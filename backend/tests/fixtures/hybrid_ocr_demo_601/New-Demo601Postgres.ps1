#Requires -Version 7.2
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidatePattern('\A[A-Za-z_][A-Za-z0-9_]{0,62}\z', Options = [Text.RegularExpressions.RegexOptions]::CultureInvariant)]
    [string] $TestAdmin,

    [Parameter(Mandatory)]
    [securestring] $TestAdminPassword
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$containerName = 'fintech_hybrid_test_pg'
$dbHost = '127.0.0.1'
$dbPort = '55432'
$volumeName = 'fintech_hybrid_test_data'
$dockerCommand = Get-Command docker.exe -CommandType Application -ErrorAction SilentlyContinue |
    Select-Object -First 1
if ($null -eq $dockerCommand -or -not (Test-Path -LiteralPath $dockerCommand.Source -PathType Leaf)) {
    throw 'docker.exe was not found at a valid file path in PATH.'
}
[string] $dockerPath = $dockerCommand.Source

function Confirm-TestContainer {
    if ($env:DOCKER_HOST) { throw 'Remove DOCKER_HOST and select the verified local Docker Desktop context.' }
    $contextJson = & $dockerPath context inspect
    if ($LASTEXITCODE -ne 0) { throw 'Cannot inspect the Docker context.' }
    $context = @(ConvertFrom-Json -InputObject ($contextJson -join "`n"))
    if ($context.Count -ne 1 -or $context[0].Endpoints.docker.Host -notmatch '^npipe://') {
        throw 'A local Windows Docker Desktop named pipe is required.'
    }

    $containerJson = & $dockerPath inspect --type container $containerName
    if ($LASTEXITCODE -ne 0) { throw 'Cannot inspect the DEMO-601 test container.' }
    $container = @(ConvertFrom-Json -InputObject ($containerJson -join "`n"))
    if ($container.Count -ne 1 -or $container[0].Name -cne "/$containerName" -or
        -not $container[0].State.Running) {
        throw 'The expected test container is not running.'
    }
    $bindings = @($container[0].NetworkSettings.Ports.'5432/tcp')
    if ($bindings.Count -ne 1 -or $bindings[0].HostIp -cne $dbHost -or
        $bindings[0].HostPort -cne $dbPort) {
        throw 'Expected exactly one PostgreSQL binding at 127.0.0.1:55432.'
    }
    $mounts = @($container[0].Mounts)
    if ($mounts.Count -ne 1 -or $mounts[0].Type -cne 'volume' -or
        $mounts[0].Name -cne $volumeName -or -not $mounts[0].RW) {
        throw 'Expected only the dedicated writable PostgreSQL test volume.'
    }
    $mainJson = & $dockerPath inspect --type container fintech_ocr_postgres
    if ($LASTEXITCODE -ne 0) { throw 'Cannot inspect production mounts to verify isolation.' }
    $main = @(ConvertFrom-Json -InputObject ($mainJson -join "`n"))
    if ($main.Count -ne 1 -or $main[0].Name -cne '/fintech_ocr_postgres' -or
        -not @($main[0].Mounts | Where-Object { $_.Type -ceq 'volume' -and $_.Name -ceq 'fintech_ocr_new_data' }).Count) {
        throw 'Expected production volume could not be verified.'
    }
    $testSource = $mounts[0].Source.TrimEnd('/')
    foreach ($mount in $main[0].Mounts) {
        $mainSource = $mount.Source.TrimEnd('/')
        if (($mount.PSObject.Properties['Name'] -and $mount.Name -ceq $volumeName) -or
            $mainSource -ceq $testSource -or $mainSource.StartsWith("$testSource/", [StringComparison]::Ordinal) -or
            $testSource.StartsWith("$mainSource/", [StringComparison]::Ordinal)) {
            throw 'Test and production Docker mounts overlap.'
        }
    }
    return [pscustomobject]@{ Id = $container[0].Id; MountPath = $mounts[0].Destination.TrimEnd('/') }
}

