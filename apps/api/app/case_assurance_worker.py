"""One bounded assessment invocation for a dedicated synthetic evaluator login."""

import argparse
import json
import os
import ssl
from pathlib import Path
from uuid import UUID

from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from app.core.errors import AppError
from app.services.case_assurance_service import CaseAssuranceService, EvidenceKeys
from app.services.case_event_observer import CaseEventObserver
from app.services.upstream_event_service import KEY, MAX_INTEGER
from app.services.verification_binding import parse_evidence_key
from app.verification_worker import read_secret_file

SECRETS = Path("/run/case-evaluator")


def verify_evaluator_role(connection, tenant_id: UUID) -> str:
    role = f"case_evaluator_{tenant_id.hex}"
    allowed = connection.scalar(text("""
        SELECT current_user::text = :role AND session_user::text = :role
          AND NOT EXISTS (
            SELECT FROM pg_roles WHERE rolname = current_user
            AND (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolreplication)
          )
          AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member = to_regrole(:role))
          AND NOT has_schema_privilege(current_schema(), 'CREATE')
          AND row_security_active('case_assessments') AND row_security_active('audit_events')
          AND NOT EXISTS (
            SELECT FROM unnest(ARRAY['tenants','tool_calls','tools','jobs','business_operations','upstream_issuers',
                'approval_requests','operation_verifications','verification_observations','users','agent_api_keys']) AS t
            WHERE has_any_column_privilege(t, 'SELECT,INSERT,UPDATE,REFERENCES')
                OR has_table_privilege(t, 'DELETE,TRUNCATE,TRIGGER')
          )
          AND NOT has_table_privilege('case_assessments', 'DELETE,TRUNCATE,TRIGGER')
          AND NOT has_column_privilege('case_assessments','deadline','UPDATE')
          AND NOT has_column_privilege('case_assessments','tenant_id','UPDATE')
          AND NOT has_any_column_privilege('audit_events', 'UPDATE')
          AND NOT has_table_privilege('audit_events', 'DELETE,TRUNCATE,TRIGGER')
    """), {"role": role})
    if not allowed or connection.scalar(text("SELECT case_evaluator_source(:tenant, NULL)"), {
        "tenant": str(tenant_id),
    }) != {"tenant_id": str(tenant_id)}:
        raise ValueError("Dedicated evaluator database scope required.")
    return role


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("call_id", type=UUID)
    parser.add_argument("reader_id", type=UUID)
    parser.add_argument("reader_version", type=int)
    args = parser.parse_args()
    engine = None
    try:
        if not get_settings().synthetic_case_assurance_enabled:
            raise ValueError("Synthetic assessment is disabled.")
        tenant = UUID(os.environ.get("AGENTGATE_CASE_EVALUATOR_TENANT_ID", ""))
        database = read_secret_file(SECRETS / "database-url")
        keys = [parse_evidence_key(read_secret_file(SECRETS / name))
                for name in ("evidence-key", "review-key", "event-key")]
        if not database.startswith("postgresql+psycopg://") or not all(keys) or len(set(keys)) != 3:
            raise ValueError("Missing evaluator database or evidence key.")
        if not 1 <= args.reader_version <= MAX_INTEGER:
            raise ValueError("Invalid reader version.")
        key = read_secret_file(SECRETS / "readers" / f"{args.reader_id.hex}_v{args.reader_version}", maximum=67)
        if not KEY.fullmatch(key):
            raise ValueError("Missing versioned case reader key.")
        tls = ssl.create_default_context(cafile=SECRETS / "case-ca.pem")
        engine = create_engine(database, hide_parameters=True, pool_pre_ping=True,
                               isolation_level="READ COMMITTED", connect_args={
                                   "connect_timeout": 5, "options": "-c lock_timeout=5000 -c statement_timeout=8000",
                               })
        with engine.begin() as connection:
            verify_evaluator_role(connection, tenant)
        result = CaseAssuranceService(keys=EvidenceKeys(*keys)).evaluate(
            sessionmaker(bind=engine, autoflush=False, info={"case_evaluator": True}),
            tenant_id=str(tenant), call_id=str(args.call_id),
            key=key, observer=CaseEventObserver(tls=tls), reader=(str(args.reader_id), args.reader_version),
        )
        print(json.dumps({name: result[name] for name in ("state", "reason", "current_state", "attempts")}))
    except AppError as exc:
        print(exc.code)
        return 1
    except (ValueError, OSError, SQLAlchemyError):
        print("Evaluator configuration or database operation failed.")
        return 1
    finally:
        if engine is not None:
            engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
