# Governed GitHub issue comment sandbox

This experiment targets issue `1` in a dedicated repository named `agentgate-sandbox`. The synthetic run uses the fixture namespace `example-org/agentgate-sandbox`. A separately authorized live run requires the operator to select its own repository owner and provision GitHub credentials.

## What gets configured

The gateway operation is `comment_on_issue_or_pr`. The runner sends `POST /v1/gateway/tool-call` with `X-API-Key` and this request shape. `agent_id` and the marker come from the runner. The agent request omits user attribution.

```json
{
  "agent_id": "<generated agent ID>",
  "tool_name": "GitHubSandbox",
  "action_name": "comment_on_issue_or_pr",
  "original_intent": "Post one synthetic verification comment on the sandbox issue.",
  "arguments": {
    "repository": "example-org/agentgate-sandbox",
    "number": 1,
    "body": "AgentGate sandbox verification. Marker: <generated marker>"
  },
  "data_classifications": ["customer_visible"],
  "metadata": {"trace_finalize": true}
}
```

The setup command creates a fresh tenant, owner, and separate `security_reviewer` account. It registers a staging agent with only `GitHubSandbox` allowed and a one-day key scoped to `gateway:invoke`. Its explicit policy requires approval when **all** of `tool_name = GitHubSandbox`, `action_name = comment_on_issue_or_pr`, and `environment = staging` match. The approval API redacts comment bodies. After authenticating the reviewer and finding the pending approval, the local Docker operator command reads the protected arguments inside the API container and compares the entire payload with the expected repository, issue number, and comment. The comparison exposes no protected arguments in its output.

The connector uses `auth_mode=github_app`, numeric `app_id` and `installation_id`, `private_key_env_var=AGENTGATE_GITHUB_APP_PRIVATE_KEY`, and a repository allowlist with one entry. Live execution uses `https://api.github.com`. The worker mounts the PEM read-only at `/run/secrets/github-app-key` and loads it into the worker process environment. AgentGate signs an App JWT, exchanges it for an installation token, and sends one `POST /repos/{owner}/agentgate-sandbox/issues/1/comments`. Successful responses return a comment ID. The adapter uses a single attempt for the write and declines mutation redirects.

## Local boundaries

| Component | Network and credentials |
| --- | --- |
| Agent | One-shot container on the internal `control` network. It can reach the API and receives only the agent ID and invocation key on stdin. |
| API | Internal `control` and `data` networks. It can reach PostgreSQL and has no provider network or GitHub credential. Use `docker compose exec` for the operator commands. |
| Worker | Internal `data` and `provider` networks. It can reach PostgreSQL and the proxy or synthetic fixture. It is the only service with the PEM mount. |
| Observer | One-shot container on the internal `provider` network. Live read-back receives a separate read-only token on stdin. It has no access to the AgentGate API, database, or PEM. |
| Live proxy | The sole service on `uplink`. It accepts HTTP `CONNECT` only for `api.github.com:443` and tunnels TLS bytes. GitHub TLS verification stays in the clients. |

The Compose topology blocks direct external routes from the agent, API, worker, and observer. No service publishes a host port. The proxy enforces a destination host and port. GitHub App installation scope and the connector repository allowlist constrain the repository separately. Issue `1` is checked by the review command and bound into each approval. The proxy sees encrypted bytes, so repository paths are outside its enforcement scope. This lab assumes a trusted Docker host and administrators, who can inspect or change containers and networks. Compose file secrets are read-only mounts from your workstation. Protect the source file and its backups accordingly.

## 1. Start a synthetic rehearsal in PowerShell

Start Docker Desktop, confirm `docker compose version` works, then open PowerShell at the AgentGate repository root. Keep the same shell open so the local session variables are available. `--env-file .env.example` avoids automatically loading a personal checkout `.env` file.

