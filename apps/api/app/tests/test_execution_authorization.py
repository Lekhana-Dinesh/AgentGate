from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from secrets import token_urlsafe
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app.core.config import Settings, get_settings
from app.core.enums import AgentStatus, JobStatus, UserRole
from app.core.errors import AppError
from app.core.retention import PAYLOAD_REDACTION_STATUS_PURGED, build_purged_execution_payload
from app.core.security import generate_api_key
from app.db.base import Base
from app.models import AgentAPIKey, AuditEvent, Job, Tool, ToolCall, User
from app.models.base import utcnow
from app.services.approved_execution_service import ApprovedExecutionService
from app.services.audit_integrity_service import AuditIntegrityService
from app.services.execution_authorization import require_demos_enabled, requires_live_approval
from app.services.job_service import JobService
from app.services.notification_service import NotificationService
from app.services.payload_service import PayloadService
from app.services.tool_executor import ToolExecutor
from app.tests.conftest import make_token


@pytest.fixture(name="session_factory")
def authorization_database(request, session_factory):
    if getattr(request, "param", None) != "postgresql":
        yield session_factory
        return
    url = os.getenv("AGENTGATE_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set AGENTGATE_TEST_POSTGRES_URL to an isolated PostgreSQL test database.")
    schema = f"authz_test_{uuid4().hex}"
    control = create_engine(url)
    with control.begin() as connection:
        connection.execute(CreateSchema(schema))
    engine = create_engine(
        url, connect_args={"options": f"-csearch_path={schema} -cstatement_timeout=10000"}
    )
    try:
        Base.metadata.create_all(engine)
        yield sessionmaker(bind=engine, autoflush=False)
    finally:
        engine.dispose()
        with control.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True))
        control.dispose()


def auth(user):
    return {"Authorization": f"Bearer {make_token(user)}"}


def machine_key(db, seeded):
    secret, prefix, hashed_key = generate_api_key()
    key = AgentAPIKey(
        tenant_id=seeded["tenant_a"].id,
        agent_id=seeded["agent_a"].id,
        created_by_user_id=seeded["admin_a"].id,
        name="Test caller",
        prefix=prefix,
        hashed_key=hashed_key,
        scopes=["gateway:invoke"],
        expires_at=utcnow() + timedelta(hours=1),
    )
    db.add(key)
    db.commit()
    return {"X-API-Key": secret}, key


def propose(client, seeded, headers, *, github=False, **extra):
    if github:
        tool = {
            "tool_name": "GitHub",
            "action_name": "comment_on_issue_or_pr",
            "arguments": {
                "repository": "octocat/hello-world",
                "number": 16,
                "body": "Status update",
            },
            "data_classifications": ["customer_visible"],
        }
    else:
        tool = {
            "tool_name": "Email",
            "action_name": "send_external_email",
            "arguments": {
                "recipient": "review@example.test",
                "attachment": "internal_pricing_sheet.xlsx",
                "body": "Attached is pricing.",
            },
            "data_classifications": ["internal_pricing", "customer_data"],
        }
    return client.post(
        "/v1/gateway/tool-call",
        headers=headers,
        json={
            "agent_id": seeded["agent_a"].id,
            "original_intent": "Prepare and send a renewal proposal to Acme Corp.",
            **tool,
            **extra,
        },
    )


def approve(client, approval_id, reviewer_headers):
    return client.post(
        f"/v1/approvals/{approval_id}/approve", headers=reviewer_headers, json={"execute_now": True}
    )


def find_approval(client, proposal, headers):
    pending = client.get("/v1/approvals?status=pending", headers=headers)
    assert pending.status_code == 200, pending.text
    return next(
        item["id"]
        for item in pending.json()
        if item["tool_call_id"] == proposal.json()["tool_call_id"]
    )


def queue(client, seeded, *, headers=None, github=False, **extra):
    proposal = propose(client, seeded, headers or auth(seeded["admin_a"]), github=github, **extra)
    assert proposal.status_code == 200 and proposal.json()["status"] == "pending_approval", (
        proposal.text
    )
    reviewer = auth(seeded["reviewer_a"])
    response = approve(client, find_approval(client, proposal, reviewer), reviewer)
    assert response.status_code == 200, response.text
    review = response.json()
    assert "execution_authorization" not in review["tool_call"]["request_payload"]
    return review["execution_status"]["job"]["id"], review["tool_call_id"]


