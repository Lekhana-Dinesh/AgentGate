from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
from threading import Barrier, Event
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.api.routes.gateway import gateway_service
from app.core.config import get_settings
from app.core.enums import JobStatus
from app.core.errors import AppError
from app.models import Agent, ApprovalRequest, BusinessOperation, Job, Tool, ToolCall
from app.models.base import utcnow
from app.services.business_operation_service import enroll
from app.services.execution_authorization import BINDING_KEY
from app.services.job_service import JobService
from app.services.retention_service import RetentionPurgeFilters, RetentionService
from app.tests.test_execution_authorization import approve, auth, find_approval, propose, queue
from app.tests.test_execution_verification import configured, migrated_postgres  # noqa: F401
from app.tests.test_execution_verification import run_migration, start, verification_path
from app.verification_worker import run_once

ARGS = {"repository": "octocat/hello-world", "number": 16, "body": "Status update"}


@pytest.fixture
def identity_enabled(request, monkeypatch):
    fake, _, _ = request.getfixturevalue("configured")
    monkeypatch.setenv("AGENTGATE_ENVIRONMENT", "test")
    monkeypatch.setenv("AGENTGATE_SYNTHETIC_BUSINESS_OPERATIONS_ENABLED", "true")
    get_settings.cache_clear()
    return fake


def provision(sessions, seeded, operation_id=None, *, tenant="a", arguments=ARGS):
    operation_id = operation_id or str(uuid4())
    tenant_id = seeded[f"tenant_{tenant}"].id
    with sessions.begin() as db:
        connector_id = db.scalar(select(Tool.id).where(Tool.tenant_id == tenant_id, Tool.name == "GitHub"))
        enroll(db, tenant_id=tenant_id, connector_id=connector_id, operation_id=operation_id, arguments=arguments)
    return operation_id, (tenant_id, connector_id, operation_id)


def submit(client, seeded, identity=None, **extra):
    return propose(client, seeded, auth(seeded["admin_a"]), github=True, business_operation_id=identity, **extra)


def assert_error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code


def test_concurrent_cross_agent_proposals_with_lost_response_and_independent_success(
    client, seeded_tenants, session_factory, identity_enabled, monkeypatch,
):
    fake = identity_enabled
    identity, key = provision(session_factory, seeded_tenants)
    first_agent = seeded_tenants["agent_a"]
    with session_factory.begin() as db:
        second = Agent(tenant_id=first_agent.tenant_id, name="Second caller", owner_user_id=first_agent.owner_user_id,
                       purpose="Post synthetic updates", environment=first_agent.environment, status=first_agent.status,
                       allowed_tools=first_agent.allowed_tools, allowed_data_classes=first_agent.allowed_data_classes,
                       risk_level=first_agent.risk_level)
        db.add(second)
        db.flush()
        second_id = second.id
    race = Barrier(2, timeout=10)

    def propose_as(agent_id):
        race.wait()
        return submit(client, seeded_tenants, identity, agent_id=agent_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(propose_as, [first_agent.id, second_id]))
    winner, duplicate = sorted(results, key=lambda response: response.status_code)
    assert winner.status_code == 200 and winner.json()["status"] == "pending_approval", winner.text
    assert_error(duplicate, 409, "business_operation_already_admitted")
    call_id = winner.json()["tool_call_id"]
    reviewer = auth(seeded_tenants["reviewer_a"])
    reviewed = approve(client, find_approval(client, winner, reviewer), reviewer)
    assert reviewed.status_code == 200, reviewed.text
    job_id = reviewed.json()["execution_status"]["job"]["id"]
    write_entered, release_response = Event(), Event()
    initial_write = fake.write

    def write(request):
        write_entered.set()
        assert release_response.wait(8)
        return initial_write(request)

    monkeypatch.setattr(fake, "write", write)

    def dispatch():
        with session_factory() as db:
            return JobService().process_job(db, job_id=job_id).payload["execution_outcome"]

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(dispatch)
        try:
            assert write_entered.wait(8)
            assert_error(submit(client, seeded_tenants, identity), 409, "business_operation_already_admitted")
        finally:
            release_response.set()
        assert future.result(timeout=10) == "unknown"
    assert fake.writes == 1
    assert_error(submit(client, seeded_tenants, identity), 409, "business_operation_already_admitted")
    start(client, seeded_tenants, call_id)
    assert run_once(session_factory, fake.observer())
    observed = client.get(verification_path(call_id), headers=reviewer).json()
    assert (observed["execution_outcome"], observed["verification_state"]) == ("unknown", "observed_success")
    assert_error(submit(client, seeded_tenants, identity), 409, "business_operation_already_admitted")
    with session_factory() as db:
        assert db.get(BusinessOperation, key).admitted_call_id == call_id
        assert db.scalar(select(func.count()).select_from(ApprovalRequest)) == 1
        assert db.scalar(select(func.count()).select_from(Job)) == 1
    assert fake.writes == 1


