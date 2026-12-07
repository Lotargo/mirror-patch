# PowerShell script to stop and unregister Antigravity Auto-Patcher watcher from Windows Task Scheduler

$taskName = "AntigravityAutoPatcher"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$mainScript = Join-Path $scriptDir "source\main.py"

Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue

$procs = Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe' OR Name = 'python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -and $_.CommandLine -like "*$mainScript*--watch*" }
foreach ($p in $procs) {
    Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
    Write-Host "[+] Stopped watcher process (PID $($p.ProcessId))." -ForegroundColor Green
}

try {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction Stop
    Write-Host "[+] Task '$taskName' removed from Task Scheduler." -ForegroundColor Green
} catch {
    Write-Host "[-] Task '$taskName' not found or already removed." -ForegroundColor Yellow
}
