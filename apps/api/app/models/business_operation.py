from sqlalchemy import CheckConstraint, ForeignKey, ForeignKeyConstraint, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class BusinessOperation(Base):
    __tablename__ = "business_operations"
    __table_args__ = (
        UniqueConstraint("tenant_id", "admitted_call_id", name="uq_business_operation_call"),
        UniqueConstraint("tenant_id", "upstream_issuer_id", "upstream_event_id", name="uq_business_operation_event"),
        ForeignKeyConstraint(
            ["tenant_id", "upstream_issuer_id"], ["upstream_issuers.tenant_id", "upstream_issuers.id"],
            name="fk_business_operation_issuer",
        ),
        CheckConstraint(
            "(upstream_issuer_id IS NULL AND upstream_event_id IS NULL AND upstream_event_fingerprint IS NULL) OR "
            "(upstream_issuer_id IS NOT NULL AND upstream_event_id IS NOT NULL AND upstream_event_fingerprint IS NOT NULL)",
            name="ck_business_operation_event_binding",
        ),
    )

    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True)
    connector_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    # A tombstone retains this opaque reference after the source is purged or deleted.
    admitted_call_id: Mapped[str | None] = mapped_column(String(36))
    upstream_issuer_id: Mapped[str | None] = mapped_column(String(36))
    upstream_event_id: Mapped[str | None] = mapped_column(String(36))
    upstream_event_fingerprint: Mapped[str | None] = mapped_column(String(64))
