# Automation Tool uptime watchdog. Run by the AzureInkbladeWatchdog scheduled task every 10 minutes
# while David is logged on, and at logon. Decision logic is in tools\uptime_watchdog.py (tested in
# tests\test_uptime_watchdog.py): start only app.py (no browser) when nothing listens on :8765; run
# scripts\launch_chrome_helper.ps1 when nothing listens on :9222 and no release worker is active.
# Writes grok-jobs\watchdog\status.json and appends grok-jobs\watchdog\watchdog.log.
# Never reads cookies, browser storage, .env files or tokens. Never touches David's normal Chrome,
# ComfyUI, or the Hermes Path CDP.
param([switch]$DryRun)
$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Py = Join-Path $Root ".venv-gpu\Scripts\python.exe"
if (-not (Test-Path $Py)) { $Py = "python" }
$argsList = @("-m", "tools.uptime_watchdog")
if ($DryRun) { $argsList += "--dry-run" }
Push-Location $Root
try {
  $env:CUDA_VISIBLE_DEVICES = ""
  & $Py @argsList *> $null
  exit $LASTEXITCODE
} finally {
  Pop-Location
}
