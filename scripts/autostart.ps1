# Keeps GUY startable from the online panel: registers a Windows logon task that runs the launcher (backend\app\launcher.py).
#   .\scripts\autostart.ps1            register (or update) the task: it starts at every login of this Windows user
#   .\scripts\autostart.ps1 -Remove    remove it again
# It needs no administrator rights (a per-user task). The task only starts the LAUNCHER, a tiny program that starts GUY when it is not
# running, restarts it after a crash, keeps the Kick tunnel alive, and starts GUY when an admin presses Start in the panel.
param([switch]$Remove)

$ErrorActionPreference = "Stop"
$name = "StealthBot launcher"

if ($Remove) {
    if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $name -Confirm:$false
        Write-Host "Removed the '$name' task. GUY no longer starts by itself; stop a running launcher with: Get-Process pythonw | Stop-Process"
    } else {
        Write-Host "There is no '$name' task."
    }
    return
}

$python = Join-Path $env:LOCALAPPDATA "stealthbot\venv\Scripts\pythonw.exe"   # pythonw: no console window
if (-not (Test-Path $python)) { throw "The bot's Python was not found at $python. Run scripts\setup.ps1 first." }
$backend = (Resolve-Path (Join-Path $PSScriptRoot "..\backend")).Path

$action = New-ScheduledTaskAction -Execute $python -Argument "-m app.launcher" -WorkingDirectory $backend
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Force `
    -Description "Starts and watches GUY (the stream chat bot) and its Kick tunnel; lets the online panel press Start." | Out-Null
Write-Host "Registered the '$name' task: it runs at every login. To start it right now:  Start-ScheduledTask -TaskName '$name'"
