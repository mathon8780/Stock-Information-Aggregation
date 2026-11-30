param(
    [string]$Destination = 'D:\Files\Backup\StockInfoAggregation',
    [string]$PostgresHome = 'D:\Software\PostgreSQL',
    [string]$DatabaseHost = '127.0.0.1',
    [int]$Port = 5432,
    [switch]$Check
)

$ErrorActionPreference = 'Stop'
$directory = Get-Item -LiteralPath $Destination
if (-not $directory.PSIsContainer -or ($directory.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    throw 'The backup destination must be a local directory.'
}
$Destination = $directory.FullName
$passfile = Join-Path $PostgresHome 'config\market_backup.pgpass'
$bin = Join-Path $PostgresHome 'pgsql\bin'
$stateFile = Join-Path (Split-Path -Parent $PSScriptRoot) 'data\runtime\data_collection_control.json'
$timestamp = [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssfffZ')
$prefix = Join-Path $Destination "market_agent-$timestamp"
$log = Join-Path $Destination 'backup-status.json'
$previousPassfile = $env:PGPASSFILE
$previousPassword = $env:PGPASSWORD

if ($Check) {
    if (Test-Path -LiteralPath $log -PathType Leaf) {
        $status = Get-Content -LiteralPath $log -Raw | ConvertFrom-Json
        if ($status.status -eq 'ok' -and [DateTimeOffset]::Parse($status.finished_utc) -ge [DateTimeOffset]::UtcNow.AddHours(-26) -and
            (Test-Path -LiteralPath $status.archive -PathType Leaf)) {
            return
        }
    }
    $message = 'StockInfoAggregation has no successful database backup within the past 26 hours, or the latest backup failed. See backup-status.json in the backup directory.'
    $shell = New-Object -ComObject WScript.Shell
    $shell.Popup($message, 30, 'StockInfoAggregation backup', 48) | Out-Null
    throw $message
}

# File sharing prevents concurrent scheduled and manual runs from rotating the same files.
$lock = [IO.File]::Open((Join-Path $Destination 'backup.lock'), 'OpenOrCreate', 'Write', 'None')
try {
    if (-not (Test-Path -LiteralPath $passfile -PathType Leaf)) {
        throw 'The dedicated backup account password file is missing.'
    }
    $env:PGPASSFILE = $passfile
    $env:PGPASSWORD = $null
    & "$bin\pg_isready.exe" -q -h $DatabaseHost -p $Port -t 5
    if ($LASTEXITCODE -ne 0) {
        $readiness = $LASTEXITCODE
        $data = Join-Path $PostgresHome 'data'
        $startupLog = Join-Path $PostgresHome 'logs\startup.log'
        if ($readiness -eq 2) {
            & "$bin\pg_ctl.exe" status -D $data *> $null
            if ($LASTEXITCODE -eq 3) {
                # Give PostgreSQL a separate hidden console so it can outlive this task.
                $arguments = @('start', '-D', ('"' + $data + '"'), '-l', ('"' + $startupLog + '"'), '-w', '-t', '30')
                $controller = Start-Process -FilePath "$bin\pg_ctl.exe" -ArgumentList $arguments -WindowStyle Hidden -PassThru
                try {
                    if (-not $controller.WaitForExit(35000)) { throw "PostgreSQL startup timed out. See $startupLog." }
                } finally {
                    $controller.Dispose()
                }
            }
        }
        $deadline = [DateTime]::UtcNow.AddSeconds(30)
        do {
            & "$bin\pg_isready.exe" -q -h $DatabaseHost -p $Port -t 2
            if ($LASTEXITCODE -eq 0) { break }
            if ([DateTime]::UtcNow -ge $deadline) { throw "PostgreSQL is not ready. See $startupLog." }
            Start-Sleep -Milliseconds 500
        } while ($true)
    }

    & "$bin\pg_dump.exe" -w -h $DatabaseHost -p $Port -U market_backup -d market_agent -Fc --lock-wait-timeout=30s -f "$prefix.dump.partial"
    if ($LASTEXITCODE -ne 0) { throw "pg_dump failed (exit $LASTEXITCODE)." }
    & "$bin\pg_restore.exe" --list "$prefix.dump.partial" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Archive catalog check failed (exit $LASTEXITCODE)." }
    $manifest = @{
        database = 'market_agent'
        created_utc = [DateTime]::UtcNow.ToString('o')
        bytes = (Get-Item -LiteralPath "$prefix.dump.partial").Length
        sha256 = (Get-FileHash -LiteralPath "$prefix.dump.partial" -Algorithm SHA256).Hash.ToLowerInvariant()
    }
    if (Test-Path -LiteralPath $stateFile -PathType Leaf) {
        Copy-Item -LiteralPath $stateFile -Destination "$prefix.collection.json"
        $manifest.collection_sha256 = (Get-FileHash -LiteralPath "$prefix.collection.json" -Algorithm SHA256).Hash.ToLowerInvariant()
    }
    $manifest | ConvertTo-Json | Set-Content -Encoding UTF8 -LiteralPath "$prefix.json"
    Move-Item -LiteralPath "$prefix.dump.partial" -Destination "$prefix.dump"

    $archives = Get-ChildItem -LiteralPath $Destination -File | Where-Object {
        $_.Name -match '^market_agent-\d{8}T\d{6}(?:\d{3})?Z\.dump$' -and
        -not ($_.Attributes -band [IO.FileAttributes]::ReparsePoint) -and
        (Test-Path -LiteralPath ([IO.Path]::ChangeExtension($_.FullName, 'json')) -PathType Leaf)
    } | Sort-Object -Property @{ Expression = { $_.BaseName.TrimEnd('Z').PadRight(31, '0') } } -Descending
    Add-Type -AssemblyName Microsoft.VisualBasic
    foreach ($archive in ($archives | Select-Object -Skip 10)) {
        $expired = Join-Path $Destination $archive.BaseName
        foreach ($candidate in @($archive.FullName, "$expired.json", "$expired.collection.json", "$expired.globals.sql")) {
            if (Test-Path -LiteralPath $candidate -PathType Leaf) {
                [Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile(
                    $candidate, 'OnlyErrorDialogs', 'SendToRecycleBin')
            }
        }
    }
    @{
        status = 'ok'; archive = "$prefix.dump"; exit_code = 0
        finished_utc = [DateTime]::UtcNow.ToString('o')
    } | ConvertTo-Json | Set-Content -Encoding UTF8 -LiteralPath $log
    Write-Output "$prefix.dump"
} catch {
    if (-not (Test-Path -LiteralPath "$prefix.dump")) {
        foreach ($candidate in @("$prefix.dump.partial", "$prefix.json", "$prefix.collection.json")) {
            if (Test-Path -LiteralPath $candidate -PathType Leaf) { Remove-Item -LiteralPath $candidate }
        }
    }
    @{
        status = 'failed'; error = $_.Exception.Message; exit_code = 1
        finished_utc = [DateTime]::UtcNow.ToString('o')
    } | ConvertTo-Json | Set-Content -Encoding UTF8 -LiteralPath $log
    throw
} finally {
    $env:PGPASSFILE = $previousPassfile
    $env:PGPASSWORD = $previousPassword
    $lock.Dispose()
}
