from __future__ import annotations

import asyncio
import hmac
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings
from app.core.enums import ApprovalStatus, AuditActorType, PayloadRetentionClass
from app.core.errors import AppError
from app.core.retention import PAYLOAD_REDACTION_STATUS_PROTECTED
from app.models import (
    ApprovalRequest, BusinessOperation, CaseAssessment, Job, OperationVerification, Tenant, ToolCall,
    UpstreamIssuer, VerificationObservation,
)
from app.services.audit_service import AuditService
from app.services.case_event_observer import READ_SECONDS, CaseEventObserver, EventRead, EventScope
from app.services.execution_authorization import BINDING_KEY, review_receipt, timestamp
from app.services.execution_verification_service import _clock, _source_retained, _tenant
from app.services.github_comment_verifier import Reason, Result
from app.services.upstream_event_service import MAX_INTEGER, NAMESPACE, _credential_digest, event_fingerprint
from app.services.verification_binding import (
    CUTOFF_KEY, GITHUB_COMMENT, RECEIPT_KEY, VerificationDescriptor, body_digest, evidence_key, load_reader,
    provider_id, verify_cutoff,
)

MAX_ATTEMPTS = 3
LEASE = timedelta(seconds=READ_SECONDS + 7)
BUDGET_WINDOW = timedelta(minutes=2)
FRESHNESS = timedelta(minutes=2)
MAX_READ_SPAN = timedelta(seconds=60)
CLOCK_SKEW = timedelta(seconds=2)
DOWNSTREAM_VERDICTS = {Result.SUCCESS, Result.MISMATCH, Result.DUPLICATES}
RETRYABLE = {"upstream_missing", "upstream_incomplete", "upstream_unavailable", "upstream_stale", "upstream_unstable"}


@dataclass(frozen=True)
class Source:
    operation: BusinessOperation
    issuer: UpstreamIssuer
    verification: OperationVerification
    descriptor: VerificationDescriptor
    scope: EventScope
    approval_receipt_valid: bool


@dataclass(frozen=True)
class Claim:
    scope: EventScope
    call_id: str
    assessment_id: str
    operation_id: str
    connector_id: str
    fingerprint: str
    observation_id: str
    descriptor: VerificationDescriptor
    reader_id: str
    reader_version: int
    reader_digest: str
    generation: int
    lease_id: str


@dataclass(frozen=True)
class EvidenceKeys:
    cutoff: bytes
    receipt: bytes
    event: bytes


def _not_found() -> AppError:
    return AppError("Case assessment not found.", status_code=404, code="case_assessment_not_found")


def _require_enabled(db: Session) -> None:
    if (
        not get_settings().synthetic_case_assurance_enabled
        or db.get_bind().dialect.name != "postgresql"
        or db.connection().get_isolation_level() != "READ COMMITTED"
    ):
        raise _not_found()


def _audit(db: Session, resource_id: str, tenant_id: str, action: str, metadata: dict) -> None:
    AuditService().create_event(
        db, tenant_id=tenant_id, actor_type=AuditActorType.SYSTEM, actor_id=None,
        event_type=f"case_assurance.{action}", resource_type="case_assurance", resource_id=resource_id,
        metadata=metadata,
    )


def set_case_reader(
    db: Session, *, tenant_id: str, issuer_id: str, reader_id: str, expected_version: int, key: str | None,
) -> None:
    """Trusted operator provisioning. The caller owns the transaction."""
    _require_enabled(db)
    if not _tenant(db, tenant_id):
        raise _not_found()
    issuer = db.scalar(select(UpstreamIssuer).where(
        UpstreamIssuer.tenant_id == tenant_id, UpstreamIssuer.id == issuer_id,
    ).with_for_update())
    version = (issuer.case_reader_version or 0) if issuer else 0
    if (
        not issuer or version != expected_version or reader_id == issuer_id
        or (version and reader_id != issuer.case_reader_id)
    ):
        raise AppError("Case reader binding changed.", status_code=409, code="case_reader_binding_changed")
    if key is None:
        if issuer.case_reader_digest is None:
            return
        issuer.case_reader_digest = None
    else:
        digest = _credential_digest(key)
        if version == MAX_INTEGER or digest in (issuer.credential_digest, issuer.case_reader_digest):
            raise ValueError("Case reader rotation requires a distinct key and a new version.")
        issuer.case_reader_id, issuer.case_reader_version = reader_id, version + 1
        issuer.case_reader_digest = digest
    _audit(db, issuer_id, tenant_id, "reader_configured", {
        "reader_id": reader_id, "reader_version": issuer.case_reader_version, "enabled": key is not None,
    })


