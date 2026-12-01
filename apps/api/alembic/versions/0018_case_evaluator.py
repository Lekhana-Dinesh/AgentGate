"""Expose only case evidence bindings and constrain evaluator lifecycle writes."""

from alembic import op
import sqlalchemy as sa

revision = "0018_case_evaluator"
down_revision = "0017_case_assurance"
branch_labels = None
depends_on = None


def upgrade():
    db = op.get_bind()
    if db.dialect.name != "postgresql":
        return
    schema = db.dialect.identifier_preparer.quote(db.scalar(sa.text("SELECT current_schema()")))
    op.execute(f"""
    CREATE FUNCTION {schema}.case_evaluator_source(p_tenant text, p_call text)
    RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, {schema}, pg_temp AS $$
    DECLARE
        t tenants%ROWTYPE;
        c tool_calls%ROWTYPE;
        b business_operations%ROWTYPE;
        i upstream_issuers%ROWTYPE;
        v operation_verifications%ROWTYPE;
        a approval_requests%ROWTYPE;
        j jobs%ROWTYPE;
        o verification_observations%ROWTYPE;
    BEGIN
        IF p_tenant IS NULL OR p_tenant !~ '^[0-9a-f]{{8}}(-[0-9a-f]{{4}}){{3}}-[0-9a-f]{{12}}$'
           OR session_user::text <> 'case_evaluator_' || replace(p_tenant, '-', '') THEN
            RETURN NULL;
        END IF;
        SELECT * INTO t FROM tenants WHERE id = p_tenant FOR NO KEY UPDATE;
        IF NOT FOUND THEN RETURN NULL; END IF;
        IF p_call IS NULL THEN RETURN jsonb_build_object('tenant_id', t.id); END IF;
        SELECT * INTO c FROM tool_calls WHERE tenant_id = p_tenant AND id = p_call FOR SHARE;
        IF NOT FOUND OR c.payload_redaction_status <> 'protected'
           OR (c.payload_expires_at IS NOT NULL AND c.payload_expires_at <= clock_timestamp())
           OR (c.payload_expires_at IS NULL AND c.payload_retention_class <> 'legal_hold') THEN
            RETURN NULL;
        END IF;
        SELECT * INTO b FROM business_operations
          WHERE tenant_id = p_tenant AND admitted_call_id = p_call
            AND id = c.request_payload->'execution_authorization'->>'business_operation_id' FOR SHARE;
        IF NOT FOUND THEN RETURN NULL; END IF;
        SELECT * INTO i FROM upstream_issuers
          WHERE tenant_id = p_tenant AND id = b.upstream_issuer_id FOR SHARE;
        IF NOT FOUND THEN RETURN NULL; END IF;
        SELECT * INTO v FROM operation_verifications
          WHERE tenant_id = p_tenant AND tool_call_id = p_call FOR SHARE;
        IF NOT FOUND THEN RETURN NULL; END IF;
        SELECT * INTO j FROM jobs WHERE tenant_id = p_tenant AND id = v.execution_job_id;
        SELECT * INTO a FROM approval_requests
          WHERE tenant_id = p_tenant AND id = v.approval_id AND tool_call_id = p_call AND status = 'approved';
        SELECT * INTO o FROM verification_observations
          WHERE tenant_id = p_tenant AND verification_id = v.id AND attempt = v.generation FOR SHARE;
        RETURN jsonb_build_object(
            'tenant_binding', t.verification_reader_binding,
            'call', jsonb_build_array(c.action_name, c.request_payload->'verification_cutoff',
                c.request_payload->'execution_authorization'->>'business_operation_id',
                c.request_payload->'execution_authorization'->>'seal'),
            'retention', jsonb_build_array(c.payload_expires_at, c.payload_retention_class, c.payload_redaction_status),
            'job', jsonb_build_array(j.payload->>'review_receipt', j.payload->'verification_receipt_id',
                j.payload->>'execution_outcome'),
            'operation', jsonb_build_object('id', b.id, 'tenant_id', b.tenant_id, 'connector_id', b.connector_id,
                'upstream_event_id', b.upstream_event_id, 'upstream_event_fingerprint', b.upstream_event_fingerprint),
            'issuer', jsonb_build_object('id', i.id, 'namespace', i.namespace, 'connector_id', i.connector_id,
                'connector_revision', i.connector_revision, 'repository', i.repository, 'issue_number', i.issue_number,
                'case_reader_id', i.case_reader_id, 'case_reader_version', i.case_reader_version,
                'case_reader_digest', i.case_reader_digest),
            'verification', jsonb_build_object('id', v.id, 'tenant_id', v.tenant_id, 'approval_id', v.approval_id,
                'execution_job_id', v.execution_job_id, 'execution_outcome', v.execution_outcome, 'descriptor', v.descriptor,
                'receipt_id', v.receipt_id, 'state', v.state, 'generation', v.generation),
            'approval', CASE WHEN a.id IS NOT NULL THEN jsonb_build_object('id', a.id, 'tenant_id', a.tenant_id,
                'status', a.status, 'assigned_to_user_id', a.assigned_to_user_id, 'decided_at', a.decided_at) END,
            'observation', CASE WHEN o.id IS NOT NULL THEN jsonb_build_object('id', o.id, 'attempt', o.attempt,
                'result', o.result, 'reason', o.reason, 'comment_ids', o.comment_ids, 'reader_id', o.reader_id,
                'reader_version', o.reader_version, 'matcher_version', o.matcher_version, 'started_at', o.started_at,
                'observed_at', o.observed_at, 'fresh_until', o.fresh_until) END);
    END
    $$;
    REVOKE ALL ON FUNCTION {schema}.case_evaluator_source(text, text) FROM PUBLIC;
    """)
    op.execute(f"""
    CREATE FUNCTION {schema}.guard_case_evaluator_transition()
    RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, {schema}, pg_temp AS $$
    DECLARE tick timestamptz := clock_timestamp();
    BEGIN
        IF session_user::text !~ '^case_evaluator_[0-9a-f]{{32}}$' THEN RETURN NEW; END IF;
        IF TG_OP = 'INSERT' THEN
            IF NEW.state <> 'pending' OR NEW.attempts <> 0 OR NEW.reason <> 'waiting_for_downstream'
               OR NEW.deadline <= tick OR NEW.deadline > tick + interval '2 minutes'
               OR NEW.lease_id IS NOT NULL OR NEW.recorded_at IS NOT NULL OR NEW.fresh_until IS NOT NULL
               OR NEW.downstream_attempt IS NOT NULL OR coalesce(NEW.upstream_evidence::text, 'null') <> 'null'
               OR NOT EXISTS (
                    SELECT FROM business_operations AS b JOIN operation_verifications AS v
                    ON v.tenant_id = b.tenant_id AND v.tool_call_id = b.admitted_call_id
                    WHERE b.tenant_id = NEW.tenant_id AND b.connector_id = NEW.connector_id AND b.id = NEW.operation_id
                      AND b.upstream_issuer_id IS NOT NULL AND v.id = NEW.verification_id
               ) THEN
                RAISE EXCEPTION 'invalid initial assessment' USING ERRCODE = 'check_violation';
            END IF;
            RETURN NEW;
        END IF;
        IF OLD.state <> 'pending' OR NEW.attempts NOT IN (OLD.attempts, OLD.attempts + 1) THEN
            RAISE EXCEPTION 'invalid assessment transition' USING ERRCODE = 'check_violation';
        END IF;
        IF NEW.attempts > OLD.attempts THEN
            IF NEW.lease_id IS NULL OR NEW.lease_id IS NOT DISTINCT FROM OLD.lease_id
               OR NEW.lease_started_at NOT BETWEEN tick - interval '5 seconds' AND tick
               OR (OLD.lease_id IS NOT NULL AND tick < OLD.lease_started_at + interval '15 seconds')
               OR tick >= OLD.deadline OR NEW.state <> 'pending' THEN
                RAISE EXCEPTION 'invalid assessment claim' USING ERRCODE = 'check_violation';
            END IF;
        ELSIF NEW.lease_id IS NOT NULL AND
            (NEW.lease_id IS DISTINCT FROM OLD.lease_id OR NEW.lease_started_at IS DISTINCT FROM OLD.lease_started_at) THEN
            RAISE EXCEPTION 'invalid assessment lease change' USING ERRCODE = 'check_violation';
        END IF;
        IF NEW.state IN ('observed_consistent', 'observed_inconsistent') AND (
            OLD.lease_id IS NULL OR tick >= least(OLD.lease_started_at + interval '15 seconds', OLD.deadline)
            OR NEW.recorded_at NOT BETWEEN OLD.lease_started_at AND tick
            OR NEW.fresh_until NOT BETWEEN tick AND OLD.lease_started_at + interval '2 minutes'
            OR NEW.upstream_evidence->>'result' IS NULL
        ) THEN
            RAISE EXCEPTION 'assessment has no current claim' USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END
    $$;
    REVOKE ALL ON FUNCTION {schema}.guard_case_evaluator_transition() FROM PUBLIC;
    CREATE TRIGGER guard_case_evaluator_transition BEFORE INSERT OR UPDATE ON {schema}.case_assessments
        FOR EACH ROW EXECUTE FUNCTION {schema}.guard_case_evaluator_transition();
    """)


def downgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("DROP TRIGGER guard_case_evaluator_transition ON case_assessments")
    op.execute("DROP FUNCTION guard_case_evaluator_transition()")
    op.execute("DROP FUNCTION case_evaluator_source(text, text)")
