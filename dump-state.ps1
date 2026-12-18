# FILE_BUILD: bld-20261218T1008Z-d7f3a9c4 | dump-state.ps1
[CmdletBinding()]
param(
    [string]$Day = (Get-Date).ToString("yyyy-MM-dd"),
    [string]$DeviceName = "",
    [string]$UserId = "",
    [int]$TzOffsetHours = 1,
    [string]$OutDir = "",
    [string]$Branch = "",
    [string]$Bucket = "prana-co2-config-logs",
    [string]$Endpoint = "grpcs://ydb.serverless.yandexcloud.net:2135",
    [string]$Database = "/ru-central1/b1gkboi7c3gsfri54ep9/etnu729ga3o5ar7gemj5"
)

$ErrorActionPreference = "Stop"

if (-not (Get-Command yc -ErrorAction SilentlyContinue)) {
    throw "yc CLI not found in PATH."
}
if (-not (Get-Command ydb -ErrorAction SilentlyContinue)) {
    throw "ydb CLI not found in PATH."
}

if (-not $Branch) {
    $gitCmd = Get-Command git -ErrorAction SilentlyContinue
    if ($gitCmd) {
        try {
            $gitBranch = (& git rev-parse --abbrev-ref HEAD 2>$null | Out-String).Trim()
            if ($LASTEXITCODE -eq 0 -and $gitBranch -and $gitBranch -ne "HEAD") {
                $Branch = $gitBranch
            }
        }
        catch {
            $Branch = ""
        }
    }
}
$BranchSafe = ($Branch -replace '[^A-Za-z0-9._-]', '_').Trim('_')
if (-not $BranchSafe) {
    $BranchSafe = "cloud"
}

if (-not $OutDir) {
    $OutDir = Join-Path (Get-Location).Path (Join-Path "dumps" "${Day}_${BranchSafe}")
}
if (-not (Test-Path -LiteralPath $OutDir)) {
    New-Item -ItemType Directory -Path $OutDir -Force | Out-Null
}

# 1. Скачивание логов smart-ic из S3 с переименованием .log -> .txt
$prefix = "logs/smart-ic/${Day}"
Write-Host "Listing S3 objects: s3://$Bucket/$prefix*" -ForegroundColor Cyan
$listJson = & yc storage s3api list-objects --bucket $Bucket --prefix $prefix --format json 2>&1
if ($LASTEXITCODE -ne 0) {
    throw "Failed to list S3 objects: $listJson"
}

$listObj = ($listJson -join "`n") | ConvertFrom-Json
$contents = @()
if ($null -ne $listObj -and $null -ne $listObj.contents) {
    $contents = @($listObj.contents)
}

if ($contents.Count -eq 0) {
    Write-Warning "No S3 logs found for prefix '$prefix'."
}
else {
    foreach ($item in $contents) {
        $key = [string]$item.key
        if (-not $key -or $key.EndsWith("/")) { continue }
        $baseName = [System.IO.Path]::GetFileName($key)
        $txtName = "smart-ic_" + [System.IO.Path]::ChangeExtension($baseName, ".txt")
        $dstPath = Join-Path $OutDir $txtName

        & yc storage s3api get-object --bucket $Bucket --key $key $dstPath | Out-Null
        if ($LASTEXITCODE -ne 0) {
            Write-Warning "Failed to download '$key'."
        }
        else {
            Write-Host "Saved log: $dstPath" -ForegroundColor Green
        }
    }
}

# 2. Снапшот данных из YDB (ic_devices, ic_regulation_rules, ic_control_state и ic_telemetry_points за текущие сутки)
$env:YDB_TOKEN = (& yc iam create-token).Trim()
if ($LASTEXITCODE -ne 0 -or -not $env:YDB_TOKEN) {
    throw "Failed to create YDB IAM token via yc iam create-token."
}

$tzSpan = [TimeSpan]::FromHours($TzOffsetHours)
$dayParsed = [DateTime]::ParseExact($Day, "yyyy-MM-dd", [System.Globalization.CultureInfo]::InvariantCulture)
$startLocal = [DateTimeOffset]::new($dayParsed, $tzSpan)
$midLocal = $startLocal.AddHours(12)
$endLocal = $startLocal.AddDays(1)
$nowUtc = [DateTimeOffset]::UtcNow

$utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Invoke-YdbQueryLines {
    param(
        [string]$Query,
        [string]$Label
    )
    $raw = & ydb -e $Endpoint -d $Database table query execute -q $Query --format json-unicode 2>&1
    if ($LASTEXITCODE -ne 0) {
        $errText = ($raw | ForEach-Object { [string]$_ }) -join "`n"
        Write-Warning "YDB query failed for ${Label}: $errText"
        return $null
    }
    $lines = [string[]]@($raw | ForEach-Object { [string]$_ } | Where-Object { $_.Trim() -ne "" })
    return ,$lines
}

function Export-YdbQuery {
    param(
        [string]$Query,
        [string]$OutFile
    )
    $lines = Invoke-YdbQueryLines -Query $Query -Label $OutFile
    if ($null -eq $lines) { return ,@() }
    $content = if ($lines.Count -gt 0) { ($lines -join "`n") + "`n" } else { "" }
    [System.IO.File]::WriteAllText($OutFile, $content, $utf8NoBom)
    Write-Host "Saved YDB: $OutFile" -ForegroundColor Green
    return ,$lines
}

$icDeviceLines = Export-YdbQuery `
    -Query "SELECT * FROM ic_devices ORDER BY user_id, device_id;" `
    -OutFile (Join-Path $OutDir "ydb_ic_devices_${Day}.txt")

