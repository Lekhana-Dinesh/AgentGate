# Independent execution verification

Status: implemented for a single GitHub issue-comment matcher and exercised with a fake provider on PostgreSQL. The sandbox observer remains a diagnostic. Rollout is disabled by default.

## Scope and evidence claim

Support one operation, a GitHub issue comment, and one versioned matcher. A separately authenticated reader checks the state of the bound repository and issue. The original execution receipt and outcome remain immutable. The API can simultaneously display `execution_outcome=unknown` and `verification_state=observed_success`. This establishes what the trusted reader saw at a recorded time. Provider edits, deletions, compromised services, and other actors operating as the same bot can limit what that evidence proves.

The execution cutoff fences dispatch for one authorized job. A second approval can authorize the same business operation. A correlation marker locates evidence and has no provider deduplication effect. Verification can enqueue only reads. No result, timeout, operator request or recovery path can enqueue, authorize or retry the original mutation.

## Record ownership and identity

Use two additive tables and one nullable, service-managed reader binding on the existing tenant row. The tenant owns the verification. A reviewer is the attributed requester, and a dedicated verifier service owns observation writes. The verification row is also the durable database queue entry. It carries the due time, generation and lease. No verifier job enters the mutation queue, so older binaries can still decode and process existing jobs.

| Record | Required bindings and constraints |
| --- | --- |
| `operation_verifications` | Server UUID, tenant, approval, call, terminal execution job, requester, outcome snapshot and receipt, versioned descriptor, state, generation and lease, due time and deadline. One record per tenant/call and tenant/execution job. Tenant-qualified foreign keys enforce source ownership. The generation counts charged attempts. |
| `verification_observations` | Server UUID, tenant and verification, attempt and claim ID, reader and matcher versions, read interval, result and fixed reason, up to eight numeric provider object IDs, freshness and audit reference. Unique `(tenant_id, verification_id, attempt)`. The highest committed attempt is the latest observation. Intended worker access is insert-only. |

V1 eligibility requires a terminal dispatch with a trusted cutoff record, a supported matcher/descriptor version and an original outcome of `unknown` or `confirmed_success`. The execution path verifies the approval seal at cutoff and persists a bounded, versioned verification descriptor derived from the exact authorized arguments and independently checked connector registration. The descriptor binds the tenant, connector/version, canonical GitHub authority, immutable repository and issue IDs, expected numeric bot account ID, exact approved body fingerprint, and a high-entropy operation marker included before approval. Compare the receipt's provider comment ID when present. Accept eligible legacy executions only if these bindings can already be established from durable trusted records. No reconstruction from caller-supplied JSON, deleted arguments or mutable connector settings. Never reopen an expired approval or decrypt a historical payload merely to start verification.

The execution receipt belongs to the bound job and must be read from trusted storage. A binder must reject conflicting approval, job, tool-call, repository, installation or connector identities. A marker match from a different actor or a body edit is conflicting evidence. Comparing an exact digest of the approved UTF-8 body under a versioned scheme preserves whitespace and case. Use a keyed digest under a verifier-specific, versioned evidence key if the fingerprint is persisted. Keep keys and comment contents out of API responses.

## Credentials and API

