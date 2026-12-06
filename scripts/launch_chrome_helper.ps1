# Launch only the Automation Tool Chrome helper (CDP 127.0.0.1:9222).
# Does not start the app, does not touch Hermes Path CDP, and is a no-op if 9222 is already up
# and usable. Uses a dedicated user-data-dir (%LOCALAPPDATA%\AzureInkbladeAutomationChrome),
# --profile-directory=Default, --no-first-run, and --no-default-browser-check so a normal
# Start-menu Chrome cannot take over this instance.
# If 9222 is up but only chrome://profile-picker is open, the helper may close THAT
# automation-profile Chrome (command line contains AzureInkbladeAutomationChrome) and
# relaunch it. It never touches Chrome processes that lack that user-data-dir (David's
# normal Chrome). A close is also refused when the release worker is active or the
# worker check errors, or when the reason is picker_recent (uptime under 10 minutes, or not
# yet seen twice at least 60s apart). -DryRun decides and logs but never closes.
param(
  [switch]$DryRun,
  [string]$FakeProcessJson = "",
  [string]$FakeKillLog = "",
  [switch]$SelfTestClose
)

$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$HelperDir = Join-Path $Root "chrome-helper"
$ChromePort = 9222
$HelperProfile = Join-Path $env:LOCALAPPDATA "AzureInkbladeAutomationChrome"
$ProfileDirectory = "Default"
$LogDir = Join-Path $Root "grok-jobs"
$LogPath = Join-Path $LogDir "chrome_helper_launch_log.json"
$WatchPath = Join-Path $LogDir "chrome_helper_picker_watch.json"
$PolicyPy = Join-Path $Root ".venv-gpu\Scripts\python.exe"
if (-not (Test-Path $PolicyPy)) { $PolicyPy = "python" }

