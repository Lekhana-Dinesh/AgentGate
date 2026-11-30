from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger, CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Index,
    JSON, String, UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.base import TimestampMixin, UUIDPrimaryKeyMixin


class OperationVerification(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "operation_verifications"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "tool_call_id"], ["tool_calls.tenant_id", "tool_calls.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "approval_id"], ["approval_requests.tenant_id", "approval_requests.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "execution_job_id"], ["jobs.tenant_id", "jobs.id"], ondelete="CASCADE",
        ),
        UniqueConstraint("tenant_id", "id", name="uq_verification_tenant_id"),
        UniqueConstraint("tenant_id", "execution_job_id", name="uq_verification_execution"),
        UniqueConstraint("tenant_id", "tool_call_id", name="uq_verification_call"),
        CheckConstraint("generation BETWEEN 0 AND 3", name="ck_verification_budget"),
        CheckConstraint(
            "state IN ('pending', 'observed_success', 'observed_mismatch', "
            "'duplicate_observations', 'inconclusive', 'cancelled')",
            name="ck_verification_state",
        ),
        CheckConstraint(
            "(lease_id IS NULL AND lease_started_at IS NULL AND lease_expires_at IS NULL) OR "
            "(state = 'pending' AND lease_id IS NOT NULL AND lease_started_at IS NOT NULL "
            "AND lease_expires_at IS NOT NULL)",
            name="ck_verification_lease",
        ),
        Index("ix_verification_due", "state", "next_attempt_at"),
    )

    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    tool_call_id: Mapped[str] = mapped_column(String(36))
    approval_id: Mapped[str] = mapped_column(String(36))
    execution_job_id: Mapped[str] = mapped_column(String(36))
    requested_by: Mapped[str] = mapped_column(String(36))
    execution_outcome: Mapped[str] = mapped_column(String(24))
    descriptor: Mapped[dict] = mapped_column(JSON)
    receipt_id: Mapped[int | None] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(String(24), default="pending")
    reason: Mapped[str | None] = mapped_column(String(48))
    generation: Mapped[int] = mapped_column(default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deadline: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    lease_id: Mapped[str | None] = mapped_column(String(36))
    lease_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class VerificationObservation(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "verification_observations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "verification_id"],
            ["operation_verifications.tenant_id", "operation_verifications.id"],
            ondelete="CASCADE",
        ),
        UniqueConstraint("tenant_id", "verification_id", "attempt", name="uq_verification_attempt"),
        CheckConstraint("attempt BETWEEN 1 AND 3", name="ck_observation_attempt"),
    )

    tenant_id: Mapped[str] = mapped_column(String(36))
    verification_id: Mapped[str] = mapped_column(String(36))
    attempt: Mapped[int]
    claim_id: Mapped[str] = mapped_column(String(36))
    reader_id: Mapped[str] = mapped_column(String(36))
    reader_version: Mapped[int]
    matcher_version: Mapped[int]
    result: Mapped[str] = mapped_column(String(24))
    reason: Mapped[str] = mapped_column(String(48))
    comment_ids: Mapped[list[int]] = mapped_column(JSON)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    fresh_until: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    audit_event_id: Mapped[str] = mapped_column(ForeignKey("audit_events.id"))
