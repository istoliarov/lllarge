param(
    [string]$Version = "0.3.2"
)

$ErrorActionPreference = "Stop"

Write-Host "Building lllarge v$Version standalone Windows x64 desktop executable (console-free)..." -ForegroundColor Cyan

uv sync --group build

$exeBaseName = "lllarge-v$Version-windows-x64"
uv run pyinstaller `
    --noconfirm `
    --clean `
    --onefile `
    --windowed `
    --icon "assets\lllarge.ico" `
    --splash "assets\lllarge-splash.png" `
    --name $exeBaseName `
    --paths src `
    --add-data "src\lllarge\web\static;lllarge\web\static" `
    --collect-all pyicloud `
    --collect-all keyring `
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

$exePath = Join-Path "dist" "$exeBaseName.exe"
if (-not (Test-Path $exePath)) {
    throw "Expected artifact not found: $exePath"
}

$hash = (Get-FileHash -Algorithm SHA256 -Path $exePath).Hash.ToLowerInvariant()
$sumLine = "$hash  $exeBaseName.exe"
Set-Content -Path (Join-Path "dist" "SHA256SUMS.txt") -Value $sumLine -Encoding ascii

$sizeMb = [Math]::Round((Get-Item $exePath).Length / 1MB, 2)
Write-Host "Built: $exePath ($sizeMb MB)" -ForegroundColor Green
Write-Host "SHA256: $hash" -ForegroundColor Green
