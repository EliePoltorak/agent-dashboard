<#
  Installs the local Agent Dashboard app: a logon task that runs `usage-history.py --serve` (no console window,
  via pythonw.exe) and a Start-menu shortcut that opens it as a standalone app window.
    usage-app-install.ps1              install / reinstall
    usage-app-install.ps1 -Uninstall   remove the task and the shortcut
  A QUOTA_STATE_DIR set when this runs is resolved once (against the current folder) and passed to the task as --state-dir,
  since a scheduled task does not inherit this shell's environment.
  PowerShell 7. The task starts at Task Scheduler priority 6 (Normal class; 7, the default, is Below Normal and reportedly lowers disk and memory priority too), and usage-history.py --serve then sets itself to Below Normal
  and starts every child at Below Normal, whatever launched it.
#>
param([switch]$Uninstall, [int]$Port = 8787)

$ErrorActionPreference = 'Stop'
try { (Get-Process -Id $PID).PriorityClass = 'Idle' } catch {}      # first: every child below (schtasks, the shortcut writer) inherits Idle
$dir = $PSScriptRoot
$script = Join-Path $dir 'usage-history.py'
$taskName = 'Claude usage dashboard'
$oldTask = 'Claude usage history'
$menu = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs'
$lnk = Join-Path $menu 'Agent Dashboard.lnk'
$oldLnks = @((Join-Path $menu 'Quota Management.lnk'), (Join-Path $menu 'Quota.lnk'))     # the app's earlier names
$url = "http://127.0.0.1:$Port/"

# one argument for a Windows command line: quoted, with trailing backslashes doubled so `D:\dir\` (or `D:\`) does not end in \" (an escaped quote)
function Quote-Arg([string]$s) { '"' + ($s -replace '(\\+)$', '$1$1') + '"' }

# the state folder: a scheduled task does not inherit this shell's environment, so a QUOTA_STATE_DIR set here is passed to the server as
# --state-dir, or the server would write its history and provider cache (pending-reset marks included) to the default folder instead. Resolved
# once, against PowerShell's current FileSystem folder (not the process's, and not a registry location), and written back so --make-icons below uses the same folder.
# Resolved before -Uninstall too: Remove-Task looks for the running server's .server-pid there.
$stateArg = ''
if ($env:QUOTA_STATE_DIR) {
    $env:QUOTA_STATE_DIR = [IO.Path]::GetFullPath($env:QUOTA_STATE_DIR, (Get-Location -PSProvider FileSystem).ProviderPath)
    $stateArg = ' --state-dir ' + (Quote-Arg $env:QUOTA_STATE_DIR)
}
$state = if ($env:QUOTA_STATE_DIR) { $env:QUOTA_STATE_DIR } else { Join-Path $HOME '.claude-cli-accounts' }

# The dashboard can be running outside the task: after a self-update the old server starts its replacement detached from the task, so Stop-ScheduledTask does not stop it.
# The server writes {"pid", "started", "port"} to <state folder>\.server-pid. Stop-StrayServer ends that process (by pid, never by name) when it is still alive and its
# command line is usage-history.py (a recycled pid belongs to somebody else), and removes the file.
function Get-ServerPid($folder) {
    try { return [int](Get-Content -LiteralPath (Join-Path $folder '.server-pid') -Raw -ErrorAction Stop | ConvertFrom-Json).pid } catch { return $null }
}
function Stop-StrayServer($folder) {
    $id = Get-ServerPid $folder
    if (-not $id) { return }
    $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$id" -ErrorAction SilentlyContinue
    if ($proc -and $proc.CommandLine -match 'usage-history\.py') {
        Stop-Process -Id $id -ErrorAction SilentlyContinue
        Wait-Process -Id $id -Timeout 10 -ErrorAction SilentlyContinue
        if (Get-Process -Id $id -ErrorAction SilentlyContinue) { throw "could not stop the running dashboard (pid $id); end it in Task Manager and run this again" }
        Write-Host "Stopped the running dashboard (pid $id)."
    }
    Remove-Item -LiteralPath (Join-Path $folder '.server-pid') -Force -ErrorAction SilentlyContinue
}

