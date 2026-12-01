from __future__ import annotations

import hmac
import re
from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.enums import ToolType
from app.models import Tenant, Tool
from app.services.execution_authorization import canonical_json, is_mock, requires_live_approval, timestamp
from app.tools.github_adapter import DEFAULT_GITHUB_API_BASE_URL, github_repository_parts

GITHUB_COMMENT = "comment_on_issue_or_pr"
CUTOFF_KEY = "verification_cutoff"
RECEIPT_KEY = "verification_receipt_id"
MARKER = re.compile(r"<!-- agentgate-verification:[0-9a-f]{32} -->")
ProviderID = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]


class ReaderBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool
    reader_id: UUID
    version: Annotated[int, Field(strict=True, ge=1, le=2**31 - 1)]
    connector_id: UUID
    connector_version: float
    installation_id: ProviderID
    repository: Annotated[str, Field(pattern=r"^[a-z0-9-]+/[a-z0-9_][a-z0-9_.-]*$", max_length=141)]
    repository_id: ProviderID
    issue_number: ProviderID
    issue_id: ProviderID
    actor_id: ProviderID
    reader_user_id: ProviderID

    @model_validator(mode="after")
    def distinct_provider_identities(self) -> "ReaderBinding":
        if self.reader_user_id == self.actor_id:
            raise ValueError("Reader and mutation actor identities must be distinct.")
        return self


class VerificationDescriptor(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1]
    reader: ReaderBinding
    marker: Annotated[str, Field(pattern=r"^<!-- agentgate-verification:[0-9a-f]{32} -->$")]
    body_digest: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    evidence_key_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


def evidence_key() -> bytes | None:
    settings = get_settings()
    secret = settings.verification_evidence_key
    key = secret.get_secret_value() if secret else ""
    return parse_evidence_key(key) if key != settings.secret_key else None


def parse_evidence_key(raw: str) -> bytes | None:
    return bytes.fromhex(raw) if re.fullmatch(r"[0-9a-fA-F]{64}", raw) else None


def load_reader(raw: dict | None) -> ReaderBinding | None:
    try:
        reader = ReaderBinding.model_validate(raw)
    except ValidationError:
        return None
    return reader if reader.enabled else None


def provider_id(value: object) -> int | None:
    return value if type(value) is int and 0 < value < 2**63 else None


def configured_for(reader: ReaderBinding, tool: Tool, action: str, arguments: dict) -> bool:
    config = tool.config or {}
    parts = github_repository_parts(arguments)
    number = arguments.get("number")
    return (
        action.lower() == GITHUB_COMMENT
        and tool.type == ToolType.GITHUB
        and tool.enabled
        and not is_mock(tool)
        and requires_live_approval(tool, action)
        and (tool.base_url or DEFAULT_GITHUB_API_BASE_URL).rstrip("/") == DEFAULT_GITHUB_API_BASE_URL
        and str(reader.connector_id) == tool.id
        and reader.connector_version == timestamp(tool.updated_at)
        and str(config.get("auth_mode", "")).lower().strip() == "github_app"
        and str(config.get("installation_id", "")).strip() == str(reader.installation_id)
        and parts is not None
        and "/".join(parts).lower() == reader.repository
        and type(number) in (int, str)
        and str(number).strip() == str(reader.issue_number)
    )


def mark_approved_arguments(
    db: Session, tenant_id: str, tool: Tool, action: str, arguments: dict,
) -> tuple[dict, str | None]:
    key = evidence_key() if get_settings().execution_verification_enabled else None
    if not key:
        return arguments, None
    tenant = db.get(Tenant, tenant_id)
    reader = load_reader(tenant.verification_reader_binding if tenant else None)
    body = arguments.get("body")
    if not reader or not configured_for(reader, tool, action, arguments) or not isinstance(body, str):
        return arguments, None
    body = body.strip()
    marker = f"<!-- agentgate-verification:{uuid4().hex} -->"
    if not body or MARKER.search(body) or len(body) + len(marker) + 2 > 65536:
        return arguments, None
    return {**arguments, "body": f"{body}\n\n{marker}"}, _proposal_mac(key, reader, marker)


