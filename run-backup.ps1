# Scheduled-run wrapper. Logs to logs\backup-YYYY-MM-DD.log and exits with the
# script's exit code so Task Scheduler shows failures.
#
# Register (run once, in an elevated or normal PowerShell):
#   $a = New-ScheduledTaskAction -Execute "powershell.exe" `
#        -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$PWD\run-backup.ps1`""
#   $t = New-ScheduledTaskTrigger -Daily -At 3:30am
#   Register-ScheduledTask -TaskName "Blink card backup" -Action $a -Trigger $t `
#        -Description "Copy Blink Sync Module XR clips to the PC"

$ErrorActionPreference = "Continue"
Set-Location -Path $PSScriptRoot

$logDir = Join-Path $PSScriptRoot "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$log = Join-Path $logDir ("backup-{0:yyyy-MM-dd}.log" -f (Get-Date))

"=== $(Get-Date -Format s) starting backup ===" | Tee-Object -FilePath $log -Append

$output = & .\.venv\Scripts\python.exe blink_backup.py backup *>&1
$code = $LASTEXITCODE
$output | Tee-Object -FilePath $log -Append

# Card-side pruning is opt-in and deliberately NOT enabled here. Only add it
# after `verify-delete` has confirmed deletes actually stick on your module,
# e.g.:
# & .\.venv\Scripts\python.exe blink_backup.py prune --confirm --older-than-days 14 `
#     *>&1 | Tee-Object -FilePath $log -Append

"=== $(Get-Date -Format s) finished, exit $code ===" | Tee-Object -FilePath $log -Append

# Write status.json for the tray app to read.
$summary = ($output | Where-Object { $_ -match '\S' } | Select-Object -Last 3) -join " | "
$status = @{
    ok        = ($code -eq 0)
    exit_code = $code
    ran_at    = (Get-Date -Format "o")
    summary   = $summary
    log       = $log
} | ConvertTo-Json
$status | Set-Content (Join-Path $PSScriptRoot "status.json") -Encoding utf8

if ($code -ne 0) {
    # Pull the most informative line from the output for the toast body.
    $lastLines = ($output | Where-Object { $_ -match '\S' } | Select-Object -Last 3) -join " | "
    & .\.venv\Scripts\python.exe blink_backup.py notify `
        --title "Blink Backup FAILED" `
        --body $lastLines `
        --log $log
}

exit $code
