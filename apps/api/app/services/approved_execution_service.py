from __future__ import annotations

import hmac
from copy import deepcopy

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.enums import AgentStatus, ApprovalStatus, AuditActorType, JobStatus, JobType, ToolCallStatus, TraceStatus, TraceStepType, UserRole
from app.core.errors import AppError
from app.core.retention import PAYLOAD_REDACTION_STATUS_PURGED, is_purged_execution_payload
from app.core.security import AGENT_API_KEY_SCOPE_GATEWAY_INVOKE
from app.models import Agent, AgentAPIKey, ApprovalRequest, ExecutionTrace, Job, Tool, ToolCall, User
from app.models.base import utcnow
from app.schemas.job import ApprovalExecutionStatus, serialize_job_summary
from app.services.audit_service import AuditService
from app.services.business_operation_service import verify_dispatch
from app.services.execution_authorization import (
    BINDING_KEY, REVIEWER_ROLES, active_policies, ensure_demo_tool, is_mock, lock_policy_scope,
    policy_fingerprint, requires_live_approval, review_receipt, timestamp, verify_action,
)
from app.services.job_service import APPROVED_EXECUTION_UNKNOWN, DispatchUnavailable, JobService, JobProcessingError
from app.services.payload_service import PayloadService
from app.services.tool_executor import ToolExecutor
from app.services.trace_service import TraceService
from app.services.verification_binding import CUTOFF_KEY, RECEIPT_KEY, provider_id, seal_cutoff

APPROVAL_EXECUTION_QUEUED_EVENT = "approval.execution.queued"
APPROVAL_EXECUTION_SUCCEEDED_EVENT = "approval.execution.succeeded"
APPROVAL_EXECUTION_FAILED_EVENT = "approval.execution.failed"