```powershell
. .\experiments\github-sandbox\commands.ps1
function New-SandboxLocalValue {
    [guid]::NewGuid().ToString('N') + [guid]::NewGuid().ToString('N')
}
function Read-SandboxSecret($Prompt) {
    [System.Net.NetworkCredential]::new('', (Read-Host $Prompt -AsSecureString)).Password
}
$env:SANDBOX_IMAGE = 'agentgate-github-sandbox:local'
$env:SANDBOX_MODE = 'synthetic'
$env:SANDBOX_SIGNING_KEY = New-SandboxLocalValue
$env:SANDBOX_DB_PASSWORD = New-SandboxLocalValue
$env:SANDBOX_BOOTSTRAP_TOKEN = New-SandboxLocalValue
$folder = New-Item -ItemType Directory -Force .tmp/github-sandbox
$env:SANDBOX_GITHUB_APP_KEY_FILE = Join-Path $folder.FullName 'fixture.pem'
$compose = @('--env-file', '.env.example', '-f', 'experiments/github-sandbox/compose.yml', '-p', 'agentgate-comment-synthetic', '--profile', 'synthetic')

docker compose @compose build --pull --no-cache api
if ($LASTEXITCODE -ne 0) { throw 'Build failed' }
docker image inspect --format '{{.Id}} {{.Os}}/{{.Architecture}}' $env:SANDBOX_IMAGE
docker run --rm --network none $env:SANDBOX_IMAGE python -VV
docker run --rm --network none $env:SANDBOX_IMAGE python -m pip --version
docker run --rm --network none $env:SANDBOX_IMAGE python -m pip check
docker run --rm --network none $env:SANDBOX_IMAGE python -m pip freeze
docker run --rm --network none $env:SANDBOX_IMAGE python -c "from cryptography.hazmat.primitives.asymmetric import rsa; from cryptography.hazmat.primitives import serialization as s; print(rsa.generate_private_key(public_exponent=65537,key_size=2048).private_bytes(s.Encoding.PEM,s.PrivateFormat.TraditionalOpenSSL,s.NoEncryption()).decode())" |
    Set-Content -LiteralPath $env:SANDBOX_GITHUB_APP_KEY_FILE -Encoding ascii
if ($LASTEXITCODE -ne 0) { throw 'Synthetic key generation failed' }
docker compose @compose up --no-build -d --wait api worker fixture
if ($LASTEXITCODE -ne 0) { throw 'Startup failed' }
docker compose @compose ps -a
```

The sandbox uses a digest-pinned Python 3.12 base and a wheel SHA-256 lock for `linux/amd64` in `apps/api/constraints/sandbox-linux-py312.txt`. Both API images bootstrap the installer from `apps/api/constraints/python-install-tools.txt`. Sandbox runtime installation forbids extra dependency resolution and runs `pip check`. Changing the architecture requires regenerating and validating the wheel lock for that target. This runtime lock applies to the sandbox only. PostgreSQL is also pinned by digest. Compare the installed versions with the lock. Record the app image ID, Git revision and working-tree changes, plus the hashes of the locks and the two read-only mounted experiment scripts. Application code and migrations run from the image itself. For an offline replay, choose an already validated image and use `up --no-build`. Report that replay separately from a clean rebuild.

PostgreSQL should be healthy, `migrate` should exit `0`, the API should be healthy, and the worker and fixture should be running. Initialize this fresh database once. Pick distinct local passwords of at least 12 characters and have the reviewer enter their own password. The setup result contains the raw agent key. Keep it in the variable and avoid printing it or enabling a terminal transcript for this session.

```powershell
$setup = @{
    owner_password = Read-SandboxSecret 'New sandbox owner password'
    reviewer_password = Read-SandboxSecret 'New sandbox reviewer password'
} | ConvertTo-Json -Compress
try {
    $agent = Invoke-SandboxJson -Arguments (@('compose') + $compose + @('exec','-T','api','python','/experiment/sandbox.py','setup','12345','67890')) -InputJson $setup
} finally { Remove-Variable setup }

$proposal = Invoke-SandboxJson -Arguments (@('compose') + $compose + @('run','--rm','--no-deps','-T','agent')) -InputJson ($agent | ConvertTo-Json -Compress)
$proposal
docker compose @compose run --rm --no-deps -T observer $proposal.marker

$review = @{ password = Read-SandboxSecret 'Reviewer password for this comment' } | ConvertTo-Json -Compress
try {
    $receipt = Invoke-SandboxJson -Arguments (@('compose') + $compose + @('exec','-T','api','python','/experiment/sandbox.py','review',$proposal.tool_call_id,$proposal.marker)) -InputJson $review
} finally { Remove-Variable review }
$receipt
docker compose @compose run --rm --no-deps -T observer $proposal.marker --comment-id $receipt.comment_id
```

Before approval the observer reports `unresolved` because no matching comment exists. After approval expect `confirmed_success`, `attempts: 1`, and `can_retry: false`. Read-back should report `one_match` with `receipt_id_matches: true`.

### Deliberately lose the synthetic response