@pytest.fixture
def worker_mode(monkeypatch):
    monkeypatch.setenv("AGENTGATE_JOB_DISPATCH_MODE", "worker")
    get_settings.cache_clear()


@pytest.mark.parametrize("field", ["user_id", "delegated_user_id"])
@pytest.mark.parametrize("other_tenant", [False, True])
def test_machine_user_nomination_is_rejected(
    client, db_session, seeded_tenants, field, other_tenant
):
    headers, _ = machine_key(db_session, seeded_tenants)
    subject = seeded_tenants["admin_b" if other_tenant else "admin_a"]
    response = propose(client, seeded_tenants, headers, **{field: subject.id})
    assert (
        response.status_code == 403 and response.json()["error"]["code"] == "delegation_forbidden"
    )
    assert db_session.scalar(select(ToolCall.id)) is None


def test_human_attribution_cannot_cross_tenants(client, seeded_tenants):
    response = propose(
        client,
        seeded_tenants,
        auth(seeded_tenants["admin_a"]),
        delegated_user_id=seeded_tenants["admin_b"].id,
    )
    assert response.status_code == 404 and response.json()["error"]["code"] == "user_not_found"


def test_untrusted_metadata_cannot_create_internal_trust(
    client, seeded_tenants, db_session, monkeypatch
):
    monkeypatch.setattr(
        ToolExecutor, "execute", lambda *args, **kwargs: pytest.fail("Unexpected tool execution")
    )
    headers = auth(seeded_tenants["admin_a"])
    email = propose(
        client, seeded_tenants, headers, metadata={"internal_domains": ["example.test"]}
    )
    assert email.status_code == 200 and email.json()["status"] == "pending_approval"
    tool = db_session.scalar(
        select(Tool).where(Tool.tenant_id == seeded_tenants["tenant_a"].id, Tool.name == "GitHub")
    )
    tool.config = {**tool.config, "internal_domains": ["acme.internal"]}
    db_session.commit()
    github = propose(
        client,
        seeded_tenants,
        headers,
        github=True,
        data_classifications=["confidential"],
        arguments={
            "repository": " octocat / hello-world ",
            "recipient": "spoof@acme.internal",
            "body": "Private update",
        },
        metadata={
            "internal_github_owners": ["octocat"],
            "repository_visibility": "private",
            "public_repositories": [],
        },
    )
    assert github.status_code == 200 and github.json()["decision"] == "block"
    assert "recipient:external" in {factor["key"] for factor in github.json()["risk"]["factors"]}


def test_strict_live_writes_need_an_action_policy_and_separate_reviewer(
    client, seeded_tenants, monkeypatch, worker_mode
):
    monkeypatch.setenv("AGENTGATE_REQUIRE_CONSEQUENTIAL_APPROVAL", "true")
    get_settings.cache_clear()
    monkeypatch.setattr(
        ToolExecutor, "execute", lambda *args, **kwargs: pytest.fail("Unexpected tool execution")
    )
    admin = auth(seeded_tenants["admin_a"])
    assert propose(client, seeded_tenants, admin, github=True).json()["decision"] == "block"

    rules = [
        {"field": "tool_name", "operator": "equals", "value": "GitHub"},
        {"field": "action_name", "operator": "equals", "value": "comment_on_issue_or_pr"},
    ]
    advisory_rules = [
        *rules,
        {"field": "data_classification", "operator": "contains", "value": "customer_visible"},
    ]
    for name, conditions in (("Advisory facts", advisory_rules), ("Exact action", rules)):
        policy = client.post(
            "/v1/policies",
            headers=admin,
            json={
                "name": name,
                "decision": "allow",
                "severity": "high",
                "conditions": {"match": "all", "rules": conditions},
            },
        )
        assert policy.status_code == 201, policy.text
        proposal = propose(client, seeded_tenants, admin, github=True)
        assert proposal.status_code == 200, proposal.text
        if conditions == advisory_rules:
            assert proposal.json()["decision"] == "block"
    assert proposal.json()["decision"] == "require_approval"
    approval_id = find_approval(client, proposal, admin)
    self_review = approve(client, approval_id, admin)
    assert (
        self_review.status_code == 403
        and self_review.json()["error"]["code"] == "separate_reviewer_required"
    )
    assert approve(client, approval_id, auth(seeded_tenants["reviewer_a"])).status_code == 200
    redaction = client.post(
        "/v1/policies",
        headers=admin,
        json={
            "name": "Require redaction",
            "decision": "redact",
            "severity": "high",
            "conditions": {"match": "all", "rules": rules},
        },
    )
    assert redaction.status_code == 201, redaction.text
    assert propose(client, seeded_tenants, admin, github=True).json()["decision"] == "block"


