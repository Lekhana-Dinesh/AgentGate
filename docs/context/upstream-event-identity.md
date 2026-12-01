# Authenticated upstream event identity

## Contract and trust

One synthetic event type, `case.note_ready.v1`, represents a note ready for human review from a case system. A trusted test operator registers a source namespace and its issuer UUID, then pins that issuer to a tenant, an enabled GitHub connector and revision, an allowlisted repository, and one positive issue number. The database allows one issuer to own a namespace per tenant. The issuer keeps each event UUID stable across retries and allocates a distinct UUID for a legitimately distinct event. Shared UUIDs across tenants or separately registered namespaces identify separate events.

The service accepts `POST /v1/upstream-events` under the existing synthetic-operation flag, in the test environment on PostgreSQL `READ COMMITTED`. The request uses `Content-Type: application/json` and exactly one `Authorization` header with the format `Bearer agup1.<issuer-uuid>.<version>.<key>`. The key is 32 independently random bytes encoded as lowercase hex. Human sessions and agent API keys have separate authentication. There is no HTTP issuer-management surface. The endpoint returns an operation reference and a `consumed` snapshot to the authenticated issuer. It grants no review or dispatch authority.

The only accepted body fields are `type` (the fixed literal), `event_id` (a UUID), and `note` (a non-blank string up to 4096 characters). The route caps the request body at 32 KiB. AgentGate derives the tenant, namespace, connector, action, repository and issue from trusted registration. The mapper uses `comment_on_issue_or_pr` with the registered repository and issue and the exact note as its body. A valid event enrolls an operation. Agents still authenticate at the gateway, submit the exact arguments, satisfy policy, obtain separate human approval, and dispatch through the existing cutoff. Scope changes submitted in the event body are rejected.

The synthetic test uses a fake upstream sender and fake GitHub transport. Test mode is an application gate. The isolated environment supplies the transport boundary. Deployments would need to keep issuer secrets separate from agents, authenticate transport with TLS, and protect the trusted registration process and upstream event producer. Possession of a current issuer key authorizes the bearer to assert new event IDs within the pinned scope. Registration and approval remain the controls on resulting action. Per-request signatures and external issuer attestation are outside this contract.

## Operator workflow

Run from the API environment using a delegated operator process with database access. Deliver the key to stdin from its synthetic secret source. Keep it out of command arguments, request URLs, and transcripts. Supply a fresh random key for each issuer and version.

```text
python -m app.upstream_issuer_admin register <issuer-uuid> <tenant-uuid> <namespace> <connector-uuid> <repository> <issue-number>
python -m app.upstream_issuer_admin rotate <issuer-uuid> <expected-current-version>
python -m app.upstream_issuer_admin revoke <issuer-uuid> <expected-current-version>
```

Registration starts at version 1. Rotation atomically increments the version and changes the key. Revocation clears the active credential digest, preserving the issuer and event namespace. A later rotation with a fresh key reactivates that same namespace at a higher version. PostgreSQL rejects reuse of an active key across issuers. Operators must also retire and never reuse previously rotated or revoked key material. Supplying the expected version prevents an old administrative request from disabling a newer active credential.

## Persistence, concurrency, and replay

Migration `0016_upstream_event_identity` adds an issuer table and nullable upstream provenance to existing `business_operations` rows. Manual enrollments keep their prior identity and fingerprint. A tenant-qualified foreign key and a unique `(tenant_id, upstream_issuer_id, upstream_event_id)` key bind one authenticated event to one operation. There is one admission authority for an enrolled operation and one consumed marker. Events have no independent execution lifecycle or queue.

The service checks the credential digest, takes the issuer row lock, then rechecks the credential version and digest. Concurrent deliveries serialize with one another and with rotation or revocation. A revocation that commits first prevents that request from enrolling. An enrollment that commits first remains historically valid. The new operation, upstream provenance, and audit commit in the same transaction. Replays compare a domain-separated HMAC of the tenant, issuer, namespace, event type, event UUID, and note. A conflict returns `409` and leaves the original binding intact. Database and audit records from issuer admission omit the plaintext credential and note. Audit records carry opaque resource IDs and credential versions. Request validation uses fixed errors rather than echoing sensitive inputs.

| Situation | Behavior |
| --- | --- |
| Concurrent or repeated delivery before a gateway proposal | One enrollment. Exact retries return the same operation UUID and `consumed: false`. |
| Pending approval, during execution, unknown outcome, or independently observed success | The same operation UUID and `consumed: true`. Replays never invoke the gateway, restart dispatch, or erase evidence. |
| Rejection, policy block, cancellation, expiry, or definitive provider failure | The consumed identity stays spent. Recovery requires a separately authorized intervention outside this contract. |
| Connector changed or removed | Exact replays still return the retained identity. New events fail closed against the immutable registered revision. |
| Credential rotation or revocation | After rotation, the new credential can replay existing events. The revoked credential cannot enroll or read a replay receipt. Previously enrolled operations remain under the existing gateway and approval controls. |
| Source purge or deletion | The operation UUID, opaque event UUID, keyed fingerprints and spent marker survive for the tenant lifetime. Evidence and payloads follow their existing retention rules. |
| Legitimately distinct event | A different event UUID gets its own operation and still requires normal review. |

The application signing key participates in fingerprinting. Key replacement fails closed on old fingerprints. Key migration would need to preserve comparison for retained identities. Tenant deletion removes the namespace and ledger. A stale restore can forget events delivered after its restore point. Privileged SQL writers can modify issuer registration and operation history. The schema downgrade is guarded while issuer records exist. Keep the additive schema through application rollback and quiesce incoming issuer traffic first.

## Release boundaries

The guarantee covers authenticated deliveries of the same event in its registered scope. Distinct IDs or another source can describe the same real-world intention, and independent external writers can repeat the effect. The delivery contract carries no provider exactly-once guarantee. [Synthetic case note outcome assurance](case-assurance.md) uses the identity to assess independently read evidence for one narrowly defined outcome. Production issuer and reader custody, production egress enforcement, freshly packaged verifier validation, container vulnerability remediation, production dependency locking, existing unrelated Alembic drift, evidence-writer trust, retirement of the retained experiment, production fault and load testing, independent assessment, customer discovery and competitive benchmarking remain tracked release work.
