(Get-Process -Id $PID).PriorityClass = 'Idle'   # first statement: a test run must not freeze the desktop (children inherit it)
<#
  test-usage-app-install-flow.ps1 -- the whole of usage-app-install.ps1 run against mocks, so nothing on the machine changes.
  PowerShell prefers a function to a cmdlet of the same name, so the cmdlets the installer calls (Get/Stop/Start/Unregister/Register-ScheduledTask, New-ScheduledTask*, Get-CimInstance, Stop-Process, Wait-Process,
  Get-Process, Get-NetTCPConnection, Start-Sleep, Invoke-WebRequest, New-Object for the shortcut) and `py` are defined here as functions that record what they were asked and answer from a table; the installer
  runs with & in a child scope, so its own variables stay out of this one. Python is a small script that logs its arguments and exits with a chosen code (an sh script, or a .cmd on Windows). The .cmd logs %*, which keeps the quotes PowerShell puts around an argument with a space (the state folders here have one on purpose), the sh script drops them: the log is read with double quotes removed, the same on both.
  Cases: a busy port leaves the old task registered and starts it again (the message says so; also when starting it fails, and when there is no old task); a dashboard that will not stop, or a replacement that keeps
  appearing, fails the install and -Uninstall without removing anything; a failed icon run happens before anything is stopped; an explicit -Port beats the task's; the task's port and state folder are reused
  (an old-name task too) without QUOTA_STATE_DIR being touched; a QUOTA_STATE_DIR set by the caller wins and is left as it was; a successful install and -Uninstall.
  Exit 1 on failure.
    pwsh -NoProfile -File test-usage-app-install-flow.ps1 [<path to usage-app-install.ps1>]
#>
$Script = if ($args[0]) { [string]$args[0] } else { Join-Path $PSScriptRoot 'usage-app-install.ps1' }
$ErrorActionPreference = 'Stop'

$tokens = $null; $errs = $null
[void][System.Management.Automation.Language.Parser]::ParseFile($Script, [ref]$tokens, [ref]$errs)
if ($errs) { Write-Host "FAIL  $Script does not parse: $($errs[0].Message)"; exit 1 }

$root = Join-Path ([IO.Path]::GetTempPath()) "usage-app-install-flow-$PID"
$bin = Join-Path $root 'bin'
New-Item -ItemType Directory $bin -Force | Out-Null
$keepEnv = @{ APPDATA = $env:APPDATA; X86 = ${env:ProgramFiles(x86)}; STATE = $env:QUOTA_STATE_DIR }
$env:APPDATA = Join-Path $root 'appdata'
${env:ProgramFiles(x86)} = Join-Path $root 'pf86'

# ---- fake python: logs its arguments, exits with the code in `rc`; pythonw.exe is only looked for
$calls = Join-Path $bin 'calls.log'
$rcFile = Join-Path $bin 'rc'
if ($IsWindows) {
    $fakePy = Join-Path $bin 'fakepy.cmd'
    Set-Content -LiteralPath $fakePy -Value "@echo %* >> `"%~dp0calls.log`"`r`n@set /p RC=<`"%~dp0rc`"`r`n@exit /b %RC%"
}
else {
    $fakePy = Join-Path $bin 'fakepy'
    Set-Content -LiteralPath $fakePy -Value "#!/bin/sh`necho `"`$@`" >> `"`$(dirname `"`$0`")/calls.log`"`nexit `$(cat `"`$(dirname `"`$0`")/rc`")"
    & chmod +x $fakePy
}
Set-Content -LiteralPath (Join-Path $bin 'pythonw.exe') -Value ''