- `POST /v1/operations/{tool_call_id}/verification` is for a tenant owner, admin or security reviewer. Establish tenant and current role server-side. V1 resolves one pre-provisioned reader registration from trusted deployment configuration bound to that tenant and provider resource. Repeated eligible requests return the same record and budget. The request accepts no evidence, receipt ID, URL, job arguments, outcome, observation ID or credential. Return 404 across tenant boundaries and a typed conflict for an ineligible execution.
- `GET /v1/operations/{tool_call_id}/verification` returns the original outcome, verification state, observation age/expiry and allowlisted evidence. Apply the same tenant and role boundary, rate limits and audit policy. V1 has no observation write, budget reset, refresh or retry endpoint.
- Deployment provisioning installs the reader registration ID, version, resource scope, expected reader user ID and enabled flag on the tenant row. General tenant and connector APIs cannot edit that binding. The verifier resolves the versioned secret and checks its numeric provider user ID with a fixed `GET /user` endpoint. The reader user and expected mutation bot must differ. A successful provider read does not prove the credential's full permission scope. Deployment must verify the token has Issues read-only access for the one enrolled repository and manage versions as immutable credentials. Rotate by increasing the version for the same ID. Revoke locally by disabling the binding under the tenant lock. Provider-side revocation alone takes effect when the provider rejects subsequent requests.
- The verifier has its own runtime identity and only a separate least-privilege reader secret for that registration. It cannot read the mutation key or invoke the mutation adapter. It makes GET requests to fixed provider endpoints with an allowlisted authority and resource, no redirects, bounded pagination and no caller or response URLs as destinations. An egress rule and the provider credential's read-only permissions are independent enforcement layers. A fake provider uses a distinct fixed internal endpoint in tests.
- Only a trusted verifier can publish through a private store operation that checks the current lease. The mutation worker polls a different table. The verifier role has restricted access to queue state and observation inserts. Knowing an observation ID conveys no authority and the API accepts no customer or lab evidence.

## Claims, transitions and failures

The semantic states are `pending`, `observed_success`, `observed_mismatch`, `duplicate_observations`, `inconclusive` and `cancelled`. A lease is execution metadata on a pending verification. Terminal states have no outgoing transitions in v1. The freshness window affects presentation. Source retention governs evidence deletion.

1. Start one due verification and append its start audit event in a PostgreSQL transaction. The dedicated process polls the indexed due time.
2. Claim a due verification under the tenant lock followed by the row lock. Recheck due state, source retention and the active reader version. Increment the generation and record the claim ID and lease using database time. Commit before HTTP. V1 allows three claims in two minutes, with 25-second leases, a 15-second HTTP budget, at most five pages per listing and capped response sizes. Retries use bounded jitter and fit within the deadline.
3. On acceptance, recheck the claim ID, generation, lease, deadline, retained source and active reader binding. The matcher checks the evidence key identity before requesting the provider. A wrong or rotated key cannot create a false body mismatch.
4. Insert the observation and audit event and update the state and due time in one transaction. Recovery records an expired lease against its already charged attempt. Repeated worker crashes exhaust the budget. A late result cannot overwrite newer evidence.

| Evidence | State or next step |
| --- | --- |
| Stable, complete reads yield exactly one exact match with the expected actor, issue, repository and receipt ID when present | `observed_success` |
| Stable and affirmative identity contradiction involving the bound receipt or exact marker | `observed_mismatch` |
| Stable listing proves multiple distinct exact matches | `duplicate_observations`. Do not collapse to success even if one ID matches the receipt. |
| Missing marker, hidden/404, provider latency, incomplete paging, transport error, rate limiting or inconsistent snapshots | Typed inconclusive attempt. Retry only allowlisted transient classes within budget. Absence and disagreement between reads cannot establish failure of the original mutation. |
| Permission denied, invalid registration/descriptor, or budget/deadline exhaustion | Terminal `inconclusive` with a fixed reason. Revocation or retention that wins the acceptance lock cancels or purges the verification per policy. |

Require agreement of bounded reads before a definitive verdict. If a direct receipt read disagrees with the issue listing, record an inconclusive attempt. Two matching listings cannot establish an atomic provider snapshot. Stop at a terminal verdict in v1. Later changes to provider state do not replace that observation. Expose its age and stale flag and make any future refresh feature a separately authorized, bounded review cycle.

## Retention and rollout

Retention may purge a descriptor before verification starts or while a worker is reading. The purge removes the cutoff descriptor, verification row and observations under the tenant lock in the source purge transaction. Source deletion also cascades through tenant-qualified references. A late claimant has no row on which to publish. The audit trail retains bounded status and reason metadata without provider comment IDs. Revocation prevents future claims and late publication when it wins the lock. A request already in flight may finish, and previously accepted evidence retains its original reader provenance.

