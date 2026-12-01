# Isolated verifier deployment

The verifier is opt-in and handles one enrolled tenant per replica. Each replica needs its own PostgreSQL login scoped to that tenant and permission to use the dedicated CONNECT relay. The API and the mutation worker share the evidence key with the verifier. The verifier never needs the main application signing key, connector credentials, payload decryption key, Redis, bootstrap credentials, or the API database login.

## Provisioning order

1. Apply migrations with the existing migration identity. Back up the schema and check that every legitimate non-owner API, mutation worker, scheduler and maintenance DB role has an application RLS policy before routing traffic. Table owners bypass the policies by default. Never make the verifier a table owner, superuser, BYPASSRLS role, or member of an application role. Use a fresh dedicated login for each tenant. Do not reuse an existing verifier role for a different tenant.
2. Install the grants and RLS policies with the schema owner. Run this against the intended database with the login obtained separately through the operator's normal credential workflow.

   ```powershell
   psql -X -1 -v ON_ERROR_STOP=1 -v schema=public -v verifier_role=agentgate_verifier -v app_role=agentgate_app -v tenant_id=<tenant-uuid> -f scripts/grant-verifier-postgres.sql -f scripts/scope-verifier-postgres.sql
   ```

3. Provision a numeric reader identity, separate from the expected mutation bot. Verify the credential out of band has access to only the enrolled repository and Issues read-only plus required metadata permissions. The worker checks the GitHub user ID through `GET /user`. Provider identity does not attest credential permissions. Enrollment binds the version, connector revision, installation, repository, issue and both numeric actors. Follow the [reader binding contract](../context/execution-verification-design.md).
4. Keep verifier files in a private host directory outside the repository. Mount just `database-url`, `evidence-key` and the `readers` directory. Each file under `readers` is named `AGENTGATE_VERIFIER_READER_<UUID_HEX_UPPERCASE>_V<version>`. Make files readable to UID 65532 and restrict host access. Keep credential values out of Compose interpolation and transcripts. The verifier accepts either a dedicated database URL or its `_FILE` source. Conflicting sources fail closed. When the reader directory is configured, a missing, invalid or nonregular reader file has no environment fallback.
5. Connect the database to a private `--internal` Docker network dedicated to verifier-to-database traffic. The external network passed to Compose must exist and be internal. Check its membership and the actual database TLS policy. Attach no application endpoint, credential agent, or general outbound proxy to this network. On the application project, use `deploy/verifier/enable-api.yml` with the existing Compose deployment to pass the enable flag and evidence key only to the API and mutation worker. Start the verifier as a separate project once all boundaries are ready.

   ```powershell
   docker compose -f deploy/verifier/compose.yml --profile verification config --quiet
   docker compose -f deploy/verifier/compose.yml --profile verification up -d --wait verifier
   ```

   Set `AGENTGATE_EXECUTION_VERIFICATION_ENABLED=true`, `AGENTGATE_VERIFIER_TENANT_ID`, `AGENTGATE_VERIFIER_DATA_NETWORK`, `AGENTGATE_VERIFIER_SECRETS_DIR` and the approved `AGENTGATE_API_IMAGE` through deployment configuration. The profile and flag are independent opt-ins. No verifier or relay port is published. The relay is the sole service attached to the uplink.

## Layered boundary

| Layer | Enforced behavior |
| --- | --- |
| Worker | GET-only, fixed HTTPS origin and resource paths, no redirects, explicit proxy, normal certificate verification. Trusted CA overrides are deployment-owned. |
| Relay | Accepts CONNECT to exactly `api.github.com:443`. It forwards opaque TLS and cannot enforce HTTP methods or repository paths. |
| Docker networks | Separate internal database and proxy networks. The database network is operator-supplied. The relay has the uplink. Check the actual networks and routes at deployment. |
| GitHub credential | Provider authorizes only its actual granted scope. The operator verifies read-only and repository scope during provisioning and rotation. |
| PostgreSQL | Column grants and restrictive tenant policies isolate the enrolled tenant. The role cannot read connector config, protected arguments or original job rows. It can read the scoped verification descriptor and its outcome snapshot, update lifecycle and tenant timestamp fields, insert observations and append limited verification audit event types. Observation inserts must reference an audit row in the same tenant. |

The database identity remains a trusted evidence writer for its enrolled tenant. Direct SQL with that identity can change lifecycle state and reset a generation within its column and check constraints. It can insert fabricated in-tenant observations and corresponding verification events. Application-level claim and completion checks protect the normal worker path. Database privileges deny the verifier reads, updates and deletes on committed observations, and deny updates and deletes on audit rows. The verifier can read a subset of audit columns for its tenant. Trusted host operators, infrastructure administrators and database administrators can change these controls and the evidence they protect.

## Rotation, health and rollback

Stage the new versioned reader file before updating the tenant binding. Switch the binding under its tenant lock. In-flight results from the old binding are rejected, and the worker cannot reopen a terminal verification or mint a new attempt budget. Retain historical evidence and retire the old provider credential after the switch. To revoke immediately at AgentGate, disable the binding before retiring the provider credential. Re-enabling requires a higher version. Clear stale file versions and old deployment injection references after confirming they are unused.

The worker readiness probe checks a private monotonic heartbeat. It becomes ready after a scoped database check, successful poll and readable active credential configuration. It does not probe provider permissions. An in-flight attempt may finish within its bounded budget during graceful shutdown. On hard exit, lease expiry consumes the charged attempt before recovery. The internal API metrics surface exposes queue state, expired leases and exhausted budgets. The verifier logs bounded outcome, reason and elapsed time without URLs, credential values or tenant labels.

Stop new verification starts and stop the service to roll back. Preserve the additive schema and evidence. For application rollback with row security enabled, keep application role policies in place. Restrict access to the relay and remove its uplink when retiring it. Keep the production database and credential cleanup procedures separate.

## Synthetic rehearsal

From the repository root run `powershell -NoProfile -File experiments/github-sandbox/rehearse-verifier.ps1 -Full` with a local Python/Docker installation and an existing Python 3.12 API runtime image tagged `agentgate-api:baseline-tests-fixed`, or pass `-RuntimeImage` for an equivalent local image. The disposable overlay mounts current source and pins the fake GitHub TLS endpoint to internal Docker networks. It creates fresh database and secret material, exercises the actual worker process and removes only its own containers, volumes and network. Generated scratch files remain ignored under `.tmp/`.

The full run delays the first success insert for the recovery case in disposable PostgreSQL, then kills and restarts the verifier after its lease commits. It checks that the expired lease and replacement attempt are both recorded. The fault trigger exists only in the rehearsal database.

The rehearsal uses the sandbox's existing PostgreSQL image and does not requalify the image's production security. Production egress, secret custody, DB connectivity and service limits require a deployment-specific exercise. The ECS starter does not install those controls automatically. [ECS isolation requirements](aws-ecs-deployment.md)
