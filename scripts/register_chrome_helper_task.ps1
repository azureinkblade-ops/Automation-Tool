# Register AzureInkbladeChromeHelper (logon + 07:40, 08:05, and 14:05). Backs up any existing task first.
param(
  [string]$BackupDir = "C:\Users\David\Documents\Automation tool\backups\chrome-helper-task-2026-12-06"
)
$ErrorActionPreference = "Stop"
$TaskName = "AzureInkbladeChromeHelper"
$XmlPath = Join-Path $PSScriptRoot "AzureInkbladeChromeHelper.xml"
New-Item -ItemType Directory -Force -Path $BackupDir | Out-Null
$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($existing) {
  $backupXml = Join-Path $BackupDir "$TaskName.existing.xml"
  (Export-ScheduledTask -TaskName $TaskName) | Out-File -FilePath $backupXml -Encoding unicode
  Write-Host "Backed up existing task to $backupXml"
}
Register-ScheduledTask -TaskName $TaskName -Xml (Get-Content $XmlPath -Raw) -Force | Out-Null
Copy-Item $XmlPath (Join-Path $BackupDir "AzureInkbladeChromeHelper.registered.xml") -Force
$task = Get-ScheduledTask -TaskName $TaskName
Write-Host ("Registered {0} state={1} triggers={2}" -f $TaskName, $task.State, $task.Triggers.Count)
Get-ScheduledTaskInfo -TaskName $TaskName | Format-List TaskName, NextRunTime, LastTaskResult
