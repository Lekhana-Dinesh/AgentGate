from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKeyConstraint, JSON, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.base import UUIDPrimaryKeyMixin


class CaseAssessment(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "case_assessments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "connector_id", "operation_id"],
            ["business_operations.tenant_id", "business_operations.connector_id", "business_operations.id"],
            ondelete="CASCADE", name="fk_case_assessment_operation",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "verification_id"], ["operation_verifications.tenant_id", "operation_verifications.id"],
            ondelete="CASCADE", name="fk_case_assessment_verification",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "verification_id", "downstream_attempt"],
            ["verification_observations.tenant_id", "verification_observations.verification_id",
             "verification_observations.attempt"],
            ondelete="CASCADE", name="fk_case_assessment_observation",
        ),
        UniqueConstraint("tenant_id", "connector_id", "operation_id", name="uq_case_assessment_operation"),
        UniqueConstraint("tenant_id", "verification_id", name="uq_case_assessment_verification"),
        CheckConstraint("attempts BETWEEN 0 AND 3", name="ck_case_assessment_budget"),
        CheckConstraint("predicate_version = 1", name="ck_case_assessment_predicate"),
        CheckConstraint(
            "state IN ('pending', 'observed_consistent', 'observed_inconsistent', 'inconclusive')",
            name="ck_case_assessment_state",
        ),
        CheckConstraint(
            "(lease_id IS NULL AND lease_started_at IS NULL) OR "
            "(state = 'pending' AND lease_id IS NOT NULL AND lease_started_at IS NOT NULL)",
            name="ck_case_assessment_lease",
        ),
        CheckConstraint(
            "state NOT IN ('observed_consistent', 'observed_inconsistent') OR "
            "(fresh_until IS NOT NULL AND downstream_attempt IS NOT NULL AND recorded_at IS NOT NULL)",
            name="ck_case_assessment_supported",
        ),
    )

    tenant_id: Mapped[str] = mapped_column(String(36))
    connector_id: Mapped[str] = mapped_column(String(36))
    operation_id: Mapped[str] = mapped_column(String(36))
    verification_id: Mapped[str] = mapped_column(String(36))
    downstream_attempt: Mapped[int | None]
    predicate_version: Mapped[int] = mapped_column(default=1)
    state: Mapped[str] = mapped_column(String(24), default="pending")
    reason: Mapped[str] = mapped_column(String(48))
    attempts: Mapped[int] = mapped_column(default=0)
    deadline: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    lease_id: Mapped[str | None] = mapped_column(String(36))
    lease_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    recorded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fresh_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    upstream_evidence: Mapped[dict | None] = mapped_column(JSON)