# ---- mocks (functions beat cmdlets); the table and the call record are global so a mock sees them from wherever it is called
function py { $global:T.calls.Add('py -3') | Out-Null; $fakePy }
function Get-ScheduledTask { [CmdletBinding(SupportsShouldProcess)] param($TaskName) $global:T.tasks[$TaskName] }
function Stop-ScheduledTask { [CmdletBinding(SupportsShouldProcess)] param($TaskName) $global:T.calls.Add("Stop-ScheduledTask $TaskName" + $(if (Test-Path $calls) { ' (after python)' } else { ' (before python)' })) | Out-Null }
function Start-ScheduledTask {
    [CmdletBinding()] param($TaskName)
    $global:T.calls.Add("Start-ScheduledTask $TaskName") | Out-Null
    if ($global:T.startFails) { throw 'Access is denied.' }
}
function Unregister-ScheduledTask { [CmdletBinding(SupportsShouldProcess)] param($TaskName) $global:T.calls.Add("Unregister-ScheduledTask $TaskName") | Out-Null }
function Register-ScheduledTask { [CmdletBinding(SupportsShouldProcess)] param($TaskName, $Action, $Trigger, $Settings, $Description) $global:T.calls.Add("Register-ScheduledTask $TaskName") | Out-Null; $global:T.registered = $Action }
function New-ScheduledTaskAction { [CmdletBinding(SupportsShouldProcess)] param($Execute, $Argument, $WorkingDirectory) [pscustomobject]@{ Execute = $Execute; Arguments = $Argument } }
function New-ScheduledTaskTrigger { }
function New-ScheduledTaskSettingsSet { }
function Get-CimInstance { $global:T.procs | Where-Object { $_.Alive } | ForEach-Object { [pscustomobject]@{ ProcessId = $_.ProcessId; CommandLine = $_.CommandLine } } }
function Stop-Process {
    [CmdletBinding()] param($Id)
    $global:T.calls.Add("Stop-Process $Id") | Out-Null
    if ($global:T.unstoppable) { return }
    $p = @($global:T.procs | Where-Object { $_.ProcessId -eq $Id })[0]
    if ($p) { $p.Alive = $false }
    if ($global:T.respawn) { $global:T.nextPid++; $global:T.procs.Add([pscustomobject]@{ ProcessId = $global:T.nextPid; CommandLine = $p.CommandLine; Alive = $true; Name = 'pythonw' }) | Out-Null }
}
function Remove-Item {      # only inside the scratch folder: the installer removes pid records and shortcuts, and the default state folder is the real one
    [CmdletBinding()] param([Parameter(Position = 0)]$Path, $LiteralPath, [switch]$Force, [switch]$Recurse)
    $p = if ($LiteralPath) { $LiteralPath } else { $Path }
    if ("$p".StartsWith($root)) { Microsoft.PowerShell.Management\Remove-Item -LiteralPath $p -Force -Recurse -ErrorAction SilentlyContinue } else { $global:T.calls.Add("Remove-Item (skipped) $p") | Out-Null }
}
function Wait-Process { }
function Start-Sleep { }
function Get-Process {
    [CmdletBinding()] param($Id)
    if ($Id -eq $PID) { return Microsoft.PowerShell.Management\Get-Process -Id $Id }
    $p = @($global:T.procs | Where-Object { $_.ProcessId -eq $Id })[0]
    if ($p) { if ($p.Alive) { return [pscustomobject]@{ Id = $Id; ProcessName = $p.Name } } else { return }}
    if ($global:T.holders.ContainsKey($Id)) { return [pscustomobject]@{ Id = $Id; ProcessName = $global:T.holders[$Id] } }
}
function Get-NetTCPConnection {
    [CmdletBinding()] param($LocalPort, $State)
    $global:T.calls.Add("Get-NetTCPConnection $LocalPort") | Out-Null
    foreach ($h in $global:T.holders.Keys) { [pscustomobject]@{ LocalAddress = '127.0.0.1'; LocalPort = $LocalPort; OwningProcess = $h } }
}
function Invoke-WebRequest {      # the new server answering: it also writes its record, as the real one does a moment after it binds
    [CmdletBinding()] param($Uri, [switch]$UseBasicParsing, $TimeoutSec)
    $port = [regex]::Match("$Uri", ':(\d+)/').Groups[1].Value
    $global:T.calls.Add("Invoke-WebRequest $port") | Out-Null
    if ($global:T.record.StartsWith($root)) { Set-Content -LiteralPath (Join-Path $global:T.record ".server-pid-$port") -Value (@{ pid = 4242; started = 1.5; port = [int]$port } | ConvertTo-Json) -NoNewline }
    [pscustomobject]@{ StatusCode = 200; Headers = @{ 'X-Server-Pid' = [string[]]@('4242') } }
}
function New-Object {
    [CmdletBinding()] param($ComObject)
    $sh = [pscustomobject]@{}
    $sh | Add-Member -MemberType ScriptMethod -Name CreateShortcut -Value { param($p) $l = [pscustomobject]@{ TargetPath = $null; Arguments = $null; IconLocation = $null }; $l | Add-Member -MemberType ScriptMethod -Name Save -Value { $global:T.linkArgs = $this.Arguments } -PassThru }
    $sh
}

