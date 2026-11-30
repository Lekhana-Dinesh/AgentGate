from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.services.github_comment_verifier import Reason, Result


class StartVerification(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ObservationResponse(BaseModel):
    id: str
    attempt: int
    result: Result
    reason: Reason
    comment_ids: list[int]
    read_started_at: datetime
    recorded_at: datetime
    fresh_until: datetime
    stale: bool
    audit_event_id: str


class VerificationResponse(BaseModel):
    id: str
    tool_call_id: str
    execution_job_id: str
    execution_outcome: Literal["unknown", "confirmed_success"]
    verification_state: Literal[
        "pending", "observed_success", "observed_mismatch", "duplicate_observations",
        "inconclusive", "cancelled",
    ]
    reason: str | None
    attempts: int
    deadline: datetime
    observation: ObservationResponse | None
