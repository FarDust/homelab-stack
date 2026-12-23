# Thin launcher: registers a hidden, BelowNormal 15-minute Task Scheduler entry that runs `drive-health publish`.
# Usage: register-windows-task.ps1 -ProjectDir <deployed copy> -EnvFile <private env> [-Uv <uv.exe>]
# Runs as the current user, not elevated, with no stored password. Never starts WSL. Uninstall:
#   Unregister-ScheduledTask -TaskName drive-health -Confirm:$false

param(
    [Parameter(Mandatory)] [string] $ProjectDir,
    [Parameter(Mandatory)] [string] $EnvFile,
    [string] $Uv = (Get-Command uv).Source,
    [string] $TaskName = 'drive-health'
)
$argLine = "--headless `"$Uv`" run --frozen --python 3.13 --project `"$ProjectDir`" drive-health publish --env-file `"$EnvFile`""
$action = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\conhost.exe" -Argument $argLine -WorkingDirectory $ProjectDir
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 15)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$settings.Priority = 7  # BelowNormal
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Description 'Publishes physical drive health into the running WSL node exporter. See docs/adr/drive_health_monitoring_adr.md' -Force
Get-ScheduledTask -TaskName $TaskName | Select-Object TaskName, State
