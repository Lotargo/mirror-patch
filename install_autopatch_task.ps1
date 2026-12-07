# PowerShell script to install and start Antigravity Auto-Patcher watcher in Windows Task Scheduler (autostart)

[CmdletBinding()]
param(
    [double]$Interval = 3.0,
    [double]$Debounce = 3.0,
    [double]$RetryInterval = 20.0,
    [switch]$NoNotify,
    [switch]$NoStart
)

$ErrorActionPreference = "Stop"

$taskName = "AntigravityAutoPatcher"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$mainScript = Join-Path $scriptDir "source\main.py"

if (-not (Test-Path $mainScript)) {
    throw "source\main.py not found at $mainScript"
}

$candidates = @(
    (Join-Path $scriptDir ".venv\Scripts\pythonw.exe"),
    "C:\Users\$env:USERNAME\AppData\Local\Programs\Python\Python312\pythonw.exe",
    "C:\Users\$env:USERNAME\AppData\Local\Programs\Python\Python313\pythonw.exe"
)
$pythonCmd = Get-Command python -ErrorAction SilentlyContinue
if ($pythonCmd) {
    $candidates += (Join-Path (Split-Path $pythonCmd.Source) "pythonw.exe")
}

$pythonw = $candidates | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
if (-not $pythonw) {
    throw "pythonw.exe not found. Ensure .venv or Python for Windows is installed."
}

$argParts = @(
    "`"$mainScript`"",
    "--watch",
    "--interval", ([string]$Interval),
    "--debounce", ([string]$Debounce),
    "--retry-interval", ([string]$RetryInterval)
)
if ($NoNotify) {
    $argParts += "--no-notify"
}
$arguments = $argParts -join " "

Write-Host "[*] Configuring background watcher task: $taskName" -ForegroundColor Cyan
Write-Host "    Executable: $pythonw"
Write-Host "    Arguments:  $arguments"
Write-Host "    WorkDir:    $scriptDir"

# Stop existing task and watcher process if already running
Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe' OR Name = 'python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -and $_.CommandLine -like "*$mainScript*--watch*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue

$action = New-ScheduledTaskAction -Execute $pythonw -Argument $arguments -WorkingDirectory $scriptDir
$triggerLogon = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger $triggerLogon `
    -Settings $settings `
    -Description "Watches Antigravity CLI/IDE binaries in the background and automatically re-applies local patches after updates." | Out-Null

Write-Host "[+] Task '$taskName' registered for autostart at user logon." -ForegroundColor Green

if (-not $NoStart) {
    Start-ScheduledTask -TaskName $taskName
    Start-Sleep -Seconds 2
    $info = Get-ScheduledTask -TaskName $taskName
    $proc = Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine -like "*$mainScript*--watch*" } |
        Select-Object -First 1
    Write-Host "[+] Task state: $($info.State)" -ForegroundColor Green
    if ($proc) {
        Write-Host "[+] Watcher running (PID $($proc.ProcessId)). Log: $(Join-Path $scriptDir 'autopatch.log')" -ForegroundColor Green
    } else {
        Write-Warning "Watcher process was not detected yet. Check $(Join-Path $scriptDir 'autopatch.log')."
    }
}
