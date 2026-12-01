"""Enroll an exact synthetic operation from trusted provisioning tooling."""

import argparse
import sys
from uuid import UUID

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.core.errors import AppError
from app.db.session import SessionLocal
from app.services.business_operation_service import enroll


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    repository: str
    number: int
    body: str


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("tenant_id", "connector_id", "operation_id"):
        parser.add_argument(name, type=UUID)
    args = parser.parse_args()
    try:
        payload = sys.stdin.read(131073)
        if len(payload) > 131072:
            raise ValueError
        arguments = Arguments.model_validate_json(payload)
        with SessionLocal.begin() as db:
            enroll(db, tenant_id=str(args.tenant_id), connector_id=str(args.connector_id),
                   operation_id=str(args.operation_id), arguments=arguments.model_dump())
    except (AppError, SQLAlchemyError, ValidationError, ValueError):
        raise SystemExit("Business operation enrollment was rejected.") from None


if __name__ == "__main__":
    main()
