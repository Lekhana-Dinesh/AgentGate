# Business operation identity

The opt-in synthetic contract admits one governed GitHub issue-comment proposal per provisioned identity. The existing dispatch fence controls execution of the resulting job. Independent verification remains a separate read of external state. A GitHub comment and its correlation marker provide no provider idempotency or business-event identifier.

## Identity and authority

- PostgreSQL keys an identity by `(tenant_id, connector_id, operation_id)`. Gateway authentication resolves the tenant. AgentGate resolves the connector registration within that tenant. Only trusted provisioning can register an event UUID. The provisioner must obtain a stable ID from the system that owns the business event and reuse it on retried enrollment. Agent-supplied UUIDs select existing enrollments. They cannot create them.
- The enrollment binds a canonical JSON fingerprint of the exact `repository`, positive integer `number`, and `body`, along with the tenant, connector revision, and fixed comment action. The fingerprint uses a domain-separated HMAC derived from the application signing key. It covers the submitted form before the gateway adds any verification marker. Key order is immaterial. Other differences in text or input values conflict. Equal fingerprints describe the same enrolled request shape. Business meaning comes from the event authority.
- For manual enrollment, the deployment operator runs `python -m app.business_operation_admin <tenant-id> <connector-id> <operation-id>` with the exact arguments as JSON on stdin. The operator is trusted to control the stable ID and inputs. Repeating the same enrollment is a no-op. A different fingerprint cannot replace the row. [Authenticated upstream events](upstream-event-identity.md) provide a second trusted enrollment path to the same registry. An eligible agent in the same tenant who knows the ID and arguments can win admission, including for a proposal that policy later blocks. Share provisioned references only with intended agents.

## Admission and dispatch

Enable `AGENTGATE_SYNTHETIC_BUSINESS_OPERATIONS_ENABLED=true` only in the test environment with strict consequential approval, PostgreSQL at `READ COMMITTED`, and a fake GitHub transport in an isolated test environment. While enabled, the gateway requires a provisioned identity for GitHub `comment_on_issue_or_pr` proposals. Default and existing callers continue through their current paths. The feature rejects an explicitly supplied identity outside its supported scope and rejects mock-mode or non-PostgreSQL execution for the enrolled operation.

The gateway checks caller permissions, locks the enrollment row, checks the fingerprint and records the winning call in the same transaction as the proposal, approval and audit. Two concurrent submissions serialize on that row. A duplicate returns a typed `409` with no winner ID or payload. A missing tenant or connector enrollment returns `404`. A transaction rollback leaves the identity available. The gateway can produce either an approval-bound proposal or a policy-blocked call, and neither path can dispatch inline at admission.

The approval seals the operation UUID alongside the exact protected arguments, connector, policy and caller facts. Before committing the existing dispatch cutoff, the worker verifies the seal and checks that the ledger still points to the approved tenant and call. A policy or connector change can stop dispatch without freeing the enrollment. Job recovery uses the existing dispatch fence and never grants a second proposal.

| Prior state | Admission under the same identity |
| --- | --- |
| Concurrent or pending approval | One call commits. Other exact requests receive `business_operation_already_admitted`. |
| Different arguments, connector revision, or fingerprint key | Returns `business_operation_conflict` within the same namespace. |
| Dispatch in progress or confirmed success | Receives `business_operation_already_admitted`. |
| Unknown outcome, including worker death after cutoff | Receives `business_operation_already_admitted`. The original outcome stays available through the existing job record. |
| Verified observed success after an unknown outcome | Receives `business_operation_already_admitted`. Verification writes only independent evidence. |
| Policy block, rejection, expiration, cancellation, or definitive provider rejection | The enrollment stays consumed. V1 has no automatic reopen, even when there is proof of no external effect. |
| Intentional repetition | The business-event authority may enroll a separate, explicitly authorized event. Normal review and dispatch still apply. |

## Storage and limits

Migration `0015_business_operations` adds one registry table and a unique index on the tenant and admitted call. Source-specific approval, job and verification records stay in their current tables. The registry keeps an opaque call reference and keyed fingerprint for the tenant lifetime. The call reference intentionally has no cascading foreign key. Payload purge, source deletion or connector deletion cannot release the consumed identity. Tenant deletion removes its namespace. Coordinate backup restore with the external system because a stale restore can lose admissions after the restore point. The downgrade stops if enrollments exist.

PostgreSQL enforces key uniqueness. The API/worker database role and provisioning process remain trusted writers. A database administrator or a compromised application database identity with update/delete grants can change the registry. The dedicated verifier gets no registry permissions from its grant scripts. Preserve the application and worker version boundary while running the synthetic contract. An older binary ignores the identity check. Quiesce synthetic traffic and keep the additive schema on rollback.

The tested guarantee covers proposals that use the same trusted identity within its connector namespace. A second upstream ID, connector namespace, or external writer can represent the same intended effect independently. GitHub has no asserted provider-side idempotency for this operation. Production enablement requires a domain-specific event authority and a lifecycle and reconciliation policy. Validation of a freshly packaged verifier image, production egress and credential custody, evidence-writer trust, container vulnerability remediation, production dependency locking, unrelated Alembic drift, production fault and load testing, independent security assessment, customer discovery and competitive benchmarking remain separate release work.