Export-YdbQuery `
    -Query "SELECT * FROM ic_regulation_rules ORDER BY user_id, device_id;" `
    -OutFile (Join-Path $OutDir "ydb_ic_regulation_rules_${Day}.txt") | Out-Null

Export-YdbQuery `
    -Query "SELECT * FROM ic_control_state ORDER BY user_id, device_id;" `
    -OutFile (Join-Path $OutDir "ydb_ic_control_state_${Day}.txt") | Out-Null

Export-YdbQuery `
    -Query "SELECT * FROM ic_room_profiles ORDER BY user_id, profile_id;" `
    -OutFile (Join-Path $OutDir "ydb_ic_room_profiles_${Day}.txt") | Out-Null

# Определяем (user_id, device_id) из ic_devices для быстрого запроса ic_telemetry_points по PRIMARY KEY
$pkTargets = [System.Collections.Generic.List[hashtable]]::new()
foreach ($line in $icDeviceLines) {
    try {
        $row = $line | ConvertFrom-Json
        if (-not $row) { continue }
        $rUid = [string]$row.user_id
        $rDid = [string]$row.device_id
        $rName = [string]$row.device_name
        if (-not $rUid -or -not $rDid) { continue }
        if ($UserId -and $rUid -ne $UserId) { continue }
        if ($DeviceName -and $rName -ne $DeviceName) { continue }
        $pkTargets.Add(@{ UserId = $rUid; DeviceId = $rDid })
    }
    catch {
        continue
    }
}

# Выгрузка ic_telemetry_points двумя 12-часовыми окнами (обход лимита 1000 строк ydb CLI)
$telemetryFile = Join-Path $OutDir "ydb_ic_telemetry_points_${Day}.txt"
$telemetryLines = [System.Collections.Generic.List[string]]::new()
$windows = @(
    @{ Start = $startLocal.ToUniversalTime(); End = $midLocal.ToUniversalTime() },
    @{ Start = $midLocal.ToUniversalTime(); End = $endLocal.ToUniversalTime() }
)

$telemetryAnySuccess = $false
$hasNonFutureWindow = $false

if ($pkTargets.Count -gt 0) {
    foreach ($tgt in $pkTargets) {
        $safeUid = $tgt.UserId.Replace("'", "''")
        $safeDid = $tgt.DeviceId.Replace("'", "''")
        foreach ($win in $windows) {
            $winStartStr = $win.Start.ToString("yyyy-MM-ddTHH:mm:ssZ")
            $winEndStr = $win.End.ToString("yyyy-MM-ddTHH:mm:ssZ")
            if ($win.Start -gt $nowUtc) {
                Write-Host "Skipping future window: $winStartStr..$winEndStr" -ForegroundColor DarkGray
                continue
            }
            $hasNonFutureWindow = $true
            $q = "SELECT * FROM ic_telemetry_points WHERE user_id = '$safeUid' AND device_id = '$safeDid' AND ts >= Timestamp('$winStartStr') AND ts < Timestamp('$winEndStr') ORDER BY ts;"
            $part = Invoke-YdbQueryLines -Query $q -Label "$telemetryFile ($($tgt.DeviceId) $winStartStr..$winEndStr)"
            if ($null -eq $part) { continue }
            $telemetryAnySuccess = $true
            foreach ($line in $part) {
                $telemetryLines.Add($line)
            }
        }
    }
}
else {
    $fallbackFilter = ""
    if ($UserId) {
        $safeUid = $UserId.Replace("'", "''")
        $fallbackFilter += " AND user_id = '$safeUid'"
    }
    if ($DeviceName) {
        $safeDeviceName = $DeviceName.Replace("'", "''")
        $fallbackFilter += " AND device_name = '$safeDeviceName'"
    }
    foreach ($win in $windows) {
        $winStartStr = $win.Start.ToString("yyyy-MM-ddTHH:mm:ssZ")
        $winEndStr = $win.End.ToString("yyyy-MM-ddTHH:mm:ssZ")
        if ($win.Start -gt $nowUtc) {
            Write-Host "Skipping future window: $winStartStr..$winEndStr" -ForegroundColor DarkGray
            continue
        }
        $hasNonFutureWindow = $true
        $q = "SELECT * FROM ic_telemetry_points WHERE ts >= Timestamp('$winStartStr') AND ts < Timestamp('$winEndStr')$fallbackFilter ORDER BY device_id, ts;"
        $part = Invoke-YdbQueryLines -Query $q -Label "$telemetryFile ($winStartStr..$winEndStr)"
        if ($null -eq $part) { continue }
        $telemetryAnySuccess = $true
        foreach ($line in $part) {
            $telemetryLines.Add($line)
        }
    }
}

if ($telemetryAnySuccess -or -not $hasNonFutureWindow) {
    $content = if ($telemetryLines.Count -gt 0) { ($telemetryLines -join "`n") + "`n" } else { "" }
    [System.IO.File]::WriteAllText($telemetryFile, $content, $utf8NoBom)
    Write-Host "Saved YDB: $telemetryFile ($($telemetryLines.Count) rows)" -ForegroundColor Green
}
else {
    Write-Warning "All ic_telemetry_points queries failed; file not written: $telemetryFile"
}

Write-Host "Done. Output directory: $OutDir" -ForegroundColor Cyan
# BUILD_END: bld-20261218T1008Z-d7f3a9c4 | dump-state.ps1 | include git branch name in dump output directory
