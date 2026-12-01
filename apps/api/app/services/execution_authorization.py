from __future__ import annotations

import hmac
import json
from datetime import datetime, timezone
from hashlib import sha256

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.enums import ToolType, UserRole
from app.core.errors import AppError
from app.core.networking import is_production_like_environment
from app.models import Agent, ApprovalRequest, Policy, Tenant, Tool, ToolCall
from app.models.base import utcnow
from app.tools.github_adapter import READ_ACTIONS as GITHUB_READS
from app.tools.jira_adapter import READ_ACTIONS as JIRA_READS
from app.tools.mcp_adapter import READ_ACTIONS as MCP_READS

REVIEWER_ROLES = frozenset(
    {UserRole.OWNER, UserRole.ADMIN, UserRole.SECURITY_REVIEWER, UserRole.APPROVER}
)
BINDING_KEY = "execution_authorization"
LIVE_READ_ACTIONS = {
    ToolType.GITHUB: GITHUB_READS,
    ToolType.JIRA: JIRA_READS,
    ToolType.MCP: MCP_READS,
}


def canonical_json(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode()


def timestamp(value: datetime) -> float:
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).timestamp()


def require_demos_enabled() -> None:
    settings = get_settings()
    if not settings.demos_enabled or is_production_like_environment(settings.environment):
        raise AppError("Demo is unavailable.", status_code=404, code="demo_unavailable")


def is_mock(tool: Tool) -> bool:
    config = tool.config or {}
    return (
        tool.type == ToolType.MOCK
        or config.get("mock") is True
        or (tool.type == ToolType.GITHUB and config.get("demo_safe_mock") is True)
    )


def requires_live_approval(tool: Tool, action: str) -> bool:
    settings = get_settings()
    if not (
        settings.require_consequential_approval
        or is_production_like_environment(settings.environment)
    ):
        return False
    if is_mock(tool):
        return False
    reads = LIVE_READ_ACTIONS.get(tool.type)
    return reads is not None and action.lower() not in reads


def ensure_demo_tool(tool: Tool) -> None:
    require_demos_enabled()
    if not is_mock(tool):
        raise AppError(
            "The demo requires a synthetic connector.",
            status_code=409,
            code="demo_safe_connector_required",
        )


def lock_policy_scope(db: Session, tenant_id: str) -> None:
    # Also used by policy writers. NO KEY UPDATE serializes writers without blocking unrelated FK checks.
    db.scalar(select(Tenant.id).where(Tenant.id == tenant_id).with_for_update(key_share=True))


def active_policies(db: Session, tenant_id: str) -> list[Policy]:
    return list(
        db.scalars(
            select(Policy)
            .where(Policy.tenant_id == tenant_id, Policy.enabled.is_(True))
            .execution_options(populate_existing=True)
        )
    )


def policy_fingerprint(policies: list[Policy]) -> str:
    snapshot = [
        [
            policy.id,
            timestamp(policy.updated_at),
            policy.severity.value,
            policy.decision.value,
            policy.conditions,
        ]
        for policy in sorted(policies, key=lambda policy: policy.id)
    ]
    return sha256(canonical_json(snapshot)).hexdigest()


def bind_action(
    approval: ApprovalRequest,
    call: ToolCall,
    agent: Agent,
    tool: Tool,
    *,
    authority: dict,
    policies: list[Policy],
    demo: bool,
    verification: str | None = None,
    business_operation_id: str | None = None,
) -> dict:
    claims = {
        "version": 1,
        "authority": authority,
        "policy_fingerprint": policy_fingerprint(policies),
        "protected_arguments_seal": _protected_arguments_seal(call),
        "expires_at": utcnow().timestamp() + get_settings().approval_validity_seconds,
        "demo": demo,
        "separate_reviewer": requires_live_approval(tool, call.action_name),
    }
    if verification:
        claims["verification"] = verification
    if business_operation_id:
        claims["business_operation_id"] = business_operation_id
    return {**claims, "seal": _action_seal(approval, call, agent, tool, claims)}


def verify_action(
    approval: ApprovalRequest,
    call: ToolCall,
    agent: Agent,
    tool: Tool,
    *,
    verify_payload: bool = True,
) -> dict:
    binding = call.request_payload.get(BINDING_KEY)
    if (
        not isinstance(binding, dict)
        or binding.get("version") != 1
        or not isinstance(binding.get("seal"), str)
    ):
        raise AppError(
            "Submit a new proposal for executable approval.",
            status_code=409,
            code="approval_binding_required",
        )
    claims = {name: value for name, value in binding.items() if name != "seal"}
    try:
        expected = _action_seal(approval, call, agent, tool, claims)
        payload_matches = not verify_payload or hmac.compare_digest(
            claims.get("protected_arguments_seal", ""), _protected_arguments_seal(call)
        )
    except (TypeError, ValueError) as exc:
        raise AppError(
            "Approved action facts are invalid.", status_code=409, code="approval_binding_changed"
        ) from exc
    if not hmac.compare_digest(binding["seal"], expected) or not payload_matches:
        raise AppError(
            "Approved action facts changed. Submit a new proposal.",
            status_code=409,
            code="approval_binding_changed",
        )
    if claims["expires_at"] <= utcnow().timestamp():
        raise AppError("Executable approval has expired.", status_code=409, code="approval_expired")
    return binding


def review_receipt_key() -> bytes:
    return _seal_key(b"review-v1")


def review_receipt(approval: ApprovalRequest, binding: dict, *, key: bytes | None = None) -> str:
    return hmac.new(
        review_receipt_key() if key is None else key,
        canonical_json([
            approval.tenant_id,
            approval.id,
            approval.status.value,
            approval.assigned_to_user_id,
            timestamp(approval.decided_at) if approval.decided_at else None,
            binding["seal"],
        ]),
        sha256,
    ).hexdigest()


def _action_seal(
    approval: ApprovalRequest, call: ToolCall, agent: Agent, tool: Tool, claims: dict
) -> str:
    action = {
        "claims": claims,
        "approval": [
            approval.id,
            approval.tenant_id,
            approval.tool_call_id,
            approval.requested_by_agent_id,
        ],
        "call": [
            call.id,
            call.tenant_id,
            call.agent_id,
            call.user_id,
            call.trace_id,
            call.tool_name,
            call.action_name,
        ],
        "agent": [
            agent.id,
            agent.environment.value,
            agent.allowed_tools,
            agent.allowed_data_classes,
        ],
        "connector": [
            tool.id,
            tool.tenant_id,
            timestamp(tool.updated_at),
            tool.type.value,
            tool.base_url,
            tool.config,
            tool.risk_level.value,
        ],
        "display_arguments": call.request_payload.get("arguments"),
        "policy_facts": call.request_payload.get("data_classifications"),
        "destination": call.request_payload.get("connector_context"),
        "trace_finalize": bool((call.request_payload.get("metadata") or {}).get("trace_finalize")),
    }
    return _seal(b"action-v1", action)


def _protected_arguments_seal(call: ToolCall) -> str:
    return _seal(b"arguments-v1", call.request_payload.get("execution_arguments"))


def business_operation_fingerprint(tool: Tool, action: str, arguments: dict) -> str:
    return _seal(b"business-operation-v1", [tool.tenant_id, tool.id, timestamp(tool.updated_at), action, arguments])


def _seal_key(domain: bytes) -> bytes:
    return hmac.digest(
        get_settings().secret_key.encode(), b"agentgate:execution-authorization:" + domain, "sha256"
    )


def _seal(domain: bytes, material: object) -> str:
    return hmac.new(_seal_key(domain), canonical_json(material), sha256).hexdigest()
