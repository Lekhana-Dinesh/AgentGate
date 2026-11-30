function Invoke-SandboxJson {
    param(
        [string]$Command = 'docker',
        [Parameter(Mandatory)][string[]]$Arguments,
        [string]$InputJson
    )

    # Check the native exit code before interpreting output. Diagnostics must not include stdin or raw stdout.
    $PSNativeCommandUseErrorActionPreference = $false
    $OutputEncoding = [System.Text.UTF8Encoding]::new($false)
    if ($PSBoundParameters.ContainsKey('InputJson')) {
        $output = $InputJson | & $Command @Arguments
    } else {
        $output = & $Command @Arguments
    }
    $exitCode = $LASTEXITCODE
    if ($exitCode -ne 0) {
        throw "Sandbox command failed with native exit code $exitCode. Check command diagnostics."
    }
    try {
        $json = $output -join "`n"
        if ([string]::IsNullOrWhiteSpace($json)) { throw 'Missing JSON' }
        ConvertFrom-Json -InputObject $json -ErrorAction Stop
    } catch {
        throw 'Sandbox command succeeded but did not return valid JSON.'
    }
}
