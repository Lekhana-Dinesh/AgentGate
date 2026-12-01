"""Dedicated read-only provider worker. Run with a restricted PostgreSQL role."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import signal
import ssl
import time
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from app.core.logging import configure_logging, get_logger
from app.services.execution_verification_service import ExecutionVerificationService
from app.services.github_comment_verifier import GitHubCommentVerifier, Observation, Reason, Result
from app.services.verification_binding import ReaderBinding, load_reader, parse_evidence_key
from app.verification_health import READY_FILE

logger = get_logger(__name__)


def read_secret_file(path: Path, maximum: int = 4096) -> str:
    if path.is_symlink() or not path.is_file():
        return ""
    try:
        with path.open("rb") as stream:
            value = stream.read(maximum + 1)
        return value.decode("ascii").strip() if len(value) <= maximum else ""
    except (OSError, UnicodeError):
        return ""


def secret(name: str) -> str:
    value, file = os.environ.get(name, ""), os.environ.get(f"{name}_FILE", "")
    if file:
        return read_secret_file(Path(file)) if not value else ""
    return value


def reader_token(binding: ReaderBinding) -> str | None:
    name = f"AGENTGATE_VERIFIER_READER_{binding.reader_id.hex.upper()}_V{binding.version}"
    directory = os.environ.get("AGENTGATE_VERIFIER_READER_DIR", "")
    token = read_secret_file(Path(directory) / name, 514) if directory else os.environ.get(name, "")
    return token if re.fullmatch(r"[A-Za-z0-9_\-.]{12,512}", token) else None


def worker_evidence_key() -> bytes | None:
    enabled = os.environ.get("AGENTGATE_EXECUTION_VERIFICATION_ENABLED", "").lower()
    if enabled in {"1", "true", "on", "yes"}:
        return parse_evidence_key(secret("AGENTGATE_VERIFICATION_EVIDENCE_KEY"))
    return None


def run_once(
    sessions: sessionmaker, observer: GitHubCommentVerifier, *,
    tenant_id: str | None = None, key: bytes | None = None,
) -> bool:
    key = key or worker_evidence_key()
    if key is None:
        return False
    service = ExecutionVerificationService()
    claim = service.claim(sessions, tenant_id=tenant_id)
    if not claim:
        return False
    token = reader_token(claim.descriptor.reader)
    started = time.monotonic()
    result = (
        asyncio.run(observer.observe(claim.descriptor, claim.receipt_id, token=token, key=key))
        if token else Observation(Result.INCONCLUSIVE, Reason.CREDENTIAL)
    )
    accepted = service.complete(sessions, claim, result)
    logger.info(
        "verification_attempt outcome=%s reason=%s elapsed_ms=%d",
        result.result.value if accepted else "discarded",
        result.reason.value if accepted else "stale_claim",
        (time.monotonic() - started) * 1000,
        extra={"event_type": "verification_attempt"},
    )
    return True


def verify_database_role(connection) -> None:
    excessive = connection.scalar(text("""
        SELECT has_any_column_privilege('jobs', 'SELECT, UPDATE')
            OR has_table_privilege('jobs', 'INSERT, DELETE, TRUNCATE')
            OR has_any_column_privilege('tools', 'SELECT, UPDATE')
            OR has_table_privilege('tools', 'INSERT, DELETE, TRUNCATE')
            OR has_column_privilege('tool_calls', 'request_payload', 'SELECT')
            OR has_column_privilege('tool_calls', 'response_payload', 'SELECT')
            OR has_any_column_privilege('tool_calls', 'UPDATE')
            OR has_table_privilege('tool_calls', 'INSERT, DELETE, TRUNCATE')
            OR has_column_privilege('tenants', 'verification_reader_binding', 'UPDATE')
            OR has_column_privilege('operation_verifications', 'descriptor', 'UPDATE')
            OR has_table_privilege('operation_verifications', 'INSERT, DELETE, TRUNCATE')
            OR has_any_column_privilege('verification_observations', 'SELECT, UPDATE')
            OR has_table_privilege('verification_observations', 'DELETE, TRUNCATE')
            OR has_any_column_privilege('audit_events', 'UPDATE')
            OR has_table_privilege('audit_events', 'DELETE, TRUNCATE')
    """))
    if excessive:
        raise ValueError("The verifier role has mutation, credential, or evidence rewrite access.")
    sufficient = connection.scalar(text("""
        SELECT has_table_privilege('operation_verifications', 'SELECT')
           AND has_column_privilege('operation_verifications', 'lease_id', 'UPDATE')
           AND has_column_privilege('tenants', 'updated_at', 'UPDATE')
           AND has_table_privilege('verification_observations', 'INSERT')
           AND has_table_privilege('audit_events', 'INSERT')
    """))
    if not sufficient:
        raise ValueError("The verifier role lacks the required publication grants.")


def verify_tenant_scope(connection, tenant_id: str) -> ReaderBinding | None:
    rls = connection.scalar(text("""
        SELECT row_security_active('tenants') AND row_security_active('tool_calls')
           AND row_security_active('operation_verifications')
           AND row_security_active('verification_observations')
           AND row_security_active('audit_events')
    """))
    rows = connection.execute(text(
        "SELECT id, verification_reader_binding FROM tenants LIMIT 2"
    )).all()
    if not rls or len(rows) != 1 or rows[0].id != tenant_id:
        raise ValueError("The verifier role is not scoped to the configured tenant.")
    return load_reader(rows[0].verification_reader_binding)


def require_proxy(raw: str) -> str:
    parsed = urlsplit(raw)
    if (
        parsed.scheme != "http" or not parsed.hostname or not parsed.port
        or parsed.netloc != f"{parsed.hostname}:{parsed.port}"
        or parsed.path or parsed.query or parsed.fragment
        or not re.fullmatch(r"[A-Za-z0-9.-]+", parsed.hostname)
    ):
        raise ValueError("Set a dedicated HTTP CONNECT proxy endpoint.")
    return raw


def main() -> None:
    configure_logging()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    READY_FILE.unlink(missing_ok=True)
    key = worker_evidence_key()
    if not key:
        raise SystemExit("Execution verification is disabled or its evidence key is unavailable.")
    database_url = secret("AGENTGATE_VERIFIER_DATABASE_URL")
    if not database_url.startswith("postgresql+psycopg://"):
        raise SystemExit("Set a dedicated verifier PostgreSQL connection.")
    engine = None
    try:
        tenant_id = str(UUID(os.environ.get("AGENTGATE_VERIFIER_TENANT_ID", "")))
        proxy = require_proxy(os.environ.get("AGENTGATE_VERIFIER_PROXY_URL", ""))
        ca = os.environ.get("AGENTGATE_VERIFIER_CA_FILE", "")
        tls = ssl.create_default_context(cafile=ca) if ca else None
        engine = create_engine(
            database_url, isolation_level="READ COMMITTED", pool_pre_ping=True, hide_parameters=True,
            connect_args={"connect_timeout": 5, "options": "-c lock_timeout=5000 -c statement_timeout=8000"},
            pool_size=1, max_overflow=0, pool_timeout=5,
        )
        with engine.connect() as connection:
            verify_database_role(connection)
            binding = verify_tenant_scope(connection, tenant_id)
            if binding is None or reader_token(binding) is None:
                raise ValueError("The active reader credential is unavailable.")
    except (SQLAlchemyError, ValueError, OSError, ImportError):
        if engine is not None:
            engine.dispose()
        raise SystemExit("The verifier could not validate its deployment configuration.") from None
    sessions = sessionmaker(bind=engine, autoflush=False)
    observer = GitHubCommentVerifier(proxy=proxy, tls=tls)
    stopping = Event()

    def drain(*_) -> None:
        stopping.set()
        READY_FILE.unlink(missing_ok=True)

    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, drain)
    try:
        while not stopping.is_set():
            try:
                with engine.connect() as connection:
                    binding = verify_tenant_scope(connection, tenant_id)
                if binding is None:
                    READY_FILE.unlink(missing_ok=True)
                    # Reconcile due revoked claims without a provider request.
                    run_once(sessions, observer, tenant_id=tenant_id, key=key)
                    stopping.wait(1)
                    continue
                if reader_token(binding) is None:
                    READY_FILE.unlink(missing_ok=True)
                    stopping.wait(1)
                    continue
                processed = run_once(sessions, observer, tenant_id=tenant_id, key=key)
                if not stopping.is_set():
                    READY_FILE.write_text(str(time.monotonic()), encoding="ascii")
            except (SQLAlchemyError, ValueError):
                READY_FILE.unlink(missing_ok=True)
                logger.warning("verification_database_error", extra={"event_type": "verification_database_error"})
                processed = False
            if not processed:
                stopping.wait(1)
    finally:
        READY_FILE.unlink(missing_ok=True)
        engine.dispose()


if __name__ == "__main__":
    main()