function Write-Log([hashtable]$entry) {
  New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
  $entry.at = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
  $items = [System.Collections.Generic.List[object]]::new()
  if (Test-Path $LogPath) {
    try {
      $parsed = Get-Content -Raw $LogPath | ConvertFrom-Json
      if ($null -ne $parsed) {
        foreach ($item in @($parsed)) {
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

function Get-ChromeProcessSnapshot {
  if ($FakeProcessJson -and (Test-Path $FakeProcessJson)) {
    $parsed = Get-Content -Raw $FakeProcessJson | ConvertFrom-Json
    $rows = @()
    foreach ($proc in @($parsed)) {
      $rows += @{
        pid = [int]$proc.pid
        command_line = [string]$proc.command_line
        running_seconds = [double]$(if ($null -ne $proc.running_seconds) { $proc.running_seconds } else { 0 })
      }
    }
    return $rows
  }
  $now = Get-Date
  $rows = @()
  foreach ($proc in @(Get-CimInstance Win32_Process -Filter "Name='chrome.exe'" -ErrorAction SilentlyContinue)) {
    $created = $null
    if ($proc.CreationDate -is [datetime]) { $created = $proc.CreationDate }
    elseif ($proc.CreationDate) {
      try { $created = [Management.ManagementDateTimeConverter]::ToDateTime($proc.CreationDate) } catch { $created = $null }
    }
    $age = 0
    if ($created) { $age = [Math]::Max(0, ($now - $created).TotalSeconds) }
    $rows += @{
      pid = [int]$proc.ProcessId
      command_line = [string]$proc.CommandLine
      running_seconds = [double]$age
    }
  }
  return $rows
}

function Quote-Arg([string]$value) {
  if ($value -match '[\s"]') { return '"' + ($value -replace '"','\"') + '"' }
  return $value
}

function Get-HelperChromeArguments {
  return @(
    ("--user-data-dir=" + (Quote-Arg $HelperProfile)),
    "--profile-directory=$ProfileDirectory",
    "--remote-debugging-address=127.0.0.1",
    "--remote-debugging-port=$ChromePort",
    "--remote-allow-origins=*",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-background-mode",
    ("--load-extension=" + (Quote-Arg $HelperDir))
  )
}

function Start-HelperChrome {
  param([string]$ChromeExe)
  $argString = [string]::Join(" ", (Get-HelperChromeArguments))
  Write-Host ("  Args:    {0}" -f $argString)
  $psi = New-Object System.Diagnostics.ProcessStartInfo
  $psi.FileName = $ChromeExe
  $psi.Arguments = $argString
  $psi.UseShellExecute = $true
  $psi.WindowStyle = [System.Diagnostics.ProcessWindowStyle]::Normal
  [void][System.Diagnostics.Process]::Start($psi)
}

function Decide-ProfilePickerClose {
  $snapshot = @(Get-ChromeProcessSnapshot)
  $payload = @{
    port_answers = $true
    only_picker = $true
    processes = $snapshot
  } | ConvertTo-Json -Depth 6 -Compress
  $psi = New-Object System.Diagnostics.ProcessStartInfo
  $psi.FileName = $PolicyPy
  $psi.Arguments = "-m tools.chrome_helper_policy --decide --watch `"$WatchPath`" --log `"$LogPath`""
  $psi.WorkingDirectory = $Root
  $psi.UseShellExecute = $false
  $psi.RedirectStandardInput = $true
  $psi.RedirectStandardOutput = $true
  $psi.RedirectStandardError = $true
  $proc = New-Object System.Diagnostics.Process
  $proc.StartInfo = $psi
  try {
    [void]$proc.Start()
    $proc.StandardInput.Write($payload)
    $proc.StandardInput.Close()
    $stdout = $proc.StandardOutput.ReadToEnd()
    $stderr = $proc.StandardError.ReadToEnd()
    if (-not $proc.WaitForExit(120000)) {
      try { $proc.Kill() } catch { }
      return @{ allowClose = $false; reason = "worker_active"; pids = @(); workerCheckError = "policy_timeout"; policyStderr = $stderr }
    }
  } catch {
    return @{ allowClose = $false; reason = "worker_active"; pids = @(); workerCheckError = "policy_exception:$($_.Exception.Message)" }
  }
  try {
    $decision = $stdout | ConvertFrom-Json
  } catch {
    return @{ allowClose = $false; reason = "worker_active"; pids = @(); workerCheckError = "policy_json"; policyStdout = $stdout; policyStderr = $stderr }
  }
  return $decision
}

function Get-ProcessCommandLineForClose([int]$ProcId) {
  if ($FakeProcessJson -and (Test-Path $FakeProcessJson)) {
    $parsed = Get-Content -Raw $FakeProcessJson | ConvertFrom-Json
    foreach ($proc in @($parsed)) {
      $candidateId = 0
      try { $candidateId = [int]$proc.pid } catch { continue }
      if ($candidateId -eq $ProcId) { return [string]$proc.command_line }
    }
    return $null
  }
  $live = Get-CimInstance Win32_Process -Filter "ProcessId=$ProcId" -ErrorAction SilentlyContinue
  if (-not $live) { return $null }
  return [string]$live.CommandLine
}

function Clear-PickerWatchFile {
  if (Test-Path $WatchPath) {
    Remove-Item $WatchPath -Force -ErrorAction SilentlyContinue
  }
}

function Close-AllowedAutomationPids([object]$Decision) {
  $closed = @()
  $ids = @()
  if ($Decision.pids) { $ids = @($Decision.pids) }
  foreach ($procId in $ids) {
    $id = 0
    try { $id = [int]$procId } catch { continue }
    if ($id -le 0) { continue }
    # Re-check the command line immediately before any close. Never use $PID (automatic).
    $commandLine = Get-ProcessCommandLineForClose $id
    if ($null -eq $commandLine) { continue }
    if ($commandLine -notlike "*AzureInkbladeAutomationChrome*") {
      Write-Host ("Refusing to close PID {0}: command line is not the automation profile." -f $id) -ForegroundColor Yellow
      continue
    }
    if ($DryRun) { $closed += $id; continue }
    if ($FakeKillLog) {
      $line = [string]$id + [Environment]::NewLine
      [System.IO.File]::AppendAllText($FakeKillLog, $line)
      $closed += $id
      continue
    }
    # /T only after the command-line re-check; this is still only our user-data-dir process tree.
    $killed = Start-Process -FilePath "taskkill.exe" -ArgumentList "/PID",$id,"/T","/F" -Wait -PassThru -WindowStyle Hidden
    if ($killed.ExitCode -eq 0 -or -not (Get-Process -Id $id -ErrorAction SilentlyContinue)) {
      $closed += $id
    }
  }
  return $closed
}

if ($SelfTestClose) {
  if (-not $DryRun -and -not $FakeKillLog) {
    Write-Host "SelfTestClose refused: require -DryRun or -FakeKillLog so no live Chrome is closed." -ForegroundColor Red
    exit 1
  }
  if (-not $FakeProcessJson -or -not (Test-Path $FakeProcessJson)) {
    Write-Host "SelfTestClose refused: -FakeProcessJson is required." -ForegroundColor Red
    exit 1
  }
  $snapshot = @(Get-ChromeProcessSnapshot)
  $ids = @()
  foreach ($proc in $snapshot) { $ids += [int]$proc.pid }
  $decision = @{ allowClose = $true; reason = "self_test"; pids = $ids }
  $closed = Close-AllowedAutomationPids $decision
  Write-Host ("SELF_TEST_CLOSE pids=" + ($closed -join ","))
  exit 0
}

$version = Test-CdpVersion
if ($null -eq $version) {
  Clear-PickerWatchFile
}
if ($null -ne $version) {
  $page = Test-UsablePage
  if ($page.ok) {
    Write-Host ("Chrome helper already ready on 127.0.0.1:{0} ({1})" -f $ChromePort, $version.Browser) -ForegroundColor Green
    Clear-PickerWatchFile
    Write-Log @{ action = "already_running"; ready = $true; browser = [string]$version.Browser; port = $ChromePort }
    exit 0
  }
  if ($page.reason -eq "profile_picker") {
    Write-Host "Chrome is on 9222 but only the profile picker is open. Checking whether the automation profile may be relaunched." -ForegroundColor Yellow
    $decision = Decide-ProfilePickerClose
    $reason = [string]$decision.reason
    $allow = [bool]$decision.allowClose
    if (-not $allow) {
      Write-Host ("Not closing any Chrome (reason={0}). David's normal Chrome is never touched." -f $reason) -ForegroundColor Yellow
      Write-Log @{ action = "already_running_unusable"; ready = $false; reason = $page.reason; closeReason = $reason; port = $ChromePort; dryRun = [bool]$DryRun }
      exit 2
    }
    $closed = Close-AllowedAutomationPids $decision
    Write-Host ("Policy allowed close of automation profile-picker PIDs: {0} (dryRun={1})" -f (($closed -join ","), [bool]$DryRun))
    if ($DryRun) {
      Write-Log @{ action = "would_close_profile_picker"; ready = $false; reason = $reason; pids = $closed; port = $ChromePort; dryRun = $true }
      exit 2
    }
    Write-Log @{ action = "closed_profile_picker"; ready = $false; reason = $reason; pids = $closed; port = $ChromePort }
    $deadline = (Get-Date).AddSeconds(20)
    while ((Get-Date) -lt $deadline) {
      if ($null -eq (Test-CdpVersion)) { break }
      Start-Sleep -Seconds 1
    }
    # Fall through and relaunch with --profile-directory=Default.
  } else {
    Write-Host "Chrome is on 9222 but has no usable page ($($page.reason)). Not killing it. Select the automation profile if the picker is showing." -ForegroundColor Yellow
    Clear-PickerWatchFile
    Write-Log @{ action = "already_running_unusable"; ready = $false; reason = $page.reason; port = $ChromePort }
    exit 2
  }
}

if ($DryRun) {
  Write-Host "Dry run: would launch the helper Chrome with a dedicated user-data-dir and --profile-directory=Default. Not starting it." -ForegroundColor Yellow
  Write-Log @{ action = "would_launch"; ready = $false; dryRun = $true; port = $ChromePort }
  exit 0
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
try {
  Start-HelperChrome -ChromeExe $chromeExe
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
