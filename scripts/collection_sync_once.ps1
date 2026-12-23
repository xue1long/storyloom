#Requires -Version 5.1
[CmdletBinding(PositionalBinding = $false)]
param(
    [Parameter(Mandatory)]
    [string]$DatabasePath,

    [Parameter(Mandatory)]
    [string]$ConfigPath,

    [Parameter(Mandatory)]
    [string]$PythonExe,

    [ValidateRange(0, 2147483647)]
    [int]$DueAfterSeconds = 86400,

    [ValidateRange(1, 50)]
    [int]$MaxItems = 10,

    [string]$LogDirectory,

    [switch]$DryRun
)

# Require a full drive path or UNC path. IsPathRooted also accepts paths such
# as C:relative and \relative, whose meanings depend on the caller's location.
$fullPathPattern = '^(?:[A-Za-z]:[\\/]|\\\\[^\\/]+\\[^\\/]+\\)'
$requiredFiles = [ordered]@{
    DatabasePath = $DatabasePath
    ConfigPath = $ConfigPath
    PythonExe = $PythonExe
}
foreach ($file in $requiredFiles.GetEnumerator()) {
    if ($file.Value -notmatch $fullPathPattern -or -not [IO.File]::Exists($file.Value)) {
        [Console]::Error.WriteLine("-$($file.Key) must be an absolute path to an existing file.")
        exit 2
    }
}
if ([IO.Path]::GetExtension($PythonExe) -ne '.exe') {
    [Console]::Error.WriteLine('-PythonExe must point to a Python executable (.exe).')
    exit 2
}
if ($PSBoundParameters.ContainsKey('LogDirectory') -and
    ($LogDirectory -notmatch $fullPathPattern -or -not [IO.Directory]::Exists($LogDirectory))) {
    [Console]::Error.WriteLine('-LogDirectory must be an absolute path to an existing directory.')
    exit 2
}

$runId = 'sync-' + [guid]::NewGuid().ToString('N')
if ($LogDirectory) {
    $metadata = [ordered]@{
        run_id = $runId
        started_at_utc = [DateTime]::UtcNow.ToString('o')
        dry_run = [bool]$DryRun
    } | ConvertTo-Json -Compress
    try {
        $logPath = Join-Path -Path $LogDirectory -ChildPath "$runId.jsonl" -ErrorAction Stop
        $log = [IO.File]::Open($logPath, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
        try {
            $header = [Text.Encoding]::UTF8.GetBytes($metadata + [Environment]::NewLine)
            $log.Write($header, 0, $header.Length)
        } finally {
            $log.Dispose()
        }
    } catch {
        [Console]::Error.WriteLine('StoryLoom collection sync could not create its run log. The CLI was not started.')
        exit 2
    }
}

$cliArgs = @(
    '-B', '-E', '-s', '-m', 'storyloom.nml_cli',
    '--db', $DatabasePath, 'collection', 'sync', '--config', $ConfigPath,
    '--due-after-seconds', $DueAfterSeconds.ToString([Globalization.CultureInfo]::InvariantCulture),
    '--max-items', $MaxItems.ToString([Globalization.CultureInfo]::InvariantCulture)
)
if ($DryRun) {
    $cliArgs += '--dry-run'
} else {
    $key = 'collection-sync-' + [guid]::NewGuid().ToString('N')
    $cliArgs += @('--run-id', $runId, '--key', $key)
}

# Capture only the CLI's sanitized stdout. Do not forward native stderr,
# which may contain diagnostics from outside the CLI's JSON error handler.
$PSNativeCommandUseErrorActionPreference = $false
$cliOutput = @()
try {
    Push-Location -LiteralPath (Split-Path -Parent $PSScriptRoot) -ErrorAction Stop
    try {
        $LASTEXITCODE = $null
        $cliOutput = @(& $PythonExe @cliArgs 2>$null)
        $exitCode = $LASTEXITCODE
        if ($null -eq $exitCode) {
            throw 'Python did not return an exit code.'
        }
    } finally {
        Pop-Location
    }
} catch {
    [Console]::Error.WriteLine('StoryLoom collection sync could not invoke the CLI.')
    $exitCode = 1
}

$cliOutput
if ($LogDirectory) {
    $completion = @{ exit_code = $exitCode } | ConvertTo-Json -Compress
    try {
        [IO.File]::AppendAllLines($logPath, [string[]](@($completion) + $cliOutput))
    } catch {
        [Console]::Error.WriteLine("StoryLoom collection sync could not append its run log. Exit code: $exitCode.")
    }
}
exit $exitCode
