$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$DaemonDir = Join-Path $RootDir "core-daemon"
$VenvPython = Join-Path $DaemonDir ".venv\Scripts\python.exe"

if (-not (Test-Path $VenvPython)) {
    Write-Host "Creating Python virtual environment in $DaemonDir\.venv ..." -ForegroundColor Cyan
    python -m venv (Join-Path $DaemonDir ".venv")
    & $VenvPython -m pip install -r (Join-Path $DaemonDir "requirements.txt")
}

Write-Host "Starting RPG Loremaster Core Daemon (http://127.0.0.1:8765)..." -ForegroundColor Green
$DaemonProc = Start-Process -FilePath $VenvPython -ArgumentList "-m app.main" -WorkingDirectory $DaemonDir -PassThru

Start-Sleep -Seconds 2

Write-Host "Starting Native Click-Through Overlay (Hold Mouse4 / F13 / F9 to inspect subtitles)..." -ForegroundColor Green
Write-Host "Press Ctrl+C in this window or close the daemon process to stop." -ForegroundColor Yellow

try {
    Push-Location $DaemonDir
    & $VenvPython -m app.native_overlay
} finally {
    Pop-Location
    if ($DaemonProc -and -not $DaemonProc.HasExited) {
        Stop-Process -Id $DaemonProc.Id -Force
    }
}
