#Requires -Version 7
# Thin launcher: registers a hidden, BelowNormal 5-minute Task Scheduler entry that runs `memory-guard check`.
# Usage: register-windows-task.ps1 -ProjectDir <deployed copy> -EnvFile <private env> [-Uvw <uvw.exe>]
# Runs as the current user, logged-on only, with no stored password. Uninstall:
#   Unregister-ScheduledTask -TaskName memory-guard -Confirm:$false

param(
    [Parameter(Mandatory)] [string] $ProjectDir,
    [Parameter(Mandatory)] [string] $EnvFile,
    [ValidateScript({ (Split-Path $_ -Leaf) -eq 'uvw.exe' }, ErrorMessage = 'Pass uvw.exe: uv.exe opens a console window.')]
    [string] $Uvw = (Get-Command uvw).Source,
    [string] $TaskName = 'memory-guard'
)
# uvw hides the console and passes on the exit code; conhost --headless always reported 0.
$argLine = "run --frozen --python 3.13 --project `"$ProjectDir`" memory-guard check --env-file `"$EnvFile`""
$action = New-ScheduledTaskAction -Execute $Uvw -Argument $argLine -WorkingDirectory $ProjectDir
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 5)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$settings.Priority = 7  # BelowNormal
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Description 'Alerts on low free virtual memory or RAM; opt-in WSL cache drop (kill switch MEMORY_GUARD_RECLAIM_ENABLED=false). See docs/adr/memory_guard_adr.md' -Force
Get-ScheduledTask -TaskName $TaskName | Select-Object TaskName, State
