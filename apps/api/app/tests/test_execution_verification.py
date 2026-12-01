from __future__ import annotations

import asyncio
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

import httpx
import pytest
from alembic import command
from alembic.config import Config
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, event, func, inspect, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app.core.config import get_settings
from app.core.enums import JobStatus
from app.db.base import Base
from app.models import AuditEvent, Job, OperationVerification, Tenant, Tool, ToolCall, VerificationObservation
from app.models.base import utcnow
from app.services.execution_authorization import timestamp
from app.services.execution_verification_service import ExecutionVerificationService
from app.services.github_comment_verifier import GitHubCommentVerifier, Observation, Reason, Result
from app.services.job_service import JobService
from app.services.retention_service import RetentionPurgeFilters, RetentionService
from app.services.verification_binding import (
    CUTOFF_KEY, ReaderBinding, VerificationDescriptor, body_digest, evidence_key_id, set_reader_binding,
)
from app.tests.test_execution_authorization import auth, queue
from app.tools.github_adapter import GitHubToolAdapter
from app.tools.github_auth import ConfiguredGitHubAuthProvider, GitHubAuthContext
from app.verification_worker import run_once, verify_database_role

ORIGIN = "https://api.github.com"
REPO = "/repos/octocat/hello-world"
ISSUE = f"{REPO}/issues/16"
KEY = bytes(range(32))
READER = "synthetic_reader_only"
WRITER = "synthetic_mutation_only"
MARKER = "<!-- agentgate-verification:eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee -->"


