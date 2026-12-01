param([string]$RuntimeImage = 'agentgate-api:baseline-tests-fixed', [switch]$Full)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'commands.ps1')
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$project = 'agentgate-verifier-rehearsal-' + [guid]::NewGuid().ToString('N').Substring(0,10)
$folder = (New-Item -ItemType Directory -Path (Join-Path $root ".tmp/$project")).FullName
$dataNetwork = "$project-db"
function Invoke-Docker([string[]]$Arguments) {
    & docker @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Docker command failed ($LASTEXITCODE)." }
}
function New-LocalValue { [guid]::NewGuid().ToString('N') + [guid]::NewGuid().ToString('N') }
$env:REHEARSAL_DIR = $folder
$env:SANDBOX_MODE = 'synthetic'
$env:SANDBOX_REPOSITORY = ''
$env:SANDBOX_IMAGE = $RuntimeImage
$env:AGENTGATE_API_IMAGE = $RuntimeImage
$env:SANDBOX_SIGNING_KEY = New-LocalValue
$env:SANDBOX_DB_PASSWORD = New-LocalValue
$env:SANDBOX_BOOTSTRAP_TOKEN = New-LocalValue
$env:SANDBOX_GITHUB_APP_KEY_FILE = Join-Path $folder 'app-key.pem'
$env:AGENTGATE_VERIFIER_DATA_NETWORK = $dataNetwork
$env:AGENTGATE_VERIFIER_SECRETS_DIR = Join-Path $folder 'verifier'
$env:AGENTGATE_EXECUTION_VERIFICATION_ENABLED = 'true'
$env:AGENTGATE_VERIFIER_TENANT_ID = ''
$env:REHEARSAL_EVIDENCE_KEY = New-LocalValue
$env:COMPOSE_PROFILES = 'synthetic,verification'
$compose = @('--env-file','.env.example','-p',$project,'-f','experiments/github-sandbox/compose.yml',
    '-f','deploy/verifier/compose.yml','-f','experiments/github-sandbox/verifier-rehearsal.yml')