```powershell
$lost = Invoke-SandboxJson -Arguments (@('compose') + $compose + @('run','--rm','--no-deps','-T','agent','--lost-response')) -InputJson ($agent | ConvertTo-Json -Compress)
$review = @{ password = Read-SandboxSecret 'Reviewer password for the lost-response rehearsal' } | ConvertTo-Json -Compress
try {
    $lostReceipt = Invoke-SandboxJson -Arguments (@('compose') + $compose + @('exec','-T','api','python','/experiment/sandbox.py','review',$lost.tool_call_id,$lost.marker)) -InputJson $review
} finally { Remove-Variable review }
$lostReceipt
docker compose @compose run --rm --no-deps -T observer $lost.marker
```

The fixture stores the comment and closes the connection before sending a response. Expect terminal job status `failed` with `execution_outcome: unknown`, one attempt, and `can_retry: false`. The observer should find exactly one comment by marker, exact body, and App bot login. The fixture simulates GitHub with local credentials. A live submission can still encounter a naturally lost response, which uses the same read-back procedure.

When finished with this disposable rehearsal, use `docker compose @compose down --volumes` only while `$compose` points to `agentgate-comment-synthetic` with the `synthetic` profile. The fixture comments disappear with its container. Remove the synthetic PEM from `.tmp/github-sandbox` when you no longer need it. Keep the live database and its volume out of this cleanup command.

## 2. Create and restrict the GitHub credentials manually

