from __future__ import annotations

import hmac
import re
from hashlib import sha256
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.enums import AuditActorType, ToolType
from app.core.errors import AppError
from app.models import BusinessOperation, Tool, UpstreamIssuer
from app.services.audit_service import AuditService
from app.services.business_operation_service import ACTION, enroll
from app.services.execution_authorization import canonical_json, lock_policy_scope, requires_live_approval

MAX_INTEGER = 2**31 - 1
KEY = re.compile(r"[0-9a-f]{64}")
NAMESPACE = re.compile(r"[a-z][a-z0-9_-]{0,63}")
REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_][A-Za-z0-9._-]{0,99}")
CREDENTIALS = re.compile(
    r"(?i:Bearer) agup1\.([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.([1-9][0-9]{0,9})\.([0-9a-f]{64})"
)


class CaseNoteReady(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["case.note_ready.v1"]
    event_id: UUID
    note: str = Field(min_length=1, max_length=4096)


def _require_enabled() -> None:
    if not get_settings().synthetic_business_operations_enabled:
        raise AppError("Upstream event admission is unavailable.", status_code=404, code="upstream_event_unavailable")


def _require_postgres(db: Session) -> None:
    if db.get_bind().dialect.name != "postgresql" or db.connection().get_isolation_level() != "READ COMMITTED":
        raise AppError("Upstream event admission is unavailable.", status_code=409, code="upstream_event_unavailable")


def _auth_error() -> AppError:
    return AppError("Invalid upstream issuer credentials.", status_code=401, code="upstream_issuer_unauthorized")


def parse_credentials(authorization: list[str]) -> tuple[str, int, str]:
    _require_enabled()
    match = CREDENTIALS.fullmatch(authorization[0]) if len(authorization) == 1 else None
    if match is not None:
        issuer_id, version, key = match.groups()
        if int(version) <= MAX_INTEGER:
            return issuer_id, int(version), sha256(bytes.fromhex(key)).hexdigest()
    raise _auth_error()


def _matches(issuer: UpstreamIssuer | None, version: int, digest: str) -> bool:
    return bool(issuer and issuer.credential_digest and issuer.credential_version == version
                and hmac.compare_digest(issuer.credential_digest, digest))


def _lock_issuer(db: Session, issuer_id: str) -> UpstreamIssuer | None:
    return db.scalar(select(UpstreamIssuer).where(UpstreamIssuer.id == issuer_id)
                     .with_for_update().execution_options(populate_existing=True))


def admit(db: Session, credentials: tuple[str, int, str], raw_event: bytes) -> dict:
    _require_enabled()
    _require_postgres(db)
    issuer_id, version, digest = credentials
    # Bad credentials never acquire an issuer lock. Check again after taking the lock
    # so a rotation or revocation that commits first fences the old credential.
    issuer = db.get(UpstreamIssuer, issuer_id)
    if not _matches(issuer, version, digest):
        raise _auth_error()
    lock_policy_scope(db, issuer.tenant_id)
    issuer = _lock_issuer(db, issuer_id)
    if issuer is None or not _matches(issuer, version, digest):
        raise _auth_error()
    try:
        event = CaseNoteReady.model_validate_json(raw_event)
        if not event.note.strip():
            raise ValueError
    except (ValidationError, ValueError):
        raise AppError("Invalid upstream event.", status_code=422, code="upstream_event_invalid") from None

    event_id = str(event.event_id)
    fingerprint = event_fingerprint(issuer.tenant_id, issuer.id, issuer.namespace, event)
    existing = db.scalar(select(BusinessOperation).where(
        BusinessOperation.tenant_id == issuer.tenant_id,
        BusinessOperation.upstream_issuer_id == issuer.id,
        BusinessOperation.upstream_event_id == event_id,
    ))
    if existing is not None:
        if not hmac.compare_digest(existing.upstream_event_fingerprint, fingerprint):
            raise AppError("Upstream event payload conflicts.", status_code=409, code="upstream_event_conflict")
        return {"operation_id": existing.id, "consumed": existing.admitted_call_id is not None}

    tool = _registered_tool(db, issuer.tenant_id, issuer.connector_id, issuer.repository)
    if tool.updated_at != issuer.connector_revision:
        raise _registration_unavailable()
    operation_id = str(uuid4())
    if not enroll(db, tenant_id=issuer.tenant_id, connector_id=issuer.connector_id, operation_id=operation_id,
                  arguments={"repository": issuer.repository, "number": issuer.issue_number, "body": event.note}):
        raise AppError("Operation enrollment conflicts.", status_code=409, code="business_operation_conflict")
    operation = db.get(BusinessOperation, (issuer.tenant_id, issuer.connector_id, operation_id))
    operation.upstream_issuer_id = issuer.id
    operation.upstream_event_id = event_id
    operation.upstream_event_fingerprint = fingerprint
    _audit(db, issuer, "event_enrolled", resource_id=operation_id)
    return {"operation_id": operation_id, "consumed": False}


def event_fingerprint_key() -> bytes:
    return hmac.digest(get_settings().secret_key.encode(), b"agentgate:upstream-event-v1", "sha256")


def event_fingerprint(tenant_id: str, issuer_id: str, namespace: str, event: CaseNoteReady, *, key: bytes | None = None) -> str:
    key = event_fingerprint_key() if key is None else key
    return hmac.digest(key, canonical_json([
        tenant_id, issuer_id, namespace, event.type, str(event.event_id), event.note,
    ]), "sha256").hex()


def _registration_unavailable() -> AppError:
    return AppError("The issuer destination is unavailable.", status_code=409, code="upstream_destination_unavailable")


def _registered_tool(db: Session, tenant_id: str, connector_id: str, repository: str) -> Tool:
    tool = db.scalar(select(Tool).where(Tool.tenant_id == tenant_id, Tool.id == connector_id).with_for_update(read=True))
    if (tool is None or not tool.enabled or tool.type != ToolType.GITHUB or not requires_live_approval(tool, ACTION)
            or repository.lower() not in {item.strip().lower() for item in ((tool.config or {}).get("repository_allowlist") or [])
                                          if isinstance(item, str)}):
        raise _registration_unavailable()
    return tool


def _credential_digest(key: str) -> str:
    if not KEY.fullmatch(key):
        raise ValueError("Invalid issuer key format.")
    return sha256(bytes.fromhex(key)).hexdigest()


def register(db: Session, *, issuer_id: str, tenant_id: str, namespace: str, connector_id: str,
             repository: str, issue_number: int, key: str) -> None:
    _require_enabled()
    _require_postgres(db)
    if not NAMESPACE.fullmatch(namespace) or not REPOSITORY.fullmatch(repository) or not 1 <= issue_number <= MAX_INTEGER:
        raise ValueError("Invalid issuer scope.")
    digest = _credential_digest(key)
    lock_policy_scope(db, tenant_id)
    tool = _registered_tool(db, tenant_id, connector_id, repository)
    issuer = UpstreamIssuer(id=issuer_id, tenant_id=tenant_id, namespace=namespace, connector_id=connector_id,
                            connector_revision=tool.updated_at, repository=repository, issue_number=issue_number,
                            credential_version=1, credential_digest=digest)
    db.add(issuer)
    _audit(db, issuer, "registered")


def update_credential(db: Session, *, issuer_id: str, expected_version: int, new_key: str | None) -> None:
    _require_enabled()
    _require_postgres(db)
    issuer = db.get(UpstreamIssuer, issuer_id)
    if issuer is not None:
        lock_policy_scope(db, issuer.tenant_id)
        issuer = _lock_issuer(db, issuer_id)
    if issuer is None or issuer.credential_version != expected_version:
        raise AppError("Issuer credential version changed.", status_code=409, code="upstream_credential_conflict")
    if new_key is None:
        if issuer.credential_digest is not None:
            issuer.credential_digest = None
            _audit(db, issuer, "revoked")
        return
    digest = _credential_digest(new_key)
    if expected_version == MAX_INTEGER or digest in (issuer.credential_digest, issuer.case_reader_digest):
        raise ValueError("Issuer rotation requires a fresh key and version.")
    issuer.credential_version += 1
    issuer.credential_digest = digest
    _audit(db, issuer, "rotated")


def _audit(db: Session, issuer: UpstreamIssuer, action: str, *, resource_id: str | None = None) -> None:
    AuditService().create_event(
        db, tenant_id=issuer.tenant_id, actor_type=AuditActorType.SYSTEM, actor_id=None,
        event_type=f"upstream_issuer.{action}", resource_type="business_operation" if resource_id else "upstream_issuer",
        resource_id=resource_id or issuer.id, metadata={"issuer_id": issuer.id, "credential_version": issuer.credential_version},
    )
