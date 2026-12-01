param([string]$RuntimeImage = 'agentgate-case-assurance:synthetic')
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'commands.ps1')
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$project = 'agentgate-case-packaged-' + [guid]::NewGuid().ToString('N').Substring(0,10)
$scratch = (New-Item -ItemType Directory -Force -Path (Join-Path $root '.tmp')).FullName
$folder = (New-Item -ItemType Directory -Path (Join-Path $scratch $project)).FullName
$dataNetwork = "$project-verifier-db"
function Invoke-Docker([string[]]$Arguments) {
    & docker.exe @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Docker command failed ($LASTEXITCODE)." }
}
function New-Value { [guid]::NewGuid().ToString('N') + [guid]::NewGuid().ToString('N') }
function Emit($Value) { $Value | ConvertTo-Json -Compress -Depth 6 | Write-Output }
$env:REHEARSAL_DIR = $folder
$env:SANDBOX_MODE = 'synthetic'
$env:SANDBOX_REPOSITORY = ''
$env:SANDBOX_IMAGE = $RuntimeImage
$env:AGENTGATE_API_IMAGE = $RuntimeImage
$env:SANDBOX_SIGNING_KEY = New-Value
$env:SANDBOX_DB_PASSWORD = New-Value
$env:SANDBOX_BOOTSTRAP_TOKEN = New-Value
$env:SANDBOX_GITHUB_APP_KEY_FILE = Join-Path $folder 'app-key.pem'
$env:AGENTGATE_VERIFIER_DATA_NETWORK = $dataNetwork
$env:AGENTGATE_VERIFIER_SECRETS_DIR = Join-Path $folder 'verifier'
$env:AGENTGATE_EXECUTION_VERIFICATION_ENABLED = 'true'
$env:AGENTGATE_VERIFIER_TENANT_ID = ''
$env:CASE_TENANT_ID = ''
$env:REHEARSAL_EVIDENCE_KEY = New-Value
$env:COMPOSE_PROFILES = 'synthetic,verification,case-client'
$compose = @('--env-file','.env.example','-p',$project,'-f','experiments/github-sandbox/compose.yml',
    '-f','deploy/verifier/compose.yml','-f','experiments/github-sandbox/case-rehearsal.yml')
$harness = '/experiment/case_rehearsal.py'
function Invoke-Lab([string[]]$Command, $InputData) {
    $arguments = @('compose') + $compose + @('exec','-T','api','python',$harness) + $Command
    if ($PSBoundParameters.ContainsKey('InputData')) {
        Invoke-SandboxJson -Arguments $arguments -InputJson ($InputData | ConvertTo-Json -Depth 6 -Compress)
    } else { Invoke-SandboxJson -Arguments $arguments }
}
function Invoke-Oneshot([string]$Service, [string[]]$Command, [string[]]$Options = @()) {
    Invoke-SandboxJson -Arguments (@('compose') + $compose + @('run','--rm','--no-deps','-T') +
        $Options + @($Service) + $Command)
}
function Psql-Arguments([string[]]$Options) {
    @('compose') + $compose + @('exec','-T','postgres','psql','-X','-q','-1','-v','ON_ERROR_STOP=1',
        '-U','sandbox','-d','sandbox','-v','schema=public','-v','app_role=sandbox',
        '-v',"tenant_id=$env:CASE_TENANT_ID") + $Options
}
function New-Case([string]$Mode) {
    $enrolled = Invoke-Oneshot issuer @($Mode,'new')
    $proposalData = @{agents=$identity.agents; reviewer_password=$passwords.reviewer_password;
        operation_id=$enrolled.operation_id; event=$issuerFixture.events.$Mode}
    $receipt = Invoke-Lab @('propose') $proposalData
    $repeat = Invoke-Oneshot issuer @($Mode,'consumed')
    if ($repeat.operation_id -ne $enrolled.operation_id) { throw 'Consumed identity changed.' }
    @{call=$receipt.call_id; operation=$enrolled.operation_id; event=$proposalData.event.event_id}
}
function Evaluate($Case) { Invoke-Oneshot evaluator @($Case.call,$caseFixture.reader_id,'1') }
function Start-Evaluation($Case, [string]$Suffix) {
    $name = "$project-evaluator-$Suffix"
    Invoke-Docker (@('compose') + $compose + @('run','--no-deps','-T','-d','--name',$name,'evaluator',
        $Case.call,$caseFixture.reader_id,'1')) | Out-Null
    return $name
}
function Finish-Evaluation([string]$Name, [int]$Code = 0) {
    $exited = Invoke-Docker @('wait',$Name)
    if ($exited -ne "$Code") { throw "Evaluator exited with $exited rather than $Code." }
    Invoke-Docker @('logs',$Name)
    Invoke-Docker @('rm',$Name) | Out-Null
}
function Get-Mutations {
    (Invoke-SandboxJson -Arguments (@('compose') + $compose +
        @('exec','-T','fixture','python','/experiment/verifier_rehearsal.py','mutations'))).mutations
}

