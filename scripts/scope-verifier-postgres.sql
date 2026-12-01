-- Apply as table owner after grant-verifier-postgres.sql using psql -1.
-- Parameters are schema, verifier_role, app_role and tenant_id.
-- Install for every non-owner application identity before switching its traffic to this schema.
-- app_role is trusted application access. Never grant membership to a verifier role.
\set ON_ERROR_STOP on
SELECT 1 / (CASE WHEN :'verifier_role' <> :'app_role' AND :'tenant_id' ~
    '^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$' THEN 1 ELSE 0 END);
SELECT format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', :'schema', tab)
FROM unnest(ARRAY['tenants','tool_calls','operation_verifications','verification_observations','audit_events']) AS tab
\gexec

SELECT format('DROP POLICY IF EXISTS %I ON %I.%I', 'application_' || md5(:'app_role'), :'schema', tab)
FROM unnest(ARRAY['tenants','tool_calls','operation_verifications','verification_observations','audit_events']) AS tab
\gexec
SELECT format('CREATE POLICY %I ON %I.%I TO %I USING (true) WITH CHECK (true)',
              'application_' || md5(:'app_role'), :'schema', tab, :'app_role')
FROM unnest(ARRAY['tenants','tool_calls','operation_verifications','verification_observations','audit_events']) AS tab
\gexec

SELECT format('DROP POLICY IF EXISTS %I ON %I.%I', prefix || md5(:'verifier_role'), :'schema', tab)
FROM unnest(ARRAY['tenants','tool_calls','operation_verifications','verification_observations','audit_events']) AS tab
CROSS JOIN unnest(ARRAY['verifier_allow_', 'verifier_scope_']) AS prefix
\gexec
SELECT format('CREATE POLICY %I ON %I.%I TO %I USING (true) WITH CHECK (true)',
              'verifier_allow_' || md5(:'verifier_role'), :'schema', tab, :'verifier_role')
FROM unnest(ARRAY['tenants','tool_calls','operation_verifications','verification_observations','audit_events']) AS tab
\gexec
SELECT format('CREATE POLICY %I ON %I.%I AS RESTRICTIVE TO %I USING (%I = %L) WITH CHECK (%I = %L%s)',
              'verifier_scope_' || md5(:'verifier_role'), :'schema', tab, :'verifier_role',
              tenant_column, :'tenant_id', tenant_column, :'tenant_id',
              CASE WHEN tab = 'audit_events' THEN
                ' AND event_type IN (''verification.observed'', ''verification.finished'') AND actor_type = ''system'' AND actor_id IS NULL AND resource_type = ''operation_verification'''
              WHEN tab = 'verification_observations' THEN
                format(' AND EXISTS (SELECT 1 FROM %I.audit_events AS a WHERE a.id = verification_observations.audit_event_id AND a.tenant_id = verification_observations.tenant_id)', :'schema')
              ELSE '' END)
FROM (VALUES ('tenants','id'), ('tool_calls','tenant_id'), ('operation_verifications','tenant_id'),
             ('verification_observations','tenant_id'), ('audit_events','tenant_id')) AS scoped(tab, tenant_column)
\gexec
