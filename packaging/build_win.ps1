# One-click Windows build script for slim LiteDive.exe (optional Inno Setup installer)
# Run on Windows inside the `dive` conda/venv environment:
#   powershell -ExecutionPolicy Bypass -File packaging/build_win.ps1

$ErrorActionPreference = "Stop"
$RootDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $RootDir

try {
    python -c "import PyInstaller" 2>$null
    if ($LASTEXITCODE -ne 0) { throw "missing" }
} catch {
    Write-Host "[Build] Installing pyinstaller..."
    pip install pyinstaller
}

Write-Host "[Build] Running PyInstaller (slim Pillow + trimmed PySide6)..."
pyinstaller --noconfirm --clean packaging/LiteDive.spec

$OutDir = Join-Path $RootDir "dist\LiteDive"
$SizeMB = [math]::Round(((Get-ChildItem -Recurse $OutDir | Measure-Object -Property Length -Sum).Sum / 1MB), 1)
Write-Host "[Build] Built: $OutDir ($SizeMB MB)"

# Optional: build single-file setup installer if Inno Setup (ISCC.exe) is installed
$Iscc = Get-Command "ISCC.exe" -ErrorAction SilentlyContinue
if ($Iscc) {
    Write-Host "[Build] Building LiteDive-Setup.exe via Inno Setup..."
    & $Iscc.Source (Join-Path $RootDir "packaging\LiteDive.iss")
} else {
    Write-Host "[Build] Tip: Install Inno Setup and compile packaging\LiteDive.iss to create LiteDive-Setup.exe"
}
