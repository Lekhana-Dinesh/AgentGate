# Synthetic case note outcome assurance

`case_note_effect.v1` is a test-only assessment of one enrolled `case.note_ready.v1` event and its governed GitHub issue comment. A result of `observed_consistent` means the authoritative event endpoint returned the correct immutable event twice and the independent GitHub verifier observed exactly one matching effect for the operation's sealed dispatch. The result applies to the recorded observation windows. It makes no assertion about current case status, completion of the wider workflow, who caused the event, or permanent visibility of the comment.

## Predicate and evidence

1. The tenant-qualified operation points to the consumed call and the authenticated event's issuer, namespace and UUID. The call points to that same operation in its persisted authorization binding. The retained GitHub verification binds the call, approval and terminal job through the dispatch cutoff seal. The descriptor's connector revision, repository and issue must match the issuer registration. A valid historical review receipt establishes that the current application signing key can compare the enrolled fingerprint. An unverifiable receipt leaves the assessment inconclusive.
2. A separate upstream reader uses the registered reader identity and credential version to read the historical event twice. Both authenticated snapshots must name the expected tenant, issuer, namespace, event UUID and reader version. The event type and exact untrimmed note must match the enrolled event's keyed fingerprint. An issuer delivery creates enrollment and supports replay deduplication. The evaluator establishes the source facts through the independent read path.
3. The verifier's trusted observation must match its terminal verification, matcher, configured reader, and exact-effect rules. The evaluator independently derives the expected marked body fingerprint from the observed note and compares it to the cutoff. The existing GitHub marker construction trims outer whitespace and adds the authorized marker. The upstream fingerprint still covers the original note exactly.
4. The evidence must pass freshness and binding checks at publication. A stable immutable note conflict, an affirmative GitHub mismatch or duplicate, or a conflict with the sealed expected effect can produce `observed_inconsistent` when supported by both fresh reads. Missing, hidden, malformed, partial, identity-mismatched or changing snapshots and unavailable readers result in uncertainty. An observation of `unknown` execution remains historical even when the composite predicate is satisfied.

The result records a predicate version, tenant-qualified operation and event identities, a reference to the existing downstream observation, reader versions, time bounds and fixed reasons. The upstream summary belongs to the assessment attempt. It carries no note, raw response or key. Audit records preserve state and reasons across attempts. The latest accepted attempt and any terminal assessment are available to tenant owners, admins and security reviewers through `GET /v1/operations/{tool_call_id}/case-assessment`. That route shares the existing verification read rate limit. There is no HTTP assessment-start or evidence-submission route.

## Reading the synthetic authority

The synthetic reader issues two GETs to the fixed TLS origin `https://case-authority.test` at `/v1/tenants/{tenant}/namespaces/{namespace}/events/{event}`. A trusted test network supplies that origin. No redirect, environment proxy, pagination, compressed response or caller-selected destination is accepted. Each response is capped at 32 KiB. The two-request attempt has an eight-second aggregate budget and a three-second per-operation HTTP timeout. The request bearer is `agcase1.<reader-uuid>.<version>.<key>`. Use independently random 32-byte lowercase hex keys for the issuer and reader, and never reuse retired keys.

Each response supplies the exact fields `tenant_id`, `issuer_id`, `namespace`, `reader_id`, `reader_version`, `nonce`, `snapshot_at` and `event`. The historical event has only `type`, `event_id` and `note`. The authority echoes the per-request `X-AgentGate-Read-Nonce` and gives the UTC read timestamp from its authoritative store. Mutable case state has no role in this resource. The test authority implements separate provider-side reader authentication and stores historical events independently from AgentGate's admissions. A timestamp and nonce rely on the honesty of that authority and its TLS endpoint.

## Freshness and lifecycle

