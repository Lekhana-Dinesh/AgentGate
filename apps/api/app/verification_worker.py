"""Dedicated read-only provider worker. Run with a restricted PostgreSQL role."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time

from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from app.core.logging import configure_logging, get_logger
from app.services.execution_verification_service import ExecutionVerificationService
from app.services.github_comment_verifier import GitHubCommentVerifier, Observation, Reason, Result
from app.services.verification_binding import ReaderBinding, parse_evidence_key

logger = get_logger(__name__)


def reader_token(binding: ReaderBinding) -> str | None:
    token = os.environ.get(f"AGENTGATE_VERIFIER_READER_{binding.reader_id.hex.upper()}_V{binding.version}", "")
    return token if re.fullmatch(r"[A-Za-z0-9_\-.]{12,512}", token) else None


def worker_evidence_key() -> bytes | None:
    enabled = os.environ.get("AGENTGATE_EXECUTION_VERIFICATION_ENABLED", "").lower()
    if enabled in {"1", "true", "on", "yes"}:
        return parse_evidence_key(os.environ.get("AGENTGATE_VERIFICATION_EVIDENCE_KEY", ""))
    return None


def run_once(sessions: sessionmaker, observer: GitHubCommentVerifier) -> bool:
    key = worker_evidence_key()
    if key is None:
        return False
    service = ExecutionVerificationService()
    claim = service.claim(sessions)
    if not claim:
        return False
    token = reader_token(claim.descriptor.reader)
    result = (
        asyncio.run(observer.observe(claim.descriptor, claim.receipt_id, token=token, key=key))
        if token else Observation(Result.INCONCLUSIVE, Reason.CREDENTIAL)
    )
    accepted = service.complete(sessions, claim, result)
    logger.info(
        "verification_attempt outcome=%s reason=%s",
        result.result.value if accepted else "discarded",
        result.reason.value if accepted else "stale_claim",
        extra={"event_type": "verification_attempt"},
    )
    return True


def verify_database_role(connection) -> None:
    excessive = connection.scalar(text("""
        SELECT has_any_column_privilege('jobs', 'SELECT, UPDATE')
            OR has_table_privilege('jobs', 'INSERT, DELETE, TRUNCATE')
            OR has_any_column_privilege('tools', 'SELECT, UPDATE')
            OR has_column_privilege('tool_calls', 'request_payload', 'SELECT')
            OR has_column_privilege('tenants', 'verification_reader_binding', 'UPDATE')
            OR has_column_privilege('operation_verifications', 'descriptor', 'UPDATE')
            OR has_any_column_privilege('verification_observations', 'UPDATE')
            OR has_table_privilege('verification_observations', 'DELETE, TRUNCATE')
    """))
    if excessive:
        raise ValueError("The verifier role has mutation, credential, or evidence rewrite access.")


def main() -> None:
    configure_logging()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    database_url = os.environ.get("AGENTGATE_VERIFIER_DATABASE_URL", "")
    if not worker_evidence_key():
        raise SystemExit("Execution verification is disabled or its evidence key is unavailable.")
    if not database_url.startswith("postgresql+psycopg://"):
        raise SystemExit("Set a dedicated verifier PostgreSQL connection.")
    try:
        engine = create_engine(
            database_url, isolation_level="READ COMMITTED", pool_pre_ping=True, hide_parameters=True,
            connect_args={"connect_timeout": 5, "options": "-c lock_timeout=5000 -c statement_timeout=8000"},
        )
        with engine.connect() as connection:
            verify_database_role(connection)
    except (SQLAlchemyError, ValueError):
        raise SystemExit("The verifier database configuration is invalid.") from None
    sessions = sessionmaker(bind=engine, autoflush=False)
    observer = GitHubCommentVerifier()
    try:
        while True:
            try:
                processed = run_once(sessions, observer)
            except SQLAlchemyError:
                logger.warning("verification_database_error", extra={"event_type": "verification_database_error"})
                processed = False
            if not processed:
                time.sleep(1)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
