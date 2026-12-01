# Packaged synthetic case assurance

The rehearsal runs the packaged API, dispatcher, GitHub verifier, GitHub CONNECT relay, case evaluator, issuer, and two fake providers in disposable Docker processes. The package includes the application and migrations. The runtime mounts synthetic key files, certificates and database provisioning scripts. The public API remains opt-in and test-only for this predicate.

## Run

From the repository root, use the pinned Python image and sandbox hash lock to build the synthetic package, then run the rehearsal.

```powershell
docker build --build-context rehearsal=experiments/github-sandbox -f apps/api/Dockerfile.assurance -t agentgate-case-assurance:synthetic apps/api
powershell -NoProfile -File experiments/github-sandbox/rehearse-case-assurance.ps1
```

The runner prints the image ID, Python and PostgreSQL versions, selected dependency versions and machine-readable assertions. It uses fresh project names and ephemeral credentials, and removes its containers, volumes, network and credential directory. Keep the resulting local synthetic image for review. The rehearsal deliberately waits for real lease and evidence expiry.

The validated local image was `sha256:479e25fc66310f73a44eb28701cdfa6bc06de77a25088594339c9e18a76897f7` on Docker 29.4.3, with Python 3.12.16 and PostgreSQL 16.13. The defining event stored one comment, kept its historical execution at `unknown`, and reached `observed_consistent` on the second evaluator attempt after a hard kill. PostgreSQL rejected positive publication under the expired lease. The same rehearsal exercised wrong reader identity, a missing reader key, invalid database login, stale and conflicting evidence, redirects, provider unavailability, source deletion, reader revocation, and natural evidence expiry.

The API and issuer communicate on an internal control network. The dispatcher can reach the fake GitHub mutation endpoint on its private provider network. The verifier connects to PostgreSQL on its own network and to GitHub through the existing relay, which allows only `api.github.com:443`. The evaluator joins a separate PostgreSQL network and an internal two-peer network with the case authority at `case-authority.test:443`. There is no general outbound relay for the evaluator. The case authority sees only its versioned reader credential and fixture data. The evaluator and verifier run as UID 65532 with read-only roots and dropped capabilities. The verifier uses its existing small heartbeat tmpfs. The one-shot evaluator needs no writable mount.

Both provider connections use real TLS, with disposable trust anchors scoped to the relevant containers. The issuer-to-API control network and internal PostgreSQL links in this rehearsal use plaintext. Application clients use fixed GET paths and reject redirects. The GitHub relay restricts CONNECT destinations. The fake providers independently deny writes with reader credentials, and the fake GitHub installation-token endpoint verifies the disposable App JWT. Production egress and credential scopes require separate evidence.

## Database grants and operation

Migration `0018_case_evaluator` installs a PostgreSQL source projection function with public execution revoked and a lifecycle trigger. Run migrations and grant scripts as the owner of the trusted application schema and tables. Provision one fresh, non-inheriting login named `case_evaluator_<tenant UUID without hyphens>` per evaluator and install its policies transactionally. The grant script checks role attributes and membership. Install application policies for each legitimate non-owner application role before enabling row-level security.

```text
psql -X -1 -v ON_ERROR_STOP=1 -v schema=public -v app_role=<trusted-app-role> -v tenant_id=<tenant-uuid> -v evaluator_role=<dedicated-login> -f scripts/grant-case-evaluator-postgres.sql
```

| Surface | Evaluator permission |
| --- | --- |
| Source projection | EXECUTE only. Scope derives from the authenticated PostgreSQL session login. The function locks the tenant and retained source records in the application order. It returns only association, cutoff, review receipt, retention, reader binding and downstream observation fields needed by the predicate. |
| Case assessments | Tenant-scoped SELECT and INSERT. UPDATE is limited to assessment lifecycle and evidence columns. The trigger checks that a new assessment starts at attempt zero and binds a consumed event to its own verification. It enforces monotonic claims, rejects expired positive publication and blocks changes to terminal assessments. |
| Audit events | Tenant-scoped SELECT of ID, timestamp, sequence, hash and tenant columns for the chain. INSERT is scoped to system assessment start, result and lease-expiry events. Publication uses the same transactional chain lock as the API. |
| Remaining application tables | The dedicated login receives no direct table or column grants, including jobs, protected tool call payloads, connector configuration, issuer credentials, consumed operation rows and downstream observations. |

The evaluator login still trusts the evaluator as an in-tenant publisher. Direct SQL can create allowed audit events or fabricate in-tenant assessment material within a valid lifecycle transition. The controls fence scope and constrain updates. PostgreSQL owners and infrastructure administrators remain privileged.

Mount only the evaluator directory read-only at `/run/case-evaluator`. It contains `database-url`, `evidence-key`, `review-key`, `event-key`, `case-ca.pem`, and `readers/<reader_uuid_hex>_v<version>`. A trusted provisioner derives the two comparison keys together from the active application signing key using `review_receipt_key()` and `event_fingerprint_key()`. Stage the pair together and update it as a unit. Provision the reader binding using the trusted application operator path. The evaluator has no environment credential fallback. The shared evidence and comparison keys are sensitive symmetric keys and provide no independent attestation.

```text
python -m app.case_assurance_worker <call-uuid> <reader-uuid> <reader-version>
```

The command verifies the configured login and scope, loads the selected credential, and makes at most one charged attempt. Its JSON output includes historical state, current state, reason and attempts. Exit 1 indicates configuration, authorization or database failure. An inconclusive assessment is a successful invocation. A repeated invocation can recover a dead claim after lease expiry and within the existing budget. Use the authorized assessment read API and audit chain for historical and current evidence. A one-shot evaluator has invocation status and exit code in place of a persistent readiness probe. The GitHub verifier keeps its existing readiness check.
