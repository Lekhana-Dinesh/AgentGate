$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'commands.ps1')

try {
    $null = Invoke-SandboxJson -Command 'cmd.exe' -Arguments @('/d','/c','echo discarded & exit 19')
    throw 'Expected native exit failure'
} catch {
    if ($_.Exception.Message -notmatch 'native exit code 19') { throw }
}
try {
    $null = Invoke-SandboxJson -Command 'cmd.exe' -Arguments @('/d','/c','echo invalid-json')
    throw 'Expected JSON parse failure'
} catch {
    if ($_.Exception.Message -notmatch '^Sandbox command succeeded but did not return valid JSON\.$') { throw }
}
$result = Invoke-SandboxJson -Command 'cmd.exe' -Arguments @('/d','/c','more') -InputJson '{"ready":true}'
if (-not $result.ready) { throw 'Expected JSON response from stdin' }
$inputText = 'probe-' + [char]0x00E9
$result = Invoke-SandboxJson -Command 'python' -Arguments @('-c', "import json,sys; print(json.dumps({'value':sys.stdin.buffer.read().decode('utf8').strip()}))") -InputJson $inputText
if ($result.value -cne $inputText) { throw 'Expected UTF-8 stdin without loss' }
'4 PowerShell command checks passed.'