@pytest.mark.parametrize(
    ("change", "error_code"),
    [
        ("mismatched_call", "approval_execution_binding_mismatch"),
        ("missing_call", "approval_execution_job_invalid"),
        ("account_ref", "approval_binding_changed"),
        ("destination", "approval_binding_changed"),
        ("execution_arguments", "approval_binding_changed"),
        ("review_receipt", "approval_execution_binding_mismatch"),
        ("other_receipt", "approval_execution_binding_mismatch"),
        ("rotated_key", "approval_binding_changed"),
        ("unsigned", "approval_binding_required"),
        ("agent", "agent_inactive"),
        ("connector", "tool_disabled"),
        ("reviewer", "execution_reviewer_invalid"),
        ("revoked", "execution_authority_invalid"),
        ("expired", "execution_authority_invalid"),
        ("policy", "approval_policy_changed"),
    ],
)
def test_worker_refuses_changed_execution_authority(
    client,
    db_session,
    seeded_tenants,
    session_factory,
    monkeypatch,
    worker_mode,
    change,
    error_code,
):
    monkeypatch.setattr(
        ToolExecutor, "execute", lambda *args, **kwargs: pytest.fail("Unexpected tool execution")
    )
    headers, key = machine_key(db_session, seeded_tenants)
    use_github = change in {"account_ref", "destination"}
    job_id, call_id = queue(client, seeded_tenants, headers=headers, github=use_github)
    job = db_session.get(Job, job_id)
    call = db_session.get(ToolCall, call_id)
    tool = db_session.scalar(
        select(Tool).where(Tool.tenant_id == job.tenant_id, Tool.name == call.tool_name)
    )
    if change == "mismatched_call":
        _, different_call = queue(client, seeded_tenants, headers=headers)
        job.payload = {**job.payload, "tool_call_id": different_call}
    elif change == "missing_call":
        job.payload = {**job.payload, "tool_call_id": None}
    elif change == "account_ref":
        tool.config = {**tool.config, "token_env_var": "SYNTHETIC_DIFFERENT_ACCOUNT_REF"}
    elif change == "destination":
        tool.base_url = "https://changed.example.test"
    elif change == "execution_arguments":
        call.request_payload = {
            **call.request_payload,
            "execution_arguments": {"recipient": "other@example.test"},
        }
    elif change == "review_receipt":
        job.payload = {**job.payload, "review_receipt": "changed"}
    elif change == "other_receipt":
        other_job_id, _ = queue(client, seeded_tenants, headers=headers)
        job.payload = {
            **job.payload,
            "review_receipt": db_session.get(Job, other_job_id).payload["review_receipt"],
        }
    elif change == "rotated_key":
        monkeypatch.setenv("AGENTGATE_SECRET_KEY", token_urlsafe(48))
        get_settings.cache_clear()
    elif change == "unsigned":
        call.request_payload = {
            key: value
            for key, value in call.request_payload.items()
            if key != "execution_authorization"
        }
    elif change == "agent":
        seeded_tenants["agent_a"].status = AgentStatus.SUSPENDED
    elif change == "connector":
        tool.enabled = False
    elif change == "reviewer":
        db_session.get(User, seeded_tenants["reviewer_a"].id).role = UserRole.DEVELOPER
    elif change == "revoked":
        key.revoked_at = utcnow()
    elif change == "expired":
        key.expires_at = utcnow() - timedelta(seconds=1)
    elif change == "policy":
        response = client.post(
            "/v1/policies",
            headers=auth(seeded_tenants["admin_a"]),
            json={
                "name": "New external email denial",
                "decision": "block",
                "severity": "critical",
                "conditions": {
                    "match": "all",
                    "rules": [{"field": "tool_name", "operator": "equals", "value": "Email"}],
                },
            },
        )
        assert response.status_code == 201, response.text
    # Exercise authorization independently of wall-clock steps between API and worker calls.
    job.next_run_at = job.created_at - timedelta(days=1)
    db_session.commit()
    service = JobService()
    with session_factory() as db:
        processed = service.process_job(db, job_id=job_id, raise_on_error=False)
        assert processed.status == JobStatus.FAILED
        assert processed.dead_letter_reason == error_code
        assert processed.payload["execution_outcome"] == "not_dispatched"
        assert "dispatch_started_at" not in processed.payload


