from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from secrets import randbelow
from uuid import uuid4

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings
from app.core.enums import ApprovalStatus, AuditActorType, JobStatus, JobType, PayloadRetentionClass
from app.core.errors import AppError
from app.core.retention import PAYLOAD_REDACTION_STATUS_PROTECTED
from app.models import ApprovalRequest, Job, OperationVerification, Tenant, ToolCall, VerificationObservation
from app.services.audit_service import AuditService
from app.services.github_comment_verifier import ATTEMPT_SECONDS, TRANSIENT, Observation, Reason, Result
from app.services.verification_binding import (
    CUTOFF_KEY, GITHUB_COMMENT, RECEIPT_KEY, VerificationDescriptor, load_reader,
    provider_id, verify_cutoff,
)

MAX_ATTEMPTS = 3
LIFETIME = timedelta(minutes=2)
LEASE = timedelta(seconds=ATTEMPT_SECONDS + 10)
FRESHNESS = timedelta(hours=1)


@dataclass(frozen=True)
class Claim:
    tenant_id: str
    verification_id: str
    generation: int
    lease_id: str
    descriptor: VerificationDescriptor
    receipt_id: int | None


def _not_found() -> AppError:
    return AppError("Operation verification not found.", status_code=404, code="verification_not_found")


def _ineligible() -> AppError:
    return AppError(
        "The operation has no eligible retained verification binding.",
        status_code=409, code="verification_ineligible",
    )


def _clock(db: Session) -> datetime:
    return db.scalar(select(func.clock_timestamp()))


def _tenant(db: Session, tenant_id: str, *, skip_locked: bool = False) -> Tenant | None:
    return db.scalar(
        select(Tenant).where(Tenant.id == tenant_id)
        .with_for_update(key_share=True, skip_locked=skip_locked)
        .execution_options(populate_existing=True)
    )


def _source_retained(db: Session, tenant_id: str, call_id: str, now: datetime) -> bool:
    # The verifier only needs retention metadata. Never load protected arguments or connector credentials.
    source = db.execute(select(
        ToolCall.payload_expires_at,
        ToolCall.payload_retention_class, ToolCall.payload_redaction_status,
    ).where(ToolCall.tenant_id == tenant_id, ToolCall.id == call_id)).one_or_none()
    if not source or source.payload_redaction_status != PAYLOAD_REDACTION_STATUS_PROTECTED:
        return False
    expiry = source.payload_expires_at
    return expiry > now if expiry is not None else source.payload_retention_class == PayloadRetentionClass.LEGAL_HOLD