function Remove-Task($name) {
    $task = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    $folders = @($state)      # where the server records itself: this run's folder, and the one in the task's own arguments (an earlier install may have used another)
    if ($task) {
        $m = [regex]::Match("$($task.Actions[0].Arguments)", '--state-dir\s+"([^"]*)"')
        if ($m.Success) { $folders += [regex]::Replace($m.Groups[1].Value, '(\\+)$', { param($b) $b.Value.Substring(0, $b.Value.Length / 2) }) }
        Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $name -Confirm:$false
    }
    foreach ($f in ($folders | Select-Object -Unique)) { Stop-StrayServer $f }      # also with no task left: a server that outlived it
}

if ($Uninstall) {
    Remove-Task $taskName
    foreach ($l in @($lnk) + $oldLnks) { if (Test-Path $l) { Remove-Item $l } }
    Write-Host 'Agent Dashboard app removed.'
    return
}

$py = (py -3 -c 'import sys; print(sys.executable)').Trim()
$pythonw = Join-Path (Split-Path $py) 'pythonw.exe'
if (-not (Test-Path $pythonw)) { throw "pythonw.exe not found next to $py" }

& $py $script --make-icons
if ($LASTEXITCODE) { throw 'icon generation failed' }

$pidBefore = Get-ServerPid $state      # the server this run replaces (none, or one with no record, is fine)
Remove-Task $oldTask
Remove-Task $taskName
foreach ($l in $oldLnks) { if (Test-Path $l) { Remove-Item $l } }

# Whatever still listens on the port now would keep the new task's server from binding, and its answer would pass the check below. Fail here and name it.
$holder = @(Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
if ($holder) {
    $hp = $holder[0].OwningProcess
    $hn = (Get-Process -Id $hp -ErrorAction SilentlyContinue).ProcessName
    throw "port $Port is already in use by pid $hp ($hn), so the new dashboard could not start. If that is an old dashboard, end it (Stop-Process -Id $hp), then run this again."
}

$action = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$script`" --serve --port $Port$stateArg" -WorkingDirectory $dir
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -Priority 6 `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings `
    -Description 'Quota dashboard: samples AI-seat usage every 5 minutes and serves it on 127.0.0.1' | Out-Null
Start-ScheduledTask -TaskName $taskName

# The answer must come from the server this task started: /api/data carries the answering process's pid, and the server records the same pid in .server-pid once it has bound the port.
$up = $false
$answered = $null
for ($i = 0; $i -lt 30 -and -not $up; $i++) {
    try {
        $resp = Invoke-WebRequest -Uri "${url}api/data" -UseBasicParsing -TimeoutSec 2
        $up = $resp.StatusCode -eq 200
        if ($up) { $answered = ($resp.Content | ConvertFrom-Json).pid }
    }
    catch { Start-Sleep -Seconds 1 }
}
if (-not $up) { throw "the app did not answer on ${url}api/data within 30 s; see .usage-app-log.txt" }
$recorded = Get-ServerPid $state
if (-not $answered -or $answered -ne $recorded -or $answered -eq $pidBefore) {
    throw "the app answered on ${url}api/data, but not from the server this task started (answering pid: $answered; recorded in $state\.server-pid: $recorded). See .usage-app-log.txt."
}

$chrome = 'C:\Program Files\Google\Chrome\Application\chrome.exe'
$edge = Join-Path ${env:ProgramFiles(x86)} 'Microsoft\Edge\Application\msedge.exe'
$browser = if (Test-Path $chrome) { $chrome } else { $edge }
$sh = (New-Object -ComObject WScript.Shell).CreateShortcut($lnk)
$sh.TargetPath = $browser
$sh.Arguments = "--app=$url"
$sh.IconLocation = Join-Path $state 'usage-app\icon.ico'
$sh.Save()

Write-Host 'Open Start, type Agent Dashboard, right-click it, Pin to taskbar.'