def test_live_dispatch_exception_is_unknown_and_never_retried(
    client, seeded_tenants, session_factory, monkeypatch, worker_mode
):
    job_id, call_id = queue(client, seeded_tenants, github=True)
    calls = []

    def simulated_timeout(*args, **kwargs):
        calls.append(1)
        raise TimeoutError("Simulated lost response")

    monkeypatch.setattr(ToolExecutor, "execute", simulated_timeout)
    service = JobService()
    with session_factory() as db:
        for _ in range(2):
            processed = service.process_job(db, job_id=job_id, raise_on_error=False)
            assert processed.dead_letter_reason == "execution_outcome_unknown"
            assert processed.payload["execution_outcome"] == "unknown"
            assert not service.can_retry_manually(processed)
        assert calls == [1]
        assert db.get(ToolCall, call_id).response_payload["execution_outcome"] == "unknown"
        assert db.scalar(
            select(AuditEvent.id).where(
                AuditEvent.event_type == "approval.execution.outcome_unknown"
            )
        )
    response = client.get(f"/v1/jobs/{job_id}", headers=auth(seeded_tenants["reviewer_a"]))
    assert response.status_code == 200 and response.json()["execution_outcome"] == "unknown"
    assert "review_receipt" not in response.json()["payload"]
    fresh = propose(client, seeded_tenants, auth(seeded_tenants["admin_a"]), github=True)
    assert fresh.status_code == 200 and fresh.json()["status"] == "pending_approval"
    assert fresh.json()["tool_call_id"] != call_id
    assert calls == [1]


def test_inline_approval_returns_committed_review_and_unknown_outcome(
    client, seeded_tenants, monkeypatch
):
    monkeypatch.setenv("AGENTGATE_JOB_DISPATCH_MODE", "inline")
    get_settings.cache_clear()
    calls = []

    def timeout(*args, **kwargs):
        calls.append(1)
        raise TimeoutError("Simulated missing provider response")

    monkeypatch.setattr(ToolExecutor, "execute", timeout)
    proposal = propose(client, seeded_tenants, auth(seeded_tenants["admin_a"]), github=True)
    assert proposal.status_code == 200 and proposal.json()["status"] == "pending_approval"
    assert calls == []
    reviewer = auth(seeded_tenants["reviewer_a"])
    response = approve(client, find_approval(client, proposal, reviewer), reviewer)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "approved"
    assert response.json()["execution_status"]["job"]["execution_outcome"] == "unknown"
    assert calls == [1]


def test_dispatch_rechecks_expiry_after_decryption(
    client, seeded_tenants, session_factory, monkeypatch, worker_mode
):
    monkeypatch.setenv("AGENTGATE_APPROVAL_VALIDITY_SECONDS", "60")
    get_settings.cache_clear()
    job_id, _ = queue(client, seeded_tenants)
    decrypt = PayloadService.decrypt_payload_for_execution
    future = utcnow() + timedelta(seconds=90)

    def slow_decryption(self, payload):
        monkeypatch.setattr("app.services.job_service.utcnow", lambda: future)
        return decrypt(self, payload)

    monkeypatch.setattr(PayloadService, "decrypt_payload_for_execution", slow_decryption)
    monkeypatch.setattr(
        ToolExecutor, "execute", lambda *args, **kwargs: pytest.fail("Unexpected tool execution")
    )
    with session_factory() as db:
        job = JobService().process_job(db, job_id=job_id, raise_on_error=False)
        assert job.dead_letter_reason == "approval_expired"
        assert job.payload["execution_outcome"] == "not_dispatched"
        assert "dispatch_started_at" not in job.payload