class FakeGitHub:
    def __init__(self):
        self.writes = 0
        self.reads = []
        self.comments: list[dict] = []
        self.lost_response = True
        self.list_reads = 0
        self.reader_user_id = 45
        self.list_response = None

    @staticmethod
    def comment(body: str, identifier: int = 71, actor: int = 54) -> dict:
        return {
            "id": identifier, "body": body, "user": {"id": actor},
            "issue_url": f"{ORIGIN}{ISSUE}", "html_url": "https://example.test/comment",
            "created_at": "2026-01-01T00:00:00Z",
        }

    def write(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == f"{ISSUE}/comments"
        assert request.headers["authorization"] == f"Bearer {WRITER}"
        self.writes += 1
        item = self.comment(json.loads(request.content)["body"])
        self.comments.append(item)
        if self.lost_response:
            raise httpx.ReadTimeout("The fake provider committed before the response was lost.")
        return httpx.Response(201, json=item)

    def read(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and request.url.host == "api.github.com"
        assert request.headers["authorization"] == f"Bearer {READER}"
        path = request.url.path
        self.reads.append(path)
        if path == "/user":
            return httpx.Response(200, json={"id": self.reader_user_id})
        if path == REPO:
            return httpx.Response(200, json={"id": 55, "full_name": "octocat/Hello-World"})
        if path == ISSUE:
            return httpx.Response(200, json={
                "id": 56, "number": 16, "repository_url": f"{ORIGIN}{REPO}",
            })
        if path == f"{ISSUE}/comments":
            self.list_reads += 1
            if self.list_response:
                return self.list_response(request, self.list_reads)
            return httpx.Response(200, json=self.comments)
        if path == f"{REPO}/issues/comments/71":
            return httpx.Response(200, json=self.comments[0])
        raise AssertionError("Unexpected provider endpoint.")

    def observer(self) -> GitHubCommentVerifier:
        return GitHubCommentVerifier(httpx.MockTransport(self.read))


def reader_binding(**overrides) -> ReaderBinding:
    return ReaderBinding.model_validate({
        "reader_id": uuid4(), "version": 1, "enabled": True, "connector_id": uuid4(),
        "connector_version": 1.0, "installation_id": 77, "repository": "octocat/hello-world",
        "repository_id": 55, "issue_number": 16, "issue_id": 56, "actor_id": 54,
        "reader_user_id": 45, **overrides,
    })


@pytest.mark.parametrize(("case", "result", "reason"), [
    ("success", Result.SUCCESS, Reason.EXACT),
    ("receipt", Result.SUCCESS, Reason.EXACT),
    ("duplicates", Result.DUPLICATES, Reason.DUPLICATES),
    ("different_actor", Result.MISMATCH, Reason.CONFLICT),
    ("different_body", Result.MISMATCH, Reason.CONFLICT),
    ("different_issue", Result.MISMATCH, Reason.RESOURCE_IDENTITY),
    ("different_reader", Result.INCONCLUSIVE, Reason.READER_IDENTITY),
    ("different_key", Result.INCONCLUSIVE, Reason.EVIDENCE_KEY),
    ("missing", Result.INCONCLUSIVE, Reason.MISSING),
    ("permission", Result.INCONCLUSIVE, Reason.PERMISSION),
    ("rate", Result.INCONCLUSIVE, Reason.RATE),
    ("partial", Result.INCONCLUSIVE, Reason.INCOMPLETE),
    ("repeated", Result.INCONCLUSIVE, Reason.REPEATED),
    ("unstable", Result.INCONCLUSIVE, Reason.UNSTABLE),
    ("redirect", Result.INCONCLUSIVE, Reason.HTTP),
    ("unavailable", Result.INCONCLUSIVE, Reason.UNAVAILABLE),
    ("hidden", Result.INCONCLUSIVE, Reason.HIDDEN),
    ("timeout", Result.INCONCLUSIVE, Reason.TRANSPORT),
    ("malformed", Result.INCONCLUSIVE, Reason.INVALID),
])
def test_matcher(case, result, reason):
    fake = FakeGitHub()
    approved_body = f"Status update\n\n{MARKER}"
    item = fake.comment(approved_body)
    fake.comments = [item]
    binding = reader_binding(issue_id=999) if case == "different_issue" else reader_binding()
    if case == "duplicates":
        fake.comments += [fake.comment(approved_body, 72)]
    if case == "different_actor":
        item["user"]["id"] = 999
    if case == "different_body":
        item["body"] = f"Different body\n\n{MARKER}"
    if case == "missing":
        fake.comments = []
    if case == "different_reader":
        fake.reader_user_id = 54

    def altered_list(request, read_number):
        if case == "timeout":
            raise httpx.ReadTimeout("synthetic error payload omitted")
        if case == "repeated":
            assert request.url.params["page"] == str(read_number)
            return httpx.Response(200, json=[item], headers={
                "Link": '<https://untrusted.example/comments>; rel="next"',
            })
        if case == "unstable":
            return httpx.Response(200, json=[item] if read_number == 1 else [])
        responses = {
            "permission": httpx.Response(403),
            "rate": httpx.Response(429, headers={"Retry-After": "60"}),
            "partial": httpx.Response(206, json=[item]),
            "redirect": httpx.Response(302, headers={"Location": "https://untrusted.example/"}),
            "unavailable": httpx.Response(503),
            "hidden": httpx.Response(404),
            "malformed": httpx.Response(200, json=[{"id": 71}]),
        }
        return responses[case]

    if case not in {"success", "receipt", "duplicates", "different_actor", "different_body",
                    "different_issue", "different_reader", "different_key", "missing"}:
        fake.list_response = altered_list
    descriptor = VerificationDescriptor(
        version=1, reader=binding, marker=MARKER, body_digest=body_digest(KEY, approved_body),
        evidence_key_id=evidence_key_id(KEY),
    )
    found = asyncio.run(fake.observer().observe(
        descriptor, 71 if case == "receipt" else None, token=READER,
        key=b"wrong" if case == "different_key" else KEY,
    ))
    assert (found.result, found.reason) == (result, reason)
    assert fake.writes == 0
    if case == "rate":
        assert found.retry_after == 60


def run_migration(engine, target, *, downgrade=False):
    config = Config("alembic.ini")
    config.set_main_option("path_separator", "os")
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        (command.downgrade if downgrade else command.upgrade)(config, target)


@pytest.fixture(name="session_factory")
def migrated_postgres():
    url = os.getenv("AGENTGATE_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set AGENTGATE_TEST_POSTGRES_URL to a disposable PostgreSQL database.")
    schema = f"verification_test_{uuid4().hex}"
    control = create_engine(url)
    with control.begin() as connection:
        connection.execute(CreateSchema(schema))
    engine = create_engine(url, connect_args={
        "options": f"-csearch_path={schema} -cstatement_timeout=10000 -clock_timeout=8000",
    })
    try:
        run_migration(engine, "head")
        yield sessionmaker(bind=engine, autoflush=False)
    finally:
        engine.dispose()
        with control.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True))
        control.dispose()