class ExecutionVerificationService:
    def __init__(self) -> None:
        self.audit = AuditService()

    def start(self, db: Session, *, tenant_id: str, call_id: str, requester_id: str) -> dict:
        if not get_settings().execution_verification_enabled or db.get_bind().dialect.name != "postgresql":
            raise _not_found()
        tenant = _tenant(db, tenant_id)
        if db.connection().get_isolation_level() != "READ COMMITTED":
            raise _ineligible()
        call = db.scalar(select(ToolCall).where(
            ToolCall.id == call_id, ToolCall.tenant_id == tenant_id,
        ).execution_options(populate_existing=True))
        if not tenant or not call:
            raise _not_found()
        now = _clock(db)
        if not _source_retained(db, tenant_id, call_id, now):
            raise _ineligible()
        existing = self._for_call(db, tenant_id, call_id)
        if existing:
            return self._projection(db, existing, now)
        job_id = (call.response_payload or {}).get("approved_execution_job_id")
        job = db.scalar(select(Job).where(
            Job.id == job_id, Job.tenant_id == tenant_id, Job.job_type == JobType.APPROVAL_EXECUTION_TOOL_CALL,
        ))
        if not job or call.action_name.lower() != GITHUB_COMMENT:
            raise _ineligible()
        payload = job.payload
        approval = db.scalar(select(ApprovalRequest).where(
            ApprovalRequest.id == payload.get("approval_id"),
            ApprovalRequest.tenant_id == tenant_id,
            ApprovalRequest.tool_call_id == call.id,
            ApprovalRequest.requested_by_agent_id == call.agent_id,
            ApprovalRequest.status == ApprovalStatus.APPROVED,
        ))
        outcome = payload.get("execution_outcome")
        cutoff = payload.get("dispatch_started_at")
        if (
            not approval or payload.get("tool_call_id") != call.id
            or job.idempotency_key != f"approval_execution.tool_call:{approval.id}"
            or not isinstance(cutoff, str) or not cutoff or not job.completed_at
            or (job.status, outcome) not in {
                (JobStatus.FAILED, "unknown"), (JobStatus.SUCCEEDED, "confirmed_success"),
            }
        ):
            raise _ineligible()
        descriptor = verify_cutoff(call.request_payload.get(CUTOFF_KEY), [
            tenant_id, job.id, call.id, approval.id, payload.get("review_receipt"),
        ])
        receipt = provider_id(payload.get(RECEIPT_KEY))
        if (
            not descriptor or descriptor.reader != load_reader(tenant.verification_reader_binding)
            or (outcome == "confirmed_success" and (
                receipt is None or (call.response_payload.get("tool_output") or {}).get("comment_id") != receipt
            ))
            or (outcome == "unknown" and RECEIPT_KEY in payload)
        ):
            raise _ineligible()
        row = OperationVerification(
            tenant_id=tenant_id, tool_call_id=call.id, approval_id=approval.id,
            execution_job_id=job.id, requested_by=requester_id, execution_outcome=outcome,
            descriptor=descriptor.model_dump(mode="json"), receipt_id=receipt,
            next_attempt_at=now, deadline=now + LIFETIME,
        )
        db.add(row)
        db.flush()
        self.audit.create_event(
            db, tenant_id=tenant_id, actor_type=AuditActorType.USER, actor_id=requester_id,
            event_type="verification.started", resource_type="operation_verification",
            resource_id=row.id, metadata={"tool_call_id": call.id, "execution_job_id": job.id},
        )
        return self._projection(db, row, now)

    def read(self, db: Session, *, tenant_id: str, call_id: str) -> dict:
        if db.get_bind().dialect.name != "postgresql":
            raise _not_found()
        row = self._for_call(db, tenant_id, call_id, stabilize=True)
        if row is None:
            raise _not_found()
        now = _clock(db)
        if not _source_retained(db, tenant_id, call_id, now):
            raise _not_found()
        return self._projection(db, row, now)

    def _for_call(
        self, db: Session, tenant_id: str, call_id: str, *, stabilize: bool = False,
    ) -> OperationVerification | None:
        query = select(OperationVerification).where(
            OperationVerification.tenant_id == tenant_id, OperationVerification.tool_call_id == call_id,
        )
        return db.scalar(query.with_for_update(read=True) if stabilize else query)

    def _projection(self, db: Session, row: OperationVerification, now: datetime) -> dict:
        evidence = db.scalar(select(VerificationObservation).where(
            VerificationObservation.tenant_id == row.tenant_id,
            VerificationObservation.verification_id == row.id,
        ).order_by(VerificationObservation.attempt.desc()).limit(1))
        return {
            "id": row.id,
            "tool_call_id": row.tool_call_id,
            "execution_job_id": row.execution_job_id,
            "execution_outcome": row.execution_outcome,
            "verification_state": row.state,
            "reason": row.reason,
            "attempts": row.generation,
            "deadline": row.deadline,
            "observation": None if not evidence else {
                "id": evidence.id, "attempt": evidence.attempt, "result": evidence.result,
                "reason": evidence.reason, "comment_ids": evidence.comment_ids,
                "read_started_at": evidence.started_at, "recorded_at": evidence.observed_at,
                "fresh_until": evidence.fresh_until, "stale": evidence.fresh_until <= now,
                "audit_event_id": evidence.audit_event_id,
            },
        }

    def claim(self, sessions: sessionmaker, *, tenant_id: str | None = None) -> Claim | None:
        with sessions() as db:
            if db.get_bind().dialect.name != "postgresql":
                raise RuntimeError("The verifier requires PostgreSQL.")
            due = select(
                OperationVerification.tenant_id, OperationVerification.id,
            ).where(
                OperationVerification.state == "pending",
                OperationVerification.next_attempt_at <= func.clock_timestamp(),
            )
            if tenant_id is not None:
                due = due.where(OperationVerification.tenant_id == tenant_id)
            candidates = db.execute(due.order_by(
                OperationVerification.next_attempt_at, OperationVerification.id
            ).limit(32)).all()
        for candidate_tenant_id, row_id in candidates:
            with sessions.begin() as db:
                tenant, row = self._lock(db, candidate_tenant_id, row_id, skip_locked=True)
                if not row or not tenant:
                    continue
                now = _clock(db)
                if row.next_attempt_at is None or row.next_attempt_at > now:
                    continue
                descriptor = self._active_descriptor(db, tenant, row, now)
                if not descriptor:
                    continue
                if row.lease_id:
                    self._record(db, row, descriptor, now, Observation(Result.INCONCLUSIVE, Reason.LEASE))
                    continue
                if row.deadline - now < LEASE or row.generation >= MAX_ATTEMPTS:
                    self._terminate(db, row, "inconclusive", "deadline_or_budget_exhausted")
                    continue
                row.generation += 1
                row.lease_id = str(uuid4())
                row.lease_started_at = now
                row.lease_expires_at = now + LEASE
                row.next_attempt_at = row.lease_expires_at
                return Claim(candidate_tenant_id, row.id, row.generation, row.lease_id, descriptor, row.receipt_id)
        return None

    def complete(self, sessions: sessionmaker, claim: Claim, observation: Observation) -> bool:
        with sessions.begin() as db:
            tenant, row = self._lock(db, claim.tenant_id, claim.verification_id)
            if not tenant or not row or row.lease_id != claim.lease_id or row.generation != claim.generation:
                return False
            now = _clock(db)
            if not row.lease_expires_at or row.lease_expires_at <= now or row.deadline <= now:
                return False
            descriptor = self._active_descriptor(db, tenant, row, now)
            if descriptor != claim.descriptor or row.receipt_id != claim.receipt_id:
                return False
            self._record(db, row, descriptor, now, observation)
            return True

    def _lock(
        self, db: Session, tenant_id: str, row_id: str, *, skip_locked: bool = False,
    ) -> tuple[Tenant | None, OperationVerification | None]:
        tenant = _tenant(db, tenant_id, skip_locked=skip_locked)
        if tenant is None:
            return None, None
        row = db.scalar(select(OperationVerification).where(
            OperationVerification.tenant_id == tenant_id, OperationVerification.id == row_id,
            OperationVerification.state == "pending",
        ).with_for_update().execution_options(populate_existing=True))
        return tenant, row

    def _active_descriptor(
        self, db: Session, tenant: Tenant, row: OperationVerification, now: datetime,
    ) -> VerificationDescriptor | None:
        try:
            descriptor = VerificationDescriptor.model_validate(row.descriptor)
        except ValidationError:
            self._terminate(db, row, "inconclusive", "invalid_descriptor")
            return None
        if not _source_retained(db, row.tenant_id, row.tool_call_id, now):
            self._terminate(db, row, "cancelled", "source_expired")
            return None
        if descriptor.reader != load_reader(tenant.verification_reader_binding):
            self._terminate(db, row, "cancelled", "reader_binding_changed")
            return None
        return descriptor

    def _terminate(self, db: Session, row: OperationVerification, state: str, reason: str) -> None:
        row.state, row.reason, row.next_attempt_at = state, reason, None
        self._clear_lease(row)
        self.audit.create_event(
            db, tenant_id=row.tenant_id, actor_type=AuditActorType.SYSTEM, actor_id=None,
            event_type="verification.finished", resource_type="operation_verification",
            resource_id=row.id, metadata={"state": state, "reason": reason},
        )

    @staticmethod
    def _clear_lease(row: OperationVerification) -> None:
        row.lease_id = row.lease_started_at = row.lease_expires_at = None

    def _record(
        self, db: Session, row: OperationVerification, descriptor: VerificationDescriptor,
        now: datetime, observation: Observation,
    ) -> None:
        retry_at = now + timedelta(seconds=max(
            observation.retry_after, 2**row.generation + randbelow(3),
        ))
        can_retry = (
            observation.result == Result.INCONCLUSIVE and observation.reason in TRANSIENT
            and row.generation < MAX_ATTEMPTS and retry_at + LEASE <= row.deadline
        )
        state = "pending" if can_retry else observation.result.value
        audit = self.audit.create_event(
            db, tenant_id=row.tenant_id, actor_type=AuditActorType.SYSTEM, actor_id=None,
            event_type="verification.observed", resource_type="operation_verification", resource_id=row.id,
            metadata={"attempt": row.generation, "state": state, "reason": observation.reason.value},
        )
        db.add(VerificationObservation(
            tenant_id=row.tenant_id, verification_id=row.id, attempt=row.generation,
            claim_id=row.lease_id, reader_id=str(descriptor.reader.reader_id),
            reader_version=descriptor.reader.version, matcher_version=descriptor.version,
            result=observation.result.value, reason=observation.reason.value,
            comment_ids=list(observation.comment_ids), started_at=row.lease_started_at,
            observed_at=now, fresh_until=now + FRESHNESS, audit_event_id=audit.id,
        ))
        row.state = state
        row.reason = observation.reason.value
        row.next_attempt_at = retry_at if can_retry else None
        self._clear_lease(row)
