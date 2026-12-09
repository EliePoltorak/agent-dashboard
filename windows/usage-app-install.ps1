<#
  Installs the local Agent Dashboard app: a logon task that runs `usage-history.py --serve` (no console window,
  via pythonw.exe) and a Start-menu shortcut that opens it as a standalone app window.
    usage-app-install.ps1              install / reinstall
    usage-app-install.ps1 -Uninstall   remove the task and the shortcut
  A QUOTA_STATE_DIR set when this runs is resolved once (against the current folder) and passed to the task as --state-dir,
  since a scheduled task does not inherit this shell's environment.
  A reinstall keeps what the existing task was registered with: -Port, when not given, and the state folder, when QUOTA_STATE_DIR is not set, are read from the task's
  arguments (--port, --state-dir), so re-running this after a self-update never moves the dashboard to the defaults.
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

# ---- helpers: no side effects on the machine (test-usage-app-install.ps1 extracts them by name and runs them)

# one argument for a Windows command line: quoted, with trailing backslashes doubled so `D:\dir\` (or `D:\`) does not end in \" (an escaped quote)
function Quote-Arg([string]$s) { '"' + ($s -replace '(\\+)$', '$1$1') + '"' }

# Is this process command line a dashboard SERVER on this port? usage-history.py with --serve and --port <Port>, each a whole word: a --selftest, --sample or --make-icons run, a dev copy on another port
# and a port that only starts with these digits (8787 vs 87870) are not.
function Test-ServerCommandLine([string]$CommandLine, [int]$Port) {
    if (-not $CommandLine) { return $false }
    return ($CommandLine -match 'usage-history\.py') -and ($CommandLine -cmatch '(^|\s)--serve(\s|$)') -and ($CommandLine -cmatch "(^|\s)--port(\s+|=)`"?$Port`"?(\s|`$)")
}

# --port and --state-dir out of a task action's arguments (what this script registered: `"<script>" --serve --port N --state-dir "<folder>"`), $null for one that is not there.
# The state folder is read back as it was before Quote-Arg doubled its trailing backslashes.
function Read-TaskArguments([string]$Arguments) {
    $port = $null; $state = $null
    $m = [regex]::Match("$Arguments", '(^|\s)--port\s+"?(\d+)"?(\s|$)')
    if ($m.Success) { $port = [int]$m.Groups[2].Value }
    $m = [regex]::Match("$Arguments", '--state-dir\s+"([^"]*)"')
    if ($m.Success) { $state = [regex]::Replace($m.Groups[1].Value, '(\\+)$', { param($b) $b.Value.Substring(0, [int]($b.Value.Length / 2)) }) }
    return [pscustomobject]@{ Port = $port; StateDir = $state }
}

# The pid in a server's record file (<state folder>\.server-pid-<port>: {"pid", "started", "port"}), $null when the file is missing, unreadable, not a record, or is for another port.
function Get-ServerPid([string]$Path, [int]$Port) {
    try {
        $r = Get-Content -LiteralPath $Path -Raw -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
        if ([int]$r.port -ne $Port) { return $null }
        $id = [int]$r.pid
        if ($id -gt 0) { return $id } else { return $null }
    } catch { return $null }
}

# The pid the server named in its X-Server-Pid response header ($Headers: the response's header collection, whose values are string arrays in PowerShell 7), $null when it is missing or not a number.
function Get-ResponsePid($Headers) {
    $v = $null
    try { $v = @($Headers['X-Server-Pid'])[0] } catch { return $null }
    $n = 0
    if ("$v" -match '^\d+$' -and [int]::TryParse("$v", [ref]$n) -and $n -gt 0) { return $n }
    return $null
}

# ---- acting on the machine