def test_approval_of_a_purged_action_cannot_authorize_restored_arguments(
    client,
    seeded_tenants,
    db_session,
    session_factory,
    monkeypatch,
    worker_mode,
):
    proposal = propose(client, seeded_tenants, auth(seeded_tenants["admin_a"]))
    assert proposal.status_code == 200 and proposal.json()["status"] == "pending_approval"
    call = db_session.get(ToolCall, proposal.json()["tool_call_id"])
    original_payload, original_status = call.request_payload, call.payload_redaction_status
    call.request_payload = {
        **original_payload,
        "execution_arguments": build_purged_execution_payload(
            purged_at=utcnow(), reason="retention_expired"
        ),
    }
    call.payload_redaction_status = PAYLOAD_REDACTION_STATUS_PURGED
    db_session.commit()
    reviewer = auth(seeded_tenants["reviewer_a"])
    decision = approve(client, find_approval(client, proposal, reviewer), reviewer)
    assert decision.status_code == 200, decision.text
    call.request_payload, call.payload_redaction_status = original_payload, original_status
    db_session.commit()
    monkeypatch.setattr(
        ToolExecutor, "execute", lambda *args, **kwargs: pytest.fail("Unexpected tool execution")
    )
    job_id = decision.json()["execution_status"]["job"]["id"]
    with session_factory() as db:
        job = JobService().process_job(db, job_id=job_id, raise_on_error=False)
        assert job.payload["execution_outcome"] == "not_dispatched"
        assert job.dead_letter_reason == "approval_execution_binding_mismatch"


def test_demos_can_be_disabled_and_never_send_notifications(client, seeded_tenants, monkeypatch):
    admin = auth(seeded_tenants["admin_a"])
    monkeypatch.setenv("AGENTGATE_SLACK_NOTIFICATIONS_ENABLED", "true")
    get_settings.cache_clear()
    monkeypatch.setattr(
        NotificationService,
        "notify_approval_request_created",
        lambda *args, **kwargs: pytest.fail("Demo notification"),
    )
    route = "/v1/demo/run-sales-agent-risk-scenario"
    assert client.post(route, headers=admin).status_code == 200
    monkeypatch.setenv("AGENTGATE_DEMOS_ENABLED", "false")
    get_settings.cache_clear()
    for endpoint in (route, "/v1/demo/run-governed-github-workflow"):
        response = client.post(endpoint, headers=admin)
        assert (
            response.status_code == 404 and response.json()["error"]["code"] == "demo_unavailable"
        )


@pytest.mark.parametrize("environment", ["production", "staging"])
def test_deployed_environment_enforces_live_approval_and_disables_demos(
    db_session,
    seeded_tenants,
    monkeypatch,
    environment,
):
    monkeypatch.delenv("AGENTGATE_ENVIRONMENT", raising=False)
    monkeypatch.setenv("AGENTGATE_ENV", environment)
    with pytest.raises(ValueError, match="AGENTGATE_SECRET_KEY must be explicitly set"):
        Settings(secret_key="short")
    settings = Settings.model_construct(
        environment=environment, require_consequential_approval=False, demos_enabled=True
    )
    monkeypatch.setattr("app.services.execution_authorization.get_settings", lambda: settings)
    tool = db_session.scalar(
        select(Tool).where(Tool.tenant_id == seeded_tenants["tenant_a"].id, Tool.name == "MCP")
    )
    assert requires_live_approval(tool, "call_tool")
    assert not requires_live_approval(tool, "list_tools")
    with pytest.raises(AppError, match="Demo is unavailable"):
        require_demos_enabled()


