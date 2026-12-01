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
        CheckConstraint(
            "(case_reader_id IS NULL AND case_reader_version IS NULL AND case_reader_digest IS NULL) OR "
            "(case_reader_id IS NOT NULL AND case_reader_id <> id AND case_reader_version IS NOT NULL "
            "AND case_reader_version > 0 AND (case_reader_digest IS NULL OR credential_digest IS NULL "
            "OR case_reader_digest <> credential_digest))",
            name="ck_upstream_issuer_case_reader",
        ),
        UniqueConstraint("case_reader_id", name="uq_upstream_case_reader_id"),
        UniqueConstraint("case_reader_digest", name="uq_upstream_case_reader_digest"),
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
    case_reader_id: Mapped[str | None] = mapped_column(String(36))
    case_reader_version: Mapped[int | None]
    case_reader_digest: Mapped[str | None] = mapped_column(String(64))