Push-Location $root
$networkCreated = $false
try {
    Invoke-Docker @('image','inspect','--format','artifact={{.Id}}',$RuntimeImage)
    Invoke-Docker @('run','--rm','--pull','never','--network','none',$RuntimeImage,'python','-VV')
    Invoke-Docker @('run','--rm','--pull','never','--network','none',$RuntimeImage,'python','-m','pip','check')
    Invoke-Docker @('run','--rm','--pull','never','--network','none',$RuntimeImage,'python','-c',
        "from importlib.metadata import version; print({name:version(name) for name in ('httpx','psycopg','SQLAlchemy','alembic','fastapi','uvicorn')})")
    Invoke-Docker @('network','create','--internal',$dataNetwork) | Out-Null
    $networkCreated = $true
    $env:AGENTGATE_SECRET_KEY = $env:SANDBOX_SIGNING_KEY
    Invoke-Docker @('run','--rm','--pull','never','--network','none','--mount',"type=bind,source=$folder,target=/output",
        '-e','AGENTGATE_SECRET_KEY','-e','REHEARSAL_EVIDENCE_KEY',$RuntimeImage,'python',$harness,'generate')
    Remove-Item Env:AGENTGATE_SECRET_KEY
    $resolved = (Invoke-Docker (@('compose') + $compose + @('config','--format','json'))) |
        py -c "import json,sys; d=json.load(sys.stdin); print(json.dumps(dict(networks=d['networks'], services={name:{k:s.get(k,{}) for k in ('networks','volumes')} for name,s in d['services'].items()})))" |
        ConvertFrom-Json
    $services = 'migrate','api','worker','fixture','verifier','verifier-egress','case-authority','issuer','evaluator','postgres'
    foreach ($service in $services) {
        $entry = $resolved.services.$service
        foreach ($net in $entry.networks.PSObject.Properties.Name) {
            if ($net -ne 'verifier-data' -and -not $resolved.networks.$net.internal) { throw 'Unexpected public network.' }
        }
        foreach ($volume in $entry.volumes) {
            if ($volume.type -eq 'bind' -and ($volume.target -like '/app*' -or $volume.target -like '/experiment*')) {
                throw 'Application source mount is prohibited.'
            }
        }
    }
    $expectedNetworks = @{evaluator='case-provider,evaluator-data';issuer='control';worker='data,provider';
        verifier='verifier-data,verifier-proxy';'case-authority'='case-provider'}
    foreach ($pair in $expectedNetworks.GetEnumerator()) {
        if ((($resolved.services.($pair.Key).networks.PSObject.Properties.Name | Sort-Object) -join ',') -ne $pair.Value) {
            throw 'Unexpected rehearsal topology.'
        }
    }
    Remove-Variable resolved
    Invoke-Docker (@('compose') + $compose + @('up','--no-build','--pull','never','-d','--wait','--wait-timeout','40',
        'api','worker','fixture'))
    Invoke-Docker (@('compose') + $compose + @('exec','-T','postgres','postgres','--version'))
    $issuerFixture = Get-Content -Raw -LiteralPath (Join-Path $folder 'issuer/fixture.json') | ConvertFrom-Json
    $caseFixture = Get-Content -Raw -LiteralPath (Join-Path $folder 'case-provider/fixture.json') | ConvertFrom-Json
    $passwords = @{owner_password=New-Value;reviewer_password=New-Value}
    $identity = Invoke-Lab @('setup') ($passwords + @{issuer_id=$issuerFixture.issuer_id;issuer_key=$issuerFixture.issuer_key;
        reader_id=$caseFixture.reader_id;reader_key=$caseFixture.reader_key})
    $env:CASE_TENANT_ID = $identity.tenant_id
    $env:AGENTGATE_VERIFIER_TENANT_ID = $identity.tenant_id
    $role = 'case_evaluator_' + $identity.tenant_id.Replace('-','')
    $evalPassword = New-Value
    $verifierPassword = New-Value
    $psql = Psql-Arguments @()
    "CREATE ROLE $role LOGIN PASSWORD '$evalPassword'; CREATE ROLE rehearsal_verifier LOGIN PASSWORD '$verifierPassword';" |
        docker.exe @psql
    if ($LASTEXITCODE) { throw 'Could not create synthetic database identities.' }
    $evaluatorUrl = "postgresql+psycopg://${role}:$evalPassword@postgres:5432/sandbox"
    Set-Content -Encoding ascii -LiteralPath (Join-Path $folder 'evaluator/database-url') -Value $evaluatorUrl
    $verifierUrl = "postgresql+psycopg://rehearsal_verifier:$verifierPassword@postgres:5432/sandbox"
    Set-Content -Encoding ascii -LiteralPath (Join-Path $folder 'verifier/database-url') -Value $verifierUrl
    Set-Content -Encoding ascii -LiteralPath (Join-Path $folder 'verifier/evidence-key') -Value $env:REHEARSAL_EVIDENCE_KEY
    Invoke-Docker (Psql-Arguments @('-v','verifier_role=rehearsal_verifier','-f','/rehearsal/grants.sql','-f','/rehearsal/scope.sql'))
    Invoke-Docker (Psql-Arguments @('-v',"evaluator_role=$role",'-f','/rehearsal/evaluator.sql'))
    Invoke-Docker (@('compose') + $compose + @('up','--no-build','--pull','never','-d','--wait','--wait-timeout','40',
        'verifier','case-authority'))
    $github = @(Invoke-Docker @('inspect','--format','{{range .NetworkSettings.Networks}}{{println .IPAddress}}{{end}}',
        "$project-fixture-1") | Where-Object { $_ })
    $verifierProbe = Invoke-SandboxJson -Arguments (@('compose') + $compose +
        @('exec','-T','verifier','python',$harness,'github-boundary',$github[0]))
    Emit $verifierProbe
    Emit (Invoke-Oneshot evaluator @($harness,'boundary',$identity.outside_tenant,$github[0]) @('--entrypoint','python'))

    $defined = New-Case 'defining'
    Invoke-Lab @('lifecycle',$defined.call,'arm') | Out-Null
    $killed = Start-Evaluation $defined 'crash'
    Invoke-Lab @('lifecycle',$defined.call,'claimed') | Out-Null
    Invoke-Docker @('inspect','--format','uid={{.Config.User}} readonly={{.HostConfig.ReadonlyRootfs}} image={{.Image}}',$killed)
    Invoke-Docker @('kill','--signal','KILL',$killed) | Out-Null
    Finish-Evaluation $killed 137
    Start-Sleep -Seconds 16
    Emit (Invoke-Oneshot evaluator @($harness,'fence') @('--entrypoint','python'))
    $recovered = Evaluate $defined
    if ($recovered.state -ne 'observed_consistent' -or $recovered.attempts -ne 2) { throw 'Recovery failed.' }
    $assessment = Invoke-Lab @('assessment',$defined.call,'observed_consistent') $passwords
    if ($assessment.lease_expiry_events -ne 1 -or $assessment.operation_id -ne $defined.operation -or
        $assessment.upstream_event_id -ne $defined.event -or $assessment.current_state -ne 'observed_consistent') {
        throw 'Composite evidence provenance or recovery audit is invalid.'
    }
    if ((Evaluate $defined).attempts -ne 2 -or (Get-Mutations) -ne 1 -or
        (Invoke-Oneshot issuer @('defining','consumed')).operation_id -ne $defined.operation) {
        throw 'The defining operation was repeated or its identity changed.'
    }
    Emit @{defining=$assessment; execution_outcome='unknown'; verification_state='observed_success'; mutations=1; killed_exit=137}

    $failures = [ordered]@{wrong_identity='upstream_identity_conflict'; unavailable='upstream_unavailable';
        stale='upstream_stale'; conflict='immutable_event_conflict'; redirect='upstream_unexpected_status'}
    foreach ($failure in $failures.GetEnumerator()) {
        $case = New-Case $failure.Key
        if ($failure.Key -eq 'wrong_identity') {
            $missing = @('compose') + $compose + @('run','--rm','--no-deps','-T','evaluator',
                $case.call,$caseFixture.reader_id,'2')
            $message = & docker.exe @missing
            if ($LASTEXITCODE -ne 1 -or ($message -join ' ') -notmatch 'configuration or database operation failed') {
                throw 'Missing reader key was accepted.'
            }
        }
        for ($attempt = 1; $attempt -le 3; $attempt++) {
            $result = Evaluate $case
            if ($result.reason -ne $failure.Value) { throw 'Unexpected evaluator reason.' }
            if ($result.state -ne 'pending') { break }
        }
        $expected = if ($failure.Key -eq 'conflict') { 'observed_inconsistent' } else { 'inconclusive' }
        if ($result.state -ne $expected -or ($failure.Key -eq 'unavailable' -and $result.attempts -ne 3)) {
            throw 'Unexpected terminal evaluator state or budget.'
        }
        Emit $result
    }
    $removed = New-Case 'delete'
    $running = Start-Evaluation $removed 'delete'
    Invoke-Lab @('lifecycle',$removed.call,'claimed') | Out-Null
    Invoke-Lab @('lifecycle',$removed.call,'delete') | Out-Null
    Finish-Evaluation $running 1
    if ((Invoke-Oneshot issuer @('delete','consumed')).operation_id -ne $removed.operation) {
        throw 'Source deletion released the consumed identity.'
    }
    $expired = Invoke-Lab @('assessment',$defined.call,'expired') $passwords
    if ($expired.state -ne 'observed_consistent' -or $expired.current_state -ne 'inconclusive') { throw 'Expiry failed.' }
    Emit $expired
    $revoked = New-Case 'revoke'
    $running = Start-Evaluation $revoked 'revoke'
    Invoke-Lab @('lifecycle',$revoked.call,'claimed') | Out-Null
    Invoke-Docker (@('compose') + $compose + @('exec','-T','api','python','-m','app.case_assurance_admin','reader-revoke',
        $identity.tenant_id,$issuerFixture.issuer_id,$caseFixture.reader_id,'1'))
    Finish-Evaluation $running
    $result = Invoke-Lab @('assessment',$revoked.call,'inconclusive') $passwords
    if ($result.reason -ne 'upstream_reader_changed') { throw 'In-flight revocation did not fence publication.' }
    if ((Get-Mutations) -ne 8) { throw 'A synthetic operation was re-executed.' }
    Emit @{source_deleted=$true; revocation=$result.reason; mutations_across_eight_distinct_events=8}
} finally {
    try {
        if ($networkCreated) {
            Invoke-Docker (@('compose') + $compose + @('down','--volumes','--remove-orphans'))
            Invoke-Docker @('network','rm',$dataNetwork)
        }
    } finally {
        $absolute = (Resolve-Path -LiteralPath $folder).Path
        if ($absolute -eq (Join-Path $scratch $project)) { Remove-Item -LiteralPath $absolute -Recurse -Force }
        Pop-Location
    }
}