$harness = '/experiment/verifier_rehearsal.py'
function Invoke-LabJson([string]$Service, [string[]]$Command, [string]$InputJson) {
    $argsList = @('compose') + $compose + @('exec','-T',$Service,'python',$harness) + $Command
    if ($PSBoundParameters.ContainsKey('InputJson')) {
        Invoke-SandboxJson -Arguments $argsList -InputJson $InputJson
    } else { Invoke-SandboxJson -Arguments $argsList }
}
function Start-Reader {
    try {
        Invoke-Docker (@('compose') + $compose + @('up','--no-build','--pull','never','-d','--wait','--wait-timeout','40','verifier'))
    } catch {
        docker compose @compose logs --tail 12 verifier
        docker inspect --format '{{json .State.Health}}' "$project-verifier-1"
        throw
    }
}
function Stop-Reader {
    Invoke-Docker (@('compose') + $compose + @('stop','verifier'))
}
function Assert-Rejected([string]$Override) {
    $ErrorActionPreference = 'Continue'
    $output = & docker compose @compose run --rm --no-deps -T -e $Override verifier 2>&1
    if ($LASTEXITCODE -eq 0 -or ($output -join ' ') -notmatch 'verification is disabled|dedicated verifier PostgreSQL|could not validate') {
        throw 'Invalid configuration did not fail closed.'
    }
}
Push-Location $root
$networkCreated = $false
try {
    # Guard the disposable topology before starting any service.
    $resolved = (Invoke-Docker (@('compose') + $compose + @('config','--format','json'))) |
        python -c "import json,sys; d=json.load(sys.stdin); print(json.dumps(dict(networks=d['networks'], services=dict(verifier=dict(networks=d['services']['verifier']['networks'])))))" |
        ConvertFrom-Json
    foreach ($name in 'control','data','provider','verifier-proxy','verifier-uplink') {
        if (-not $resolved.networks.$name.internal) { throw "Synthetic network must be internal: $name" }
    }
    if (($resolved.services.verifier.networks.PSObject.Properties.Name | Sort-Object) -join ',' -ne 'verifier-data,verifier-proxy') {
        throw 'Unexpected verifier network attachments.'
    }
    Remove-Variable resolved
    Invoke-Docker @('network','create','--internal',$dataNetwork) | Out-Null
    $networkCreated = $true
    Invoke-Docker @('run','--rm','--pull','never','--network','none','--mount',"type=bind,source=$folder,target=/output",
        '--mount',"type=bind,source=$root/experiments/github-sandbox,target=/experiment,readonly",
        $RuntimeImage,'python',$harness,'generate')
    $verifierPassword = New-LocalValue
    $null = Set-Content -Encoding ascii -LiteralPath (Join-Path $folder 'verifier/database-url') -Value "postgresql+psycopg://rehearsal_verifier:$verifierPassword@postgres:5432/sandbox"
    $null = Set-Content -Encoding ascii -LiteralPath (Join-Path $folder 'verifier/bad-database-url') -Value "postgresql+psycopg://rehearsal_invalid:synthetic@postgres:5432/sandbox"
    $null = Set-Content -Encoding ascii -LiteralPath (Join-Path $folder 'verifier/evidence-key') -Value $env:REHEARSAL_EVIDENCE_KEY
    Invoke-Docker (@('compose') + $compose + @('up','--no-build','--pull','never','-d','--wait','--wait-timeout','45','api','worker','fixture'))
    $passwords = @{owner_password=New-LocalValue; reviewer_password=New-LocalValue}
    $identity = Invoke-LabJson -Service api -Command @('setup') -InputJson ($passwords | ConvertTo-Json -Compress)
    $env:AGENTGATE_VERIFIER_TENANT_ID = $identity.tenant_id
    $drive = @{agent_id=$identity.agent_id; api_key=$identity.api_key; reviewer_password=$passwords.reviewer_password} | ConvertTo-Json -Compress
    "CREATE ROLE rehearsal_verifier LOGIN PASSWORD '$verifierPassword';" |
        docker compose @compose exec -T postgres psql -X -q -v ON_ERROR_STOP=1 -U sandbox -d sandbox
    if ($LASTEXITCODE) { throw 'Could not create the synthetic role.' }
    Invoke-Docker (@('compose') + $compose + @('exec','-T','postgres','psql','-X','-q','-1','-v','ON_ERROR_STOP=1',
        '-U','sandbox','-d','sandbox','-v','schema=public','-v','verifier_role=rehearsal_verifier',
        '-v','app_role=sandbox',"-v","tenant_id=$($identity.tenant_id)",'-f','/rehearsal/grants.sql','-f','/rehearsal/scope.sql')) | Out-Null
    Invoke-LabJson -Service api -Command @('enroll','1','on') | Out-Null
    Assert-Rejected 'AGENTGATE_EXECUTION_VERIFICATION_ENABLED=false'
    Assert-Rejected 'AGENTGATE_VERIFIER_DATABASE_URL_FILE=/run/verifier-secrets/missing'
    Assert-Rejected 'AGENTGATE_VERIFIER_DATABASE_URL_FILE=/run/verifier-secrets/bad-database-url'
    'Disabled rollout and missing/invalid database credentials rejected.'
    Start-Reader
    $links = (Invoke-Docker @('network','inspect','--format','{{json .Containers}}',"${project}_verifier-uplink")) | ConvertFrom-Json
    $fixtureLink = $links.PSObject.Properties | ForEach-Object Value | Where-Object Name -eq "$project-fixture-1"
    if (-not $fixtureLink.IPv4Address) { throw 'Missing fake provider network address.' }
    $fixtureIp = $fixtureLink.IPv4Address.Split('/')[0]
    Invoke-LabJson -Service verifier -Command @('probe',$fixtureIp)
    $first = Invoke-LabJson -Service api -Command @('drive','created') -InputJson $drive
    Invoke-LabJson -Service api -Command @('drive','observed_success',$first.call_id) -InputJson $drive
    if ((Invoke-LabJson -Service fixture -Command @('mutations')).mutations -ne 1) { throw 'Expected exactly one provider effect.' }
    Invoke-LabJson -Service api -Command @('metrics') | Out-Null
    'Exactly one mutation persisted; original outcome unknown; independent evidence and audit committed.'
    if ($Full) {
        Invoke-LabJson -Service api -Command @('enroll','2','on') | Out-Null
        $historical = Invoke-LabJson -Service api -Command @('drive','observed_success',$first.call_id) -InputJson $drive
        if ($historical.attempts -ne 1) { throw 'Rotation modified historical attempt count.' }
        Invoke-LabJson -Service api -Command @('drive','observed_success') -InputJson $drive
        Invoke-LabJson -Service api -Command @('enroll','3','on') | Out-Null
        $wrong = Invoke-LabJson -Service api -Command @('drive','inconclusive') -InputJson $drive
        if ($wrong.reason -ne 'reader_identity_conflict' -or $wrong.attempts -ne 1) { throw 'Wrong reader did not fail closed.' }
        Invoke-LabJson -Service api -Command @('enroll','4','on') | Out-Null
        $down = Invoke-LabJson -Service api -Command @('drive','inconclusive') -InputJson $drive
        if ($down.reason -ne 'provider_unavailable' -or $down.attempts -ne 3) { throw 'Unavailable provider exceeded or skipped its budget.' }
        'Rotation, wrong numeric identity and provider failure budget passed.'
        Invoke-LabJson -Service api -Command @('arm-recovery-fault') | Out-Null
        Invoke-LabJson -Service api -Command @('enroll','5','on') | Out-Null
        $recovery = Invoke-LabJson -Service api -Command @('drive','created') -InputJson $drive
        Invoke-LabJson -Service api -Command @('wait-claim',$recovery.call_id) | Out-Null
        Invoke-Docker (@('compose') + $compose + @('kill','verifier'))
        Start-Reader
        $recovered = Invoke-LabJson -Service api -Command @('drive','observed_success',$recovery.call_id) -InputJson $drive
        if ($recovered.attempts -ne 2 -or $recovered.expired_leases -ne 1) {
            throw "Expected two attempts and one expired lease. Got $($recovered.attempts) attempts and $($recovered.expired_leases) expired leases."
        }
        'Hard restart recovered one expired lease and consumed two attempts.'
        Invoke-LabJson -Service api -Command @('enroll','6','on') | Out-Null
        $revoke = Invoke-LabJson -Service api -Command @('drive','revoke_claim') -InputJson $drive
        $revoked = Invoke-LabJson -Service api -Command @('drive','cancelled',$revoke.call_id) -InputJson $drive
        if ($revoked.reason -ne 'reader_binding_changed') { throw 'Revocation did not fence late evidence.' }
        Stop-Reader
        if ((Invoke-LabJson -Service fixture -Command @('mutations')).mutations -ne 6) { throw 'Unexpected mutation count after negative cases.' }
        'Rotation, wrong identity, budget exhaustion, crash recovery and in-flight revocation passed.'
    }
} finally {
    try {
        if ($networkCreated) {
            Invoke-Docker (@('compose') + $compose + @('down','--volumes'))
            Invoke-Docker @('network','rm',$dataNetwork)
        }
    } finally {
        Pop-Location
    }
}
