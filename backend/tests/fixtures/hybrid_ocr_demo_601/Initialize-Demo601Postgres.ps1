#Requires -Version 7.2
[CmdletBinding()]
param(
    [Parameter(Mandatory)] [psobject] $Demo601,
    [Parameter(Mandatory)] [securestring] $EmployeePassword
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
if ($Demo601.Verified -cne $true -or $Demo601.EmptySchema -cne $true -or
    $Demo601.Container -cne 'fintech_hybrid_test_pg' -or $Demo601.Host -cne '127.0.0.1' -or
    $Demo601.Port -ne 55432 -or $Demo601.RunnerPassword -isnot [securestring]) {
    throw 'Expected the verified DEMO-601 provisioning result.'
}
$databaseMatch = [regex]::Match([string] $Demo601.Database, '\Afintech_demo601_([a-f0-9]{24})\z')
if (-not $databaseMatch.Success -or $Demo601.Role -cne "demo601_runner_$($databaseMatch.Groups[1].Value)" -or
    $Demo601.Marker -cne "FINTECH-DEMO601:$($databaseMatch.Groups[1].Value)") {
    throw 'DEMO-601 database, role and marker must have the same nonce.'
}
if ($EmployeePassword.Length -lt 12) { throw 'Use an employee password of at least 12 characters.' }

$python = Get-Command python.exe -CommandType Application -ErrorAction SilentlyContinue |
    Select-Object -First 1
if ($null -eq $python -or -not (Test-Path -LiteralPath $python.Source -PathType Leaf)) {
    throw 'Activate the backend Python environment first.'
}
$info = [Diagnostics.ProcessStartInfo]::new($python.Source)
$info.UseShellExecute = $false
$info.RedirectStandardInput = $true
$info.RedirectStandardOutput = $true
$info.RedirectStandardError = $true
$info.StandardInputEncoding = [Text.UTF8Encoding]::new($false)
foreach ($arg in @('-I', '-B', (Join-Path $PSScriptRoot 'bootstrap_demo601.py'))) {
    $info.ArgumentList.Add($arg)
}

$payload = $null
try {
    # Passwords travel via stdin only. Do not echo this JSON or pipe it to a file.
    $payload = @{
        host = $Demo601.Host
        port = [int] $Demo601.Port
        database = $Demo601.Database
        role = $Demo601.Role
        marker = $Demo601.Marker
        runner_password = [Net.NetworkCredential]::new('', $Demo601.RunnerPassword).Password
        employee_password = [Net.NetworkCredential]::new('', $EmployeePassword).Password
    } | ConvertTo-Json -Compress
    $process = [Diagnostics.Process]::Start($info)
    try {
        $output = $process.StandardOutput.ReadToEndAsync()
        $discardedError = $process.StandardError.ReadToEndAsync()
        $process.StandardInput.WriteLine($payload)
        $process.StandardInput.Close()
        $process.WaitForExit()
        $result = $output.GetAwaiter().GetResult()
        [void] $discardedError.GetAwaiter().GetResult()
        $report = ConvertFrom-Json -InputObject $result -ErrorAction SilentlyContinue
        if ($process.ExitCode -ne 0 -or $null -eq $report -or $report.Status -cne 'verified') {
            $stage = if ($null -ne $report -and $report.PSObject.Properties['Stage']) { $report.Stage } else { 'process' }
            throw "DEMO-601 bootstrap stopped during $stage (exit $($process.ExitCode)). No cleanup was run."
        }
        $report | Select-Object Status, Database, Role, TablesCreated, EmployeeEmail, EmployeeRole, UploadDir
    } finally {
        $process.Dispose()
    }
} finally {
    Remove-Variable payload -ErrorAction SilentlyContinue
}
