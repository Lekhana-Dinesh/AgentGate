-- Run transactionally as schema owner after 0018. Provision a fresh login separately.
\set ON_ERROR_STOP on
SELECT 1 / CASE WHEN :'tenant_id' ~ '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
    AND :'evaluator_role' = 'case_evaluator_' || replace(:'tenant_id', '-', '')
    AND :'app_role' <> :'evaluator_role'
    AND EXISTS (SELECT FROM pg_roles WHERE rolname = :'evaluator_role' AND rolcanlogin
        AND NOT (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolreplication))
    AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member = to_regrole(:'evaluator_role'))
    AND NOT has_schema_privilege(:'evaluator_role', :'schema', 'CREATE')
    THEN 1 ELSE 0 END;

GRANT USAGE ON SCHEMA :"schema" TO :"evaluator_role";
GRANT EXECUTE ON FUNCTION :"schema".case_evaluator_source(text, text) TO :"evaluator_role";
GRANT SELECT, INSERT ON :"schema".case_assessments TO :"evaluator_role";
GRANT UPDATE (downstream_attempt, state, reason, attempts, lease_id, lease_started_at,
    recorded_at, fresh_until, upstream_evidence) ON :"schema".case_assessments TO :"evaluator_role";
GRANT INSERT ON :"schema".audit_events TO :"evaluator_role";
GRANT SELECT (tenant_id, event_hash, sequence_number, created_at, id) ON :"schema".audit_events TO :"evaluator_role";

ALTER TABLE :"schema".case_assessments ENABLE ROW LEVEL SECURITY;
ALTER TABLE :"schema".audit_events ENABLE ROW LEVEL SECURITY;
SELECT format('CREATE POLICY %I ON %I.%I TO %I USING (true) WITH CHECK (true)',
              'application_' || md5(:'app_role'), :'schema', tab, :'app_role')
FROM unnest(ARRAY['case_assessments', 'audit_events']) AS tab
WHERE NOT EXISTS (SELECT FROM pg_policies WHERE schemaname = :'schema' AND tablename = tab
    AND policyname = 'application_' || md5(:'app_role'))
\gexec
SELECT format('CREATE POLICY %I ON %I.%I TO %I USING (true) WITH CHECK (true)',
              'case_evaluator_allow_' || md5(:'evaluator_role'), :'schema', tab, :'evaluator_role')
FROM unnest(ARRAY['case_assessments', 'audit_events']) AS tab
\gexec
SELECT format('CREATE POLICY %I ON %I.%I AS RESTRICTIVE TO %I USING (tenant_id = %L) WITH CHECK (tenant_id = %L%s)',
              'case_evaluator_scope_' || md5(:'evaluator_role'), :'schema', tab, :'evaluator_role',
              :'tenant_id', :'tenant_id', CASE WHEN tab = 'audit_events' THEN
                ' AND event_type IN (''case_assurance.started'', ''case_assurance.assessed'', ''case_assurance.lease_expired'')'
                ' AND actor_type = ''system'' AND actor_id IS NULL AND resource_type = ''case_assurance'''
              ELSE '' END)
FROM unnest(ARRAY['case_assessments', 'audit_events']) AS tab
\gexec
