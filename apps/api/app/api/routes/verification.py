from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.api.deps import require_roles
from app.core.enums import UserRole
from app.db.session import get_db
from app.models import User
from app.schemas.verification import StartVerification, VerificationResponse
from app.services.case_assurance_service import CaseAssuranceService
from app.services.execution_verification_service import ExecutionVerificationService
from app.services.rate_limit_service import get_rate_limit_settings, get_rate_limiter

router = APIRouter()
reviewer = require_roles(UserRole.OWNER, UserRole.ADMIN, UserRole.SECURITY_REVIEWER)


def _limit(request: Request, user: User, scope: str) -> None:
    get_rate_limiter().enforce(
        scope=scope,
        key_parts=[request.client.host if request.client else None, user.tenant_id, user.id],
        settings=get_rate_limit_settings(scope),
    )


@router.post("/{tool_call_id}/verification", response_model=VerificationResponse)
def start(
    tool_call_id: str,
    request: Request,
    payload: StartVerification | None = None,
    user: User = Depends(reviewer),
    db: Session = Depends(get_db),
) -> dict:
    _limit(request, user, "verification_start")
    result = ExecutionVerificationService().start(
        db, tenant_id=user.tenant_id, call_id=tool_call_id, requester_id=user.id,
    )
    db.commit()
    return result


@router.get("/{tool_call_id}/verification", response_model=VerificationResponse)
def read(
    tool_call_id: str,
    request: Request,
    user: User = Depends(reviewer),
    db: Session = Depends(get_db),
) -> dict:
    _limit(request, user, "verification_read")
    return ExecutionVerificationService().read(db, tenant_id=user.tenant_id, call_id=tool_call_id)


@router.get("/{tool_call_id}/case-assessment")
def read_case_assessment(
    tool_call_id: str,
    request: Request,
    user: User = Depends(reviewer),
    db: Session = Depends(get_db),
) -> dict:
    _limit(request, user, "verification_read")
    return CaseAssuranceService().read(db, tenant_id=user.tenant_id, call_id=tool_call_id)