@pytest.mark.parametrize("deadline", ["approval", "session"])
def test_dispatch_rechecks_human_session_and_approval_deadlines(
    client,
    seeded_tenants,
    session_factory,
    monkeypatch,
    worker_mode,
    deadline,
):
    job_id, _ = queue(client, seeded_tenants)
    monkeypatch.setattr(
        ToolExecutor, "execute", lambda *args, **kwargs: pytest.fail("Unexpected tool execution")
    )
    future = utcnow() + timedelta(hours=2)
    module = "execution_authorization" if deadline == "approval" else "approved_execution_service"
    monkeypatch.setattr(f"app.services.{module}.utcnow", lambda: future)
    with session_factory() as db:
        job = JobService().process_job(db, job_id=job_id, raise_on_error=False)
        assert job.payload["execution_outcome"] == "not_dispatched"
        assert job.dead_letter_reason == (
            "approval_expired" if deadline == "approval" else "execution_authority_invalid"
        )


def test_only_privileged_reviewers_can_cancel_within_their_tenant(
    client, seeded_tenants, worker_mode
):
    job_id, _ = queue(client, seeded_tenants)
    url = f"/v1/jobs/{job_id}/cancel"
    assert client.post(url, headers=auth(seeded_tenants["developer_a"])).status_code == 403
    assert client.post(url, headers=auth(seeded_tenants["admin_b"])).status_code == 404
    response = client.post(url, headers=auth(seeded_tenants["reviewer_a"]))
    assert response.status_code == 200 and response.json()["execution_outcome"] == "not_dispatched"


@pytest.mark.parametrize(
    "session_factory, permitted",
    [("sqlite", False), ("postgresql", True)],
    indirect=["session_factory"],
)
def test_strict_inline_dispatch_checks_transaction_support(
    client,
    seeded_tenants,
    session_factory,
    db_session,
    monkeypatch,
    permitted,
):
    monkeypatch.setenv("AGENTGATE_REQUIRE_CONSEQUENTIAL_APPROVAL", "true")
    monkeypatch.setenv("AGENTGATE_JOB_DISPATCH_MODE", "inline")
    get_settings.cache_clear()
    admin = auth(seeded_tenants["admin_a"])
    headers, _ = machine_key(db_session, seeded_tenants)
    calls = []

    def adapter(*args, **kwargs):
        calls.append(1)
        return {"id": 1}

    monkeypatch.setattr(ToolExecutor, "execute", adapter)
    assert propose(client, seeded_tenants, headers, github=True).json()["decision"] == "block"
    policy = client.post(
        "/v1/policies",
        headers=admin,
        json={
            "name": "Explicit sandbox action",
            "severity": "high",
            "decision": "allow",
            "conditions": {
                "match": "all",
                "rules": [
                    {"field": "tool_name", "operator": "equals", "value": "GitHub"},
                    {
                        "field": "action_name",
                        "operator": "equals",
                        "value": "comment_on_issue_or_pr",
                    },
                ],
            },
        },
    )
    assert policy.status_code == 201, policy.text
    proposal = propose(client, seeded_tenants, headers, github=True)
    assert proposal.json()["decision"] == "require_approval" and calls == []
    reviewer = auth(seeded_tenants["reviewer_a"])
    outcome = approve(client, find_approval(client, proposal, reviewer), reviewer)
    assert outcome.status_code == 200, outcome.text
    job = outcome.json()["execution_status"]["job"]
    if permitted:
        assert job["execution_outcome"] == "confirmed_success" and calls == [1]
    else:
        assert job["dead_letter_reason"] == "execution_database_unsupported"
        assert job["execution_outcome"] == "not_dispatched" and calls == []


