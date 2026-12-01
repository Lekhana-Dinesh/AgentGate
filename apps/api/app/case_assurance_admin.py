"""Trusted synthetic-only reader provisioning and one-shot assessment."""

import argparse
import json
import sys
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

from app.core.errors import AppError
from app.db.session import SessionLocal
from app.services.case_assurance_service import CaseAssuranceService, set_case_reader
from app.services.case_event_observer import CaseEventObserver


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("reader-set", "reader-revoke"):
        command = commands.add_parser(name)
        command.add_argument("tenant_id", type=UUID)
        command.add_argument("issuer_id", type=UUID)
        command.add_argument("reader_id", type=UUID)
        command.add_argument("expected_version", type=int)
    evaluate = commands.add_parser("evaluate")
    evaluate.add_argument("tenant_id", type=UUID)
    evaluate.add_argument("call_id", type=UUID)
    args = parser.parse_args()

    key = None if args.command == "reader-revoke" else sys.stdin.readline(67).rstrip("\r\n")
    try:
        if args.command == "evaluate":
            outcome = CaseAssuranceService().evaluate(
                SessionLocal, tenant_id=str(args.tenant_id), call_id=str(args.call_id),
                key=key, observer=CaseEventObserver(),
            )
            print(json.dumps(outcome, default=lambda value: value.isoformat()))
        else:
            with SessionLocal.begin() as db:
                set_case_reader(
                    db, tenant_id=str(args.tenant_id), issuer_id=str(args.issuer_id), reader_id=str(args.reader_id),
                    expected_version=args.expected_version, key=key,
                )
    except AppError as exc:
        print(exc.code, file=sys.stderr)
        return 1
    except (ValueError, SQLAlchemyError):
        print("Case assurance operation could not be completed.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
