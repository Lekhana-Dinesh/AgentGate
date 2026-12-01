import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from secrets import token_hex
from threading import Barrier, Event
from time import monotonic, sleep
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import IntegrityError

from app.core.config import get_settings
from app.core.enums import JobStatus
from app.core.errors import AppError
from app.models import (
    Agent, ApprovalRequest, AuditEvent, BusinessOperation, CaseAssessment, Job, Tenant, Tool, ToolCall, UpstreamIssuer,
    VerificationObservation,
)
from app.models.base import utcnow
from app.services import case_assurance_service as assurance
from app.services import upstream_event_service as upstream
from app.services.case_event_observer import CaseEventObserver
from app.services.job_service import JobService
from app.services.retention_service import RetentionPurgeFilters, RetentionService
from app.services.verification_binding import ReaderBinding, set_reader_binding
from app.tests.test_business_operations import ARGS, assert_error, identity_enabled, provision  # noqa: F401
from app.tests.test_execution_authorization import approve, auth, find_approval, machine_key, propose
from app.tests.test_execution_verification import configured, migrated_postgres  # noqa: F401
from app.tests.test_execution_verification import run_migration, start, verification_path
from app.verification_worker import run_once

PATH = "/v1/upstream-events"


def deliver(client, issuer_id, key, event, version=1):
    return client.post(PATH, json=event, headers=credential(issuer_id, key, version))


def credential(issuer_id, key, version=1):
    return {"Authorization": f"Bearer agup1.{issuer_id}.{version}.{key}"}


def event_ready():
    return {"type": "case.note_ready.v1", "event_id": str(uuid4()), "note": ARGS["body"]}


def install_issuer(sessions, tenant_id, connector_id, *, issuer_id=None, key=None, **scope):
    issuer_id, key = issuer_id or str(uuid4()), key or token_hex(32)
    destination = {"namespace": "synthetic-cases", "repository": ARGS["repository"], "issue_number": ARGS["number"]}
    with sessions.begin() as db:
        upstream.register(db, issuer_id=issuer_id, tenant_id=tenant_id, connector_id=connector_id,
                          key=key, **(destination | scope))
    return issuer_id, key


@pytest.fixture
def enrolled(request, seeded_tenants, session_factory):
    fake = request.getfixturevalue("identity_enabled")
    tenant_id = seeded_tenants["tenant_a"].id
    with session_factory() as db:
        connector_id = db.scalar(select(Tool.id).where(Tool.tenant_id == tenant_id, Tool.name == "GitHub"))
    issuer_id, key = install_issuer(session_factory, tenant_id, connector_id)
    return fake, tenant_id, connector_id, issuer_id, key


def dispatch_job(sessions, job_id):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        with sessions() as db:
            job = JobService().process_job(db, job_id=job_id)
            if job.status != JobStatus.QUEUED:
                return job.payload["execution_outcome"]
        sleep(0.05)
    pytest.fail("The approved job stayed queued past the test deadline.")


class FakeCaseAuthority:
    """Provider-side independently registered reader and immutable event store."""

    def __init__(self, tenant_id, issuer_id, event):
        self.tenant_id, self.issuer_id = tenant_id, issuer_id
        self.event_id = event["event_id"]
        self.events = {self.event_id: dict(event)}
        self.reader_id, self.key, self.version = str(uuid4()), token_hex(32), 1
        self.case_state = "open"
        self.reads = 0
        self.failure = None
        self.before_read = None

    def read(self, request):
        self.reads += 1
        if self.before_read:
            self.before_read()
        assert request.method == "GET" and request.url.host == "case-authority.test"
        assert request.url.path == f"/v1/tenants/{self.tenant_id}/namespaces/synthetic-cases/events/{self.event_id}"
        if request.headers.get("authorization") != f"Bearer agcase1.{self.reader_id}.{self.version}.{self.key}":
            return httpx.Response(403)
        event = self.events.get(self.event_id)
        if event is None:
            return httpx.Response(404)
        envelope = {
            "tenant_id": self.tenant_id, "issuer_id": self.issuer_id, "namespace": "synthetic-cases",
            "reader_id": self.reader_id, "reader_version": self.version,
            "nonce": request.headers["x-agentgate-read-nonce"],
            "snapshot_at": utcnow().isoformat().replace("+00:00", "Z"), "event": dict(event),
        }
        if self.failure == "unavailable":
            return httpx.Response(503)
        if self.failure == "redirect":
            return httpx.Response(302, headers={"Location": "https://example.invalid/"})
        if self.failure == "incomplete":
            return httpx.Response(206, json=envelope)
        if self.failure == "malformed":
            del envelope["event"]["note"]
        if self.failure == "duplicate_fields":
            return httpx.Response(200, content=b'{"event":{},"event":{}}',
                                  headers={"Content-Type": "application/json"})
        if self.failure == "oversized":
            return httpx.Response(200, content=b" " * 32769, headers={"Content-Type": "application/json"})
        if self.failure == "stale":
            envelope["snapshot_at"] = "2026-01-01T00:00:00Z"
        if self.failure == "cached":
            envelope["nonce"] = "cached"
        if self.failure == "identity":
            envelope["event"]["event_id"] = str(uuid4())
        if self.failure == "tenant":
            envelope["tenant_id"] = str(uuid4())
        if self.failure == "conflict" or (self.failure == "unstable" and self.reads % 2 == 0):
            envelope["event"]["note"] = "Different immutable note"
        return httpx.Response(200, json=envelope)

    def observer(self):
        return CaseEventObserver(httpx.MockTransport(self.read))

    def bind(self, sessions, *, expected=0, revoke=False):
        with sessions.begin() as db:
            assurance.set_case_reader(
                db, tenant_id=self.tenant_id, issuer_id=self.issuer_id, reader_id=self.reader_id,
                expected_version=expected, key=None if revoke else self.key,
            )