function Invoke-TestPsql {
    param([string] $ContainerId, [string] $Database, [string] $Role, [securestring] $Password,
          [string] $Sql, [string] $Stage, [hashtable] $Variables = @{})

    # The shell reads one password line from stdin before psql reads the SQL.
    # Neither the Docker arguments nor the psql arguments contain that password.
    $reader = @'
set +x
IFS= read -r PGPASSWORD || exit 1
unset PGSERVICE PGSERVICEFILE
export PGPASSWORD PGHOSTADDR=127.0.0.1 PGCONNECT_TIMEOUT=5
export PGOPTIONS='-c search_path=pg_catalog -c statement_timeout=15000 -c standard_conforming_strings=on'
exec psql "$@"
'@
    $info = [Diagnostics.ProcessStartInfo]::new($dockerPath)
    $info.UseShellExecute = $false
    $info.RedirectStandardInput = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $info.StandardInputEncoding = [Text.UTF8Encoding]::new($false)
    foreach ($arg in @('exec', '-i', $ContainerId, 'sh', '-c', ($reader -replace "`r`n", "`n"), 'demo601-psql',
                       '-X', '-qAt', '-w', '-h', $dbHost, '-p', '5432', '-U', $Role,
                       '-d', $Database, '-v', 'ON_ERROR_STOP=1')) {
        $info.ArgumentList.Add($arg)
    }
    foreach ($key in $Variables.Keys) {
        $info.ArgumentList.Add('-v')
        $info.ArgumentList.Add("$key=$($Variables[$key])")
    }
    $plainPassword = [Net.NetworkCredential]::new('', $Password).Password
    try {
        if (-not $plainPassword -or $plainPassword -match '[\r\n\x00]') {
            throw 'A nonempty password without line breaks is required for stdin transfer.'
        }
        $process = [Diagnostics.Process]::Start($info)
        try {
            $output = $process.StandardOutput.ReadToEndAsync()
            $discardedError = $process.StandardError.ReadToEndAsync()
            $process.StandardInput.Write($plainPassword)
            $process.StandardInput.Write("`n")
            $process.StandardInput.Write(($Sql -replace "`r`n", "`n") + "`n")
            $process.StandardInput.Close()
            $process.WaitForExit()
            $result = $output.GetAwaiter().GetResult()
            [void] $discardedError.GetAwaiter().GetResult()
            if ($process.ExitCode -ne 0) {
                throw "PostgreSQL failed during $Stage (exit $($process.ExitCode)). Server output suppressed."
            }
            return $result.Trim()
        } finally {
            $process.Dispose()
        }
    } finally {
        Remove-Variable plainPassword -ErrorAction SilentlyContinue
    }
}

$testContainer = Confirm-TestContainer
$mountPath = $testContainer.MountPath
$nonce = [guid]::NewGuid().ToString('N').Substring(0, 24)
$database = "fintech_demo601_$nonce"
$role = "demo601_runner_$nonce"
$marker = "FINTECH-DEMO601:$nonce"
$sqlVariables = @{ demo_admin = $TestAdmin; demo_db = $database; demo_role = $role; demo_marker = $marker }
$identitySql = @'
SELECT current_database(), session_user, current_user, current_setting('port'),
       current_setting('data_directory'), NOT EXISTS (
           SELECT FROM pg_database WHERE datname = :'demo_db'
       ), NOT EXISTS (
           SELECT FROM pg_roles WHERE rolname = :'demo_role'
       );
'@
$identity = (Invoke-TestPsql $testContainer.Id 'postgres' $TestAdmin $TestAdminPassword $identitySql 'read-only preflight' $sqlVariables) -split '\|'
if ($identity.Count -ne 7 -or $identity[0] -cne 'postgres' -or
    $identity[1] -cne $TestAdmin -or $identity[2] -cne $TestAdmin -or $identity[3] -cne '5432' -or
    ($identity[4] -cne $mountPath -and -not $identity[4].StartsWith("$mountPath/")) -or
    $identity[5] -cne 't' -or $identity[6] -cne 't') {
    throw 'Maintenance identity, data directory or unused-name checks failed. No DDL was submitted.'
}
$sqlVariables['demo_data_dir'] = $identity[4]