def _source(db: Session, tenant_id: str, call_id: str) -> Source | None:
    # Callers hold the tenant lock used by retention and reader rotation. Shared
    # source locks also serialize ordinary direct row deletions with publication.
    call = db.execute(select(
        ToolCall.action_name, ToolCall.request_payload[CUTOFF_KEY],
        ToolCall.request_payload[BINDING_KEY]["business_operation_id"].as_string(),
        ToolCall.request_payload[BINDING_KEY]["seal"].as_string(),
    ).where(ToolCall.tenant_id == tenant_id, ToolCall.id == call_id).with_for_update(read=True)).one_or_none()
    if not call or call[0] != GITHUB_COMMENT or not call[1]:
        return None
    operation = db.scalar(select(BusinessOperation).where(
        BusinessOperation.tenant_id == tenant_id, BusinessOperation.admitted_call_id == call_id,
        BusinessOperation.id == call[2],
    ).with_for_update(read=True))
    if not operation or not operation.upstream_event_id:
        return None
    issuer = db.scalar(select(UpstreamIssuer).where(
        UpstreamIssuer.tenant_id == tenant_id, UpstreamIssuer.id == operation.upstream_issuer_id,
    ).with_for_update(read=True, key_share=True))
    if not issuer or issuer.connector_id != operation.connector_id or not NAMESPACE.fullmatch(issuer.namespace):
        return None
    verification = db.scalar(select(OperationVerification).where(
        OperationVerification.tenant_id == tenant_id, OperationVerification.tool_call_id == call_id,
    ).with_for_update(read=True))
    if not verification:
        return None
    job = db.execute(select(
        Job.payload["review_receipt"].as_string(),
        Job.payload[RECEIPT_KEY], Job.payload["execution_outcome"].as_string(),
    ).where(Job.tenant_id == tenant_id, Job.id == verification.execution_job_id)).one_or_none()
    approval = db.scalar(select(ApprovalRequest).where(
        ApprovalRequest.tenant_id == tenant_id, ApprovalRequest.id == verification.approval_id,
        ApprovalRequest.tool_call_id == call_id, ApprovalRequest.status == ApprovalStatus.APPROVED,
    ))
    return _bind_source(tenant_id, call_id, call, operation, issuer, verification, job, approval)


def _bind_source(
    tenant_id, call_id, call, operation, issuer, verification, job, approval, keys: EvidenceKeys | None = None,
) -> Source | None:
    if (
        call[0] != GITHUB_COMMENT or not call[1] or not operation.upstream_event_id
        or issuer.connector_id != operation.connector_id or not NAMESPACE.fullmatch(issuer.namespace)
        or not job or not job[0] or provider_id(job[1]) != verification.receipt_id
        or job[2] != verification.execution_outcome
    ):
        return None
    descriptor = verify_cutoff(
        call[1], [tenant_id, verification.execution_job_id, call_id, verification.approval_id, job[0]],
        key=keys.cutoff if keys else None,
    )
    if (
        not descriptor or descriptor.model_dump(mode="json") != verification.descriptor
        or str(descriptor.reader.connector_id) != operation.connector_id
        or descriptor.reader.connector_version != timestamp(issuer.connector_revision)
        or descriptor.reader.repository != issuer.repository.lower()
        or descriptor.reader.issue_number != issuer.issue_number
    ):
        return None
    # A valid historical receipt also establishes that the signing key in this
    # process can compare the enrolled fingerprint. Enrollment and dispatch use
    # that same key to authorize the operation.
    receipt_valid = bool(approval and call[3] and hmac.compare_digest(
        job[0], review_receipt(approval, {"seal": call[3]}, key=keys.receipt if keys else None),
    ))
    scope = EventScope(UUID(tenant_id), UUID(issuer.id), issuer.namespace, UUID(operation.upstream_event_id))
    return Source(operation, issuer, verification, descriptor, scope, receipt_valid)


def _observation(db: Session, source: Source) -> VerificationObservation | None:
    row = source.verification
    return db.scalar(select(VerificationObservation).where(
        VerificationObservation.tenant_id == row.tenant_id, VerificationObservation.verification_id == row.id,
        VerificationObservation.attempt == row.generation,
    ).with_for_update(read=True))


