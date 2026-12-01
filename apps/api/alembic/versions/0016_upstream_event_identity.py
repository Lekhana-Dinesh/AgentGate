"""Bind authenticated upstream events to existing business operation records."""

from alembic import op
import sqlalchemy as sa

revision = "0016_upstream_event_identity"
down_revision = "0015_business_operations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "upstream_issuers",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("namespace", sa.String(64), nullable=False),
        sa.Column("connector_id", sa.String(36), nullable=False),
        sa.Column("connector_revision", sa.DateTime(timezone=True), nullable=False),
        sa.Column("repository", sa.String(140), nullable=False),
        sa.Column("issue_number", sa.Integer(), nullable=False),
        sa.Column("credential_version", sa.Integer(), nullable=False),
        sa.Column("credential_digest", sa.String(64), nullable=True),
        sa.UniqueConstraint("tenant_id", "id", name="uq_upstream_issuer_tenant_id"),
        sa.UniqueConstraint("tenant_id", "namespace", name="uq_upstream_issuer_namespace"),
        sa.UniqueConstraint("credential_digest", name="uq_upstream_issuer_active_credential"),
        sa.CheckConstraint("credential_version > 0", name="ck_upstream_issuer_version"),
        sa.CheckConstraint("issue_number > 0", name="ck_upstream_issuer_issue_number"),
    )
    # Batch mode also supports the repository's local SQLite migration path.
    with op.batch_alter_table("business_operations") as batch:
        batch.add_column(sa.Column("upstream_issuer_id", sa.String(36)))
        batch.add_column(sa.Column("upstream_event_id", sa.String(36)))
        batch.add_column(sa.Column("upstream_event_fingerprint", sa.String(64)))
        batch.create_unique_constraint(
            "uq_business_operation_event", ["tenant_id", "upstream_issuer_id", "upstream_event_id"],
        )
        batch.create_foreign_key(
            "fk_business_operation_issuer", "upstream_issuers", ["tenant_id", "upstream_issuer_id"], ["tenant_id", "id"],
        )
        batch.create_check_constraint(
            "ck_business_operation_event_binding",
            "(upstream_issuer_id IS NULL AND upstream_event_id IS NULL AND upstream_event_fingerprint IS NULL) OR "
            "(upstream_issuer_id IS NOT NULL AND upstream_event_id IS NOT NULL AND upstream_event_fingerprint IS NOT NULL)",
        )


def downgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        op.execute("LOCK TABLE upstream_issuers IN ACCESS EXCLUSIVE MODE")
    if connection.execute(sa.text("SELECT 1 FROM upstream_issuers LIMIT 1")).first():
        raise RuntimeError("Retain upstream issuer and event identities before downgrading the schema.")
    with op.batch_alter_table("business_operations") as batch:
        batch.drop_constraint("ck_business_operation_event_binding", type_="check")
        batch.drop_constraint("fk_business_operation_issuer", type_="foreignkey")
        batch.drop_constraint("uq_business_operation_event", type_="unique")
        batch.drop_column("upstream_event_fingerprint")
        batch.drop_column("upstream_event_id")
        batch.drop_column("upstream_issuer_id")
    op.drop_table("upstream_issuers")
