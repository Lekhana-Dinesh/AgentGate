"""Add the independent execution verification queue and evidence tables."""

from alembic import op
import sqlalchemy as sa

revision = "0014_execution_verification"
down_revision = "0013_add_jira_tool_type_foundation"
branch_labels = None
depends_on = None

IDENTITY_INDEXES = (
    ("jobs", "ux_jobs_tenant_identity"),
    ("approval_requests", "ux_approvals_tenant_identity"),
    ("tool_calls", "ux_tool_calls_tenant_identity"),
)


def upgrade() -> None:
    op.add_column("tenants", sa.Column("verification_reader_binding", sa.JSON(), nullable=True))
    for table, name in IDENTITY_INDEXES:
        op.create_index(name, table, ["tenant_id", "id"], unique=True)

    op.create_table(
        "operation_verifications",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("tool_call_id", sa.String(36), nullable=False),
        sa.Column("approval_id", sa.String(36), nullable=False),
        sa.Column("execution_job_id", sa.String(36), nullable=False),
        sa.Column("requested_by", sa.String(36), nullable=False),
        sa.Column("execution_outcome", sa.String(24), nullable=False),
        sa.Column("descriptor", sa.JSON(), nullable=False),
        sa.Column("receipt_id", sa.BigInteger(), nullable=True),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("reason", sa.String(48), nullable=True),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deadline", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lease_id", sa.String(36), nullable=True),
        sa.Column("lease_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id", "tool_call_id"], ["tool_calls.tenant_id", "tool_calls.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["tenant_id", "approval_id"], ["approval_requests.tenant_id", "approval_requests.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["tenant_id", "execution_job_id"], ["jobs.tenant_id", "jobs.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_verification_tenant_id"),
        sa.UniqueConstraint("tenant_id", "execution_job_id", name="uq_verification_execution"),
        sa.UniqueConstraint("tenant_id", "tool_call_id", name="uq_verification_call"),
        sa.CheckConstraint("generation BETWEEN 0 AND 3", name="ck_verification_budget"),
        sa.CheckConstraint(
            "state IN ('pending', 'observed_success', 'observed_mismatch', "
            "'duplicate_observations', 'inconclusive', 'cancelled')",
            name="ck_verification_state",
        ),
        sa.CheckConstraint(
            "(lease_id IS NULL AND lease_started_at IS NULL AND lease_expires_at IS NULL) OR "
            "(state = 'pending' AND lease_id IS NOT NULL AND lease_started_at IS NOT NULL "
            "AND lease_expires_at IS NOT NULL)",
            name="ck_verification_lease",
        ),
    )
    op.create_index("ix_verification_due", "operation_verifications", ["state", "next_attempt_at"])
    op.create_table(
        "verification_observations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), nullable=False),
        sa.Column("verification_id", sa.String(36), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("claim_id", sa.String(36), nullable=False),
        sa.Column("reader_id", sa.String(36), nullable=False),
        sa.Column("reader_version", sa.Integer(), nullable=False),
        sa.Column("matcher_version", sa.Integer(), nullable=False),
        sa.Column("result", sa.String(24), nullable=False),
        sa.Column("reason", sa.String(48), nullable=False),
        sa.Column("comment_ids", sa.JSON(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fresh_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("audit_event_id", sa.String(36), sa.ForeignKey("audit_events.id"), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "verification_id"],
            ["operation_verifications.tenant_id", "operation_verifications.id"],
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("tenant_id", "verification_id", "attempt", name="uq_verification_attempt"),
        sa.CheckConstraint("attempt BETWEEN 1 AND 3", name="ck_observation_attempt"),
    )


def downgrade() -> None:
    rows = op.get_bind().execute(sa.text("SELECT 1 FROM operation_verifications LIMIT 1")).first()
    if rows:
        raise RuntimeError("Verification evidence must be handled before downgrading its schema.")
    op.drop_table("verification_observations")
    op.drop_table("operation_verifications")
    for table, name in reversed(IDENTITY_INDEXES):
        op.drop_index(name, table_name=table)
    op.drop_column("tenants", "verification_reader_binding")