def _restricted_source(db, tenant_id, call_id, keys):
    record = db.scalar(text("SELECT case_evaluator_source(:tenant, :call)"), {
        "tenant": tenant_id, "call": call_id,
    })
    if not record:
        return None, None, None, None
    issuer = record["issuer"]
    issuer["connector_revision"] = datetime.fromisoformat(issuer["connector_revision"])
    approval, observation = record["approval"], record["observation"]
    if approval:
        approval["status"] = ApprovalStatus(approval["status"])
        if approval["decided_at"]:
            approval["decided_at"] = datetime.fromisoformat(approval["decided_at"])
    if observation:
        for field in ("started_at", "observed_at", "fresh_until"):
            observation[field] = datetime.fromisoformat(observation[field])
    source = _bind_source(
        tenant_id, call_id, record["call"], BusinessOperation(**record["operation"]), UpstreamIssuer(**issuer),
        OperationVerification(**record["verification"]), record["job"],
        ApprovalRequest(**approval) if approval else None, keys,
    )
    return (Tenant(verification_reader_binding=record["tenant_binding"]), source,
            VerificationObservation(**observation) if observation else None, record["retention"])


def _downstream_problem(
    tenant: Tenant, source: Source, observation: VerificationObservation | None, now: datetime,
) -> str | None:
    if not source.approval_receipt_valid:
        return "approval_receipt_unverifiable"
    if source.descriptor.reader != load_reader(tenant.verification_reader_binding):
        return "downstream_reader_changed"
    if (
        not observation or observation.result not in DOWNSTREAM_VERDICTS
        or observation.result != source.verification.state
        or observation.matcher_version != source.descriptor.version
        or observation.reader_id != str(source.descriptor.reader.reader_id)
        or observation.reader_version != source.descriptor.reader.version
        or (observation.result == Result.SUCCESS and (
            observation.reason != Reason.EXACT or not isinstance(observation.comment_ids, list)
            or len(observation.comment_ids) != 1
            or not provider_id(observation.comment_ids[0])
            or (source.verification.receipt_id is not None
                and observation.comment_ids[0] != source.verification.receipt_id)
        ))
        or (observation.result == Result.MISMATCH
            and observation.reason not in {Reason.CONFLICT, Reason.RESOURCE_IDENTITY})
        or (observation.result == Result.DUPLICATES and observation.reason != Reason.DUPLICATES)
    ):
        return "downstream_evidence_unusable"
    if (
        not observation.started_at <= observation.observed_at <= now < observation.fresh_until
        or now - observation.started_at >= MAX_READ_SPAN
    ):
        return "downstream_evidence_stale"
    return None


def _assessment(db: Session, source: Source) -> CaseAssessment | None:
    return db.scalar(select(CaseAssessment).where(
        CaseAssessment.tenant_id == source.operation.tenant_id,
        CaseAssessment.connector_id == source.operation.connector_id,
        CaseAssessment.tenant_id == source.operation.tenant_id,
        CaseAssessment.connector_id == source.operation.connector_id,
        CaseAssessment.operation_id == source.operation.id,
        CaseAssessment.verification_id == source.verification.id,
    ).with_for_update())


def _conclude(
    db: Session, row: CaseAssessment, now: datetime, state: str, reason: str,
    *, observation: VerificationObservation | None = None, upstream: dict | None = None,
    fresh_until: datetime | None = None,
) -> None:
    row.state, row.reason, row.recorded_at = state, reason, now
    row.lease_id = row.lease_started_at = None
    row.downstream_attempt = observation.attempt if observation else None
    row.upstream_evidence, row.fresh_until = upstream, fresh_until
    _audit(db, row.id, row.tenant_id, "assessed", {
        "state": state, "reason": reason, "attempt": row.attempts, "predicate_version": row.predicate_version,
        "downstream_observation_id": observation.id if observation else None,
    })