@pytest.fixture
def configured(client, seeded_tenants, db_session, monkeypatch):
    monkeypatch.setenv("AGENTGATE_REQUIRE_CONSEQUENTIAL_APPROVAL", "true")
    monkeypatch.setenv("AGENTGATE_JOB_DISPATCH_MODE", "worker")
    monkeypatch.setenv("AGENTGATE_EXECUTION_VERIFICATION_ENABLED", "true")
    monkeypatch.setenv("AGENTGATE_VERIFICATION_EVIDENCE_KEY", KEY.hex())
    get_settings.cache_clear()
    tenant_id = seeded_tenants["tenant_a"].id
    tool = db_session.scalar(select(Tool).where(Tool.tenant_id == tenant_id, Tool.name == "GitHub"))
    tool.config = {**tool.config, "auth_mode": "github_app", "installation_id": "77", "app_id": "78"}
    db_session.flush()
    binding = reader_binding(connector_id=tool.id, connector_version=timestamp(tool.updated_at))
    set_reader_binding(db_session, tenant_id, binding)
    db_session.commit()
    env_name = f"AGENTGATE_VERIFIER_READER_{binding.reader_id.hex.upper()}_V1"
    monkeypatch.setenv(env_name, READER)
    policy = client.post("/v1/policies", headers=auth(seeded_tenants["admin_a"]), json={
        "name": "Exact GitHub comment", "decision": "allow", "severity": "high",
        "conditions": {"match": "all", "rules": [
            {"field": "tool_name", "operator": "equals", "value": "GitHub"},
            {"field": "action_name", "operator": "equals", "value": "comment_on_issue_or_pr"},
        ]},
    })
    assert policy.status_code == 201, policy.text
    fake = FakeGitHub()
    monkeypatch.setattr(ConfiguredGitHubAuthProvider, "get_auth_context", lambda *_args, **_kwargs:
                        GitHubAuthContext({"Authorization": f"Bearer {WRITER}"}, "github_app"))
    monkeypatch.setattr(GitHubToolAdapter, "_build_client", lambda _self, **kwargs:
                        httpx.Client(
                            base_url=kwargs["base_url"], headers=kwargs["auth_headers"],
                            transport=httpx.MockTransport(fake.write),
                        ))
    return fake, binding, env_name


def dispatch(client, seeded, sessions):
    job_id, call_id = queue(client, seeded, github=True)
    deadline = monotonic() + 5
    while monotonic() < deadline:
        with sessions() as db:
            job = JobService().process_job(db, job_id=job_id)
            if job.status != JobStatus.QUEUED:
                return job_id, call_id, job.payload["execution_outcome"]
        # A backwards wall-clock adjustment can temporarily make the queued job not due.
        sleep(0.05)
    pytest.fail("The approved execution job stayed queued past the test deadline.")


def verification_path(call_id):
    return f"/v1/operations/{call_id}/verification"


def start(client, seeded, call_id):
    response = client.post(verification_path(call_id), headers=auth(seeded["reviewer_a"]))
    assert response.status_code == 200, response.text
    return response.json()


def count_evidence(sessions, row_id):
    with sessions() as db:
        return db.scalar(select(func.count()).select_from(VerificationObservation).where(
            VerificationObservation.verification_id == row_id,
        ))


def make_due(sessions, row_id, *, expire_lease=False):
    earlier = utcnow() - timedelta(seconds=1)
    values = {"next_attempt_at": earlier}
    if expire_lease:
        values["lease_expires_at"] = earlier
    with sessions.begin() as db:
        db.execute(update(OperationVerification).where(OperationVerification.id == row_id).values(**values))


