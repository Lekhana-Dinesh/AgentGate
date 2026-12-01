"""Manage synthetic issuer credentials from a trusted operator process."""

import argparse
import sys
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

from app.core.errors import AppError
from app.db.session import SessionLocal
from app.services.upstream_event_service import register, update_credential


def _read_key() -> str:
    key = sys.stdin.read(67)
    if len(key) > 66:
        raise ValueError("Invalid key length.")
    return key.rstrip("\r\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    registration = commands.add_parser("register")
    registration.add_argument("issuer_id", type=UUID)
    registration.add_argument("tenant_id", type=UUID)
    registration.add_argument("namespace")
    registration.add_argument("connector_id", type=UUID)
    registration.add_argument("repository")
    registration.add_argument("issue_number", type=int)
    for action in ("rotate", "revoke"):
        command = commands.add_parser(action)
        command.add_argument("issuer_id", type=UUID)
        command.add_argument("expected_version", type=int)
    args = parser.parse_args()
    try:
        key = None if args.action == "revoke" else _read_key()
        with SessionLocal.begin() as db:
            if args.action == "register":
                register(db, issuer_id=str(args.issuer_id), tenant_id=str(args.tenant_id),
                         namespace=args.namespace, connector_id=str(args.connector_id), repository=args.repository,
                         issue_number=args.issue_number, key=key)
            else:
                update_credential(db, issuer_id=str(args.issuer_id), expected_version=args.expected_version, new_key=key)
    except (AppError, SQLAlchemyError, ValueError):
        raise SystemExit("Issuer administration request was rejected.") from None


if __name__ == "__main__":
    main()
