"""Add the durable business-operation admission registry."""

from alembic import op
import sqlalchemy as sa

revision = "0015_business_operations"
down_revision = "0014_execution_verification"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "business_operations",
        sa.Column("tenant_id", sa.String(36), sa.ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("connector_id", sa.String(36), primary_key=True),
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("admitted_call_id", sa.String(36), nullable=True),
        sa.UniqueConstraint("tenant_id", "admitted_call_id", name="uq_business_operation_call"),
    )


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT 1 FROM business_operations LIMIT 1")).first():
        raise RuntimeError("Retain business operation identities before downgrading the schema.")
    op.drop_table("business_operations")