# Every dashboard server on these ports, found by command line, not by a pid file: that also finds one started before the pid file existed, a replacement a restart started a moment ago,
# and never a process that merely reuses an old pid (a dev copy on another port, a --selftest run).
function Get-ServerProcesses([int[]]$Ports) {
    foreach ($p in @(Get-CimInstance Win32_Process -Filter "CommandLine LIKE '%usage-history.py%'" -ErrorAction SilentlyContinue)) {
        foreach ($port in $Ports) { if (Test-ServerCommandLine $p.CommandLine $port) { $p; break } }
    }
}

# Ends them (by pid, never by name), waits up to 10 s for each to be gone, and looks again (a restart in flight may start its replacement just as the old one goes); then removes the pid records.
function Stop-StrayServers([int[]]$Ports, [string[]]$Folders) {
    for ($pass = 0; $pass -lt 5; $pass++) {
        $found = @(Get-ServerProcesses $Ports)
        if (-not $found) { break }
        foreach ($p in $found) {
            Stop-Process -Id $p.ProcessId -ErrorAction SilentlyContinue
            Write-Host "Stopping the running dashboard (pid $($p.ProcessId))."
        }
        foreach ($p in $found) {
            Wait-Process -Id $p.ProcessId -Timeout 10 -ErrorAction SilentlyContinue
            if (Get-Process -Id $p.ProcessId -ErrorAction SilentlyContinue) { throw "could not stop the running dashboard (pid $($p.ProcessId)); end it in Task Manager and run this again" }
        }
        Start-Sleep -Seconds 1
    }
    foreach ($f in $Folders) { foreach ($port in $Ports) { Remove-Item -LiteralPath (Join-Path $f ".server-pid-$port") -Force -ErrorAction SilentlyContinue } }
}

# Whatever listens on the port (127.0.0.1, any address, or ::/::1), for up to 10 s: Stop-ScheduledTask and Stop-Process only ask, and the listener can outlive them by a moment. -> the listeners left (none: free).
function Wait-PortFree([int]$Port) {
    for ($i = 0; $i -lt 20; $i++) {
        $holder = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Where-Object { $_.LocalAddress -in '127.0.0.1', '0.0.0.0', '::', '::1' })
        if (-not $holder) { return @() }
        Start-Sleep -Milliseconds 500
    }
    return $holder
}

# ---- what the existing task was registered with
$tasks = @(@($oldTask, $taskName) | ForEach-Object { Get-ScheduledTask -TaskName $_ -ErrorAction SilentlyContinue } | Where-Object { $_ })
$existing = $tasks | Where-Object { $_.TaskName -eq $taskName } | Select-Object -First 1
$taskArgs = Read-TaskArguments $(if ($existing) { "$($existing.Actions[0].Arguments)" } else { '' })
$reused = @()
if (-not $PSBoundParameters.ContainsKey('Port') -and $taskArgs.Port) { $Port = $taskArgs.Port; $reused += "port $Port" }
if (-not $env:QUOTA_STATE_DIR -and $taskArgs.StateDir) { $env:QUOTA_STATE_DIR = $taskArgs.StateDir; $reused += "state folder $($taskArgs.StateDir)" }
if ($reused -and -not $Uninstall) { Write-Host "Reusing the existing task's $($reused -join ' and ')." }
$url = "http://127.0.0.1:$Port/"

# the state folder: a scheduled task does not inherit this shell's environment, so a QUOTA_STATE_DIR set here (or read from the existing task above) is passed to the server as
# --state-dir, or the server would write its history and provider cache (pending-reset marks included) to the default folder instead. Resolved
# once, against PowerShell's current FileSystem folder (not the process's, and not a registry location), and written back so --make-icons below uses the same folder.
$stateArg = ''
if ($env:QUOTA_STATE_DIR) {
    $env:QUOTA_STATE_DIR = [IO.Path]::GetFullPath($env:QUOTA_STATE_DIR, (Get-Location -PSProvider FileSystem).ProviderPath)
    $stateArg = ' --state-dir ' + (Quote-Arg $env:QUOTA_STATE_DIR)
}
$state = if ($env:QUOTA_STATE_DIR) { $env:QUOTA_STATE_DIR } else { Join-Path $HOME '.claude-cli-accounts' }

