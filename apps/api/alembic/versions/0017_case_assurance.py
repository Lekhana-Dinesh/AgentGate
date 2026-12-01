"""Retain synthetic cross-system case assessments alongside verification evidence."""

import sqlalchemy as sa
from alembic import op

revision = "0017_case_assurance"
down_revision = "0016_upstream_event_identity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("upstream_issuers") as batch:
        batch.add_column(sa.Column("case_reader_id", sa.String(36)))
        batch.add_column(sa.Column("case_reader_version", sa.Integer()))
        batch.add_column(sa.Column("case_reader_digest", sa.String(64)))
        batch.create_unique_constraint("uq_upstream_case_reader_id", ["case_reader_id"])
        batch.create_unique_constraint("uq_upstream_case_reader_digest", ["case_reader_digest"])
        batch.create_check_constraint(
            "ck_upstream_issuer_case_reader",
            "(case_reader_id IS NULL AND case_reader_version IS NULL AND case_reader_digest IS NULL) OR "
            "(case_reader_id IS NOT NULL AND case_reader_id <> id AND case_reader_version IS NOT NULL "
            "AND case_reader_version > 0 AND (case_reader_digest IS NULL OR credential_digest IS NULL "
            "OR case_reader_digest <> credential_digest))",
        )
    op.create_table(
        "case_assessments",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), nullable=False),
        sa.Column("connector_id", sa.String(36), nullable=False),
        sa.Column("operation_id", sa.String(36), nullable=False),
        sa.Column("verification_id", sa.String(36), nullable=False),
        sa.Column("downstream_attempt", sa.Integer()),
        sa.Column("predicate_version", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("reason", sa.String(48), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("deadline", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lease_id", sa.String(36)),
        sa.Column("lease_started_at", sa.DateTime(timezone=True)),
        sa.Column("recorded_at", sa.DateTime(timezone=True)),
        sa.Column("fresh_until", sa.DateTime(timezone=True)),
        sa.Column("upstream_evidence", sa.JSON()),
        sa.ForeignKeyConstraint(
            ["tenant_id", "connector_id", "operation_id"],
            ["business_operations.tenant_id", "business_operations.connector_id", "business_operations.id"],
            ondelete="CASCADE", name="fk_case_assessment_operation",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "verification_id"], ["operation_verifications.tenant_id", "operation_verifications.id"],
            ondelete="CASCADE", name="fk_case_assessment_verification",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "verification_id", "downstream_attempt"],
            ["verification_observations.tenant_id", "verification_observations.verification_id",
             "verification_observations.attempt"],
            ondelete="CASCADE", name="fk_case_assessment_observation",
        ),
        sa.UniqueConstraint("tenant_id", "connector_id", "operation_id", name="uq_case_assessment_operation"),
        sa.UniqueConstraint("tenant_id", "verification_id", name="uq_case_assessment_verification"),
        sa.CheckConstraint("attempts BETWEEN 0 AND 3", name="ck_case_assessment_budget"),
        sa.CheckConstraint("predicate_version = 1", name="ck_case_assessment_predicate"),
        sa.CheckConstraint(
            "state IN ('pending', 'observed_consistent', 'observed_inconsistent', 'inconclusive')",
            name="ck_case_assessment_state",
        ),
        sa.CheckConstraint(
            "(lease_id IS NULL AND lease_started_at IS NULL) OR "
            "(state = 'pending' AND lease_id IS NOT NULL AND lease_started_at IS NOT NULL)",
            name="ck_case_assessment_lease",
        ),
        sa.CheckConstraint(
            "state NOT IN ('observed_consistent', 'observed_inconsistent') OR "
            "(fresh_until IS NOT NULL AND downstream_attempt IS NOT NULL AND recorded_at IS NOT NULL)",
            name="ck_case_assessment_supported",
        ),
    )


def downgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        op.execute("LOCK TABLE upstream_issuers, case_assessments IN ACCESS EXCLUSIVE MODE")
    if (
        connection.execute(sa.text("SELECT 1 FROM case_assessments LIMIT 1")).first()
        or connection.execute(sa.text("SELECT 1 FROM upstream_issuers WHERE case_reader_id IS NOT NULL LIMIT 1")).first()
    ):
        raise RuntimeError("Retain case assurance evidence and reader identities before downgrading the schema.")
    op.drop_table("case_assessments")
    with op.batch_alter_table("upstream_issuers") as batch:
        batch.drop_constraint("uq_upstream_case_reader_id", type_="unique")
        batch.drop_constraint("uq_upstream_case_reader_digest", type_="unique")
        batch.drop_constraint("ck_upstream_issuer_case_reader", type_="check")
        batch.drop_column("case_reader_digest")
        batch.drop_column("case_reader_version")
        batch.drop_column("case_reader_id")
