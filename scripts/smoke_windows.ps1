param(
    [Parameter(Mandatory)][string]$Version,
    [string]$DistPath = "dist"
)

$ErrorActionPreference = "Stop"
$name = "lllarge-v$Version-windows-x64.exe"
$exe = (Resolve-Path -LiteralPath (Join-Path $DistPath $name)).Path
$hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $exe).Hash.ToLowerInvariant()
$manifest = Get-Content -Raw -LiteralPath (Join-Path $DistPath "SHA256SUMS.txt")
if ($manifest.Trim() -cne "$hash  $name") { throw "Checksum or filename mismatch" }

$port = 18765
if ([Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners().Port -contains $port) {
    throw "Port $port is in use. Smoke test did not start."
}
$base = "http://127.0.0.1:$port"
$tempRoot = (Resolve-Path -LiteralPath ([IO.Path]::GetTempPath())).Path
$folder = "lllarge-smoke-" + [guid]::NewGuid().ToString("N")
$data = Join-Path $tempRoot $folder
$null = New-Item -ItemType Directory -Path $data
$process = $null
$readyName = 'Local\lllarge-update-' + [guid]::NewGuid().ToString('N')
$ready = [Threading.EventWaitHandle]::new($false, 'ManualReset', $readyName)
try {
    $launch = @("--mock", "--no-browser", "--port", "$port", "--data-dir", ('"' + $data + '"'))
    $priorSignal = $env:LLLARGE_UPDATE_READY
    try {
        $env:LLLARGE_UPDATE_READY = $readyName
        $process = Start-Process -WindowStyle Hidden -FilePath $exe -ArgumentList $launch -PassThru
    } finally {
        $env:LLLARGE_UPDATE_READY = $priorSignal
    }
    $deadline = [DateTime]::UtcNow.AddSeconds(60)
    do {
        if ($process.HasExited) { throw "EXE exited during startup ($($process.ExitCode))" }
        try {
            $page = Invoke-WebRequest -UseBasicParsing -Uri "$base/" -TimeoutSec 2
            break
        } catch {
            if ([DateTime]::UtcNow -gt $deadline) { throw "Startup timed out" }
            Start-Sleep -Milliseconds 250
        }
    } while ($true)

    if ($page.StatusCode -ne 200 -or $page.Content -notmatch 'const TOKEN = "([a-zA-Z0-9_-]+)"') {
        throw "Missing UI or session token"
    }
    $headers = @{"X-LLLarge-Token" = $Matches[1]}
    if ($page.Content.Contains('<!-- include ') -or !$page.Content.Contains('id="job-detail-panel"') -or
        !$page.Content.Contains('function renderUploadReport(') -or !$page.Content.Contains('id="jd-summary"') -or
        !$page.Content.Contains('function refreshJobs(') -or !$page.Content.Contains('.jd-transfer')) {
        throw "Packaged UI fragments were not assembled"
    }
    $health = Invoke-WebRequest -UseBasicParsing -Uri "$base/api/health" -Headers $headers -TimeoutSec 5
    $status = Invoke-WebRequest -UseBasicParsing -Uri "$base/api/auth/status" -Headers $headers -TimeoutSec 5
    $info = ConvertFrom-Json $health.Content
    $auth = ConvertFrom-Json $status.Content
    if ($health.StatusCode -ne 200 -or $status.StatusCode -ne 200 -or
        $info.version -cne $Version -or $info.backend -ne "mock" -or $auth.backend_name -ne "mock" -or
        $info.db_path -ne (Join-Path $data "mock\state.sqlite")) {
        throw "Unexpected API response, version or database for the mock build"
    }
    if (!$ready.WaitOne(5000)) { throw "Missing startup signal for Windows update helper" }
    foreach ($language in @("en-US", "ru-RU")) {
        $body = ConvertTo-Json @{ language = $language }
        $null = Invoke-RestMethod -Method Put -Uri "$base/api/settings" -Headers $headers `
            -ContentType "application/json" -Body $body -TimeoutSec 5
        $view = Invoke-WebRequest -UseBasicParsing -Uri "$base/" -TimeoutSec 5
        if (!$view.Content.Contains('<html lang="' + $language + '"') -or
            $view.Content.Contains('[[ui.')) {
            throw "Missing or incomplete UI translation for $language"
        }
    }
    # Exercise the packaged scanner, queue and final read-back on a disposable mock library.
    if (!$page.Content.Contains('id="ss-picker"') -or !$page.Content.Contains('state.smartReview =')) {
        throw "Missing Smart Switch UI"
    }
    $source = Join-Path $data "synthetic"
    $index = Join-Path $source "Photo\SmartSwitch\tmp\PHOTO"
    $camera = Join-Path $source "Photo\DCIM\Camera"
    $icons = Join-Path $source "CATEGORY_ICON"
    foreach ($part in @($index, $camera, $icons)) {
        $null = New-Item -ItemType Directory -Force -Path $part
    }
    $image = Join-Path $camera "sample.jpg"
    $fixtures = Join-Path (Split-Path -Parent $PSScriptRoot) "tests"
    $generate = 'import sys,pathlib; sys.path.insert(0,sys.argv[1]); from synthetic_motion import motion_jpeg; pathlib.Path(sys.argv[2]).write_bytes(motion_jpeg())'
    uv run --no-sync python -c $generate $fixtures $image
    if ($LASTEXITCODE -ne 0) { throw "Cannot generate the synthetic Motion Photo" }
    [IO.File]::WriteAllBytes((Join-Path $icons "ignore.jpg"), [byte[]](255, 216, 255, 217))
    $entry = @{ FileName="sample.jpg"; FilePath="/mnt/sdcard/DCIM/Camera/sample.jpg"
                Length=(Get-Item -LiteralPath $image).Length; Taken=1701234567123; is_favorite=$true }
    $manifestJson = ConvertTo-Json -Depth 5 -InputObject @{categoryType="PHOTO"; count=1; files=@($entry)}
    [IO.File]::WriteAllText((Join-Path $index "PHOTO_INFO.json"), $manifestJson)
    $request = @{ Headers=$headers; ContentType="application/json"; TimeoutSec=10; Method="Post" }
    $payload = ConvertTo-Json -Depth 5 -InputObject @{
        paths=@($source); preview=$true; check_remote=$true
        smart_switch=@{favorites=$true; albums=$true; motion="pair"}
    }
    $plan = Invoke-RestMethod @request -Uri "$base/api/jobs/dry-run/upload" -Body ([Text.Encoding]::UTF8.GetBytes($payload))
    if ($plan.discovered_files -ne 1 -or $plan.smart_switch.photos -ne 1 -or
        $plan.smart_switch.live_pairs -ne 1 -or $plan.to_transfer_count -ne 2 -or
        !$plan.smart_switch.requires_review -or !$plan.smart_switch.revision) {
        throw "Incorrect Smart Switch selection in packaged application"
    }
    $jobUrl = "$base/api/jobs/$($plan.job_id)"
    $null = Invoke-RestMethod @request -Uri "$jobUrl/start?smart_revision=$($plan.smart_switch.revision)"
    $deadline = [DateTime]::UtcNow.AddSeconds(15)
    do {
        Start-Sleep -Milliseconds 100
        $job = Invoke-RestMethod -Uri $jobUrl -Headers $headers -TimeoutSec 5
    } while ($job.status -eq "running" -and [DateTime]::UtcNow -lt $deadline)
    $result = (ConvertFrom-Json $job.config_json).smart_switch.results
    if ($job.status -ne "completed" -or $job.completed_items -ne 2 -or
        $result.confirmed_dates -ne 1 -or $result.confirmed_actions -ne 2) {
        throw "Packaged Smart Switch transfer did not verify date, album and favorite"
    }
    $outputJson = ConvertTo-Json @{target_dir=$data}
    $exported = Invoke-RestMethod @request -Uri "$jobUrl/smart-switch/live-photos" -Body ([Text.Encoding]::UTF8.GetBytes($outputJson))
    if ($exported.created -ne 1 -or $exported.bytes -ne $plan.to_transfer_bytes -or
        @(Get-ChildItem -LiteralPath (Join-Path $data "Live Photos") -File -Recurse).Count -ne 2) {
        throw "Packaged Live Photo export is incomplete"
    }
    Write-Host "Smoke passed: Smart Switch pair upload and export, date, album and favorite (mock)"
    Write-Host "Smoke passed: startup signal and HTTP 200 for /, /api/health and /api/auth/status (mock v$Version)"
} finally {
    $ready.Dispose()
    if ($process -and !$process.HasExited) {
        # PyInstaller's parent cleans its extraction directory when its child exits.
        Get-CimInstance Win32_Process -Filter "ParentProcessId=$($process.Id)" |
            Where-Object { $_.ExecutablePath -eq $exe } |
            ForEach-Object { Stop-Process -Id $_.ProcessId -ErrorAction SilentlyContinue }
        if (!$process.WaitForExit(10000)) { $process.Kill(); $process.WaitForExit() }
    }
    $resolved = (Resolve-Path -LiteralPath $data).Path
    if ((Split-Path -Parent $resolved) -eq $tempRoot.TrimEnd('\') -and
        (Split-Path -Leaf $resolved) -eq $folder -and !(Get-Item -LiteralPath $resolved).LinkType) {
        Remove-Item -LiteralPath $resolved -Recurse -Force
    }
}