def test_lost_response_preserves_execution_and_publishes_independent_observation(
    client, seeded_tenants, session_factory, configured,
):
    fake, _, _ = configured
    job_id, call_id, outcome = dispatch(client, seeded_tenants, session_factory)
    assert outcome == "unknown" and fake.writes == 1
    assert fake.comments[0]["body"].startswith("Status update\n\n<!-- agentgate-verification:")
    path = verification_path(call_id)
    reviewer = auth(seeded_tenants["reviewer_a"])
    assert client.post(path, headers=auth(seeded_tenants["developer_a"])).status_code == 403
    for method in (client.post, client.get):
        assert method(path, headers=auth(seeded_tenants["admin_b"])).status_code == 404
    forged = client.post(path, headers=reviewer, json={
        "reader_id": str(uuid4()), "observation": {"result": "observed_success"}, "receipt_id": 71,
    })
    assert forged.status_code == 422
    pending = start(client, seeded_tenants, call_id)
    assert pending["verification_state"] == "pending" and pending["attempts"] == 0
    assert JobService().process_due_jobs(session_factory=session_factory) == 0
    assert run_once(session_factory, fake.observer())
    observed = client.get(path, headers=reviewer).json()
    assert observed["execution_outcome"] == "unknown"
    assert observed["verification_state"] == "observed_success"
    assert observed["observation"]["comment_ids"] == [71]
    assert not observed["observation"]["stale"]
    assert client.get(f"/v1/jobs/{job_id}", headers=reviewer).json()["execution_outcome"] == "unknown"
    assert observed == start(client, seeded_tenants, call_id)
    assert not run_once(session_factory, fake.observer()) and fake.writes == 1
    with session_factory() as db:
        evidence = db.get(VerificationObservation, observed["observation"]["id"])
        assert db.get(AuditEvent, evidence.audit_event_id).event_type == "verification.observed"
        assert db.get(Job, job_id).attempts == 1
        assert db.get(ToolCall, call_id).response_payload["execution_outcome"] == "unknown"
    assert fake.reads.count(f"{ISSUE}/comments") == 2
    assert "agentgate-verification:" not in json.dumps(observed)
    with pytest.raises(RuntimeError, match="evidence must be handled"):
        run_migration(session_factory.kw["bind"], "0013_add_jira_tool_type_foundation", downgrade=True)


@pytest.mark.parametrize("obstruction", ["cutoff", "receipt", "connector", "credential"])
def test_incompatible_and_missing_bindings(client, seeded_tenants, session_factory, configured, monkeypatch, obstruction):
    fake, binding, env_name = configured
    fake.lost_response = False
    job_id, call_id, outcome = dispatch(client, seeded_tenants, session_factory)
    assert outcome == "confirmed_success"
    with session_factory.begin() as db:
        call = db.get(ToolCall, call_id)
        job = db.get(Job, job_id)
        if obstruction == "cutoff":
            call.request_payload = {**call.request_payload, CUTOFF_KEY: {"seal": "forged"}}
        if obstruction == "receipt":
            job.payload = {**job.payload, "verification_receipt_id": 72}
        if obstruction == "connector":
            tenant = db.get(Tenant, call.tenant_id)
            tenant.verification_reader_binding = binding.model_copy(update={"actor_id": 999}).model_dump(mode="json")
    if obstruction == "credential":
        monkeypatch.delenv(env_name)
        start(client, seeded_tenants, call_id)
        assert run_once(session_factory, fake.observer())
        result = client.get(verification_path(call_id), headers=auth(seeded_tenants["reviewer_a"])).json()
        assert result["verification_state"] == "inconclusive"
        assert result["reason"] == "reader_credential_unavailable"
        assert not fake.reads
    else:
        result = client.post(verification_path(call_id), headers=auth(seeded_tenants["reviewer_a"]))
        assert result.status_code == 409


def test_concurrent_starts_claims_and_crash_budget(client, seeded_tenants, session_factory, configured):
    _, call_id, _ = dispatch(client, seeded_tenants, session_factory)
    reviewer = auth(seeded_tenants["reviewer_a"])
    service = ExecutionVerificationService()
    with ThreadPoolExecutor(4) as threads:
        responses = list(threads.map(lambda _: client.post(verification_path(call_id), headers=reviewer), range(4)))
        assert all(response.status_code == 200 for response in responses)
        ids = {response.json()["id"] for response in responses}
        assert len(ids) == 1
        claims = [claim for claim in threads.map(lambda _: service.claim(session_factory), range(4)) if claim]
    row_id = ids.pop()
    assert len(claims) == 1
    stale = claims[0]
    for attempt in range(1, 4):
        make_due(session_factory, row_id, expire_lease=True)
        assert service.claim(session_factory) is None
        assert count_evidence(session_factory, row_id) == attempt
        if attempt < 3:
            make_due(session_factory, row_id)
            current = service.claim(session_factory)
            assert current.generation == attempt + 1
        assert not service.complete(session_factory, stale, Observation(Result.SUCCESS, Reason.EXACT, (71,)))
    terminal = start(client, seeded_tenants, call_id)
    assert (terminal["attempts"], terminal["verification_state"], terminal["reason"]) == (
        3, "inconclusive", "lease_expired",
    )
    assert service.claim(session_factory) is None