def enable_assurance(monkeypatch):
    monkeypatch.setenv("AGENTGATE_SYNTHETIC_CASE_ASSURANCE_ENABLED", "true")
    get_settings.cache_clear()


def evaluate(sessions, call_id, authority):
    return assurance.CaseAssuranceService().evaluate(
        sessions, tenant_id=authority.tenant_id, call_id=call_id, key=authority.key, observer=authority.observer(),
    )


def case_path(call_id):
    return f"/v1/operations/{call_id}/case-assessment"


def test_authenticated_event_through_lost_response_and_independent_verification(
    client, seeded_tenants, session_factory, enrolled, monkeypatch,
):
    fake, tenant_id, connector_id, issuer_id, key = enrolled
    event = event_ready()
    enable_assurance(monkeypatch)
    authority = FakeCaseAuthority(tenant_id, issuer_id, event)
    authority.bind(session_factory)
    barrier = Barrier(2, timeout=8)

    def concurrent_delivery(_):
        barrier.wait()
        response = deliver(client, issuer_id, key, event)
        assert response.status_code == 200, response.text
        return response.json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(concurrent_delivery, range(2))
    assert first == second and first["consumed"] is False
    operation_id = first["operation_id"]
    assert operation_id != event["event_id"]

    with session_factory() as db:
        first_key, _ = machine_key(db, seeded_tenants)
        base = db.get(Agent, seeded_tenants["agent_a"].id)
        independent = Agent(tenant_id=tenant_id, name="Independent synthetic agent", owner_user_id=base.owner_user_id,
                            environment=base.environment, status=base.status, allowed_tools=base.allowed_tools,
                            allowed_data_classes=base.allowed_data_classes, risk_level=base.risk_level)
        db.add(independent)
        db.flush()
        independent_seed = {**seeded_tenants, "agent_a": independent}
        second_key, _ = machine_key(db, independent_seed)
        independent_id = independent.id
    first_id = seeded_tenants["agent_a"].id
    assert first_key != second_key

    def proposal(agent):
        barrier.wait()
        agent_id, api_key = agent
        return propose(client, seeded_tenants, api_key, github=True, agent_id=agent_id, business_operation_id=operation_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        winner, duplicate = sorted(pool.map(proposal, [(first_id, first_key), (independent_id, second_key)]),
                                   key=lambda response: response.status_code)
    assert winner.status_code == 200 and winner.json()["status"] == "pending_approval", winner.text
    assert_error(duplicate, 409, "business_operation_already_admitted")
    assert fake.writes == 0
    replay = {"operation_id": operation_id, "consumed": True}
    assert deliver(client, issuer_id, key, event).json() == replay
    reviewer = auth(seeded_tenants["reviewer_a"])
    approved = approve(client, find_approval(client, winner, reviewer), reviewer)
    assert approved.status_code == 200, approved.text
    call_id = winner.json()["tool_call_id"]
    job_id = approved.json()["execution_status"]["job"]["id"]
    writing, release = Event(), Event()
    provider_write = fake.write

    def hold_dispatch(request):
        writing.set()
        assert release.wait(8)
        return provider_write(request)

    monkeypatch.setattr(fake, "write", hold_dispatch)
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(dispatch_job, session_factory, job_id)
        try:
            assert writing.wait(8)
            assert deliver(client, issuer_id, key, event).json() == replay
        finally:
            release.set()
        assert running.result(timeout=10) == "unknown"
    assert fake.writes == 1 and deliver(client, issuer_id, key, event).json() == replay
    assert_error(propose(client, seeded_tenants, first_key, github=True, business_operation_id=operation_id),
                 409, "business_operation_already_admitted")

    start(client, seeded_tenants, call_id)
    assert run_once(session_factory, fake.observer())
    verified = client.get(verification_path(call_id), headers=reviewer).json()
    assert (verified["execution_outcome"], verified["verification_state"]) == ("unknown", "observed_success")
    authority.case_state = "closed"
    outcome = evaluate(session_factory, call_id, authority)
    assert outcome["state"] == outcome["current_state"] == "observed_consistent"
    assert outcome["reason"] == "case_note_effect_matched" and outcome["predicate_version"] == 1
    assert outcome["execution_outcome"] == "unknown"
    assert outcome["operation_id"] == operation_id and outcome["upstream_event_id"] == event["event_id"]
    assert outcome["upstream_observation"]["result"] == "matched"
    assert len(outcome["upstream_observation"]["snapshot_times"]) == 2
    assert outcome["downstream_observation"]["id"] == verified["observation"]["id"]
    published = client.get(case_path(call_id), headers=reviewer)
    assert published.status_code == 200 and published.json()["id"] == outcome["id"]
    assert authority.key not in published.text and event["note"] not in published.text
    assert evaluate(session_factory, call_id, authority)["id"] == outcome["id"]
    assert authority.reads == 2
    assert deliver(client, issuer_id, key, event).json() == replay
    with session_factory() as db:
        assert db.get(BusinessOperation, (tenant_id, connector_id, operation_id)).admitted_call_id == call_id
        for model in (BusinessOperation, ToolCall, ApprovalRequest, Job):
            assert db.scalar(select(func.count()).select_from(model)) == 1
        assert db.get(Job, job_id).payload["execution_outcome"] == "unknown"
        row = db.get(CaseAssessment, outcome["id"])
        assert row.operation_id == operation_id and row.downstream_attempt == verified["observation"]["attempt"]
        audit = db.scalar(select(AuditEvent).where(
            AuditEvent.event_type == "case_assurance.assessed", AuditEvent.resource_id == row.id,
        ))
        assert audit.metadata_json["downstream_observation_id"] == verified["observation"]["id"]
        assert audit.metadata_json["state"] == "observed_consistent"
    assert fake.writes == 1


def test_issuer_boundary_rejects_agent_and_ambiguous_credentials(client, seeded_tenants, session_factory, enrolled, caplog):
    _, _, _, issuer_id, key = enrolled
    note = "Private synthetic case note only the issuer sent"
    event = {**event_ready(), "note": note}
    with session_factory() as db:
        agent_key, _ = machine_key(db, seeded_tenants)
    headers = credential(issuer_id, key)
    for supplied in ({}, auth(seeded_tenants["admin_a"]), agent_key, credential(issuer_id, token_hex(32)),
                     credential(str(uuid4()), key), list(headers.items()) * 2):
        assert_error(client.post(PATH, json=event, headers=supplied), 401, "upstream_issuer_unauthorized")
    assert propose(client, seeded_tenants, headers, github=True).status_code == 401
    malformed = client.post(PATH, headers=headers, json={**event, "tenant_id": seeded_tenants["tenant_b"].id})
    assert_error(malformed, 422, "upstream_event_invalid")
    assert note not in malformed.text and key not in malformed.text
    assert_error(client.post(PATH, headers={**headers, "Content-Type": "application/json"}, content=b" " * 32769),
                 413, "upstream_event_too_large")
    assert note not in caplog.text and key not in caplog.text
    with session_factory() as db:
        assert db.scalar(select(BusinessOperation.id)) is None


def test_namespace_and_operation_foreign_key_are_tenant_bound(client, seeded_tenants, session_factory, enrolled):
    _, tenant_id, connector_id, issuer_id, key = enrolled
    other = seeded_tenants["tenant_b"].id
    with pytest.raises(IntegrityError):
        install_issuer(session_factory, tenant_id, connector_id)
    with pytest.raises(IntegrityError):
        install_issuer(session_factory, tenant_id, connector_id, namespace="other-source", key=key)
    with pytest.raises(AppError, match="destination is unavailable"):
        install_issuer(session_factory, other, connector_id)
    with session_factory.begin() as db:
        original = db.get(Tool, connector_id)
        copied = Tool(tenant_id=other, name=original.name, type=original.type, risk_level=original.risk_level,
                      base_url=original.base_url, config=original.config, enabled=True)
        db.add(copied)
        db.flush()
        other_connector = copied.id
    other_issuer, other_key = install_issuer(session_factory, other, other_connector)
    event = event_ready()
    assert_error(deliver(client, other_issuer, key, event), 401, "upstream_issuer_unauthorized")
    one, two = (deliver(client, identity, credential_key, event).json()["operation_id"]
                for identity, credential_key in ((issuer_id, key), (other_issuer, other_key)))
    assert one != two
    with session_factory() as db:
        assert db.get(BusinessOperation, (tenant_id, connector_id, one)).upstream_issuer_id == issuer_id
        assert db.get(BusinessOperation, (other, other_connector, two)).upstream_issuer_id == other_issuer
    with pytest.raises(IntegrityError), session_factory.begin() as db:
        db.get(BusinessOperation, (other, other_connector, two)).upstream_issuer_id = issuer_id


def test_payload_and_destination_are_immutable(client, seeded_tenants, session_factory, enrolled, caplog):
    _, tenant_id, connector_id, issuer_id, key = enrolled
    event = {**event_ready(), "note": "Bound synthetic text absent from audit"}
    for injected in ({"repository": "elsewhere/issue"}, {"action": "create_issue"}, {"connector_id": connector_id},
                     {"type": "case.closed.v1"}, {"number": 99}):
        assert_error(deliver(client, issuer_id, key, {**event, **injected}), 422, "upstream_event_invalid")
    original = deliver(client, issuer_id, key, event).json()
    assert_error(deliver(client, issuer_id, key, {**event, "note": "Changed"}), 409, "upstream_event_conflict")
    assert_error(propose(client, seeded_tenants, auth(seeded_tenants["admin_a"]), github=True,
                         business_operation_id=original["operation_id"],
                         arguments={**ARGS, "body": event["note"], "number": 99}), 409, "business_operation_conflict")
    with session_factory.begin() as db:
        meta = db.scalar(select(AuditEvent.metadata_json).where(AuditEvent.event_type == "upstream_issuer.event_enrolled"))
        assert meta == {"issuer_id": issuer_id, "credential_version": 1}
        assert event["note"] not in caplog.text and key not in caplog.text
        record = db.get(BusinessOperation, (tenant_id, connector_id, original["operation_id"]))
        assert record.upstream_event_id == event["event_id"] and len(record.upstream_event_fingerprint) == 64
        db.get(Tool, connector_id).description = "Changed connector revision"
    assert deliver(client, issuer_id, key, event).json() == original
    assert_error(deliver(client, issuer_id, key, event_ready()), 409, "upstream_destination_unavailable")


def test_rotation_and_revocation_preserve_event_namespace(client, session_factory, enrolled):
    _, _, _, issuer_id, key = enrolled
    event, replacement = event_ready(), token_hex(32)
    original = deliver(client, issuer_id, key, event).json()
    with session_factory.begin() as db:
        upstream.update_credential(db, issuer_id=issuer_id, expected_version=1, new_key=replacement)
    for old_key, version in ((key, 1), (key, 2), (replacement, 1)):
        assert_error(deliver(client, issuer_id, old_key, event, version), 401, "upstream_issuer_unauthorized")
    assert deliver(client, issuer_id, replacement, event, 2).json() == original
    with pytest.raises(AppError, match="version changed"), session_factory.begin() as db:
        upstream.update_credential(db, issuer_id=issuer_id, expected_version=1, new_key=None)
    with session_factory.begin() as db:
        upstream.update_credential(db, issuer_id=issuer_id, expected_version=2, new_key=None)
    for submitted in (event, event_ready()):
        assert_error(deliver(client, issuer_id, replacement, submitted, 2), 401, "upstream_issuer_unauthorized")
    with session_factory.begin() as db:
        assert db.get(UpstreamIssuer, issuer_id).credential_digest is None
        fresh_key = token_hex(32)
        upstream.update_credential(db, issuer_id=issuer_id, expected_version=2, new_key=fresh_key)
    assert deliver(client, issuer_id, fresh_key, event, 3).json() == original


def test_revocation_wins_against_an_inflight_delivery(client, session_factory, enrolled, monkeypatch):
    _, _, _, issuer_id, key = enrolled
    checked = Event()
    original_match = upstream._matches

    def check(*args):
        matched = original_match(*args)
        if matched:
            checked.set()
        return matched

    monkeypatch.setattr(upstream, "_matches", check)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with session_factory.begin() as db:
            upstream.update_credential(db, issuer_id=issuer_id, expected_version=1, new_key=None)
            delivery = pool.submit(deliver, client, issuer_id, key, event_ready())
            assert checked.wait(5)
        assert_error(delivery.result(timeout=8), 401, "upstream_issuer_unauthorized")
    with session_factory() as db:
        assert db.scalar(select(BusinessOperation.id)) is None


def test_enrollment_and_provenance_roll_back_together(client, session_factory, enrolled, monkeypatch):
    _, _, _, issuer_id, key = enrolled
    event = event_ready()

    def fail_after_binding(db, *args, **kwargs):
        db.flush()
        raise AppError("Synthetic transaction failure.", status_code=503, code="synthetic_transaction_failure")

    with monkeypatch.context() as patch:
        patch.setattr(upstream, "_audit", fail_after_binding)
        assert_error(deliver(client, issuer_id, key, event), 503, "synthetic_transaction_failure")
    with session_factory() as db:
        assert db.scalar(select(BusinessOperation.id)) is None
        assert db.scalar(select(AuditEvent.id).where(AuditEvent.event_type == "business_operation.enrolled")) is None
    assert deliver(client, issuer_id, key, event).status_code == 200


def test_purge_and_source_deletion_preserve_consumed_events(client, seeded_tenants, session_factory, enrolled):
    _, tenant_id, _, issuer_id, key = enrolled
    event = event_ready()
    operation_id = deliver(client, issuer_id, key, event).json()["operation_id"]
    headers = auth(seeded_tenants["admin_a"])
    proposal = propose(client, seeded_tenants, headers, github=True, business_operation_id=operation_id)
    assert proposal.status_code == 200, proposal.text
    call_id = proposal.json()["tool_call_id"]
    with session_factory.begin() as db:
        db.get(ToolCall, call_id).payload_expires_at = utcnow() - timedelta(seconds=5)
    with session_factory.begin() as db:
        assert RetentionService().run_purge(
            db, tenant_id=tenant_id, dry_run=False, filters=RetentionPurgeFilters(tool_call_ids=[call_id]),
            job_id=None, requested_by_user_id=None, ip_address=None,
        ).purged == 1
        db.execute(delete(ToolCall).where(ToolCall.id == call_id))
    assert deliver(client, issuer_id, key, event).json() == {"operation_id": operation_id, "consumed": True}
    assert_error(propose(client, seeded_tenants, headers, github=True, business_operation_id=operation_id),
                 409, "business_operation_already_admitted")
    distinct = deliver(client, issuer_id, key, event_ready()).json()
    assert distinct["operation_id"] != operation_id and distinct["consumed"] is False
    assert propose(client, seeded_tenants, headers, github=True, business_operation_id=distinct["operation_id"]).status_code == 200


def test_upgrade_preserves_legacy_enrollment_and_guards_issuer_history(request, seeded_tenants, session_factory, db_session):
    request.getfixturevalue("identity_enabled")
    _, key = provision(session_factory, seeded_tenants)
    db_session.rollback()
    engine = session_factory.kw["bind"]
    with engine.connect() as db:
        fingerprint = db.scalar(text("SELECT fingerprint FROM business_operations WHERE id = :id"), {"id": key[2]})
    run_migration(engine, "0015_business_operations", downgrade=True)
    run_migration(engine, "head")
    with session_factory() as db:
        existing = db.get(BusinessOperation, key)
        assert existing.fingerprint == fingerprint and existing.upstream_issuer_id is None
    install_issuer(session_factory, key[0], key[1])
    with pytest.raises(RuntimeError, match="Retain upstream issuer"):
        run_migration(engine, "0015_business_operations", downgrade=True)


def test_upstream_endpoint_is_disabled_by_default(client, monkeypatch):
    monkeypatch.setenv("AGENTGATE_SYNTHETIC_BUSINESS_OPERATIONS_ENABLED", "false")
    get_settings.cache_clear()
    assert_error(deliver(client, str(uuid4()), token_hex(32), event_ready()), 404, "upstream_event_unavailable")


@pytest.fixture
def case_ready(client, seeded_tenants, session_factory, enrolled, monkeypatch):
    fake, tenant_id, _, issuer_id, key = enrolled
    enable_assurance(monkeypatch)
    event = event_ready()
    authority = FakeCaseAuthority(tenant_id, issuer_id, event)
    authority.bind(session_factory)
    operation_id = deliver(client, issuer_id, key, event).json()["operation_id"]
    reviewer = auth(seeded_tenants["reviewer_a"])
    response = propose(client, seeded_tenants, auth(seeded_tenants["admin_a"]),
                       github=True, business_operation_id=operation_id)
    assert response.status_code == 200, response.text
    call_id = response.json()["tool_call_id"]
    approved = approve(client, find_approval(client, response, reviewer), reviewer)
    assert approved.status_code == 200, approved.text
    job_id = approved.json()["execution_status"]["job"]["id"]
    assert dispatch_job(session_factory, job_id) == "unknown"
    start(client, seeded_tenants, call_id)
    return fake, authority, call_id


def verify_case_downstream(client, seeded_tenants, sessions, fake, call_id):
    assert run_once(sessions, fake.observer())
    verified = client.get(verification_path(call_id), headers=auth(seeded_tenants["reviewer_a"])).json()
    assert verified["verification_state"] == "observed_success"
    return verified["observation"]


@pytest.mark.parametrize(("failure", "reason", "state"), [
    ("missing", "upstream_missing", "inconclusive"),
    ("unavailable", "upstream_unavailable", "inconclusive"),
    ("incomplete", "upstream_incomplete", "inconclusive"),
    ("oversized", "upstream_incomplete", "inconclusive"),
    ("stale", "upstream_stale", "inconclusive"),
    ("cached", "upstream_stale", "inconclusive"),
    ("malformed", "upstream_invalid_payload", "inconclusive"),
    ("duplicate_fields", "upstream_invalid_payload", "inconclusive"),
    ("identity", "upstream_identity_conflict", "inconclusive"),
    ("tenant", "upstream_identity_conflict", "inconclusive"),
    ("unstable", "upstream_unstable", "inconclusive"),
    ("redirect", "upstream_unexpected_status", "inconclusive"),
    ("conflict", "immutable_event_conflict", "observed_inconsistent"),
])
def test_case_assessment_rejects_unusable_upstream_evidence(
    client, seeded_tenants, session_factory, case_ready, failure, reason, state,
):
    fake, authority, call_id = case_ready
    verify_case_downstream(client, seeded_tenants, session_factory, fake, call_id)
    authority.failure = failure
    if failure == "missing":
        authority.events.clear()
    for _ in range(3):
        outcome = evaluate(session_factory, call_id, authority)
        assert outcome["current_state"] in {"pending", state}
        assert outcome["reason"] == reason
    assert outcome["state"] == state and outcome["execution_outcome"] == "unknown"
    assert outcome["downstream_observation"]["result"] == "observed_success"
    assert authority.reads <= 6 and fake.writes == 1
    if failure == "redirect":
        assert authority.reads == 1


def test_case_assessment_waits_for_both_systems(client, seeded_tenants, session_factory, case_ready):
    fake, authority, call_id = case_ready
    pending = evaluate(session_factory, call_id, authority)
    assert pending["state"] == "pending" and pending["attempts"] == 0 and authority.reads == 0
    github_comments, fake.comments = fake.comments, []
    assert run_once(session_factory, fake.observer())
    assert evaluate(session_factory, call_id, authority)["attempts"] == 0
    fake.comments = github_comments
    with session_factory.begin() as db:
        db.execute(text("UPDATE operation_verifications SET next_attempt_at=clock_timestamp()"))
    verify_case_downstream(client, seeded_tenants, session_factory, fake, call_id)
    event = authority.events.pop(authority.event_id)
    assert evaluate(session_factory, call_id, authority)["reason"] == "upstream_missing"
    authority.events[authority.event_id] = event
    outcome = evaluate(session_factory, call_id, authority)
    assert outcome["id"] == pending["id"] and outcome["attempts"] == 2
    assert outcome["state"] == "observed_consistent" and fake.writes == 1


def test_case_assessment_access_boundaries(client, seeded_tenants, session_factory, case_ready, enrolled, monkeypatch):
    fake, authority, call_id = case_ready
    verify_case_downstream(client, seeded_tenants, session_factory, fake, call_id)
    service = assurance.CaseAssuranceService()
    with pytest.raises(AppError, match="credential is unavailable"):
        service.evaluate(session_factory, tenant_id=authority.tenant_id, call_id=call_id, key=enrolled[-1],
                         observer=authority.observer())
    assert authority.reads == 0
    with pytest.raises(ValueError, match="distinct key"):
        with session_factory.begin() as db:
            assurance.set_case_reader(db, tenant_id=authority.tenant_id, issuer_id=authority.issuer_id,
                                      reader_id=authority.reader_id, expected_version=1, key=enrolled[-1])
    assert deliver(client, authority.issuer_id, authority.key, event_ready()).status_code == 401
    outcome = evaluate(session_factory, call_id, authority)
    reviewer = auth(seeded_tenants["reviewer_a"])
    assert client.post(case_path(call_id), headers=reviewer, json={"state": "observed_consistent"}).status_code == 405
    assert client.get(case_path(call_id), headers=auth(seeded_tenants["viewer_a"])).status_code == 403
    assert client.get(case_path(call_id), headers=auth(seeded_tenants["admin_b"])).status_code == 404
    assert client.get(case_path(call_id)).status_code == 401
    with pytest.raises(IntegrityError):
        with session_factory.begin() as db:
            db.execute(update(CaseAssessment).where(CaseAssessment.id == outcome["id"]).values(
                tenant_id=seeded_tenants["tenant_b"].id,
            ))
    monkeypatch.setenv("AGENTGATE_SYNTHETIC_CASE_ASSURANCE_ENABLED", "false")
    get_settings.cache_clear()
    assert client.get(case_path(call_id), headers=reviewer).status_code == 404


def test_case_assessment_rejects_wrong_operation_and_stale_downstream(client, seeded_tenants, session_factory, case_ready):
    fake, authority, call_id = case_ready
    observation = verify_case_downstream(client, seeded_tenants, session_factory, fake, call_id)
    with session_factory.begin() as db:
        call = db.get(ToolCall, call_id)
        payload = call.request_payload
        binding = payload["execution_authorization"]
        call.request_payload = {**payload, "execution_authorization": {**binding, "business_operation_id": str(uuid4())}}
    with pytest.raises(AppError, match="Case assessment not found"):
        evaluate(session_factory, call_id, authority)
    with session_factory.begin() as db:
        db.get(ToolCall, call_id).request_payload = payload
        db.get(VerificationObservation, observation["id"]).started_at = utcnow() - timedelta(seconds=61)
    assert evaluate(session_factory, call_id, authority)["reason"] == "downstream_evidence_stale"
    assert authority.reads == 0 and fake.writes == 1


def test_case_assessment_requires_a_unique_downstream_effect(client, seeded_tenants, session_factory, case_ready):
    fake, authority, call_id = case_ready
    fake.comments.append({**fake.comments[0], "id": 72})
    assert run_once(session_factory, fake.observer())
    outcome = evaluate(session_factory, call_id, authority)
    assert outcome["state"] == "observed_inconsistent" and outcome["reason"] == "downstream_effect_conflict"
    assert outcome["downstream_observation"]["result"] == "duplicate_observations"
    assert fake.writes == 1


def test_case_assessment_requires_the_historical_signing_key(
    client, seeded_tenants, session_factory, case_ready, monkeypatch,
):
    fake, authority, call_id = case_ready
    verify_case_downstream(client, seeded_tenants, session_factory, fake, call_id)
    monkeypatch.setenv("AGENTGATE_SECRET_KEY", token_hex(32))
    get_settings.cache_clear()
    outcome = evaluate(session_factory, call_id, authority)
    assert outcome["state"] == "inconclusive" and outcome["reason"] == "approval_receipt_unverifiable"
    assert authority.reads == 0 and fake.writes == 1


def test_case_assessment_cannot_use_a_snapshot_deleted_between_reads(client, seeded_tenants, session_factory, case_ready):
    fake, authority, call_id = case_ready
    verify_case_downstream(client, seeded_tenants, session_factory, fake, call_id)

    def delete_after_first_read():
        if authority.reads == 2:
            authority.events.clear()

    authority.before_read = delete_after_first_read
    outcome = evaluate(session_factory, call_id, authority)
    assert outcome["state"] == "pending" and outcome["reason"] == "upstream_missing"
    assert outcome["upstream_observation"]["snapshot_times"] == []
    assert authority.reads == 2 and fake.writes == 1


@pytest.mark.parametrize("change", [
    "revoke_upstream", "rotate_upstream", "revoke_downstream", "purge", "delete", "delete_observation",
])
def test_case_assessment_discards_inflight_evidence(
    client, seeded_tenants, session_factory, case_ready, change,
):
    fake, authority, call_id = case_ready
    observation = verify_case_downstream(client, seeded_tenants, session_factory, fake, call_id)
    reading, release = Event(), Event()

    def wait_for_change():
        reading.set()
        assert release.wait(8)

    authority.before_read = wait_for_change
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(evaluate, session_factory, call_id, authority)
        try:
            assert reading.wait(8)
            if change == "revoke_upstream":
                authority.bind(session_factory, expected=1, revoke=True)
            if change == "rotate_upstream":
                next_reader = FakeCaseAuthority(authority.tenant_id, authority.issuer_id, authority.events[authority.event_id])
                next_reader.reader_id = authority.reader_id
                next_reader.bind(session_factory, expected=1)
            if change == "revoke_downstream":
                with session_factory.begin() as db:
                    binding = ReaderBinding.model_validate(db.get(Tenant, authority.tenant_id).verification_reader_binding)
                    set_reader_binding(db, authority.tenant_id, binding.model_copy(update={"enabled": False}))
            if change == "purge":
                with session_factory.begin() as db:
                    db.get(ToolCall, call_id).payload_expires_at = utcnow() - timedelta(seconds=5)
                with session_factory.begin() as db:
                    assert RetentionService().run_purge(
                        db, tenant_id=authority.tenant_id, dry_run=False,
                        filters=RetentionPurgeFilters(tool_call_ids=[call_id]), job_id=None,
                        requested_by_user_id=None, ip_address=None,
                    ).purged == 1
            if change == "delete":
                with session_factory.begin() as db:
                    db.execute(delete(ToolCall).where(ToolCall.id == call_id))
            if change == "delete_observation":
                with session_factory.begin() as db:
                    db.execute(delete(VerificationObservation).where(VerificationObservation.id == observation["id"]))
        finally:
            release.set()
        if change in {"purge", "delete"}:
            with pytest.raises(AppError, match="Case assessment not found"):
                pending.result(timeout=8)
            with session_factory() as db:
                assert db.scalar(select(func.count()).select_from(CaseAssessment)) == 0
                assert db.scalar(select(BusinessOperation.admitted_call_id)) == call_id
        else:
            outcome = pending.result(timeout=8)
            assert outcome["state"] == "inconclusive"
            assert outcome["reason"] == {
                "revoke_upstream": "upstream_reader_changed", "rotate_upstream": "upstream_reader_changed",
                "revoke_downstream": "downstream_reader_changed", "delete_observation": "evidence_binding_changed",
            }[change]
            assert outcome["upstream_observation"] is None
    assert fake.writes == 1


def test_case_assessment_single_claim_and_expiry(client, seeded_tenants, session_factory, case_ready):
    fake, authority, call_id = case_ready
    verify_case_downstream(client, seeded_tenants, session_factory, fake, call_id)
    reading, release = Event(), Event()

    def wait_for_concurrent_call():
        reading.set()
        assert release.wait(8)

    authority.before_read = wait_for_concurrent_call
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(evaluate, session_factory, call_id, authority)
        try:
            assert reading.wait(8)
            duplicate = evaluate(session_factory, call_id, authority)
            assert duplicate["state"] == "pending" and duplicate["attempts"] == 1
        finally:
            release.set()
        published = first.result(timeout=8)
    assert published["id"] == duplicate["id"] and published["state"] == "observed_consistent"
    assert authority.reads == 2 and fake.writes == 1
    authority.bind(session_factory, expected=1, revoke=True)
    reviewer = auth(seeded_tenants["reviewer_a"])
    revoked = client.get(case_path(call_id), headers=reviewer).json()
    assert revoked["state"] == "observed_consistent" and revoked["current_reason"] == "evidence_binding_changed"
    with session_factory.begin() as db:
        db.get(CaseAssessment, published["id"]).fresh_until = utcnow() - timedelta(seconds=1)
    expired = client.get(case_path(call_id), headers=reviewer).json()
    assert expired["state"] == "observed_consistent" and expired["current_reason"] == "assessment_expired"
    assert expired["current_state"] == "inconclusive"


def test_case_assessment_rollback_and_worker_recovery(client, seeded_tenants, session_factory, case_ready, monkeypatch):
    fake, authority, call_id = case_ready
    verify_case_downstream(client, seeded_tenants, session_factory, fake, call_id)
    service = assurance.CaseAssuranceService()
    audit = assurance._audit
    old_claim = service._claim(session_factory, authority.tenant_id, call_id, upstream._credential_digest(authority.key))

    def fail_publication(db, resource_id, tenant_id, action, metadata):
        audit(db, resource_id, tenant_id, action, metadata)
        if action == "assessed":
            raise RuntimeError("forced publication rollback")

    read = asyncio.run(authority.observer().observe(
        old_claim.scope, reader_id=UUID(authority.reader_id), version=1, key=authority.key,
    ))
    with monkeypatch.context() as patch:
        patch.setattr(assurance, "_audit", fail_publication)
        with pytest.raises(RuntimeError, match="forced publication rollback"):
            service._publish(session_factory, old_claim, read)
    with session_factory.begin() as db:
        row = db.get(CaseAssessment, old_claim.assessment_id)
        assert row.state == "pending" and row.lease_id == old_claim.lease_id and row.upstream_evidence is None
        assert db.scalar(select(func.count()).select_from(AuditEvent).where(
            AuditEvent.event_type == "case_assurance.assessed",
        )) == 0
        row.lease_started_at -= assurance.LEASE
    recovered = evaluate(session_factory, call_id, authority)
    assert recovered["state"] == "observed_consistent" and recovered["attempts"] == 2
    assert not service._publish(session_factory, old_claim, read)
    assert fake.writes == 1


def test_case_assurance_upgrade_preserves_0016_events(client, session_factory, enrolled, monkeypatch):
    _, tenant_id, connector_id, issuer_id, key = enrolled
    event = event_ready()
    operation_id = deliver(client, issuer_id, key, event).json()["operation_id"]
    engine = session_factory.kw["bind"]
    run_migration(engine, "0016_upstream_event_identity", downgrade=True)
    with engine.connect() as db:
        legacy = db.execute(text("SELECT upstream_event_id, upstream_event_fingerprint FROM business_operations")).one()
    run_migration(engine, "head")
    with session_factory() as db:
        operation = db.get(BusinessOperation, (tenant_id, connector_id, operation_id))
        assert (operation.upstream_event_id, operation.upstream_event_fingerprint) == legacy
        assert db.get(UpstreamIssuer, issuer_id).case_reader_id is None
    enable_assurance(monkeypatch)
    authority = FakeCaseAuthority(tenant_id, issuer_id, event)
    authority.bind(session_factory)
    authority.bind(session_factory, expected=1, revoke=True)
    with pytest.raises(RuntimeError, match="Retain case assurance"):
        run_migration(engine, "0016_upstream_event_identity", downgrade=True)
