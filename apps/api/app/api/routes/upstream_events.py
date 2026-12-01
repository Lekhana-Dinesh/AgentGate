from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.db.session import get_db
from app.services.rate_limit_service import get_rate_limit_settings, get_rate_limiter
from app.services.upstream_event_service import admit, parse_credentials

router = APIRouter()
MAX_EVENT_BYTES = 32768


class EnrollmentReceipt(BaseModel):
    operation_id: str
    consumed: bool


async def _read_event(request: Request) -> tuple[tuple[str, int, str], bytes]:
    credentials = parse_credentials(request.headers.getlist("authorization"))
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise AppError("Upstream events require JSON.", status_code=415, code="upstream_event_media_type")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_EVENT_BYTES:
            raise AppError("Upstream event is too large.", status_code=413, code="upstream_event_too_large")
        body.extend(chunk)
    return credentials, bytes(body)


@router.post("/upstream-events", response_model=EnrollmentReceipt)
def ingest(request: Request, response: Response, delivery=Depends(_read_event), db: Session = Depends(get_db)) -> dict:
    get_rate_limiter().enforce(
        scope="upstream_events", key_parts=[request.client.host if request.client else None],
        settings=get_rate_limit_settings("gateway"),
    )
    receipt = admit(db, *delivery)
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return receipt