class ApprovedExecutionService:
    def __init__(self) -> None:
        self.audit_service = AuditService()
        self.job_service = JobService()
        self.payload_service = PayloadService()
        self.tool_executor = ToolExecutor()
        self.trace_service = TraceService()

    def job_idempotency_key(self, approval_id: str) -> str:
        return f"approval_execution.tool_call:{approval_id}"

    def enqueue_approved_execution(
        self,
        db: Session,
        *,
        approval: ApprovalRequest,
        tool_call: ToolCall,
        approver: User,
        ip_address: str | None,
    ) -> Job:
        tool = db.scalar(select(Tool).where(Tool.tenant_id == approval.tenant_id, Tool.name == tool_call.tool_name))
        if not tool:
            raise AppError("Tool not found for approval execution.", status_code=404, code="tool_not_found")
        agent = db.scalar(select(Agent).where(Agent.id == tool_call.agent_id, Agent.tenant_id == approval.tenant_id))
        if not agent:
            raise AppError("Agent not found for approved execution.", status_code=409, code="agent_inactive")
        purged = tool_call.payload_redaction_status == PAYLOAD_REDACTION_STATUS_PURGED and is_purged_execution_payload(
            tool_call.request_payload.get("execution_arguments")
        )
        binding = verify_action(approval, tool_call, agent, tool, verify_payload=not purged)
        self._check_reviewer(approver, tool_call, binding, requires_live_approval(tool, tool_call.action_name))
        if not self.tool_executor.supports(
            tool_call.tool_name,
            tool_call.action_name,
            {},
            tool_type=tool.type.value,
            base_url=tool.base_url,
            config=tool.config or {},
        ):
            raise AppError(
                "Immediate execution is not supported for this tool in the current build.",
                status_code=400,
                code="tool_execution_unsupported",
            )

        job = self.job_service.enqueue(
            db,
            tenant_id=approval.tenant_id,
            job_type=JobType.APPROVAL_EXECUTION_TOOL_CALL,
            idempotency_key=self.job_idempotency_key(approval.id),
            payload={
                "approval_id": approval.id,
                "tool_call_id": tool_call.id,
                "approver_id": approver.id,
                "ip_address": ip_address,
                # Preserve the retention failure workflow without issuing a dispatch permit for a tombstone.
                "review_receipt": None if purged else review_receipt(approval, binding),
            },
            max_attempts=1,
        )
        self.audit_service.create_event(
            db,
            tenant_id=approval.tenant_id,
            actor_type=AuditActorType.USER,
            actor_id=approver.id,
            event_type=APPROVAL_EXECUTION_QUEUED_EVENT,
            resource_type="tool_call",
            resource_id=tool_call.id,
            metadata={"approval_id": approval.id, "job_id": job.id},
            ip_address=ip_address,
        )
        tool_call.response_payload = {
            **(tool_call.response_payload or {}),
            "approved_execution_requested": True,
            "approved_execution_job_id": job.id,
        }
        return job

    def handle_tool_call_execution_job(self, db: Session, *, job: Job) -> None:
        claimant = job.locked_by
        job = self.job_service.lock_dispatch_job(db, job.id)
        if not job or job.status != JobStatus.RUNNING or job.locked_by != claimant or job.payload.get("dispatch_started_at"):
            raise DispatchUnavailable
        job_id = job.id
        approval_id = str(job.payload.get("approval_id") or "").strip()
        tool_call_id = str(job.payload.get("tool_call_id") or "").strip()
        approver_id = str(job.payload.get("approver_id") or "").strip() or None
        ip_address = str(job.payload.get("ip_address") or "").strip() or None
        if not approval_id or not tool_call_id:
            raise JobProcessingError(
                detail="Approved execution job payload is invalid.",
                code="approval_execution_job_invalid",
                retryable=False,
            )

        approval = db.scalar(
            select(ApprovalRequest).where(
                ApprovalRequest.id == approval_id,
                ApprovalRequest.tenant_id == job.tenant_id,
            ).with_for_update(read=True).execution_options(populate_existing=True)
        )
        tool_call = db.scalar(
            select(ToolCall).where(
                ToolCall.id == tool_call_id,
                ToolCall.tenant_id == job.tenant_id,
            )
        )
        if not approval or not tool_call:
            raise JobProcessingError(
                detail="Approved execution target was not found in the tenant.",
                code="approval_execution_target_not_found",
                retryable=False,
            )
        if (
            approval.tool_call_id != tool_call.id or approval.requested_by_agent_id != tool_call.agent_id
            or job.idempotency_key != self.job_idempotency_key(approval.id)
            or (tool_call.response_payload or {}).get("approved_execution_job_id") != job_id
            or not approver_id or approval.assigned_to_user_id != approver_id
        ):
            raise JobProcessingError(
                detail="Approved execution job does not match the recorded review and tool call.",
                code="approval_execution_binding_mismatch",
            )
        if approval.status != ApprovalStatus.APPROVED or tool_call.status != ToolCallStatus.ALLOWED:
            raise JobProcessingError(
                detail="Approval is not in an approved state for execution.",
                code="approval_not_ready_for_execution",
                retryable=False,
            )
        trace_id = tool_call.trace_id
        metadata = tool_call.request_payload.get("metadata") or {}
        trace_finalize = bool(metadata.get("trace_finalize"))
        live_dispatch_started = False

        try:
            tool = db.scalar(
                select(Tool).where(
                    Tool.tenant_id == job.tenant_id,
                    Tool.name == tool_call.tool_name,
                ).with_for_update(read=True).execution_options(populate_existing=True)
            )
            if not tool:
                raise AppError("Tool not found for approval execution.", status_code=404, code="tool_not_found")
            if not tool.enabled:
                raise AppError("Tool is disabled.", status_code=409, code="tool_disabled")
            self._require_retained_payload(tool_call)
            agent = db.scalar(select(Agent).where(
                Agent.id == tool_call.agent_id, Agent.tenant_id == job.tenant_id,
            ).with_for_update(read=True).execution_options(populate_existing=True))
            if not agent or agent.status != AgentStatus.ACTIVE:
                raise AppError("Agent is inactive.", status_code=409, code="agent_inactive")
            stored_binding = tool_call.request_payload.get(BINDING_KEY)
            if isinstance(stored_binding, dict) and stored_binding.get("demo") is True:
                ensure_demo_tool(tool)
            binding = verify_action(approval, tool_call, agent, tool)
            receipt = job.payload.get("review_receipt")
            if not isinstance(receipt, str) or not hmac.compare_digest(receipt, review_receipt(approval, binding)):
                raise AppError("Approved execution review is invalid.", status_code=409, code="approval_execution_binding_mismatch")
            separate_reviewer = requires_live_approval(tool, tool_call.action_name)
            if separate_reviewer != binding["separate_reviewer"]:
                raise AppError("Execution authorization mode changed.", status_code=409, code="approval_policy_changed")
            if separate_reviewer and (
                db.get_bind().dialect.name != "postgresql" or db.connection().get_isolation_level() != "READ COMMITTED"
            ):
                raise AppError(
                    "Strict live execution requires PostgreSQL with READ COMMITTED isolation.",
                    status_code=409, code="execution_database_unsupported",
                )
            origin_expires_at = self._check_origin(db, tool_call, binding)
            approver = self._get_active_user(db, job.tenant_id, approver_id)
            self._check_reviewer(approver, tool_call, binding, separate_reviewer)

            lock_policy_scope(db, job.tenant_id)
            # Retention acquires the tenant audit lock before updating tool calls.
            db.refresh(tool_call, with_for_update={"read": True})
            execution_payload = self._require_retained_payload(tool_call)
            latest = verify_action(approval, tool_call, agent, tool)
            if (
                latest["seal"] != binding["seal"] or tool_call.status != ToolCallStatus.ALLOWED
                or (tool_call.response_payload or {}).get("approved_execution_job_id") != job_id
            ):
                raise AppError("Approved action changed before dispatch.", status_code=409, code="approval_binding_changed")
            if policy_fingerprint(active_policies(db, job.tenant_id)) != binding["policy_fingerprint"]:
                raise AppError("Active policies changed. Submit a new proposal.", status_code=409, code="approval_policy_changed")
            verify_dispatch(db, tool_call, tool, latest)

            execution_arguments = self.payload_service.decrypt_payload_for_execution(execution_payload)
            execution_target = {
                "tool_type": tool.type.value, "base_url": tool.base_url, "config": deepcopy(tool.config or {}),
            }
            tool_name, action_name = tool_call.tool_name, tool_call.action_name
            mock = is_mock(tool)
            if not self.tool_executor.supports(
                tool_name, action_name, execution_arguments, **execution_target,
            ):
                raise AppError(
                    "Immediate execution is not supported for this tool in the current build.",
                    status_code=400,
                    code="tool_execution_unsupported",
                )

            verification_cutoff = seal_cutoff(
                db, tenant_id=job.tenant_id, tool=tool, action=action_name,
                arguments=execution_arguments, planned=binding.get("verification"),
                identity=[job.tenant_id, job_id, tool_call.id, approval.id, receipt],
            )
            self.job_service.record_dispatch_cutoff(
                db, job, approval_expires_at=binding["expires_at"], origin_expires_at=origin_expires_at,
            )
            if verification_cutoff:
                tool_call.request_payload = {**tool_call.request_payload, CUTOFF_KEY: verification_cutoff}
            self.audit_service.create_event(
                db, tenant_id=job.tenant_id, actor_type=AuditActorType.SYSTEM, actor_id=None,
                event_type="approval.execution.dispatched", resource_type="tool_call", resource_id=tool_call.id,
                metadata={"approval_id": approval.id, "job_id": job.id},
            )
            db.commit()

            live_dispatch_started = not mock
            output = self.tool_executor.execute(tool_name, action_name, execution_arguments, **execution_target)
            if live_dispatch_started and output.get("is_error") is True:
                raise AppError(APPROVED_EXECUTION_UNKNOWN, code="execution_outcome_unknown")
            job = self._lock_running_job(db, job_id)
            job.payload = {**job.payload, "execution_outcome": "confirmed_success"}
            comment_id = provider_id(output.get("comment_id"))
            if verification_cutoff and comment_id is not None:
                job.payload = {**job.payload, RECEIPT_KEY: comment_id}
            sanitized_output = self.payload_service.sanitize_payload(output)
            tool_call.status = ToolCallStatus.EXECUTED
            tool_call.response_payload = {
                **(tool_call.response_payload or {}),
                "tool_output": sanitized_output,
                "approved_execution": True,
                "approved_execution_job_id": job.id,
                "execution_outcome": "confirmed_success",
            }

            if trace_id:
                approver_label = approver.email
                self.trace_service.append_step(
                    db,
                    trace_id=trace_id,
                    type=TraceStepType.TOOL_CALL,
                    content=(
                        f"Approved execution completed for {tool_call.tool_name}.{tool_call.action_name} "
                        f"after review by {approver_label}."
                    ),
                    metadata={"tool_output": sanitized_output, "approval_id": approval.id, "job_id": job.id},
                )
                if trace_finalize:
                    self.trace_service.set_status(
                        db,
                        trace_id=trace_id,
                        status=TraceStatus.COMPLETED,
                        summary=(
                            f"Approval granted and execution completed for "
                            f"{tool_call.tool_name}.{tool_call.action_name}."
                        ),
                        completed=True,
                    )
                    self.trace_service.append_step(
                        db,
                        trace_id=trace_id,
                        type=TraceStepType.FINAL,
                        content="Approved execution completed successfully.",
                        metadata={"approval_id": approval.id, "tool_call_id": tool_call.id, "job_id": job.id},
                    )
                else:
                    # A subsequent step may already be waiting for a different approval.
                    db.execute(
                        update(ExecutionTrace)
                        .where(
                            ExecutionTrace.id == trace_id,
                            ExecutionTrace.tenant_id == job.tenant_id,
                            ExecutionTrace.status == TraceStatus.RUNNING,
                        )
                        .values(summary="Approval granted and tool execution completed for this step.")
                    )

            self.audit_service.create_event(
                db,
                tenant_id=job.tenant_id,
                actor_type=AuditActorType.SYSTEM,
                actor_id=None,
                event_type=APPROVAL_EXECUTION_SUCCEEDED_EVENT,
                resource_type="tool_call",
                resource_id=tool_call.id,
                metadata={"approval_id": approval.id, "job_id": job.id},
                ip_address=ip_address,
            )
        except DispatchUnavailable:
            raise
        except Exception as exc:
            db.rollback()
            job = self._lock_running_job(db, job_id)
            outcome = "unknown" if live_dispatch_started else (
                "confirmed_failure" if job.payload.get("dispatch_started_at") else "not_dispatched"
            )
            job.payload = {**job.payload, "execution_outcome": outcome}
            self._record_execution_failure(
                db,
                approval=approval,
                tool_call=tool_call,
                job=job,
                trace_id=trace_id,
                ip_address=ip_address,
                outcome=outcome,
            )
            db.flush()
            raise JobProcessingError(
                detail=APPROVED_EXECUTION_UNKNOWN if live_dispatch_started else (
                    exc.detail if isinstance(exc, AppError) else "Approved execution failed unexpectedly."
                ),
                code="execution_outcome_unknown" if live_dispatch_started else (
                    exc.code if isinstance(exc, AppError) else "approved_execution_failed"
                ),
                persist_state=True,
            ) from exc

    def _lock_running_job(self, db: Session, job_id: str) -> Job:
        job = self.job_service.lock_dispatch_job(db, job_id)
        if not job or job.status != JobStatus.RUNNING:
            raise DispatchUnavailable
        return job

    def _get_active_user(self, db: Session, tenant_id: str, user_id: str) -> User | None:
        return db.scalar(select(User).where(
            User.id == user_id, User.tenant_id == tenant_id, User.is_active.is_(True),
        ).with_for_update(read=True).execution_options(populate_existing=True))

    def _require_retained_payload(self, call: ToolCall) -> dict:
        payload = call.request_payload.get("execution_arguments")
        if call.payload_redaction_status == PAYLOAD_REDACTION_STATUS_PURGED or is_purged_execution_payload(payload):
            raise AppError(
                "Protected execution payload has already been purged by retention policy.",
                status_code=409, code="protected_payload_purged",
            )
        if not isinstance(payload, dict):
            raise AppError("Protected execution payload is unavailable.", status_code=409, code="approval_binding_changed")
        return payload

    def _check_origin(self, db: Session, call: ToolCall, binding: dict) -> float | None:
        origin = binding["authority"]
        now = utcnow().timestamp()
        if origin["type"] == AuditActorType.AGENT.value:
            key = db.scalar(select(AgentAPIKey).where(
                AgentAPIKey.id == origin["key_id"], AgentAPIKey.tenant_id == call.tenant_id,
                AgentAPIKey.agent_id == call.agent_id,
            ).with_for_update(read=True).execution_options(populate_existing=True))
            if (
                key and origin["actor_id"] == call.agent_id and not key.revoked_at
                and key.created_by_user_id == origin["key_issuer_id"]
                and AGENT_API_KEY_SCOPE_GATEWAY_INVOKE in (key.scopes or [])
                and (not key.expires_at or timestamp(key.expires_at) > now)
                and (origin.get("key_expires_at") is None or origin["key_expires_at"] > now)
            ):
                return min(
                    (deadline for deadline in (timestamp(key.expires_at) if key.expires_at else None,
                                               origin.get("key_expires_at")) if deadline is not None),
                    default=None,
                )
        if origin["type"] == AuditActorType.USER.value:
            actor = self._get_active_user(db, call.tenant_id, origin["actor_id"])
            expires_at = origin["session_expires_at"]
            if actor and actor.role != UserRole.VIEWER and (binding["demo"] or (expires_at is not None and expires_at > now)):
                if call.user_id == actor.id or (
                    actor.role in {UserRole.OWNER, UserRole.ADMIN}
                    and self._get_active_user(db, call.tenant_id, call.user_id)
                ):
                    return expires_at
        raise AppError("Originating authority is no longer valid.", status_code=409, code="execution_authority_invalid")

    def _check_reviewer(self, reviewer: User | None, call: ToolCall, binding: dict, separate: bool) -> None:
        if not reviewer or not reviewer.is_active or reviewer.role not in REVIEWER_ROLES:
            raise AppError("Reviewer authority is no longer valid.", status_code=403, code="execution_reviewer_invalid")
        authority = binding["authority"]
        if separate and reviewer.id in {authority["actor_id"], authority["key_issuer_id"], call.user_id}:
            raise AppError("Live execution requires a separate reviewer.", status_code=403, code="separate_reviewer_required")

    def get_execution_status(
        self,
        db: Session,
        *,
        tenant_id: str,
        approval_id: str,
        execute_now_requested: bool,
    ) -> ApprovalExecutionStatus | None:
        if not execute_now_requested:
            return ApprovalExecutionStatus(status="not_requested", message="Approved execution was not requested.")

        job = db.scalar(
            select(Job).where(
                Job.tenant_id == tenant_id,
                Job.idempotency_key == self.job_idempotency_key(approval_id),
            )
        )
        if not job:
            return ApprovalExecutionStatus(status="not_requested")
        message = job.last_error
        if job.status == JobStatus.SUCCEEDED:
            message = "Approved execution completed successfully."
        return ApprovalExecutionStatus(
            status=job.status.value,
            job=serialize_job_summary(job),
            message=message,
        )

    def map_execution_statuses(
        self,
        db: Session,
        *,
        tenant_id: str,
        approval_ids: list[str],
    ) -> dict[str, ApprovalExecutionStatus]:
        if not approval_ids:
            return {}
        keys = [self.job_idempotency_key(item) for item in approval_ids]
        jobs = list(
            db.scalars(
                select(Job).where(
                    Job.tenant_id == tenant_id,
                    Job.idempotency_key.in_(keys),
                )
            )
        )
        by_key = {job.idempotency_key: job for job in jobs}
        statuses: dict[str, ApprovalExecutionStatus] = {}
        for approval_id in approval_ids:
            job = by_key.get(self.job_idempotency_key(approval_id))
            if not job:
                continue
            statuses[approval_id] = ApprovalExecutionStatus(
                status=job.status.value,
                job=serialize_job_summary(job),
                message=(
                    "Approved execution completed successfully."
                    if job.status == JobStatus.SUCCEEDED
                    else job.last_error
                ),
            )
        return statuses

    def _record_execution_failure(
        self,
        db: Session,
        *,
        approval: ApprovalRequest,
        tool_call: ToolCall,
        job: Job,
        trace_id: str | None,
        ip_address: str | None,
        outcome: str,
    ) -> None:
        unknown = outcome == "unknown"
        if not unknown:
            tool_call.status = ToolCallStatus.FAILED
        tool_call.response_payload = {
            **(tool_call.response_payload or {}),
            "approved_execution": False,
            "approved_execution_job_id": job.id,
            "execution_outcome": outcome,
            "execution_error": {
                "tool_name": tool_call.tool_name,
                "action_name": tool_call.action_name,
            },
        }
        if trace_id and db.scalar(select(ExecutionTrace.id).where(
            ExecutionTrace.id == trace_id, ExecutionTrace.tenant_id == approval.tenant_id,
            ExecutionTrace.agent_id == tool_call.agent_id,
        )):
            self.trace_service.append_step(
                db,
                trace_id=trace_id,
                type=TraceStepType.ERROR,
                content=APPROVED_EXECUTION_UNKNOWN if unknown else "Approved execution failed.",
                metadata={"approval_id": approval.id, "tool_call_id": tool_call.id, "job_id": job.id},
            )
            self.trace_service.set_status(
                db,
                trace_id=trace_id,
                status=TraceStatus.FAILED,
                summary=APPROVED_EXECUTION_UNKNOWN if unknown else "Approval granted, but tool execution failed.",
                completed=True,
            )
        self.audit_service.create_event(
            db,
            tenant_id=approval.tenant_id,
            actor_type=AuditActorType.SYSTEM,
            actor_id=None,
            event_type="approval.execution.outcome_unknown" if unknown else APPROVAL_EXECUTION_FAILED_EVENT,
            resource_type="tool_call",
            resource_id=tool_call.id,
            metadata={"approval_id": approval.id, "job_id": job.id, "execution_outcome": outcome},
            ip_address=ip_address,
        )
