# Restore or remove AzureInkbladeChromeHelper. If a pre-register backup XML exists, reimport it; otherwise unregister.
param(
  [string]$BackupDir = "C:\Users\David\Documents\Automation tool\backups\chrome-helper-task-2026-12-04"
)
$ErrorActionPreference = "Stop"
$TaskName = "AzureInkbladeChromeHelper"
$backupXml = Join-Path $BackupDir "$TaskName.existing.xml"
$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($existing) {
  Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
  Write-Host "Unregistered $TaskName"
}
if (Test-Path $backupXml) {
  Register-ScheduledTask -TaskName $TaskName -Xml (Get-Content $backupXml -Raw) -Force | Out-Null
  Write-Host "Restored previous $TaskName from $backupXml"
} else {
  Write-Host "No previous task backup; $TaskName left unregistered."
}