# The dashboard can be running outside the task: after a self-update the old server starts its replacement detached from the task, so Stop-ScheduledTask does not stop it.
# Stop everything first (the tasks' running instances, then every server process on the port(s) in play) and leave the tasks registered: a failure after this point (the port
# check below) still leaves the old task in place. The ports: this run's, and the one in the existing task's arguments when it differs. The folders: where the pid records live.
$ports = @(@($Port, $taskArgs.Port) | Where-Object { $_ } | Select-Object -Unique)
$folders = @(@($state, $taskArgs.StateDir) | Where-Object { $_ } | Select-Object -Unique)
foreach ($t in $tasks) { Stop-ScheduledTask -TaskName $t.TaskName -ErrorAction SilentlyContinue }
Stop-StrayServers $ports $folders

if ($Uninstall) {
    foreach ($t in $tasks) { Unregister-ScheduledTask -TaskName $t.TaskName -Confirm:$false }
    foreach ($l in @($lnk) + $oldLnks) { if (Test-Path $l) { Remove-Item $l } }
    Write-Host 'Agent Dashboard app removed.'
    return
}

$py = (py -3 -c 'import sys; print(sys.executable)').Trim()
$pythonw = Join-Path (Split-Path $py) 'pythonw.exe'
if (-not (Test-Path $pythonw)) { throw "pythonw.exe not found next to $py" }

& $py $script --make-icons
if ($LASTEXITCODE) { throw 'icon generation failed' }

# Whatever still listens on the port now would keep the new task's server from binding, and its answer would pass the check below. Fail here, before the old task is touched, and name it.
$holder = @(Wait-PortFree $Port)
if ($holder) {
    $hp = $holder[0].OwningProcess
    $hn = (Get-Process -Id $hp -ErrorAction SilentlyContinue).ProcessName
    throw "port $Port is still in use by pid $hp ($hn) after 10 s, so the new dashboard could not start; the existing task was not changed. If that is an old dashboard, end it (Stop-Process -Id $hp) and run this again; if it is another program, run this again with -Port <a free port>."
}

foreach ($t in $tasks) { Unregister-ScheduledTask -TaskName $t.TaskName -Confirm:$false }
foreach ($l in $oldLnks) { if (Test-Path $l) { Remove-Item $l } }

$action = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$script`" --serve --port $Port$stateArg" -WorkingDirectory $dir
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -Priority 6 `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings `
    -Description 'Quota dashboard: samples AI-seat usage every 5 minutes and serves it on 127.0.0.1' | Out-Null
Start-ScheduledTask -TaskName $taskName

# The answer must come from the server this task started: /api/data names the answering process's pid in its X-Server-Pid header, and the server records the same pid in .server-pid-<port> once it has bound the port.
$up = $false
$answered = $null
for ($i = 0; $i -lt 30 -and -not $up; $i++) {
    try {
        $resp = Invoke-WebRequest -Uri "${url}api/data" -UseBasicParsing -TimeoutSec 2
        $up = $resp.StatusCode -eq 200
        if ($up) { $answered = Get-ResponsePid $resp.Headers }
    }
    catch { Start-Sleep -Seconds 1 }
}
if (-not $up) { throw "the app did not answer on ${url}api/data within 30 s; see .usage-app-log.txt" }
$record = Join-Path $state ".server-pid-$Port"
$recorded = $null
for ($i = 0; $i -lt 10; $i++) {      # the record is written a moment after the bind (and its rename is retried), so give it a few seconds
    $recorded = Get-ServerPid $record $Port
    if ($answered -and $answered -eq $recorded) { break }
    Start-Sleep -Milliseconds 500
}
if (-not $answered -or $answered -ne $recorded) {
    throw "the app answered on ${url}api/data, but not from the server this task started (answering pid: $answered; recorded in ${record}: $recorded). See .usage-app-log.txt."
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