# ---- one run of the installer under a fresh table
$taskName = 'Claude usage dashboard'; $oldName = 'Claude usage history'
function task($name, $arguments) { [pscustomobject]@{ TaskName = $name; Actions = @([pscustomobject]@{ Arguments = $arguments }) } }
function servers($port, $pids) { foreach ($i in $pids) { [pscustomobject]@{ ProcessId = $i; CommandLine = "pythonw.exe `"C:\x\usage-history.py`" --serve --port $port"; Alive = $true; Name = 'pythonw' } } }
function run([hashtable]$Table, [hashtable]$Params = @{}, [int]$IconsRc = 0) {
    $global:T = @{ calls = [Collections.ArrayList]::new(); tasks = @{}; procs = [Collections.ArrayList]::new(); holders = @{}; record = $root; startFails = $false; unstoppable = $false; respawn = $false; registered = $null; nextPid = 5000 }
    foreach ($k in $Table.Keys) { if ($k -eq 'procs') { foreach ($p in $Table.procs) { $global:T.procs.Add($p) | Out-Null } } else { $global:T[$k] = $Table[$k] } }
    Microsoft.PowerShell.Management\Remove-Item -LiteralPath $calls -Force -ErrorAction SilentlyContinue
    Set-Content -LiteralPath $rcFile -Value $IconsRc -NoNewline
    $err = $null; $global:T.out = [Collections.ArrayList]::new()
    try { & $Script @Params *>&1 | ForEach-Object { $global:T.out.Add("$_") | Out-Null } } catch { $err = $_.Exception.Message }
    [pscustomobject]@{ Error = $err; Out = ($global:T.out -join "`n"); Calls = ($global:T.calls -join "`n"); Python = $(if (Test-Path $calls) { (Get-Content -LiteralPath $calls -Raw) -replace '"', '' } else { '' }); Registered = $global:T.registered }
}

$fail = 0
function check($name, $ok) {
    if ($ok) { Write-Host "  ok    $name" } else { Write-Host "  FAIL  $name"; $script:fail++ }
}
function has($r, $call) { $r.Calls -match [regex]::Escape($call) }

try {
    $S = Join-Path $root 'state one'; $S2 = Join-Path $root 'state two'; $S3 = Join-Path $root 'state three'
    foreach ($d in $S, $S2, $S3) { New-Item -ItemType Directory $d -Force | Out-Null }
    $serverPy = Join-Path (Split-Path $Script) 'usage-history.py'
    $newArgs = "`"$serverPy`" --serve --port 8790 --state-dir `"$S`""
    $env:QUOTA_STATE_DIR = $null

    # ---- a busy port
    $busy = @{ tasks = @{ $taskName = (task $taskName $newArgs) }; holders = @{ 777 = 'old-python' } }
    $r = run $busy
    $want = "port 8790 is still in use by pid 777 (old-python) after 10 s, so the new dashboard could not start. The existing task was kept and started again. If that is an old dashboard, end it (Stop-Process -Id 777) and run this again; if it is another program, run this again with -Port <a free port>."
    check 'a busy port (the task'' own port, reused) fails with the exact message' ($r.Error -ceq $want)
    check '... the old task was stopped, then started again, never unregistered or replaced' ((has $r "Stop-ScheduledTask $taskName") -and (has $r "Start-ScheduledTask $taskName") -and -not (has $r 'Unregister') -and -not (has $r 'Register-ScheduledTask'))
    check '... the port that was checked is the task''s' ((has $r 'Get-NetTCPConnection 8790') -and -not (has $r 'Get-NetTCPConnection 8787'))
    check '... and the new dashboard was never started or probed' (-not (has $r 'Invoke-WebRequest'))

    $r = run ($busy + @{ startFails = $true })
    check 'when starting the kept task fails too, the message says it is kept but stopped and how to start it' ($r.Error -clike "port 8790 is still in use by pid 777 (old-python) after 10 s, so the new dashboard could not start. The existing task was kept but is stopped; start it with Start-ScheduledTask -TaskName 'Claude usage dashboard' (starting it failed: Access is denied). If that is an old dashboard, end it (Stop-Process -Id 777)*")

    $r = run @{ holders = @{ 777 = 'old-python' } } @{ Port = 9000 }
    check 'with no task at all (a first install) the message does not claim one was kept' ($r.Error -ceq "port 9000 is still in use by pid 777 (old-python) after 10 s, so the new dashboard could not start. If that is an old dashboard, end it (Stop-Process -Id 777) and run this again; if it is another program, run this again with -Port <a free port>." -and -not (has $r 'Start-ScheduledTask'))

    # ---- a dashboard that will not stop
    $r = run @{ tasks = @{ $taskName = (task $taskName $newArgs) }; procs = @(servers 8790 @(321)); unstoppable = $true }
    check 'a server that will not end fails the install, names its pid, and the old task is started again' ($r.Error -ceq 'could not stop the running dashboard (pid 321); end it in Task Manager and run this again. The existing task was kept and started again.' -and (has $r "Start-ScheduledTask $taskName") -and -not (has $r 'Unregister'))
    $r = run @{ tasks = @{ $taskName = (task $taskName $newArgs) }; procs = @(servers 8790 @(321)); respawn = $true }
    check 'a replacement that keeps appearing after the last pass is a failure too (a verdict, not a hope), naming the newest pid' ($r.Error -clike 'could not stop the running dashboard (pid 5*); end it in Task Manager and run this again. The existing task was kept and started again.' -and -not (has $r 'Unregister') -and -not (has $r 'Register-ScheduledTask'))
    $r = run @{ tasks = @{ $taskName = (task $taskName $newArgs) }; procs = @(servers 8790 @(321)); unstoppable = $true } @{ Uninstall = $true }
    check '-Uninstall with a server that will not end fails loudly: nothing unregistered, no "removed"' ($r.Error -ceq 'could not stop the running dashboard (pid 321); end it in Task Manager and run this again' -and -not (has $r 'Unregister') -and $r.Out -notmatch 'removed')
    $r = run @{ tasks = @{ $taskName = (task $taskName $newArgs) }; procs = @(servers 8790 @(321)); respawn = $true } @{ Uninstall = $true }
    check '-Uninstall with a replacement that keeps appearing fails the same way' ($r.Error -clike 'could not stop the running dashboard (pid 5*); end it in Task Manager and run this again' -and -not (has $r 'Unregister') -and $r.Out -notmatch 'removed')

    # ---- what can fail on this machine fails before anything is stopped
    $r = run @{ tasks = @{ $taskName = (task $taskName $newArgs) }; procs = @(servers 8790 @(321)) } @{} 1
    check 'a failed icon run throws before any stop: no task stopped, no process ended, nothing unregistered' ($r.Error -ceq 'icon generation failed' -and -not (has $r 'Stop-ScheduledTask') -and -not (has $r 'Stop-Process') -and -not (has $r 'Unregister') -and $r.Python -match '--make-icons')

    # ---- a successful reinstall: the task's port and state folder are reused; -Port beats the task's
    $ok = { @{ tasks = @{ $taskName = (task $taskName $newArgs) }; procs = @(servers 8790 @(321)); record = $S } }      # fresh each time: a run ends the servers in its table
    $r = run (& $ok)
    check 'a reinstall with no -Port keeps the task''s port 8790 and state folder, says so, and starts the server there' ($null -eq $r.Error -and $r.Out -match "Reusing the existing task's port 8790 and state folder $([regex]::Escape($S))" -and $r.Registered.Arguments -ceq "`"$serverPy`" --serve --port 8790 --state-dir `"$S`"")
    check 'the shortcut opens /dashboard, the same path as the taskbar identity it is given' ($global:T.linkArgs -ceq '--app=http://127.0.0.1:8790/dashboard' -and (Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot 'usage-app-install.ps1')) -match "Set-ShortcutAppId .lnk 'Chrome\.127\.0\.0\.1_/dashboard'")
    check '... the icons were made with that state folder, before anything was stopped, and the running server was ended by pid' ($r.Python -match "--make-icons --state-dir $([regex]::Escape($S))" -and (has $r "Stop-ScheduledTask $taskName (after python)") -and (has $r 'Stop-Process 321'))
    check '... the old task was replaced and the new one started and probed on the same port' ((has $r "Unregister-ScheduledTask $taskName") -and (has $r "Register-ScheduledTask $taskName") -and (has $r "Start-ScheduledTask $taskName") -and (has $r 'Invoke-WebRequest 8790'))
    check '... and QUOTA_STATE_DIR was not set by it' ($null -eq $env:QUOTA_STATE_DIR -and -not [Environment]::GetEnvironmentVariable('QUOTA_STATE_DIR'))

    $r = run (& $ok) @{ Port = 9001 }
    check 'an explicit -Port 9001 beats the task''s 8790 (the state folder is still the task''s); the stray on the task''s port is still ended, and the check is on 9001' ($null -eq $r.Error -and $r.Registered.Arguments -ceq "`"$serverPy`" --serve --port 9001 --state-dir `"$S`"" -and (has $r 'Stop-Process 321') -and (has $r 'Get-NetTCPConnection 9001') -and -not (has $r 'Get-NetTCPConnection 8790') -and (has $r 'Invoke-WebRequest 9001') -and $r.Out -notmatch 'port 8790')

    # ---- an old-name task alone
    $r = run @{ tasks = @{ $oldName = (task $oldName "`"$serverPy`" --serve --port 8791 --state-dir `"$S2`"") }; record = $S2 }
    check 'a task under the old name alone gives its port and state folder to the new one' ($null -eq $r.Error -and $r.Registered.Arguments -ceq "`"$serverPy`" --serve --port 8791 --state-dir `"$S2`"" -and $r.Out -match 'Reusing the existing task''s port 8791 and state folder')
    check '... and is unregistered, the new name registered' ((has $r "Unregister-ScheduledTask $oldName") -and (has $r "Register-ScheduledTask $taskName"))
    $r = run @{ tasks = @{ $oldName = (task $oldName "`"$serverPy`" --serve --port 8791 --state-dir `"$S2`""); $taskName = (task $taskName $newArgs) }; record = $S }
    check 'with both, the new name''s settings win' ($null -eq $r.Error -and $r.Registered.Arguments -ceq "`"$serverPy`" --serve --port 8790 --state-dir `"$S`"" -and (has $r "Unregister-ScheduledTask $oldName") -and (has $r "Unregister-ScheduledTask $taskName"))
    $r = run @{ tasks = @{ $oldName = (task $oldName "`"$serverPy`" --serve --port 8791 --state-dir `"$S2`"") }; holders = @{ 777 = 'old-python' } }
    check 'a busy port with only the old-name task starts that task again' ((has $r "Start-ScheduledTask $oldName") -and $r.Error -match 'The existing task was kept and started again\.' -and -not (has $r 'Unregister'))

    # ---- a caller's QUOTA_STATE_DIR wins, and is left as it was
    $env:QUOTA_STATE_DIR = $S3
    $r = run @{ tasks = @{ $taskName = (task $taskName $newArgs) }; record = $S3 }
    check 'QUOTA_STATE_DIR set by the caller beats the task''s state folder and reaches the task and the icon run as --state-dir' ($null -eq $r.Error -and $r.Registered.Arguments -ceq "`"$serverPy`" --serve --port 8790 --state-dir `"$S3`"" -and $r.Python -match "--make-icons --state-dir $([regex]::Escape($S3))" -and $r.Out -match "Reusing the existing task's port 8790\." -and $r.Out -notmatch 'state folder')
    check '... and the variable is exactly what it was' ($env:QUOTA_STATE_DIR -ceq $S3)
    $env:QUOTA_STATE_DIR = $null

    # ---- no task and no state folder: defaults, nothing in the environment
    $r = run @{}      # the default state folder is the real one: the mock server writes no record there, so the install ends at the pid check; what it registered is what is looked at
    check 'a first install uses port 8787 and no --state-dir, and leaves QUOTA_STATE_DIR unset' ($r.Registered.Arguments -ceq "`"$serverPy`" --serve --port 8787" -and $r.Python -notmatch '--state-dir' -and $null -eq $env:QUOTA_STATE_DIR)

    # ---- -Uninstall
    $r = run @{ tasks = @{ $oldName = (task $oldName $newArgs); $taskName = (task $taskName $newArgs) }; procs = @(servers 8790 @(321)) } @{ Uninstall = $true }
    check '-Uninstall ends the server and removes both tasks (and does not need Python)' ($null -eq $r.Error -and $r.Out -match 'Agent Dashboard app removed\.' -and (has $r 'Stop-Process 321') -and (has $r "Unregister-ScheduledTask $oldName") -and (has $r "Unregister-ScheduledTask $taskName") -and -not (has $r 'py -3'))
}
finally {
    $env:APPDATA = $keepEnv.APPDATA; ${env:ProgramFiles(x86)} = $keepEnv.X86; $env:QUOTA_STATE_DIR = $keepEnv.STATE
    Microsoft.PowerShell.Management\Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
}

if ($fail) { Write-Host "$fail check(s) FAILED"; exit 1 }
Write-Host 'usage-app-install flow: all passed'
