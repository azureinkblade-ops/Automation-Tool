# Launch only the Automation Tool Chrome helper (CDP 127.0.0.1:9222).
# Does not start the app, does not touch Hermes Path CDP, and is a no-op if 9222 is already up.
# Profile: %LOCALAPPDATA%\AzureInkbladeAutomationChrome  (last-used: Default)
param()

$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$HelperDir = Join-Path $Root "chrome-helper"
$ChromePort = 9222
$HelperProfile = Join-Path $env:LOCALAPPDATA "AzureInkbladeAutomationChrome"
$ProfileDirectory = "Default"
$LogDir = Join-Path $Root "grok-jobs"
$LogPath = Join-Path $LogDir "chrome_helper_launch_log.json"

function Write-Log([hashtable]$entry) {
  New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
  $entry.at = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
  $items = [System.Collections.Generic.List[object]]::new()
  if (Test-Path $LogPath) {
    try {
      $parsed = Get-Content -Raw $LogPath | ConvertFrom-Json
      if ($null -ne $parsed) {
        foreach ($item in @($parsed)) {
          # Skip the wrapped Count/value objects created by earlier ConvertTo-Json array bugs.
          $names = @()
          if ($item -is [System.Management.Automation.PSObject]) { $names = @($item.PSObject.Properties.Name) }
          elseif ($item -is [hashtable]) { $names = @($item.Keys) }
          if ($names -contains "at" -or $names -contains "action") { [void]$items.Add($item) }
        }
      }
    } catch { }
  }
  [void]$items.Add([pscustomobject]$entry)
  $keep = $items
  if ($items.Count -gt 200) { $keep = [System.Collections.Generic.List[object]]($items | Select-Object -Last 200) }
  $arr = @($keep)
  $json = $arr | ConvertTo-Json -Depth 6
  if ($arr.Count -le 1 -and $json -notmatch "^\s*\[") { $json = "[" + [Environment]::NewLine + $json + [Environment]::NewLine + "]" }
  $tmp = "$LogPath.tmp"
  Set-Content -Path $tmp -Value $json -Encoding UTF8
  Move-Item $tmp $LogPath -Force
}

function Get-ChromeExe {
  foreach ($c in @(
      "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
      "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe"
    )) {
    if (Test-Path $c) { return $c }
  }
  $onPath = Get-Command chrome.exe -ErrorAction SilentlyContinue
  if ($onPath) { return $onPath.Source }
  return $null
}

function Test-CdpVersion {
  try {
    return Invoke-RestMethod -Uri "http://127.0.0.1:$ChromePort/json/version" -TimeoutSec 3 -ErrorAction Stop
  } catch { return $null }
}

function Test-UsablePage {
  try {
    $list = Invoke-RestMethod -Uri "http://127.0.0.1:$ChromePort/json/list" -TimeoutSec 3 -ErrorAction Stop
  } catch { return @{ ok = $false; reason = "cdp_list_failed"; pages = 0; picker = $false } }
  $pages = @($list | Where-Object { $_.type -eq "page" })
  $picker = [bool]($pages | Where-Object { [string]$_.url -like "chrome://profile-picker*" })
  $usable = [bool]($pages | Where-Object { [string]$_.url -notlike "chrome://profile-picker*" })
  if ($picker -and -not $usable) {
    return @{ ok = $false; reason = "profile_picker"; pages = $pages.Count; picker = $true }
  }
  if (-not $usable) {
    return @{ ok = $false; reason = "no_usable_page"; pages = $pages.Count; picker = $picker }
  }
  return @{ ok = $true; reason = "ready"; pages = $pages.Count; picker = $false }
}

$version = Test-CdpVersion
if ($null -ne $version) {
  $page = Test-UsablePage
  if ($page.ok) {
    Write-Host ("Chrome helper already ready on 127.0.0.1:{0} ({1})" -f $ChromePort, $version.Browser) -ForegroundColor Green
    Write-Log @{ action = "already_running"; ready = $true; browser = [string]$version.Browser; port = $ChromePort }
    exit 0
  }
  Write-Host "Chrome is on 9222 but has no usable page ($($page.reason)). Not killing it. Select the automation profile if the picker is showing." -ForegroundColor Yellow
  Write-Log @{ action = "already_running_unusable"; ready = $false; reason = $page.reason; port = $ChromePort }
  exit 2
}

if (-not (Test-Path $HelperDir)) {
  Write-Host "ERROR: chrome-helper extension folder is missing: $HelperDir" -ForegroundColor Red
  Write-Log @{ action = "failed"; ready = $false; reason = "helper_dir_missing" }
  exit 1
}
if (-not (Test-Path $HelperProfile)) {
  Write-Host "ERROR: Automation Chrome profile is missing: $HelperProfile" -ForegroundColor Red
  Write-Log @{ action = "failed"; ready = $false; reason = "profile_missing" }
  exit 1
}

$chromeExe = Get-ChromeExe
if (-not $chromeExe) {
  Write-Host "ERROR: chrome.exe not found; cannot start Chrome helper." -ForegroundColor Red
  Write-Log @{ action = "failed"; ready = $false; reason = "chrome_exe_missing" }
  exit 1
}

Write-Host ("Launching Automation Tool Chrome helper from {0}" -f $chromeExe) -ForegroundColor Green
Write-Host ("  CDP:     127.0.0.1:{0}" -f $ChromePort)
Write-Host ("  Profile: {0} ({1})" -f $HelperProfile, $ProfileDirectory)
Write-Host ("  Ext:     {0}" -f $HelperDir)

$cdpArgs = @(
  "--user-data-dir=`"$HelperProfile`"",
  "--profile-directory=$ProfileDirectory",
  "--remote-debugging-address=127.0.0.1",
  "--remote-debugging-port=$ChromePort",
  "--remote-allow-origins=*",
  "--disable-background-mode",
  "--load-extension=`"$HelperDir`""
)
try {
  Start-Process -FilePath $chromeExe -ArgumentList $cdpArgs -WindowStyle Normal | Out-Null
} catch {
  Write-Host ("ERROR: Failed to launch Chrome: {0}" -f $_.Exception.Message) -ForegroundColor Red
  Write-Log @{ action = "failed"; ready = $false; reason = "launch_exception"; error = $_.Exception.Message }
  exit 1
}

$deadline = (Get-Date).AddSeconds(25)
$version = $null
while ((Get-Date) -lt $deadline) {
  $version = Test-CdpVersion
  if ($null -ne $version) { break }
  Start-Sleep -Seconds 1
}
if ($null -eq $version) {
  Write-Host "ERROR: Chrome helper did not become reachable on port $ChromePort." -ForegroundColor Red
  Write-Log @{ action = "failed"; ready = $false; reason = "cdp_timeout"; port = $ChromePort }
  exit 2
}

$page = Test-UsablePage
if (-not $page.ok) {
  Write-Host ("ERROR: Chrome helper is up but not usable ({0}). If the profile picker is showing, select Default and retry." -f $page.reason) -ForegroundColor Red
  Write-Log @{ action = "started_unusable"; ready = $false; reason = $page.reason; browser = [string]$version.Browser }
  exit 2
}

Write-Host ("Chrome helper READY  127.0.0.1:{0} ({1})" -f $ChromePort, $version.Browser) -ForegroundColor Green
Write-Log @{ action = "started"; ready = $true; browser = [string]$version.Browser; port = $ChromePort }
exit 0