def body_digest(key: bytes, body: str) -> str:
    return hmac.new(key, b"github-comment-body-v1\0" + body.encode(), sha256).hexdigest()


def evidence_key_id(key: bytes) -> str:
    return hmac.new(key, b"verification-key-id-v1", sha256).hexdigest()


def _proposal_mac(key: bytes, reader: ReaderBinding, marker: str) -> str:
    return hmac.new(key, b"verification-proposal-v1\0" + canonical_json(
        [reader.model_dump(mode="json"), marker]
    ), sha256).hexdigest()


def _cutoff_mac(key: bytes, descriptor: dict, identity: list) -> str:
    return hmac.new(key, b"verification-cutoff-v1\0" + canonical_json(
        [descriptor, identity]
    ), sha256).hexdigest()


def seal_cutoff(
    db: Session, *, tenant_id: str, tool: Tool, action: str, arguments: dict,
    planned: object, identity: list,
) -> dict | None:
    key = evidence_key()
    if not get_settings().execution_verification_enabled or not key or not isinstance(planned, str):
        return None
    reader_value = db.scalar(select(Tenant.verification_reader_binding).where(Tenant.id == tenant_id))
    reader = load_reader(reader_value)
    body = arguments.get("body")
    if not reader or not configured_for(reader, tool, action, arguments) or not isinstance(body, str):
        return None
    marker = body.rsplit("\n\n", 1)[-1]
    if not MARKER.fullmatch(marker) or not hmac.compare_digest(planned, _proposal_mac(key, reader, marker)):
        return None
    descriptor = VerificationDescriptor(
        version=1, reader=reader, marker=marker, body_digest=body_digest(key, body),
        evidence_key_id=evidence_key_id(key),
    ).model_dump(mode="json")
    return {"descriptor": descriptor, "seal": _cutoff_mac(key, descriptor, identity)}


def verify_cutoff(raw: object, identity: list, *, key: bytes | None = None) -> VerificationDescriptor | None:
    key = evidence_key() if key is None else key
    if not key or not isinstance(raw, dict) or not isinstance(raw.get("seal"), str):
        return None
    try:
        descriptor = VerificationDescriptor.model_validate(raw.get("descriptor"))
    except ValidationError:
        return None
    expected = _cutoff_mac(key, descriptor.model_dump(mode="json"), identity)
    return descriptor if hmac.compare_digest(raw["seal"], expected) else None


def set_reader_binding(db: Session, tenant_id: str, binding: ReaderBinding) -> None:
    """Provision from a trusted deployment path only. The caller owns the transaction."""
    tenant = db.scalar(select(Tenant).where(Tenant.id == tenant_id).with_for_update(key_share=True))
    if not tenant:
        raise ValueError("Unknown tenant.")
    if binding.enabled:
        tool = db.scalar(select(Tool).where(Tool.id == str(binding.connector_id), Tool.tenant_id == tenant_id))
        if not tool or not configured_for(binding, tool, GITHUB_COMMENT, {
            "repository": binding.repository, "number": binding.issue_number,
        }):
            raise ValueError("Reader scope does not match the tenant's GitHub connector.")
    if tenant.verification_reader_binding:
        previous = ReaderBinding.model_validate(tenant.verification_reader_binding)
        if (
            binding.reader_id != previous.reader_id or binding.version < previous.version
            or (binding.version == previous.version and (
                binding.model_dump(exclude={"enabled"}) != previous.model_dump(exclude={"enabled"})
                or (binding.enabled and not previous.enabled)
            ))
        ):
            raise ValueError("Provision a new reader version before changing or re-enabling it.")
    tenant.verification_reader_binding = binding.model_dump(mode="json")