1. Sign in to the account that owns the dedicated `agentgate-sandbox` repository. Under **Settings → Developer settings → GitHub Apps**, select **New GitHub App**. Use a distinct App name, the sandbox repository URL as the homepage, and choose **Only on this account**. Leave callback and OAuth options unused and clear **Active** under **Webhook**. [Register a GitHub App](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/registering-a-github-app)
2. Under **Repository permissions**, set **Issues → Read and write**. Keep the mandatory **Metadata → Read-only** permission and leave other permissions and event subscriptions unset. Record the numeric **App ID** and the App slug. The expected author is normally `<app-slug>[bot]`. [GitHub issue comment permissions](https://docs.github.com/en/rest/issues/comments)
3. From the App settings, choose **Install App → Install**, select **Only select repositories**, and choose only **agentgate-sandbox**. Record the numeric installation ID from the installation settings URL ending in `/settings/installations/<id>`. Verify the selected repository in the installation settings before continuing. [Install your own GitHub App](https://docs.github.com/en/apps/using-github-apps/installing-your-own-github-app)
4. Generate one private key from the App settings. Move the downloaded PEM out of Downloads into a private local directory outside the checkout, such as `%LOCALAPPDATA%\AgentGate\SandboxSecrets`. Use Windows file properties under **Security** to restrict access to your account and trusted system administrators. Avoid synced folders and source control. Keep the path available to Docker Desktop and point Compose at it. [Manage GitHub App private keys](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/managing-private-keys-for-github-apps)
5. For independent read-back, use a GitHub account with access to that repository and create a **fine-grained personal access token** under **Settings → Developer settings → Personal access tokens**. Set a short expiration, choose the repository owner as resource owner, select only `agentgate-sandbox`, and grant **Issues → Read-only** and mandatory Metadata read. Keep this token in a password manager. The observer needs only this token. [Fine-grained personal access tokens](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens)

## 3. Set up and execute the live sandbox

Use a distinct project and fresh local values. Repeat the PowerShell helper definitions and load `commands.ps1` from step 1 if you opened a new shell. In a new shell, also set `SANDBOX_IMAGE` to `agentgate-github-sandbox:local`.

```powershell
$env:SANDBOX_MODE = 'live'
$env:SANDBOX_REPOSITORY = Read-Host 'Dedicated GitHub repository as owner/agentgate-sandbox'
$env:SANDBOX_SIGNING_KEY = New-SandboxLocalValue
$env:SANDBOX_DB_PASSWORD = New-SandboxLocalValue
$env:SANDBOX_BOOTSTRAP_TOKEN = New-SandboxLocalValue
$pem = Read-Host 'Absolute path to the GitHub App PEM outside this repository'
$env:SANDBOX_GITHUB_APP_KEY_FILE = (Resolve-Path -LiteralPath $pem).Path
$appId = Read-Host 'Numeric GitHub App ID'
$installationId = Read-Host 'Numeric GitHub App installation ID'
$bot = Read-Host 'Expected GitHub App author login including [bot]'
$compose = @('--env-file', '.env.example', '-f', 'experiments/github-sandbox/compose.yml', '-p', 'agentgate-comment-live', '--profile', 'live')

docker compose @compose up --no-build -d --wait api worker egress
if ($LASTEXITCODE -ne 0) { throw 'Startup failed' }
$setup = @{
    owner_password = Read-SandboxSecret 'New sandbox owner password'
    reviewer_password = Read-SandboxSecret 'New sandbox reviewer password'
} | ConvertTo-Json -Compress
try {
    $agent = Invoke-SandboxJson -Arguments (@('compose') + $compose + @('exec','-T','api','python','/experiment/sandbox.py','setup',$appId,$installationId)) -InputJson $setup
} finally { Remove-Variable setup }
$proposal = Invoke-SandboxJson -Arguments (@('compose') + $compose + @('run','--rm','--no-deps','-T','agent')) -InputJson ($agent | ConvertTo-Json -Compress)
$proposal
```

Startup, setup, and proposal create local records. Before approving, require a successful read with the independent token and two consistent listings with zero matching comments. Stop if there is a permission error, incomplete scan, or any evidence of a match.

```powershell
$read = @{ token = Read-SandboxSecret 'Independent read-only GitHub token' } | ConvertTo-Json -Compress
try {
    $preflight = Invoke-SandboxJson -Arguments (@('compose') + $compose + @('run','--rm','--no-deps','-T','observer',$proposal.marker,'--expected-author',$bot)) -InputJson $read
    if ($preflight.observation -ne 'unresolved') { throw 'Read-back preflight failed or the marker already exists' }
} finally { Remove-Variable read }
```

The next command authorizes the external write. Have the independent reviewer run it using their own password.

```powershell
$review = @{ password = Read-SandboxSecret 'Independent reviewer password' } | ConvertTo-Json -Compress
try {
    $receipt = Invoke-SandboxJson -Arguments (@('compose') + $compose + @('exec','-T','api','python','/experiment/sandbox.py','review',$proposal.tool_call_id,$proposal.marker)) -InputJson $review
} finally { Remove-Variable review }
$receipt
```

The observer always lists the comments on issue `1` and checks the exact body and bot login. If the worker returned a comment ID, the observer also verifies that ID and the issue URL via a separate `GET`. Use the same read-back block without a comment ID for an unknown outcome or interrupted local review poll.

```powershell
$lookup = @()
if ($receipt.comment_id) { $lookup = @('--comment-id', [string]$receipt.comment_id) }
$read = @{ token = Read-SandboxSecret 'Independent read-only GitHub token' } | ConvertTo-Json -Compress
try {
    $observation = Invoke-SandboxJson -Arguments (@('compose') + $compose + @('run','--rm','--no-deps','-T','observer',$proposal.marker,'--expected-author',$bot) + $lookup) -InputJson $read
} finally { Remove-Variable read }
$observation
```

Check `observation` even when the observer process succeeds. `one_match` means two complete, consistent listings contain one exact match. A supplied receipt must agree with both listings. `unresolved` means those listings contain no match and leaves the outcome unknown. `mismatch` identifies conflicting effect identity, and `duplicate_matches` identifies distinct matching comment IDs. `permission_error` identifies denied authentication or authorization. `inconclusive` covers timeouts, hidden resources, repeated IDs across pages, incomplete scans, and changing listings. Agreement across scans provides point-in-time evidence. GitHub pagination does not provide an atomic snapshot. If approval fails or its output is lost, inspect the existing attempt and use marker read-back. A fresh proposal would be a distinct approval and could produce a second comment. GitHub's create-comment endpoint has no documented idempotency key. [GitHub issue comment API](https://docs.github.com/en/rest/issues/comments)

## 4. Retain evidence and retire credentials

Export only the proposal, preflight, execution receipt, and observer result to a private directory outside the checkout. Exclude `$agent`, password and token variables, environment dumps, Docker inspect output, and raw request headers. Mark any manually transcribed output as transcribed. Keep private URLs and identifiers out of publication and review captures. Clear local agent and secret variables when done. Secure prompts avoid interactive echo. The commands still pass plaintext to the local process over stdin, so use a trusted workstation with transcription and shell debugging off.

`docker compose @compose stop` stops the live sandbox and preserves its database. A stopped container can still retain configuration, including the lab signing key and database credentials in its environment and the worker PEM's mount metadata. Restrict Docker access. Inventory remaining containers and the volume by exact project label using `docker ps -a --filter label=com.docker.compose.project=agentgate-comment-live` and `docker volume ls --filter label=com.docker.compose.project=agentgate-comment-live`. Use allowlisted formats for screenshots or exports. Container configuration dumps are sensitive.

When an authorized operator has captured the required metadata and arranged access to the retained database, they can remove the stopped containers by their verified IDs using `docker rm <id>` without `-v`. Keep the named volume and any authorized backup under restricted storage. Record the retention owner, expiry, and key handling separately. Never recreate a revoked provider credential to recover this evidence. Retire the observer token, uninstall the experiment App, and remove the PEM and temporary local secrets when closing the experiment.