def test_delayed_visibility_retries_only_reads(client, seeded_tenants, session_factory, configured):
    fake, _, _ = configured
    _, call_id, _ = dispatch(client, seeded_tenants, session_factory)
    pending = start(client, seeded_tenants, call_id)
    fake.list_response = lambda *_: httpx.Response(200, json=[])
    assert run_once(session_factory, fake.observer())
    status = start(client, seeded_tenants, call_id)
    assert status["verification_state"] == "pending" and status["reason"] == "match_not_visible"
    fake.list_response = None
    make_due(session_factory, pending["id"])
    assert run_once(session_factory, fake.observer())
    status = start(client, seeded_tenants, call_id)
    assert status["verification_state"] == "observed_success"
    assert status["attempts"] == 2 and fake.writes == 1


@pytest.mark.parametrize("event", ["revocation", "retention", "retention_after_success", "transaction_failure"])
def test_revocation_retention_and_atomic_failure(
    client, seeded_tenants, session_factory, configured, monkeypatch, event,
):
    _, binding, _ = configured
    _, call_id, _ = dispatch(client, seeded_tenants, session_factory)
    row_id = start(client, seeded_tenants, call_id)["id"]
    service = ExecutionVerificationService()
    claim = service.claim(session_factory)
    assert claim is not None
    outcome = Observation(Result.SUCCESS, Reason.EXACT, (71,))
    if event == "revocation":
        with session_factory.begin() as db:
            set_reader_binding(db, claim.tenant_id, binding.model_copy(update={"enabled": False}))
        assert not service.complete(session_factory, claim, outcome)
        assert start(client, seeded_tenants, call_id)["verification_state"] == "cancelled"
    elif event in {"retention", "retention_after_success"}:
        if event == "retention_after_success":
            assert service.complete(session_factory, claim, outcome)
            assert count_evidence(session_factory, row_id) == 1
        with session_factory.begin() as db:
            result = RetentionService().run_purge(
                db, tenant_id=claim.tenant_id, dry_run=False,
                filters=RetentionPurgeFilters(tool_call_ids=[call_id]), job_id=None,
                requested_by_user_id=None, ip_address=None, now=utcnow() + timedelta(days=1000),
            )
            assert result.purged == 1
        assert not service.complete(session_factory, claim, outcome)
        assert client.post(verification_path(call_id), headers=auth(seeded_tenants["reviewer_a"])).status_code == 409
        assert client.get(verification_path(call_id), headers=auth(seeded_tenants["reviewer_a"])).status_code == 404
    else:
        record = service._record

        def abort(db, *args):
            record(db, *args)
            db.flush()
            raise RuntimeError("simulated write transaction failure")

        monkeypatch.setattr(service, "_record", abort)
        with pytest.raises(RuntimeError, match="simulated write transaction failure"):
            service.complete(session_factory, claim, outcome)
        with session_factory() as db:
            row = db.get(OperationVerification, row_id)
            assert row.state == "pending" and row.lease_id == claim.lease_id
            assert db.scalar(select(AuditEvent.id).where(
                AuditEvent.resource_id == row_id, AuditEvent.event_type == "verification.observed",
            )) is None
    assert count_evidence(session_factory, row_id) == 0


def test_revocation_can_commit_during_provider_io(client, seeded_tenants, session_factory, configured):
    fake, binding, _ = configured
    _, call_id, _ = dispatch(client, seeded_tenants, session_factory)
    status = start(client, seeded_tenants, call_id)
    tenant_id = seeded_tenants["tenant_a"].id

    def revoke_while_reading(_request, read_number):
        if read_number == 1:
            with session_factory.begin() as db:
                # A leaked tenant lock would time out this transaction.
                set_reader_binding(db, tenant_id, binding.model_copy(update={"enabled": False}))
        return httpx.Response(200, json=fake.comments)

    fake.list_response = revoke_while_reading
    assert run_once(session_factory, fake.observer())
    view = start(client, seeded_tenants, call_id)
    assert view["verification_state"] == "cancelled"
    assert view["reason"] == "reader_binding_changed"
    assert count_evidence(session_factory, status["id"]) == 0 and fake.writes == 1