Store fixed reasons, bounded IDs and needed fingerprints with tenant retention, legal holds and a backup expiry policy. Keep raw response bodies, auth headers, tokens, private keys, full provider URLs and arbitrary customer metadata out of job payloads, audit, logs and metrics. Expose aggregate queue age, lease expiry, outcomes, permission denials, bounded retries, stale data and discarded results. Use non-sensitive correlation IDs in restricted operator logs.

Migration `0014_execution_verification` adds the nullable binding, both tables and tenant-qualified identity indexes. It leaves the existing PostgreSQL job enum and unrelated Alembic type drift alone. Creating the indexes takes standard PostgreSQL DDL locks. Plan the migration window around table size. Quiesce verification starts and stop the worker before application rollback. Keep the additive schema and observations during application rollback. Use a migration-aware rollback build or an explicit application-only entrypoint. An older image's default Alembic upgrade command cannot resolve revision `0014`. The schema downgrade rejects retained verification rows. A compatibility build that purges a source sets its existing purge marker, fencing later results. The updated retention job removes leftover verification records on its next eligible pass. There is no live backfill.

## Deployment and remaining release gates

Use `python -m app.verification_admin <tenant-id>` from a trusted deployment process. Supply the prevalidated `ReaderBinding` JSON through stdin. Its fields are `enabled`, `reader_id`, `version`, `connector_id`, `connector_version` (the connector's UTC update timestamp in seconds), `installation_id`, `repository`, `repository_id`, `issue_number`, `issue_id`, `actor_id` and `reader_user_id`. Validate provider IDs and issue scope out of band before installing the binding. Only strictly governed GitHub App comment operations against the pinned public API authority are eligible. Marked bodies are protected and the marker is part of the approved arguments.

Run `python -m app.verification_worker` separately. Configure `AGENTGATE_VERIFIER_DATABASE_URL` for a dedicated role and put only the reader credentials in that process. Use the role grants in `scripts/grant-verifier-postgres.sql` after migration. The worker rejects a role with access to mutation jobs, connector config, protected source arguments, or observation rewrites. The role can lock tenant rows through a limited timestamp-column privilege and can append to the existing audit chain. It has no application signing or payload-encryption secret requirement. Supply the reader through `AGENTGATE_VERIFIER_READER_<READER_UUID_HEX_UPPERCASE>_V<version>`. API, dispatcher and verifier need the same separate high-entropy 32-byte evidence key in hex under `AGENTGATE_VERIFICATION_EVIDENCE_KEY`. Enable each through `AGENTGATE_EXECUTION_VERIFICATION_ENABLED` only after provisioning and validating its boundary. V1 supports one evidence key at a time. Drain pending verifications before rotating it.

Keep production deployment disabled pending independent credential custody and rotation, egress enforcement, retention and backup policy, monitoring, load and fault testing, and independent security review. Track the PostgreSQL image advisory, remaining image and medium-confidence findings, production API dependency lock, unrelated Alembic drift, live experiment retirement, and commercial discovery separately.

## Acceptance criteria for the first implementation

- On migrated PostgreSQL with a fake GitHub provider, exact read-back of a simulated lost-response comment yields `unknown` plus `observed_success`, with exactly one prior mutation and a GET-only verifier trace.
- Exercise cross-tenant and role denial, caller-forged evidence and IDs, invalid cutoff/receipt bindings, reader separation, fixed endpoint/redirect handling, and legacy ineligibility.
- Exercise delayed visibility, permission and rate limits, malformed/incomplete pages, duplicates, stable mismatches, changing listings, receipt conflicts and stale evidence.
- Prove one budget under concurrent starts, one current claim, expiry recovery, late-worker rejection, revocation and retention races, and atomic observation/audit/outcome publication under a transaction failure.
- Verify migration compatibility, old-worker exclusion and rollback on PostgreSQL. Keep rollout disabled until evidence access, storage retention, reader rotation and operational alerts are exercised. A future authorized live validation is a separate milestone.
