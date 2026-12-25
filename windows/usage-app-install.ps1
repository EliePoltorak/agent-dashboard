<#
  Installs the local Agent Dashboard app: a logon task that runs `usage-history.py --serve` (no console window,
  via pythonw.exe) and a Start-menu shortcut that opens it as a standalone app window.
    usage-app-install.ps1              install / reinstall
    usage-app-install.ps1 -Uninstall   remove the task and the shortcut
  A QUOTA_STATE_DIR set when this runs is resolved once (against the current folder) and passed to the task as --state-dir,
  since a scheduled task does not inherit this shell's environment.
  A reinstall keeps what the existing task was registered with: -Port, when not given, and the state folder, when QUOTA_STATE_DIR is not set, are read from the task's
  arguments (--port, --state-dir), so re-running this after a self-update never moves the dashboard to the defaults (a task still under the app's old name, "Claude usage history", is read when there is none under the new one).
  QUOTA_STATE_DIR is only read here, never set. Python, pythonw and the icons are checked before anything is stopped; if stopping the running dashboard fails or the port stays taken, the existing task is started again and the message says so.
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

# The taskbar identity (System.AppUserModel.ID) of a shortcut. Chrome names an --app window Chrome.<host>_<path>, without the port; a shortcut to plain chrome.exe with no identity is one
# Windows can match to other Chrome windows, which then take its icon. Returns the identity read back from the saved file.
function Set-ShortcutAppId([string]$Path, [string]$Id) {
    if (-not ('ShortcutAppId' -as [type])) {
        Add-Type -TypeDefinition @'
using System; using System.Runtime.InteropServices;
public static class ShortcutAppId {
    [StructLayout(LayoutKind.Sequential, Pack = 4)] struct Key { public Guid Fmt; public uint Pid; }
    [StructLayout(LayoutKind.Sequential)] struct Var { public ushort Type; ushort a, b, c; public IntPtr Ptr; IntPtr d; }
    [ComImport, Guid("886d8eeb-8cf2-4446-8d02-cdba1dbdcf99"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IStore { void GetCount(out uint n); void GetAt(uint i, out Key k); void GetValue(ref Key k, out Var v); void SetValue(ref Key k, ref Var v); void Commit(); }
    [DllImport("shell32.dll", CharSet = CharSet.Unicode, PreserveSig = false)] static extern void SHGetPropertyStoreFromParsingName(string path, IntPtr ctx, int flags, ref Guid iid, out IStore store);
    static IStore Open(string path, int flags) { var iid = typeof(IStore).GUID; IStore s; SHGetPropertyStoreFromParsingName(path, IntPtr.Zero, flags, ref iid, out s); return s; }
    static Key AppId() { return new Key { Fmt = new Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3"), Pid = 5 }; }
    public static void Set(string path, string id) {
        var s = Open(path, 2); var k = AppId(); var v = new Var { Type = 31, Ptr = Marshal.StringToCoTaskMemUni(id) };
        try { s.SetValue(ref k, ref v); s.Commit(); } finally { Marshal.FreeCoTaskMem(v.Ptr); Marshal.FinalReleaseComObject(s); }
    }
    public static string Get(string path) {
        var s = Open(path, 0); var k = AppId(); Var v;
        try { s.GetValue(ref k, out v); if (v.Type != 31) return null; var r = Marshal.PtrToStringUni(v.Ptr); Marshal.FreeCoTaskMem(v.Ptr); return r; } finally { Marshal.FinalReleaseComObject(s); }
    }
}
'@
    }
    [ShortcutAppId]::Set($Path, $Id)
    return [ShortcutAppId]::Get($Path)
}

# ---- acting on the machine

# Every dashboard server on these ports, found by command line, not by a pid file: that also finds one started before the pid file existed, a replacement a restart started a moment ago,
# and never a process that merely reuses an old pid (a dev copy on another port, a --selftest run).
function Get-ServerProcesses([int[]]$Ports) {
    foreach ($p in @(Get-CimInstance Win32_Process -Filter "CommandLine LIKE '%usage-history.py%'" -ErrorAction SilentlyContinue)) {
        foreach ($port in $Ports) { if (Test-ServerCommandLine $p.CommandLine $port) { $p; break } }
    }
}

# Ends them (by pid, never by name), waits up to 10 s for each to be gone, and looks again (a restart in flight may start its replacement just as the old one goes); throws when one is still
# there after the last pass; otherwise removes the pid records.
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
    $left = @(Get-ServerProcesses $Ports)      # the last pass may have been followed by one more replacement: a verdict, not a hope
    if ($left) { throw "could not stop the running dashboard (pid $($left[0].ProcessId)); end it in Task Manager and run this again" }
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
# The task this script registered (the new name), else the one the app had before (the old name): either one's --port and --state-dir are what a re-run keeps.
$tasks = @(@($oldTask, $taskName) | ForEach-Object { Get-ScheduledTask -TaskName $_ -ErrorAction SilentlyContinue } | Where-Object { $_ })
$existing = @(@($tasks | Where-Object { $_.TaskName -eq $taskName }) + @($tasks | Where-Object { $_.TaskName -eq $oldTask })) | Select-Object -First 1
$taskArgs = Read-TaskArguments $(if ($existing) { "$($existing.Actions[0].Arguments)" } else { '' })
$reused = @()
if (-not $PSBoundParameters.ContainsKey('Port') -and $taskArgs.Port) { $Port = $taskArgs.Port; $reused += "port $Port" }
# the state folder is a local, never written back to QUOTA_STATE_DIR: this may be a caller's own session (run with & or dot-sourced), and a leaked value would steer whatever it runs next
$stateDir = $env:QUOTA_STATE_DIR
if (-not $stateDir -and $taskArgs.StateDir) { $stateDir = $taskArgs.StateDir; $reused += "state folder $($taskArgs.StateDir)" }
if ($reused -and -not $Uninstall) { Write-Host "Reusing the existing task's $($reused -join ' and ')." }
$url = "http://127.0.0.1:$Port/"

# the state folder: a scheduled task does not inherit this shell's environment, so a QUOTA_STATE_DIR set here (or read from the existing task above) is passed to the server as
# --state-dir, or the server would write its history and provider cache (pending-reset marks included) to the default folder instead. Resolved
# once, against PowerShell's current FileSystem folder (not the process's, and not a registry location); --make-icons below is given the same folder as --state-dir.
$stateArg = ''
if ($stateDir) {
    $stateDir = [IO.Path]::GetFullPath($stateDir, (Get-Location -PSProvider FileSystem).ProviderPath)
    $stateArg = ' --state-dir ' + (Quote-Arg $stateDir)
}
$state = if ($stateDir) { $stateDir } else { Join-Path $HOME '.claude-cli-accounts' }

# The dashboard can be running outside the task: after a self-update the old server starts its replacement detached from the task, so Stop-ScheduledTask does not stop it.
# Stop everything (the tasks' running instances, then every server process on the port(s) in play) and leave the tasks registered. The ports: this run's, and the one in the existing task's
# arguments when it differs. The folders: where the pid records live.
$ports = @(@($Port, $taskArgs.Port) | Where-Object { $_ } | Select-Object -Unique)
$folders = @(@($state, $taskArgs.StateDir) | Where-Object { $_ } | Select-Object -Unique)

if ($Uninstall) {
    foreach ($t in $tasks) { Stop-ScheduledTask -TaskName $t.TaskName -ErrorAction SilentlyContinue }
    Stop-StrayServers $ports $folders      # throws when one will not stop: the app is then not removed, and the script does not say it was
    foreach ($t in $tasks) { Unregister-ScheduledTask -TaskName $t.TaskName -Confirm:$false }
    foreach ($l in @($lnk) + $oldLnks) { if (Test-Path $l) { Remove-Item $l } }
    Write-Host 'Agent Dashboard app removed.'
    return
}

# What can fail for reasons of this machine comes BEFORE anything is stopped (as it always did): no Python, no pythonw, no icons leave the running dashboard alone.
$py = (py -3 -c 'import sys; print(sys.executable)').Trim()
$pythonw = Join-Path (Split-Path $py) 'pythonw.exe'
if (-not (Test-Path $pythonw)) { throw "pythonw.exe not found next to $py" }

$iconArgs = @('--make-icons')
if ($stateDir) { $iconArgs += '--state-dir', [IO.Path]::TrimEndingDirectorySeparator($stateDir) }      # a trailing backslash before the closing quote would escape it on a native command line; only a drive root keeps its separator, and it has no spaces
& $py $script @iconArgs
if ($LASTEXITCODE) { throw 'icon generation failed' }

# Stop the running dashboard, then check the port: whatever still listens on it would keep the new task's server from binding, and its answer would pass the check below. The tasks stay registered until
# both have worked; if either fails, the task the new one would have replaced is started again, so the old dashboard comes back, and the message says what was done.
$problem = $null; $advice = ''
try {
    foreach ($t in $tasks) { Stop-ScheduledTask -TaskName $t.TaskName -ErrorAction SilentlyContinue }
    Stop-StrayServers $ports $folders
    $holder = @(Wait-PortFree $Port)
    if ($holder) {
        $hp = $holder[0].OwningProcess
        $hn = (Get-Process -Id $hp -ErrorAction SilentlyContinue).ProcessName
        $problem = "port $Port is still in use by pid $hp ($hn) after 10 s, so the new dashboard could not start."
        $advice = " If that is an old dashboard, end it (Stop-Process -Id $hp) and run this again; if it is another program, run this again with -Port <a free port>."
    }
}
catch { $problem = $_.Exception.Message.TrimEnd('.') + '.' }
if ($problem) {
    $kept = ''
    if ($existing) {
        try { Start-ScheduledTask -TaskName $existing.TaskName -ErrorAction Stop; $kept = ' The existing task was kept and started again.' }
        catch { $kept = " The existing task was kept but is stopped; start it with Start-ScheduledTask -TaskName '$($existing.TaskName)' (starting it failed: $($_.Exception.Message.TrimEnd('.')))." }
    }
    throw "$problem$kept$advice"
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
$sh.Arguments = "--app=${url}dashboard"
$sh.IconLocation = Join-Path $state 'usage-app\icon.ico'
$sh.Save()
if ($browser -eq $chrome) {
    try { [void](Set-ShortcutAppId $lnk 'Chrome.127.0.0.1_/dashboard') }
    catch { Write-Warning "could not give the shortcut its own taskbar identity, so Windows may show its icon on Chrome windows: $($_.Exception.Message)" }
}

Write-Host 'Open Start, type Agent Dashboard, right-click it, Pin to taskbar. If it was pinned before, unpin the old one first.'