def test_migration_rolls_back_and_upgrades_with_existing_rows(session_factory, seeded_tenants, db_session):
    engine = session_factory.kw["bind"]
    tenant_id = seeded_tenants["tenant_a"].id
    db_session.rollback()
    with engine.begin() as db:
        assert "verification_observations" in inspect(db).get_table_names()
    run_migration(engine, "0013_add_jira_tool_type_foundation", downgrade=True)
    with engine.begin() as db:
        assert "verification_observations" not in inspect(db).get_table_names()
        assert db.scalar(text("SELECT name FROM tenants WHERE id = :id"), {"id": tenant_id}) == "Tenant A"
    run_migration(engine, "head")
    with session_factory() as db:
        assert db.get(Tenant, tenant_id).verification_reader_binding is None


def test_dedicated_database_role_cannot_access_mutation_path(
    client, seeded_tenants, session_factory, configured, monkeypatch,
):
    fake, _, _ = configured
    _, call_id, _ = dispatch(client, seeded_tenants, session_factory)
    status = start(client, seeded_tenants, call_id)
    owner = session_factory.kw["bind"]
    role = f"test_verifier_{uuid4().hex}"
    grants = (Path(__file__).resolve().parents[4] / "scripts/grant-verifier-postgres.sql").read_text()
    with owner.begin() as db:
        if not db.scalar(text("SELECT rolsuper OR rolcreaterole FROM pg_roles WHERE rolname=current_user")):
            pytest.skip("Database test role cannot provision a disposable verifier role.")
        with pytest.raises(ValueError, match="verifier role"):
            verify_database_role(db)
        schema = db.scalar(text("SELECT current_schema()"))
        db.exec_driver_sql(f'CREATE ROLE "{role}" NOLOGIN')
        for grant in grants.replace(':"schema"', f'"{schema}"').replace(':"verifier_role"', f'"{role}"').split(";"):
            if grant.strip():
                db.exec_driver_sql(grant)
    restricted = create_engine(owner.url, connect_args={"options": f"-csearch_path={schema}"})

    @event.listens_for(restricted, "begin")
    def use_verifier(connection):
        connection.exec_driver_sql(f'SET LOCAL ROLE "{role}"')

    try:
        with restricted.begin() as db:
            verify_database_role(db)
        for forbidden in ("SELECT payload FROM jobs", "SELECT config FROM tools",
                          "SELECT request_payload FROM tool_calls",
                          "UPDATE verification_observations SET result='observed_success'"):
            with pytest.raises(DBAPIError), restricted.begin() as db:
                db.exec_driver_sql(forbidden)
        with monkeypatch.context() as environment:
            environment.setenv("AGENTGATE_ENVIRONMENT", "production")
            get_settings.cache_clear()
            assert run_once(sessionmaker(bind=restricted, autoflush=False), fake.observer())
        get_settings.cache_clear()
        assert count_evidence(session_factory, status["id"]) == 1
        assert start(client, seeded_tenants, call_id)["verification_state"] == "observed_success"
    finally:
        restricted.dispose()
        with owner.begin() as db:
            db.exec_driver_sql(f'DROP OWNED BY "{role}"')
            db.exec_driver_sql(f'DROP ROLE "{role}"')


def test_verification_migration_does_not_add_schema_drift(session_factory):
    with session_factory.kw["bind"].connect() as connection:
        differences = compare_metadata(MigrationContext.configure(connection), Base.metadata)
    old_types = {
        ("audit_export_configs", "last_exported_at"),
        ("audit_integrity_checkpoints", "checkpoint_type"),
        ("audit_integrity_checkpoints", "status"),
    }
    for changes in differences:
        assert isinstance(changes, list)
        for change in changes:
            assert change[0] == "modify_type" and (change[2], change[3]) in old_types
