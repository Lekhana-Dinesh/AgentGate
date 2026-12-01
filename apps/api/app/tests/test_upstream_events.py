from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from secrets import token_hex
from threading import Barrier, Event
from time import monotonic, sleep
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError

from app.core.config import get_settings
from app.core.enums import JobStatus
from app.core.errors import AppError
from app.models import Agent, ApprovalRequest, AuditEvent, BusinessOperation, Job, Tool, ToolCall, UpstreamIssuer
from app.models.base import utcnow
from app.services import upstream_event_service as upstream
from app.services.job_service import JobService
from app.services.retention_service import RetentionPurgeFilters, RetentionService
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


def test_authenticated_event_through_lost_response_and_independent_verification(
    client, seeded_tenants, session_factory, enrolled, monkeypatch,
):
    fake, tenant_id, connector_id, issuer_id, key = enrolled
    event = event_ready()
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
    assert deliver(client, issuer_id, key, event).json() == replay
    with session_factory() as db:
        assert db.get(BusinessOperation, (tenant_id, connector_id, operation_id)).admitted_call_id == call_id
        for model in (BusinessOperation, ToolCall, ApprovalRequest, Job):
            assert db.scalar(select(func.count()).select_from(model)) == 1
        assert db.get(Job, job_id).payload["execution_outcome"] == "unknown"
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