class CaseAssuranceService:
    def __init__(self, *, keys: EvidenceKeys | None = None):
        self._keys = keys

    def _load(self, db, tenant_id, call_id):
        if self._keys:
            return _restricted_source(db, tenant_id, call_id, self._keys)
        tenant = _tenant(db, tenant_id)
        source = _source(db, tenant_id, call_id) if tenant else None
        observation = _observation(db, source) if source else None
        return tenant, source, observation, None

    def _retained(self, db, tenant_id, call_id, retention, now):
        if self._keys is None:
            return _source_retained(db, tenant_id, call_id, now)
        expiry, retention_class, redaction = retention
        return redaction == PAYLOAD_REDACTION_STATUS_PROTECTED and (
            datetime.fromisoformat(expiry) > now if expiry else retention_class == PayloadRetentionClass.LEGAL_HOLD
        )

    def evaluate(
        self, sessions: sessionmaker, *, tenant_id: str, call_id: str, key: str, observer: CaseEventObserver,
        reader: tuple[str, int] | None = None,
    ) -> dict:
        claim = self._claim(sessions, tenant_id, call_id, _credential_digest(key), reader=reader)
        if claim:
            read = asyncio.run(observer.observe(
                claim.scope, reader_id=UUID(claim.reader_id), version=claim.reader_version, key=key,
            ))
            self._publish(sessions, claim, read)
        with sessions.begin() as db:
            return self.read(db, tenant_id=tenant_id, call_id=call_id)

    def _claim(self, sessions: sessionmaker, tenant_id: str, call_id: str, digest: str, *, reader=None) -> Claim | None:
        with sessions.begin() as db:
            _require_enabled(db)
            tenant, source, observation, retention = self._load(db, tenant_id, call_id)
            now = _clock(db)
            if not source or not self._retained(db, tenant_id, call_id, retention, now):
                raise _not_found()
            issuer = source.issuer
            if (
                not issuer.case_reader_digest or not hmac.compare_digest(issuer.case_reader_digest, digest)
                or (reader is not None and reader != (issuer.case_reader_id, issuer.case_reader_version))
            ):
                raise AppError("Case reader credential is unavailable.", status_code=409, code="case_reader_unavailable")
            row = _assessment(db, source)
            if row is None:
                row = CaseAssessment(
                    tenant_id=tenant_id, connector_id=source.operation.connector_id, operation_id=source.operation.id,
                    verification_id=source.verification.id, reason="waiting_for_downstream", deadline=now + BUDGET_WINDOW,
                )
                db.add(row)
                db.flush()
                _audit(db, row.id, tenant_id, "started", {"operation_id": row.operation_id})
            if row.state != "pending" or (row.lease_started_at and now < row.lease_started_at + LEASE):
                return None
            if row.attempts >= MAX_ATTEMPTS or now + LEASE >= row.deadline:
                _conclude(db, row, now, "inconclusive", "budget_exhausted")
                return None
            if row.lease_id:
                _audit(db, row.id, tenant_id, "lease_expired", {"attempt": row.attempts})
                row.lease_id = row.lease_started_at = None
            if source.verification.state == "pending":
                return None
            problem = _downstream_problem(tenant, source, observation, now)
            if problem:
                _conclude(db, row, now, "inconclusive", problem)
                return None
            row.attempts += 1
            row.lease_id, row.lease_started_at = str(uuid4()), now
            return Claim(source.scope, call_id, row.id, source.operation.id, source.operation.connector_id,
                         source.operation.upstream_event_fingerprint, observation.id, source.descriptor,
                         issuer.case_reader_id, issuer.case_reader_version, issuer.case_reader_digest,
                         row.attempts, row.lease_id)

    def _publish(self, sessions: sessionmaker, claim: Claim, read: EventRead) -> bool:
        tenant_id = str(claim.scope.tenant_id)
        with sessions.begin() as db:
            _require_enabled(db)
            tenant, source, observation, retention = self._load(db, tenant_id, claim.call_id)
            if not source:
                return False
            row = _assessment(db, source)
            now = _clock(db)
            if (
                not row or row.id != claim.assessment_id or row.lease_id != claim.lease_id
                or row.attempts != claim.generation or now >= min(row.lease_started_at + LEASE, row.deadline)
                or not self._retained(db, tenant_id, claim.call_id, retention, now)
            ):
                return False
            issuer = source.issuer
            if (
                source.scope != claim.scope or source.operation.id != claim.operation_id
                or source.operation.connector_id != claim.connector_id or source.descriptor != claim.descriptor
                or source.operation.upstream_event_fingerprint != claim.fingerprint
                or not observation or observation.id != claim.observation_id
            ):
                _conclude(db, row, now, "inconclusive", "evidence_binding_changed")
                return False
            if (
                not issuer.case_reader_digest or issuer.case_reader_id != claim.reader_id
                or issuer.case_reader_version != claim.reader_version
                or not hmac.compare_digest(issuer.case_reader_digest, claim.reader_digest)
            ):
                _conclude(db, row, now, "inconclusive", "upstream_reader_changed")
                return False
            problem = _downstream_problem(tenant, source, observation, now)
            if problem:
                _conclude(db, row, now, "inconclusive", problem)
                return False
            self._record(db, row, source, observation, read, now)
            return True

    def _record(
        self, db: Session, row: CaseAssessment, source: Source, observation: VerificationObservation, read: EventRead,
        now: datetime,
    ) -> None:
        reason = read.reason
        start = row.lease_started_at
        first_start = min(start, observation.started_at)
        if reason == "upstream_observed" and (not read.event or len(read.snapshots) != 2):
            reason = "upstream_invalid_payload"
        if reason == "upstream_observed" and (
            now - first_start >= MAX_READ_SPAN
            or not start - CLOCK_SKEW <= read.snapshots[0] <= read.snapshots[-1] <= now + CLOCK_SKEW
        ):
            reason = "upstream_stale"
        upstream = {
            "reader_id": source.issuer.case_reader_id, "reader_version": source.issuer.case_reader_version,
            "read_started_at": start.isoformat(), "read_completed_by": now.isoformat(),
            "snapshot_times": [value.isoformat() for value in read.snapshots] if reason == "upstream_observed" else [],
            "result": reason,
        }
        if reason != "upstream_observed":
            retry = reason in RETRYABLE and row.attempts < MAX_ATTEMPTS and now + LEASE < row.deadline
            _conclude(db, row, now, "pending" if retry else "inconclusive", reason,
                      upstream=upstream, observation=observation)
            return
        upstream_matches = hmac.compare_digest(
            source.operation.upstream_event_fingerprint,
            event_fingerprint(
                row.tenant_id, source.issuer.id, source.issuer.namespace, read.event,
                key=self._keys.event if self._keys else None,
            ),
        )
        descriptor = source.descriptor
        # The cutoff was validated with the same evidence key in this transaction.
        approved_body_matches = hmac.compare_digest(descriptor.body_digest, body_digest(
            self._keys.cutoff if self._keys else evidence_key(), f"{read.event.note.strip()}\n\n{descriptor.marker}",
        ))
        upstream["result"] = "matched" if upstream_matches else "immutable_event_conflict"
        if not upstream_matches:
            state, reason = "observed_inconsistent", "immutable_event_conflict"
        elif not approved_body_matches:
            state, reason = "observed_inconsistent", "approved_effect_binding_conflict"
        elif observation.result != Result.SUCCESS:
            state, reason = "observed_inconsistent", "downstream_effect_conflict"
        else:
            state, reason = "observed_consistent", "case_note_effect_matched"
        _conclude(db, row, now, state, reason, upstream=upstream, observation=observation,
                  fresh_until=min(first_start + FRESHNESS, observation.fresh_until))

    def read(self, db: Session, *, tenant_id: str, call_id: str) -> dict:
        _require_enabled(db)
        tenant, source, observation, retention = self._load(db, tenant_id, call_id)
        if not source:
            raise _not_found()
        row = _assessment(db, source)
        now = _clock(db)
        if not row or not self._retained(db, tenant_id, call_id, retention, now):
            raise _not_found()
        current_state, current_reason = row.state, row.reason
        if row.fresh_until is not None:
            if now >= row.fresh_until:
                current_state, current_reason = "inconclusive", "assessment_expired"
            elif (
                not observation or observation.attempt != row.downstream_attempt
                or not source.approval_receipt_valid
                or source.descriptor.reader != load_reader(tenant.verification_reader_binding)
                or not source.issuer.case_reader_digest
                or row.upstream_evidence["reader_id"] != source.issuer.case_reader_id
                or row.upstream_evidence["reader_version"] != source.issuer.case_reader_version
            ):
                current_state, current_reason = "inconclusive", "evidence_binding_changed"
        elif row.state == "pending" and now >= row.deadline:
            current_state, current_reason = "inconclusive", "budget_exhausted"
        return {
            "id": row.id, "operation_id": row.operation_id, "connector_id": row.connector_id, "tenant_id": tenant_id,
            "upstream_issuer_id": str(source.scope.issuer_id), "upstream_namespace": source.scope.namespace,
            "upstream_event_id": str(source.scope.event_id), "predicate_version": row.predicate_version,
            "state": row.state, "reason": row.reason, "current_state": current_state, "current_reason": current_reason,
            "attempts": row.attempts, "recorded_at": row.recorded_at, "fresh_until": row.fresh_until,
            "execution_outcome": source.verification.execution_outcome,
            "downstream_observation": None if not observation or observation.attempt != row.downstream_attempt else {
                "id": observation.id, "result": observation.result, "reader_id": observation.reader_id,
                "reader_version": observation.reader_version, "matcher_version": observation.matcher_version,
                "started_at": observation.started_at, "observed_at": observation.observed_at,
            },
            "upstream_observation": row.upstream_evidence,
        }
