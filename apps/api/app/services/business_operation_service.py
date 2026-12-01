from __future__ import annotations

import hmac

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.enums import AuditActorType, ToolType
from app.core.errors import AppError
from app.models import BusinessOperation, Tool, ToolCall
from app.services.audit_service import AuditService
from app.services.execution_authorization import business_operation_fingerprint, requires_live_approval

ACTION = "comment_on_issue_or_pr"


def _required(tool: Tool, action: str) -> bool:
    return (
        get_settings().synthetic_business_operations_enabled
        and tool.type == ToolType.GITHUB and action.lower() == ACTION
    )


def _check_runtime(db: Session, tool: Tool) -> None:
    if (
        not requires_live_approval(tool, ACTION)
        or db.get_bind().dialect.name != "postgresql"
        or db.connection().get_isolation_level() != "READ COMMITTED"
    ):
        raise AppError(
            "Business operation admission requires strict approval and PostgreSQL READ COMMITTED.",
            status_code=409, code="business_operation_unavailable",
        )


def _fingerprint(tool: Tool, arguments: dict) -> str:
    if (
        set(arguments) != {"repository", "number", "body"}
        or not isinstance(arguments["repository"], str) or not arguments["repository"].strip()
        or type(arguments["number"]) is not int or arguments["number"] <= 0
        or not isinstance(arguments["body"], str) or not arguments["body"].strip()
    ):
        raise AppError("Invalid business operation arguments.", status_code=422, code="business_operation_arguments")
    return business_operation_fingerprint(tool, ACTION, arguments)


def _compare(operation: BusinessOperation, fingerprint: str) -> None:
    if not hmac.compare_digest(operation.fingerprint, fingerprint):
        raise AppError("Business operation binding conflicts.", status_code=409, code="business_operation_conflict")


def enroll(db: Session, *, tenant_id: str, connector_id: str, operation_id: str, arguments: dict) -> bool:
    """Enroll an exact operation and report whether a new row was created."""
    tool = db.scalar(select(Tool).where(Tool.tenant_id == tenant_id, Tool.id == connector_id))
    if tool is None or not tool.enabled or not _required(tool, ACTION):
        raise AppError("Business operation enrollment is unavailable.", status_code=409, code="business_operation_unavailable")
    _check_runtime(db, tool)
    fingerprint = _fingerprint(tool, arguments)
    created = db.scalar(insert(BusinessOperation).values(
        tenant_id=tenant_id, connector_id=connector_id, id=operation_id, fingerprint=fingerprint,
    ).on_conflict_do_nothing(index_elements=["tenant_id", "connector_id", "id"]).returning(BusinessOperation.id))
    if created is None:
        _compare(db.get(BusinessOperation, (tenant_id, connector_id, operation_id)), fingerprint)
        return False
    AuditService().create_event(
        db, tenant_id=tenant_id, actor_type=AuditActorType.SYSTEM, actor_id=None,
        event_type="business_operation.enrolled", resource_type="business_operation", resource_id=operation_id,
        metadata={"connector_id": connector_id},
    )
    return True


def reserve(
    db: Session, tool: Tool, action: str, operation_id: str | None, arguments: dict,
) -> BusinessOperation | None:
    if not _required(tool, action):
        if operation_id:
            raise AppError("Business operation admission is unavailable.", status_code=409, code="business_operation_unavailable")
        return None
    _check_runtime(db, tool)
    if not operation_id:
        raise AppError("A provisioned business operation is required.", status_code=409, code="business_operation_required")
    operation = db.scalar(select(BusinessOperation).where(
        BusinessOperation.tenant_id == tool.tenant_id,
        BusinessOperation.connector_id == tool.id,
        BusinessOperation.id == operation_id,
    ).with_for_update())
    if operation is None:
        raise AppError("Business operation not found.", status_code=404, code="business_operation_not_found")
    _compare(operation, _fingerprint(tool, arguments))
    if operation.admitted_call_id:
        raise AppError("Business operation already admitted.", status_code=409, code="business_operation_already_admitted")
    return operation


def verify_dispatch(db: Session, call: ToolCall, tool: Tool, binding: dict) -> None:
    operation_id = binding.get("business_operation_id")
    if operation_id is None and not _required(tool, call.action_name):
        return
    if operation_id is not None and _required(tool, call.action_name):
        _check_runtime(db, tool)
        operation = db.get(BusinessOperation, (call.tenant_id, tool.id, operation_id))
        if operation is not None and operation.admitted_call_id == call.id:
            return
    raise AppError("Business operation dispatch binding is invalid.", status_code=409, code="business_operation_binding_changed")
