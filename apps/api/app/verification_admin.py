"""Provision a prevalidated reader registration from trusted deployment tooling."""
from __future__ import annotations

import argparse
import sys
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.db.session import SessionLocal
from app.services.verification_binding import ReaderBinding, set_reader_binding


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tenant_id", type=UUID)
    args = parser.parse_args()
    try:
        binding = ReaderBinding.model_validate_json(sys.stdin.read(8193))
        with SessionLocal.begin() as db:
            set_reader_binding(db, str(args.tenant_id), binding)
    except (ValidationError, SQLAlchemyError, ValueError):
        raise SystemExit("Reader registration was rejected.") from None


if __name__ == "__main__":
    main()