- Database wall time defines claim, acceptance and presentation. The earliest of the upstream and downstream read starts must be less than 60 seconds before acceptance. Both upstream timestamps must fall between claim start minus two seconds and acceptance plus two seconds, in nondecreasing order. Keep database and authority clocks synchronized for this synthetic contract.
- A supported assessment expires two minutes after the earlier read start or at the downstream observation's expiry, whichever comes first. `state` is historical and `current_state` reports whether that recorded assessment still meets the evidence policy. Local rotation or revocation of either reader invalidates current support. Source expiry removes read access. A provider-side change after its last read can remain invisible until expiry. The reads have no common atomic snapshot.
- One assessment attaches to the consumed operation and existing verification. The operator can make at most three claims in two minutes. Each claim has a 15-second lease and a generation. Pending downstream verification consumes no upstream attempt. Retryable upstream uncertainty leaves the assessment pending within budget. A subsequent authorized invocation can recover an expired lease and use the next attempt. Terminal assessments have no refresh or retry reset.
- Claim and acceptance use separate PostgreSQL transactions. Acceptance rechecks local reader bindings, cutoff, consumed identity, observation reference and source retention. No database locks span provider requests. Publication and audit commit together. Local revocation, rotation, retention, or deletion that commits first prevents a stale claim from publishing a supported result. The original source-retention path removes the verification and cascades to its composite assessment while preserving the consumed identity ledger.
- Migration `0017_case_assurance` adds optional reader metadata to issuer rows and one assessment table with tenant-qualified foreign keys. Existing 0016 events require no backfill. Quiesce synthetic evaluation for rollback and retain the additive schema. Downgrade rejects retained assessments or provisioned reader identities, including revoked ones.

## Trusted operator and process boundaries

Enable `AGENTGATE_SYNTHETIC_CASE_ASSURANCE_ENABLED=true` along with synthetic business operations and independent execution verification in a disposable test environment on PostgreSQL `READ COMMITTED`. Use the trusted application operator command for reader provisioning. The packaged evaluator uses a separate login and only receives the versioned case reader key, two domain-specific comparison keys, the shared verification evidence key and the synthetic CA certificate. The verifier's credentials, grants and egress destination stay scoped to GitHub. [Packaged evaluator and rehearsal](../operations/case-assurance-rehearsal.md)

```text
python -m app.case_assurance_admin reader-set <tenant-uuid> <issuer-uuid> <reader-uuid> <expected-version>
python -m app.case_assurance_admin reader-revoke <tenant-uuid> <issuer-uuid> <reader-uuid> <expected-version>
python -m app.case_assurance_admin evaluate <tenant-uuid> <tool-call-uuid>
```

Provision through the trusted operator path, with the corresponding reader registered independently on the fake authority. An initial reader uses expected version 0. Rotation and revocation require the current version. Provide the raw reader key on stdin for `reader-set` and `evaluate`. No credential is required on stdin for revocation. Re-run `evaluate` after upstream visibility or lease recovery when it reports a pending state.

The issuer and authoritative case store, upstream reader, downstream execution worker, downstream verifier, evaluator and PostgreSQL infrastructure each remain trusted for their roles. The upstream reader and evaluator share a process because the predicate compares upstream responses in memory before publishing bounded evidence. The provider reader credential conveys no database access. The evaluator and GitHub verifier remain trusted in-tenant evidence publishers. A privileged application operator, database owner or infrastructure operator has broader access. These are independent authenticated observations, with no independent cryptographic attestation or provider exactly-once guarantee.

## Outstanding release work

- Validate the production API and verifier artifacts in the intended deployment environment. The packaged synthetic rehearsal covers a separate hash-locked test artifact.
- Remediate existing container vulnerabilities, resolve production API hash-locked dependencies and address unrelated Alembic drift and medium-confidence security findings.
- Resolve trusted evidence publication limitations and verify production issuer and reader credential custody and egress enforcement.
- Securely retire retained experiment containers under separate authorization.
- Execute production fault and load tests, validate backup restoration and stale-restore safety, and obtain independent security assessment.
- Continue customer discovery and competitive benchmarking.
