#Requires -Version 7.2
[CmdletBinding()]
param(
    [Parameter(Mandatory)] [psobject] $Demo601,
    [Parameter(Mandatory)] [psobject] $Bootstrap,
    [switch] $EnableVision
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
if ($Demo601.Verified -cne $true -or $Demo601.Container -cne 'fintech_hybrid_test_pg' -or
    $Demo601.Host -cne '127.0.0.1' -or $Demo601.Port -ne 55432 -or
    $Demo601.RunnerPassword -isnot [securestring] -or $Bootstrap.Status -cne 'verified' -or
    $Bootstrap.Database -cne $Demo601.Database -or $Bootstrap.Role -cne $Demo601.Role -or
    $Bootstrap.EmployeeEmail -cne 'demo601@example.com' -or $Bootstrap.EmployeeRole -cne 'employee') {
    throw 'Expected matching verified DEMO-601 provisioning and bootstrap results.'
}
if (Get-NetTCPConnection -State Listen -LocalPort 8000 -ErrorAction SilentlyContinue) {
    throw 'Port 8000 is in use. No process was stopped.'
}
$pythonPath = Join-Path $PSScriptRoot '..\..\..\.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonPath -PathType Leaf)) {
    throw 'The backend .venv Python executable was not found.'
}
$info = [Diagnostics.ProcessStartInfo]::new((Resolve-Path -LiteralPath $pythonPath).Path)
$info.UseShellExecute = $false
$info.RedirectStandardInput = $true
$info.StandardInputEncoding = [Text.UTF8Encoding]::new($false)
foreach ($arg in @('-I', '-B', (Join-Path $PSScriptRoot 'serve_demo601.py'))) {
    $info.ArgumentList.Add($arg)
}

$apiSecret = $null
try {
    if ($EnableVision) {
        $confirmation = Read-Host 'Confirm approved image, Free Tier, billing disabled, data policy and quota by typing DEMO-601'
        if ($confirmation -cne 'DEMO-601') { throw 'Vision confirmation did not match.' }
        $apiSecret = Read-Host 'API key cua project Gemini thu nghiem' -AsSecureString
        if ($apiSecret.Length -eq 0) { throw 'An API key is required in Vision mode.' }
    }
    $payload = @{
        database = $Demo601.Database
        role = $Demo601.Role
        marker = $Demo601.Marker
        upload_dir = $Bootstrap.UploadDir
        runner_password = [Net.NetworkCredential]::new('', $Demo601.RunnerPassword).Password
        vision = $EnableVision.IsPresent
        api_key = if ($apiSecret) { [Net.NetworkCredential]::new('', $apiSecret).Password } else { '' }
    } | ConvertTo-Json -Compress
    $process = [Diagnostics.Process]::Start($info)
    try {
        $process.StandardInput.WriteLine($payload)
        $process.StandardInput.Close()
        Remove-Variable payload
        $process.WaitForExit()
        if ($process.ExitCode -ne 0) { throw "DEMO-601 Backend exited with code $($process.ExitCode)." }
    } finally {
        if (-not $process.HasExited) { $process.Kill() }
        $process.Dispose()
    }
} finally {
    if ($apiSecret) { $apiSecret.Dispose() }
    Remove-Variable payload -ErrorAction SilentlyContinue
}
