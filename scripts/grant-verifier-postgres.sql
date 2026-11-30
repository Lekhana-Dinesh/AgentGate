-- Run as schema owner after migration. Provide identifier variables schema and verifier_role.
-- Use a dedicated login role without inherited application or owner privileges.
GRANT USAGE ON SCHEMA :"schema" TO :"verifier_role";
GRANT SELECT ON :"schema".tenants TO :"verifier_role";
-- PostgreSQL requires a column UPDATE privilege for SELECT FOR NO KEY UPDATE.
GRANT UPDATE (updated_at) ON :"schema".tenants TO :"verifier_role";
GRANT SELECT (id, tenant_id, payload_expires_at, payload_retention_class, payload_redaction_status)
    ON :"schema".tool_calls TO :"verifier_role";
GRANT SELECT ON :"schema".operation_verifications TO :"verifier_role";
GRANT UPDATE (state, reason, generation, next_attempt_at, lease_id, lease_started_at, lease_expires_at, updated_at)
    ON :"schema".operation_verifications TO :"verifier_role";
GRANT INSERT ON :"schema".verification_observations TO :"verifier_role";
GRANT INSERT ON :"schema".audit_events TO :"verifier_role";
GRANT SELECT (tenant_id, event_hash, sequence_number, created_at, id)
    ON :"schema".audit_events TO :"verifier_role";