def test_enrollment_is_exact_and_tenant_qualified(client, seeded_tenants, session_factory, identity_enabled):
    identity, key = provision(session_factory, seeded_tenants)
    assert provision(session_factory, seeded_tenants, identity)[0] == identity
    changed = {**ARGS, "body": "Different text"}
    with pytest.raises(AppError) as conflict:
        provision(session_factory, seeded_tenants, identity, arguments=changed)
    assert conflict.value.code == "business_operation_conflict"
    assert_error(submit(client, seeded_tenants, identity, arguments=changed), 409, "business_operation_conflict")
    assert_error(submit(client, seeded_tenants, metadata={"business_operation_id": identity}),
                 409, "business_operation_required")
    assert_error(submit(client, seeded_tenants, str(uuid4())), 404, "business_operation_not_found")

    other_tenant, other_agent = seeded_tenants["tenant_b"].id, seeded_tenants["agent_b"].id
    with session_factory.begin() as db:
        original = db.get(Tool, key[1])
        db.add(Tool(tenant_id=other_tenant, name=original.name, type=original.type, config=original.config,
                    base_url=original.base_url, description=original.description, risk_level=original.risk_level, enabled=True))
        db.get(Agent, other_agent).allowed_tools = ["GitHub"]
        db.get(Agent, other_agent).allowed_data_classes = ["customer_visible"]
    other = {"agent_a": seeded_tenants["agent_b"]}
    other_headers = auth(seeded_tenants["admin_b"])
    assert_error(propose(client, other, other_headers, github=True, business_operation_id=identity),
                 404, "business_operation_not_found")
    _, other_key = provision(session_factory, seeded_tenants, identity, tenant="b")
    assert propose(client, other, other_headers, github=True, business_operation_id=identity).status_code == 200
    with session_factory() as db:
        assert db.get(BusinessOperation, key).admitted_call_id is None
        assert db.get(BusinessOperation, other_key).admitted_call_id


@pytest.mark.parametrize("tamper", ["seal", "registry"])
def test_dispatch_rechecks_sealed_identity(client, seeded_tenants, session_factory, identity_enabled, tamper):
    identity, key = provision(session_factory, seeded_tenants)
    job_id, call_id = queue(client, seeded_tenants, github=True, business_operation_id=identity)
    with session_factory.begin() as db:
        call = db.get(ToolCall, call_id)
        payload = deepcopy(call.request_payload)
        assert payload[BINDING_KEY]["business_operation_id"] == identity
        if tamper == "seal":
            payload[BINDING_KEY]["business_operation_id"] = str(uuid4())
            call.request_payload = payload
        else:
            db.get(BusinessOperation, key).admitted_call_id = str(uuid4())
    with session_factory() as db:
        job = JobService().process_job(db, job_id=job_id)
        assert job.status == JobStatus.FAILED
    assert identity_enabled.writes == 0


def test_proposal_rolls_back_reservation_on_audit_error(
    client, seeded_tenants, session_factory, identity_enabled, monkeypatch,
):
    identity, key = provision(session_factory, seeded_tenants)

    def fail(*args, **kwargs):
        raise AppError("Synthetic audit failure.", status_code=503, code="synthetic_audit_failure")

    with monkeypatch.context() as patch:
        patch.setattr(gateway_service.audit_service, "create_event", fail)
        assert_error(submit(client, seeded_tenants, identity), 503, "synthetic_audit_failure")
    with session_factory() as db:
        assert db.get(BusinessOperation, key).admitted_call_id is None
        assert db.scalar(select(ToolCall.id)) is None and db.scalar(select(ApprovalRequest.id)) is None
    assert submit(client, seeded_tenants, identity).status_code == 200


