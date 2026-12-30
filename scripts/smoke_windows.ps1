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