# Send a PostgreSQL SCRAM verifier in DDL. Plaintext goes only to the
# verification psql process via stdin, never in SQL or command arguments.
$random = [Security.Cryptography.RandomNumberGenerator]::GetBytes(32)
$password = [Convert]::ToHexString($random).ToLowerInvariant()
$rolePassword = ConvertTo-SecureString $password -AsPlainText -Force
$salt = [Security.Cryptography.RandomNumberGenerator]::GetBytes(16)
$iterations = 4096
$derived = [Security.Cryptography.Rfc2898DeriveBytes]::Pbkdf2(
    $password, $salt, $iterations, [Security.Cryptography.HashAlgorithmName]::SHA256, 32)
$clientKey = [Security.Cryptography.HMACSHA256]::HashData($derived, [Text.Encoding]::ASCII.GetBytes('Client Key'))
$storedKey = [Security.Cryptography.SHA256]::HashData($clientKey)
$serverKey = [Security.Cryptography.HMACSHA256]::HashData($derived, [Text.Encoding]::ASCII.GetBytes('Server Key'))
$verifier = 'SCRAM-SHA-256${0}:{1}${2}:{3}' -f $iterations, [Convert]::ToBase64String($salt),
    [Convert]::ToBase64String($storedKey), [Convert]::ToBase64String($serverKey)
Remove-Variable password, random, derived, clientKey, storedKey, serverKey

try {
    $currentContainer = Confirm-TestContainer
    if ($currentContainer.Id -cne $testContainer.Id -or $currentContainer.MountPath -cne $mountPath) {
        throw 'Test container identity or mount changed after preflight.'
    }
    # This verifier is generated from Base64 values and a fixed iteration count.
    # Set it through stdin so it never appears in the process arguments.
    $provisionSql = "\set demo_verifier '$verifier'`n" + @'
SELECT COALESCE(current_database() = 'postgres' AND session_user = :'demo_admin' AND current_user = :'demo_admin'
       AND current_setting('port') = '5432'
       AND current_setting('data_directory') = :'demo_data_dir'
       AND NOT EXISTS (SELECT FROM pg_database WHERE datname = :'demo_db')
       AND NOT EXISTS (SELECT FROM pg_roles WHERE rolname = :'demo_role'), false) AS safe_target \gset
\if :safe_target
CREATE ROLE :"demo_role" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS
    PASSWORD :'demo_verifier';
CREATE DATABASE :"demo_db" OWNER :"demo_role" TEMPLATE template0;
REVOKE CONNECT ON DATABASE :"demo_db" FROM PUBLIC;
COMMENT ON DATABASE :"demo_db" IS :'demo_marker';
SELECT 'provisioned';
\else
\echo preflight-refused
\endif
'@
    if ((Invoke-TestPsql $testContainer.Id 'postgres' $TestAdmin $TestAdminPassword $provisionSql 'provisioning' $sqlVariables) -cne 'provisioned') {
        throw 'The write-connection preflight did not pass.'
    }

    $verifySql = @"
SELECT current_database(), session_user, current_user,
       d.datdba = r.oid, shobj_description(d.oid, 'pg_database'),
       r.rolcanlogin AND NOT (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole
                            OR r.rolinherit OR r.rolreplication OR r.rolbypassrls),
       NOT EXISTS (SELECT FROM pg_auth_members WHERE member = r.oid),
       NOT EXISTS (
           SELECT FROM pg_namespace WHERE nspname NOT IN ('public', 'information_schema') AND nspname !~ '^pg_'
           UNION ALL
           SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public'
           UNION ALL
           SELECT FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'public'
       )
FROM pg_database d JOIN pg_roles r ON r.rolname = session_user
WHERE d.datname = current_database();
"@
    $actual = Invoke-TestPsql $testContainer.Id $database $role $rolePassword $verifySql 'runner verification'
    if ($actual -cne "$database|$role|$role|t|$marker|t|t|t") {
        throw 'Database identity, owner, marker, role privileges or empty-schema verification failed.'
    }
    [pscustomobject]@{
        Verified = $true
        Container = $containerName
        Host = $dbHost
        Port = [int] $dbPort
        Database = $database
        Role = $role
        Marker = $marker
        EmptySchema = $true
        RunnerPassword = $rolePassword
    }
} catch {
    throw "DEMO-601 provisioning stopped for database '$database' and role '$role'. No automatic cleanup. $($_.Exception.Message)"
} finally {
    Remove-Variable verifier, provisionSql -ErrorAction SilentlyContinue
}
