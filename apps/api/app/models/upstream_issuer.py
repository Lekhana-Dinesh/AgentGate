from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class UpstreamIssuer(Base):
    __tablename__ = "upstream_issuers"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_upstream_issuer_tenant_id"),
        UniqueConstraint("tenant_id", "namespace", name="uq_upstream_issuer_namespace"),
        UniqueConstraint("credential_digest", name="uq_upstream_issuer_active_credential"),
        CheckConstraint("credential_version > 0", name="ck_upstream_issuer_version"),
        CheckConstraint("issue_number > 0", name="ck_upstream_issuer_issue_number"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    namespace: Mapped[str] = mapped_column(String(64))
    connector_id: Mapped[str] = mapped_column(String(36))
    connector_revision: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    repository: Mapped[str] = mapped_column(String(140))
    issue_number: Mapped[int]
    credential_version: Mapped[int]
    credential_digest: Mapped[str | None] = mapped_column(String(64))