def test_worker_crash_after_provider_effect_keeps_identity_consumed(
    client, seeded_tenants, session_factory, identity_enabled, monkeypatch,
):
    identity, _ = provision(session_factory, seeded_tenants)
    job_id, _ = queue(client, seeded_tenants, github=True, business_operation_id=identity)
    initial_write = identity_enabled.write

    class WorkerStopped(BaseException):
        pass

    def stop_after_effect(request):
        try:
            return initial_write(request)
        except Exception as exc:
            raise WorkerStopped from exc

    monkeypatch.setattr(identity_enabled, "write", stop_after_effect)
    with session_factory() as db, pytest.raises(WorkerStopped):
        JobService().process_job(db, job_id=job_id)
    with session_factory.begin() as db:
        job = db.get(Job, job_id)
        assert job.status == JobStatus.RUNNING and job.payload["dispatch_started_at"]
        job.lease_expires_at = utcnow() - timedelta(seconds=1)
    assert JobService().recover_stale_jobs(session_factory=session_factory) == 1
    with session_factory() as db:
        assert JobService().process_job(db, job_id=job_id).payload["execution_outcome"] == "unknown"
    assert_error(submit(client, seeded_tenants, identity), 409, "business_operation_already_admitted")
    assert identity_enabled.writes == 1


def test_retention_and_source_deletion_leave_admission_tombstone(client, seeded_tenants, session_factory, identity_enabled):
    identity, key = provision(session_factory, seeded_tenants)
    _, call_id = queue(client, seeded_tenants, github=True, business_operation_id=identity)
    with session_factory.begin() as db:
        db.get(ToolCall, call_id).payload_expires_at = utcnow() - timedelta(seconds=1)
    race = Barrier(2, timeout=10)

    def purge():
        race.wait()
        with session_factory.begin() as db:
            return RetentionService().run_purge(
                db, tenant_id=key[0], dry_run=False, filters=RetentionPurgeFilters(), job_id=None,
                requested_by_user_id=None, ip_address=None,
            )

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(purge)
        race.wait()
        assert_error(submit(client, seeded_tenants, identity), 409, "business_operation_already_admitted")
        assert future.result(timeout=10).purged == 1
    with session_factory.begin() as db:
        db.delete(db.get(ToolCall, call_id))
    provision(session_factory, seeded_tenants, identity)
    assert_error(submit(client, seeded_tenants, identity), 409, "business_operation_already_admitted")


def test_rejected_identity_stays_consumed_and_distinct_enrollments_can_repeat(
    client, seeded_tenants, session_factory, identity_enabled,
):
    identity, _ = provision(session_factory, seeded_tenants)
    pending = submit(client, seeded_tenants, identity)
    reviewer = auth(seeded_tenants["reviewer_a"])
    approval_id = find_approval(client, pending, reviewer)
    rejected = client.post(f"/v1/approvals/{approval_id}/reject", headers=reviewer,
                           json={"approver_comment": "Declined in this synthetic case."})
    assert rejected.status_code == 200, rejected.text
    assert_error(submit(client, seeded_tenants, identity), 409, "business_operation_already_admitted")
    identity_enabled.lost_response = False
    for _ in range(2):
        distinct, _ = provision(session_factory, seeded_tenants)
        job_id, _ = queue(client, seeded_tenants, github=True, business_operation_id=distinct)
        with session_factory() as db:
            assert JobService().process_job(db, job_id=job_id).payload["execution_outcome"] == "confirmed_success"
        assert_error(submit(client, seeded_tenants, distinct), 409, "business_operation_already_admitted")
    assert identity_enabled.writes == 2


def test_connector_revision_cannot_replace_existing_enrollment(client, seeded_tenants, session_factory, identity_enabled):
    identity, key = provision(session_factory, seeded_tenants)
    with session_factory.begin() as db:
        tool = db.get(Tool, key[1])
        tool.description = "Changed after enrollment"
    assert_error(submit(client, seeded_tenants, identity), 409, "business_operation_conflict")


def test_downgrade_preserves_enrolled_identities(seeded_tenants, session_factory, identity_enabled, db_session):
    _, key = provision(session_factory, seeded_tenants)
    db_session.rollback()
    with pytest.raises(RuntimeError, match="Retain business operation identities"):
        run_migration(session_factory.kw["bind"], "0014_execution_verification", downgrade=True)
    with session_factory() as db:
        assert db.get(BusinessOperation, key) is not None