@pytest.mark.parametrize("session_factory", ["postgresql"], indirect=True)
def test_postgresql_retention_wins_before_dispatch(
    client, seeded_tenants, session_factory, monkeypatch, worker_mode
):
    from app.services import approved_execution_service

    admin = auth(seeded_tenants["admin_a"])
    job_id, call_id = queue(
        client, seeded_tenants, github=True, data_classifications=["internal_pricing"]
    )
    with session_factory() as db:
        db.get(ToolCall, call_id).payload_expires_at = utcnow() - timedelta(seconds=1)
        db.commit()

    ready, resume = Event(), Event()
    lock_policy_scope = approved_execution_service.lock_policy_scope

    def pause_before_tenant_lock(db, tenant_id):
        ready.set()
        assert resume.wait(10)
        return lock_policy_scope(db, tenant_id)

    monkeypatch.setattr(approved_execution_service, "lock_policy_scope", pause_before_tenant_lock)
    monkeypatch.setattr(
        ToolExecutor, "execute", lambda *args, **kwargs: pytest.fail("Unexpected tool execution")
    )
    service = JobService()

    def worker():
        with session_factory() as db:
            job = service.process_job(db, job_id=job_id, raise_on_error=False)
            return job.dead_letter_reason, job.payload["execution_outcome"]

    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(worker)
        try:
            assert ready.wait(10)
            response = client.post(
                "/v1/retention/purge",
                headers=admin,
                json={"dry_run": False, "tool_call_ids": [call_id]},
            )
            assert response.status_code == 200, response.text
            with session_factory() as db:
                purge = service.process_job(
                    db, job_id=response.json()["job"]["id"], raise_on_error=False
                )
                assert purge.status == JobStatus.SUCCEEDED
                assert (
                    db.get(ToolCall, call_id).payload_redaction_status
                    == PAYLOAD_REDACTION_STATUS_PURGED
                )
        finally:
            resume.set()
        assert running.result(timeout=10) == ("protected_payload_purged", "not_dispatched")


@pytest.mark.parametrize("session_factory", ["postgresql"], indirect=True)
@pytest.mark.parametrize("scenario", ["cancel_before", "cancel_after", "watchdog_after"])
def test_dispatch_cutoff_on_postgresql(
    client, seeded_tenants, session_factory, monkeypatch, worker_mode, scenario
):
    tenant_id = seeded_tenants["tenant_a"].id
    admin = auth(seeded_tenants["admin_a"])
    job_id, _ = queue(client, seeded_tenants)
    entered, resume = Event(), Event()
    sends = []
    cancel_wins = scenario == "cancel_before"
    handle = ApprovedExecutionService.handle_tool_call_execution_job

    def pause_before_dispatch(self, db, *, job):
        if cancel_wins:
            entered.set()
            assert resume.wait(10)
        return handle(self, db, job=job)

    def simulated_provider(*args, **kwargs):
        sends.append(1)
        if not cancel_wins:
            entered.set()
            assert resume.wait(10)
        return {"status": "synthetic"}

    monkeypatch.setattr(
        ApprovedExecutionService, "handle_tool_call_execution_job", pause_before_dispatch
    )
    monkeypatch.setattr(ToolExecutor, "execute", simulated_provider)
    service = JobService()

    def worker():
        with session_factory() as db:
            return service.process_job(db, job_id=job_id, raise_on_error=False).status

    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(worker)
        try:
            assert entered.wait(10)
            response = client.post(f"/v1/jobs/{job_id}/cancel", headers=admin)
            assert response.status_code == (200 if cancel_wins else 409), response.text
            if not cancel_wins:
                with session_factory() as db:
                    duplicate = service._run_claimed_job(db, job_id=job_id, raise_on_error=False)
                    assert (
                        duplicate.status == JobStatus.RUNNING
                        and duplicate.payload["dispatch_started_at"]
                    )
                    if scenario == "watchdog_after":
                        duplicate.lease_expires_at = utcnow() - timedelta(seconds=1)
                        db.commit()
            if scenario == "watchdog_after":
                assert service.recover_stale_jobs(session_factory=session_factory, limit=1) == 1
        finally:
            resume.set()
        assert (
            running.result(timeout=10)
            == {
                "cancel_before": JobStatus.CANCELLED,
                "cancel_after": JobStatus.SUCCEEDED,
                "watchdog_after": JobStatus.FAILED,
            }[scenario]
        )
    assert sends == ([] if cancel_wins else [1])
    with session_factory() as db:
        job = db.get(Job, job_id)
        assert (
            job.payload["execution_outcome"]
            == {
                "cancel_before": "not_dispatched",
                "cancel_after": "confirmed_success",
                "watchdog_after": "unknown",
            }[scenario]
        )
        assert AuditIntegrityService().verify_chain(db, tenant_id=tenant_id).status == "verified"
