param(
    [string]$Destination = 'D:\Files\Backup\StockInfoAggregation',
    [string]$PostgresHome = 'D:\Software\PostgreSQL'
)

$ErrorActionPreference = 'Stop'
$bin = Join-Path $PostgresHome 'pgsql\bin'
$cfg = Get-Content -LiteralPath (Join-Path $PostgresHome 'config\credentials.json') -Raw | ConvertFrom-Json
$connection = @('-w', '-h', $cfg.host, '-p', $cfg.port, '-U', $cfg.admin.user)
$database = 'market_agent_drill_' + [Guid]::NewGuid().ToString('N')
$report = Join-Path $Destination 'restore-status.json'
$result = @{ database = $database; status = 'failed' }
$timer = [Diagnostics.Stopwatch]::StartNew()
$previousPassword = $env:PGPASSWORD
$created = $false

try {
    $status = Get-Content -LiteralPath (Join-Path $Destination 'backup-status.json') -Raw | ConvertFrom-Json
    $archive = Get-Item -LiteralPath $status.archive
    if ($status.status -ne 'ok' -or $archive.DirectoryName -ne (Get-Item -LiteralPath $Destination).FullName -or
        $archive.Name -notmatch '^market_agent-\d{8}T\d{6}(?:\d{3})?Z\.dump$' -or
        ($archive.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'The latest backup is unavailable.'
    }
    $result.archive = $archive.Name
    $manifest = Get-Content -LiteralPath ([IO.Path]::ChangeExtension($archive.FullName, 'json')) -Raw | ConvertFrom-Json
    if ($archive.Length -ne $manifest.bytes -or (Get-FileHash -LiteralPath $archive.FullName).Hash -ne $manifest.sha256) {
        throw 'The backup size or SHA-256 does not match.'
    }

    $env:PGPASSWORD = $cfg.admin.password
    # Create with connections disabled, then allow only the owner to connect.
    "CREATE DATABASE $database TEMPLATE template0 ALLOW_CONNECTIONS false;" |
        & "$bin\psql.exe" -X @connection -d $cfg.admin.database -v ON_ERROR_STOP=1 | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Cannot create the restore drill database.' }
    $created = $true
    @"
REVOKE CONNECT ON DATABASE $database FROM PUBLIC;
ALTER DATABASE $database ALLOW_CONNECTIONS true;
"@ | & "$bin\psql.exe" -X @connection -d $cfg.admin.database -v ON_ERROR_STOP=1 | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Cannot restrict access to the restore drill database.' }

    & "$bin\pg_restore.exe" @connection --single-transaction -d $database $archive.FullName
    if ($LASTEXITCODE -ne 0) { throw "pg_restore failed (exit $LASTEXITCODE)." }
    $query = @'
SELECT json_build_object(
    'business_tables', (SELECT count(*) FROM pg_tables WHERE schemaname = 'public' AND tablename <> 'schema_migrations'),
    'schema_revision', (SELECT max(version) FROM public.schema_migrations),
    'daily_kline_latest', (SELECT max(trade_date) FROM public.kline_daily),
    'minute_kline_latest', (SELECT max(bar_time) FROM public.kline_intraday),
    'account_count', (SELECT count(*) FROM public.paper_accounts),
    'cash_balance_total', (SELECT sum(cash_balance) FROM public.paper_accounts),
    'position_count', (SELECT count(*) FROM public.paper_positions),
    'order_count', (SELECT count(*) FROM public.paper_orders),
    'trade_count', (SELECT count(*) FROM public.paper_trades),
    'news_count', (SELECT count(*) FROM public.news)
);
'@
    $stats = $query | & "$bin\psql.exe" -X @connection -d $database -A -t -v ON_ERROR_STOP=1
    if ($LASTEXITCODE -ne 0) { throw 'Restored database validation query failed.' }
    $result.stats = $stats | ConvertFrom-Json
    $result.status = 'ok'
} catch {
    $result.error = $_.Exception.Message
    throw
} finally {
    if ($created) {
        & "$bin\dropdb.exe" @connection $database
        if ($LASTEXITCODE -ne 0) {
            $result.status = 'failed'
            $result.error = "Could not remove restore drill database $database."
        }
    }
    $env:PGPASSWORD = $previousPassword
    $result.elapsed_seconds = [Math]::Round($timer.Elapsed.TotalSeconds, 2)
    $result.finished_utc = [DateTime]::UtcNow.ToString('o')
    $result | ConvertTo-Json -Depth 4 | Set-Content -Encoding UTF8 -LiteralPath $report
}
if ($result.status -ne 'ok') { throw $result.error }
Write-Output $report
