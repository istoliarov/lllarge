param(
    [string]$Version,
    [string]$DistPath = "dist"
)

$ErrorActionPreference = "Stop"

uv sync --locked --no-dev --group build --inexact
if ($LASTEXITCODE -ne 0) {
    throw "uv sync failed with exit code $LASTEXITCODE"
}

$projectVersion = uv run --no-sync python scripts/release.py
if ($LASTEXITCODE -ne 0 -or !$projectVersion) { throw "Cannot resolve project version" }
if ($Version -and $Version -cne $projectVersion) {
    throw "Requested version $Version does not match project version $projectVersion"
}
$Version = $projectVersion
Write-Host "Building lllarge v$Version standalone Windows x64 desktop executable..." -ForegroundColor Cyan
$exeBaseName = "lllarge-v$Version-windows-x64"
$splash = "build\lllarge-splash-icons.png"
& "$PSScriptRoot\build_splash.ps1" -OutputPath $splash
uv run --no-sync python scripts/package_windows.py `
    --noconfirm `
    --clean `
    --onefile `
    --windowed `
    --distpath $DistPath `
    --icon "assets\lllarge.ico" `
    --manifest "scripts\windows.manifest" `
    --splash $splash `
    --name $exeBaseName `
    --paths src `
    --add-data "LICENSE;." `
    --add-data "src\lllarge\web\static;lllarge\web\static" `
    --add-data "src\lllarge\locales;lllarge\locales" `
    --add-data "src\lllarge\platform\apply_update.ps1;lllarge\platform" `
    --exclude-module pyicloud `
    --exclude-module pyicloud_ipd.cmdline `
    --exclude-module keyrings.alt `
    --exclude-module keyrings `
    --exclude-module starlette.testclient `
    --exclude-module fastapi.testclient `
    --exclude-module pytest `
    --exclude-module _pytest `
    --exclude-module PyInstaller `
    --exclude-module _pyinstaller_hooks_contrib `
    --exclude-module pythonnet._pyinstaller `
    --exclude-module webview.__pyinstaller `
    --exclude-module flask `
    --exclude-module waitress `
    --collect-all tzdata `
    --collect-all webview `
    --collect-all pythonnet `
    --collect-all clr_loader `
    --collect-data fido2 `
    --collect-data certifi `
    --collect-submodules uvicorn `
    --collect-submodules fastapi `
    --collect-submodules starlette `
    --collect-submodules anyio `
    --collect-submodules h11 `
    src\lllarge\__main__.py

if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller build failed with exit code $LASTEXITCODE"
}

$exePath = Join-Path $DistPath "$exeBaseName.exe"
if (-not (Test-Path $exePath)) {
    throw "Expected artifact not found: $exePath"
}

$hash = (Get-FileHash -Algorithm SHA256 -Path $exePath).Hash.ToLowerInvariant()
$sumLine = "$hash  $exeBaseName.exe"
Set-Content -Path (Join-Path $DistPath "SHA256SUMS.txt") -Value $sumLine -Encoding ascii

& "$PSScriptRoot\smoke_windows.ps1" -Version $Version -DistPath $DistPath
uv run --no-sync python scripts/check_bundle.py $exePath
if ($LASTEXITCODE -ne 0) { throw "Unexpected modules in Windows bundle" }

$sizeMb = [Math]::Round((Get-Item $exePath).Length / 1MB, 2)
Write-Host "Built: $exePath ($sizeMb MB)" -ForegroundColor Green
Write-Host "SHA256: $hash" -ForegroundColor Green
