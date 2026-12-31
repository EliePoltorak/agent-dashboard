<#
test-app-relaunch.ps1 — mocked tests for claude-app-rotator.ps1 --switch <label> --relaunch.

Nothing real is closed, switched or launched: the profile folders are a temp dir, the process list is
injected (Get-AppProcs is shadowed), Stop-Process and Start-Process are shadowed to record calls, and
the arg-parse cases run in a child pwsh that exits before any action. The one exception is the real
window-message section (Windows only, skipped elsewhere): it starts its own hidden pwsh test windows,
sends them the quit messages, and stops any that are left by their own PID.

  pwsh -NoProfile -File windows/test-app-relaunch.ps1
#>
$ErrorActionPreference = 'Stop'
(Get-Process -Id $PID).PriorityClass = 'Idle'      # first: every child below (the arg-parse pwsh) inherits Idle
$fail = 0
function Check([string]$name, [bool]$ok, [string]$detail = '') {
  if ($ok) { Write-Host "  PASS  $name" -ForegroundColor Green }
  else { $script:fail++; Write-Host "  FAIL  $name  $detail" -ForegroundColor Red }
}

$script_ = Join-Path $PSScriptRoot 'claude-app-rotator.ps1'
$root = Join-Path ([IO.Path]::GetTempPath()) ("app-relaunch-" + [guid]::NewGuid().ToString('N'))
# The whole environment is restored in finally, so a run in an existing shell (or one that throws part-way) leaves it as it was.
# Hidden per-drive names such as =C: are skipped: nothing here changes them, and they cannot be set by name.
$envSnap = @{}; Get-ChildItem Env: | Where-Object { -not $_.Name.StartsWith('=') } | ForEach-Object { $envSnap[$_.Name] = $_.Value }
try {
  Remove-Item Env:\CLAUDE_ROTATE_PROXY_PORT -ErrorAction SilentlyContinue   # every proxy URL below assumes the default port
  New-Item -ItemType Directory -Path $root -Force | Out-Null
  $env:USERPROFILE = $root
  $env:APPDATA = Join-Path $root 'AppData'
  $env:LOCALAPPDATA = Join-Path $root 'Local'
  New-Item -ItemType Directory -Path $env:APPDATA, $env:LOCALAPPDATA -Force | Out-Null
  # --- arg parse, in a child process (exits before touching anything) ---
  $out = & pwsh -NoProfile -File $script_ --status --relaunch 2>&1 | Out-String
  Check '--relaunch without --switch exits 2' ($LASTEXITCODE -eq 2 -and $out -match 'with --switch') "rc=$LASTEXITCODE out=$out"
  $out = & pwsh -NoProfile -File $script_ --relaunch 2>&1 | Out-String
  Check '--relaunch alone exits 2' ($LASTEXITCODE -eq 2) "rc=$LASTEXITCODE"
  $help = @(& pwsh -NoProfile -File $script_ --help 2>&1 | ForEach-Object { "$_" })
  Check '--help prints the whole header: through TYPICAL SETUP to its closing #>' ($LASTEXITCODE -eq 0 -and ($help -contains 'TYPICAL SETUP') -and ($help -match 'Thereafter: quit app, run --switch').Count -eq 1 -and $help[-1] -eq '#>') "rc=$LASTEXITCODE last=$($help[-1])"

  . $script_          # functions only (the dot-source guard returns before any mode runs)
  $realProcs = ${function:Get-AppProcs}     # before the tests shadow it
  $realWait = $script:CloseWaitSec     # the rotator's real wait, before the tests shorten it
  Check 'dot-source parsed no --relaunch' (-not $Relaunch)

  # Run the real Send logic with deterministic Windows API results. A full message queue is not practical to arrange in the real-window fixture.
  $endSessionSource = ${function:Send-AppEndSession}.Ast.Find({
    param($node)
    $node -is [System.Management.Automation.Language.StringConstantExpressionAst] -and $node.Value.Contains('public static class RotatorEndSession {')
  }, $true).Value
  $endSessionStub = @'
  public static int[] Handles;
  public static bool Timeout;
  public static List<int> Queries = new List<int>();
  public static List<int> Cancels = new List<int>();
  public static List<int> Quits = new List<int>();
  static bool EnumWindows(EnumProc cb, IntPtr l) { foreach (int h in Handles) cb((IntPtr)h, l); return true; }
  static uint GetWindowThreadProcessId(IntPtr h, out uint pid) { pid = h.ToInt32() == 3 ? 20u : 10u; return 1; }
  static bool IsWindow(IntPtr h) { return Array.IndexOf(Handles, h.ToInt32()) >= 0; }
  static IntPtr OpenProcess(uint access, bool inherit, int pid) { return (IntPtr)pid; }
  static bool CloseHandle(IntPtr h) { return true; }
  static bool GetProcessTimes(IntPtr h, out long c, out long e, out long k, out long u) { c = h.ToInt64(); e = k = u = 0; return true; }
  static IntPtr SendMessageTimeout(IntPtr h, uint m, IntPtr w, IntPtr l, uint flags, uint ms, out IntPtr r) {
    int n = h.ToInt32(); Queries.Add(n); r = n == 1 || (n == 3 && !Timeout) ? (IntPtr)1 : IntPtr.Zero;
    return n == 2 && Timeout ? IntPtr.Zero : (IntPtr)1;
  }
  static bool PostMessage(IntPtr h, uint m, IntPtr w, IntPtr l) { int n = h.ToInt32(); Cancels.Add(n); return n != 2 || !Timeout; }
  static bool SendNotifyMessage(IntPtr h, uint m, IntPtr w, IntPtr l) { Quits.Add(h.ToInt32()); return true; }
'@
  $endSessionSource = ($endSessionSource -replace '(?m)^ +\[DllImport\(.*\r?$', '') -replace 'public static class RotatorEndSession \{', "public static class RotatorTestEndSession {`n$endSessionStub"
  Add-Type -TypeDefinition $endSessionSource
  $ids = [int[]]@(10, 20)
  foreach ($timeout in $false, $true) {
    [RotatorTestEndSession]::Reset()
    [RotatorTestEndSession]::Handles = @(1)
    [RotatorTestEndSession]::Timeout = $timeout
    $first = [RotatorTestEndSession]::Send($ids)
    [RotatorTestEndSession]::Queries.Clear(); [RotatorTestEndSession]::Cancels.Clear(); [RotatorTestEndSession]::Quits.Clear()
    [RotatorTestEndSession]::Handles = @(1, 2, 3)    # 2 is a new window of the previously consenting PID; 3 belongs to a different PID
    $retry = [RotatorTestEndSession]::Send($ids)
    $queries = [RotatorTestEndSession]::Queries -join ','; $cancels = [RotatorTestEndSession]::Cancels -join ','
    $missed = [RotatorTestEndSession]::Missed -join ','; $noQuit = [RotatorTestEndSession]::Quits.Count -eq 0
    $detail = "first=$first retry=$retry queried=$queries cancel=$cancels missed=$missed noQuit=$noQuit"
    if ($timeout) {
      Check 'retry: a skipped timeout that misses its cancel is reported when a later window refuses' ($first -eq 1 -and $retry -eq 3 -and $queries -eq '2,3' -and $cancels -eq '2,3' -and $missed -eq '10' -and $noQuit) $detail
    } else {
      Check 'retry: an explicit refusal from the already-quitting PID stops the pass' ($first -eq 1 -and $retry -eq 0 -and $queries -eq '2' -and $cancels -eq '2' -and $noQuit) $detail
    }
  }

  # --- injected processes ---
  $script:closed = @(); $script:killed = @(); $script:started = @()
  function New-FakeProc([int]$id) { [pscustomobject]@{ Id = $id } }
  function Stop-Process { $script:killed += 1 }
  function Send-AppEndSession([int[]]$Ids) { $script:closed += $Ids; 1 }
  function Start-Process { param($FilePath, $ArgumentList, $WindowStyle, $WorkingDirectory) $script:started += , @($FilePath, @($ArgumentList)); $script:startedWd = $WorkingDirectory }
  $realInside = ${function:Test-InsideApp}
  function Test-InsideApp { $false }
  $script:CloseWaitSec = 1
  # each abort below keeps the line the rotator prints from its real CloseWhy/CloseSteps (a wait shown as the real one), measured at the end
  $script:abortLines = @()
  function Keep-AbortLine { $script:abortLines += Format-AbortLine ($script:CloseWhy -replace '\b\d+ s\b', "$realWait s") $script:CloseSteps }

  # an app that ignores the close request: abort, never force-kill
  $script:procs = @((New-FakeProc 101), (New-FakeProc 102))
  function Get-AppProcs { $script:procs }
  $t0 = Get-Date
  $r = Close-AppGracefully
  Check 'stuck app: Close-AppGracefully returns $false' ($r -eq $false); Keep-AbortLine
  Check 'stuck app: asked every app PID to quit, hidden ones too' (($script:closed -join ',') -eq '101,102') "closed=$($script:closed -join ',')"
  Check 'stuck app: nothing force-killed' ($script:killed.Count -eq 0)
  Check 'stuck app: waited about CloseWaitSec' (((Get-Date) - $t0).TotalSeconds -ge 0.9)

  # an app that refuses the quit: abort at once, not after the full wait
  function Send-AppEndSession([int[]]$Ids) { 0 }
  $script:CloseWaitSec = 30; $t0 = Get-Date
  Check 'refusing app: Close-AppGracefully returns $false without waiting' ((Close-AppGracefully) -eq $false -and ((Get-Date) - $t0).TotalSeconds -lt 10); Keep-AbortLine
  # a refusal whose cancel Windows would not take for one window: abort at once, saying so
  function Send-AppEndSession([int[]]$Ids) { 3 }
  $t0 = Get-Date
  Check 'cancel not delivered: aborts at once, saying a window was not told' ((Close-AppGracefully) -eq $false -and ((Get-Date) - $t0).TotalSeconds -lt 10 -and $script:CloseWhy -match 'did not answer; one window missed the cancel') "why=$script:CloseWhy"; Keep-AbortLine
  # consent that Windows would not take for one window: wait as at 1 (the others end the app), and the stop line says so
  function Send-AppEndSession([int[]]$Ids) { 2 }
  $script:CloseWaitSec = 1
  Check 'quit not delivered to one window: waits, then says so' ((Close-AppGracefully) -eq $false -and $script:CloseWhy -match 'one window missed the quit') "why=$script:CloseWhy"; Keep-AbortLine
  $script:CloseWaitSec = 30
  # an app with no window yet (still starting): asked again once a window appears, then goes on when it quits
  $script:asks = 0; $script:gone = $false
  function Send-AppEndSession([int[]]$Ids) { $script:asks++; if ($script:asks -ge 2) { $script:gone = $true; 1 } else { -1 } }
  function Get-AppProcs { if (-not $script:gone) { New-FakeProc 105 } }
  $script:CloseWaitSec = 30
  Check 'no window yet: asks again within the wait, and goes on once the app quits' ((Close-AppGracefully) -eq $true -and $script:asks -eq 2) "asks=$script:asks"
  function Send-AppEndSession([int[]]$Ids) { $script:asks++; if ($script:asks -ge 2) { 0 } else { -1 } }
  $script:asks = 0; $script:gone = $false
  Check 'no window yet, then a refusal: stops at once' ((Close-AppGracefully) -eq $false -and $script:CloseWhy -match '^refused to quit') "why=$script:CloseWhy"
  # a yes that comes late (the app had no window at first) gets the full wait for its quit, not what is left of the first one
  $realAsked = ${function:Get-AskedAppIds}; $script:askedIds = @(); function Get-AskedAppIds { $script:askedIds }
  $script:asks = 0; $script:yesAt = $null
  function Send-AppEndSession([int[]]$Ids) { $script:asks++; if ($script:asks -ge 2) { $script:yesAt = Get-Date; 1 } else { -1 } }
  function Get-AppProcs { if (-not $script:yesAt -or ((Get-Date) - $script:yesAt).TotalSeconds -lt 4) { New-FakeProc 106 } }     # quits 4 s after its yes
  $script:CloseWaitSec = 6; $t0 = Get-Date
  Check 'late yes: the quit gets the full wait from its yes' ((Close-AppGracefully) -eq $true -and ((Get-Date) - $t0).TotalSeconds -gt 6) "asks=$script:asks t=$(((Get-Date) - $t0).TotalSeconds)"
  # two instances, one still starting: the one that said yes is not asked again, the other is asked once its window appears
  $script:sends = @(); $script:gone = $false
  function Send-AppEndSession([int[]]$Ids) { $script:sends += ($Ids -join '+'); if ($script:sends.Count -eq 1) { $script:askedIds = @(107); 1 } else { $script:askedIds = @(108); $script:gone = $true; 1 } }
  function Get-AppProcs { if (-not $script:gone) { (New-FakeProc 107), (New-FakeProc 108) } }
  $script:CloseWaitSec = 30
  # (every app process is looked at again: the helper itself asks only windows not yet told, which the Windows section checks)
  Check 'second instance: asked again once it has a window, and the close goes on' ((Close-AppGracefully) -eq $true -and ($script:sends -join ',') -eq '107+108,107+108') "sends=$($script:sends -join ',')"
  # an instance that appears in another Windows session while the wait looks for windows: stop, asking nothing more
  $script:sends = @(); $script:looks = 0; $here = (Get-Process -Id $PID).SessionId
  function Send-AppEndSession([int[]]$Ids) { $script:sends += ($Ids -join '+'); -1 }
  function Get-AppProcs { $script:looks++; [pscustomobject]@{ Id = 109; SessionId = $here }; if ($script:looks -gt 2) { [pscustomobject]@{ Id = 110; SessionId = $here + 1 } } }
  Check 'another session appears during the wait: stops, nothing more asked' ((Close-AppGracefully) -eq $false -and $script:CloseWhy -match 'another Windows session' -and ($script:CloseLeft -join ',') -eq '110' -and $script:sends.Count -eq 1) "why=$script:CloseWhy sends=$($script:sends -join ',')"
  # the helper failing on a later look: stop at once, saying the helper failed, not "no window"
  $script:asks = 0
  function Send-AppEndSession([int[]]$Ids) { $script:asks++; if ($script:asks -ge 2) { throw 'EnumWindows failed' } else { -1 } }
  function Get-AppProcs { New-FakeProc 111 }
  $t0 = Get-Date
  Check 'helper fails on a later look: stops at once, saying the helper failed' ((Close-AppGracefully) -eq $false -and ((Get-Date) - $t0).TotalSeconds -lt 15 -and $script:CloseWhy -match '^was not asked to quit: the quit helper failed') "why=$script:CloseWhy"
  # the app already said yes and a later look fails: its quit goes on, the wait is not cut short
  $script:asks = 0; $script:looks = 0; $script:askedIds = @(112)
  $script:second = $null
  function Send-AppEndSession([int[]]$Ids) { $script:asks++; if ($script:asks -ge 2) { $script:second = Get-Date; throw 'EnumWindows failed' } else { 1 } }
  function Get-AppProcs { if (-not $script:second -or ((Get-Date) - $script:second).TotalSeconds -lt 1) { (New-FakeProc 112), (New-FakeProc 113) } }     # gone 1 s after the failed second look
  Check 'a failed look after a yes: keeps waiting, and goes on once the app quits' ((Close-AppGracefully) -eq $true -and $script:asks -ge 2) "asks=$script:asks why=$script:CloseWhy"
  # an instance that said yes quits, and one asked later refuses: stop, and the caller reopens the app on its old login
  $script:sends = 0; $script:quitAt = $null
  function Send-AppEndSession([int[]]$Ids) { $script:sends++; if ($script:sends -eq 1) { $script:askedIds = @(116); $script:quitAt = Get-Date; 1 } else { 0 } }
  function Get-AppProcs { if (-not $script:quitAt -or ((Get-Date) - $script:quitAt).TotalSeconds -lt 7) { New-FakeProc 116 }; New-FakeProc 117 }     # 116 quits 7 s after its yes
  $script:CloseWaitSec = 30
  Check 'a later instance refuses after a yes: stops, and once the first has quit marks the app for reopening' ((Close-AppGracefully) -eq $false -and $script:CloseAppGone -and $script:CloseGoneWhy -match 'another instance refused' -and $script:CloseWhy -match '^refused to quit') "gone=$script:CloseAppGone why=$script:CloseWhy"
  # every reopen line (reason + steps, the wait shown as the real one) fits in the dashboard's 200 characters
  $script:abortLines += Format-AbortLine $script:CloseGoneWhy $script:CloseGoneSteps
  # the same, but the refusal also misses a cancel (3): the reopen line keeps the missed-cancel warning
  $script:sends = 0; $script:quitAt = $null
  function Send-AppEndSession([int[]]$Ids) { $script:sends++; if ($script:sends -eq 1) { $script:askedIds = @(118); $script:quitAt = Get-Date; 1 } else { 3 } }
  function Get-AppProcs { if (-not $script:quitAt -or ((Get-Date) - $script:quitAt).TotalSeconds -lt 7) { New-FakeProc 118 }; New-FakeProc 119 }
  Check 'a later instance refuses and misses a cancel after a yes: the reopen line keeps the missed-cancel warning' ((Close-AppGracefully) -eq $false -and $script:CloseAppGone -and $script:CloseGoneWhy -match 'missed the cancel' -and $script:CloseGoneSteps -match 'tray icon') "gone=$script:CloseAppGone gwhy=$script:CloseGoneWhy"
  $script:abortLines += Format-AbortLine $script:CloseGoneWhy $script:CloseGoneSteps
  foreach ($w in $script:CloseGoneWhy, "quit, but a helper of it still ran $realWait s") { $script:abortLines += Format-AbortLine $w 'Could not reopen it; it is on the old login: open it from the Start menu.' }
  $script:abortLines += Format-AbortLine "quit, but a helper of it still ran $realWait s" 'Reopened it on the old login; retry once the PIDs left have exited.'
  # a survivor in another Windows session at the end of the wait is no helper: never reopened over it
  $here = (Get-Process -Id $PID).SessionId; $script:askedIds = @(118); $script:CloseAskSec = 0
  function Send-AppEndSession([int[]]$Ids) { 1 }
  $script:looks = 0     # the first look sees only a local instance (which says yes and quits); then only one in another session is left
  function Get-AppProcs { $script:looks++; if ($script:looks -le 1) { [pscustomobject]@{ Id = 118; SessionId = $here } } else { [pscustomobject]@{ Id = 119; SessionId = $here + 1 } } }
  $realCount = ${function:Get-AppWindowCount}; function Get-AppWindowCount { 0 }
  $script:CloseWaitSec = 1
  Check 'a survivor in another session at the end: not reopened, and the line names the other session' ((Close-AppGracefully) -eq $false -and -not $script:CloseAppGone -and $script:CloseWhy -match 'another Windows session') "gone=$script:CloseAppGone why=$script:CloseWhy"
  Set-Item function:Get-AppWindowCount $realCount; $script:CloseAskSec = 60
  # every window agreed but Windows delivered the quit to none: waits as with no window, and the stop line says the quit was not delivered
  function Send-AppEndSession([int[]]$Ids) { 4 }
  function Get-AppProcs { New-FakeProc 125 }
  $script:CloseWaitSec = 1
  Check 'quit delivered to no window: waits, then says Windows would not deliver it' ((Close-AppGracefully) -eq $false -and $script:CloseWhy -match '^agreed to quit, but Windows would not deliver it' -and -not $script:CloseAppGone) "why=$script:CloseWhy"; Keep-AbortLine
  # an instance that started during the wait (not there at the start) and has no window yet is not taken for a helper
  $script:askedIds = @(120); $script:looks = 0
  function Send-AppEndSession([int[]]$Ids) { 1 }
  function Get-AppProcs { $script:looks++; if ($script:looks -le 1) { New-FakeProc 120 } else { New-FakeProc 121 } }
  $realCount = ${function:Get-AppWindowCount}; function Get-AppWindowCount { 0 }
  $script:CloseAskSec = 0; $script:CloseWaitSec = 1
  Check 'a windowless process that started during the wait: not reopened' ((Close-AppGracefully) -eq $false -and -not $script:CloseAppGone) "gone=$script:CloseAppGone why=$script:CloseWhy"
  Set-Item function:Get-AppWindowCount $realCount; $script:CloseAskSec = 60
  # one instance takes the quit and exits; Windows delivers the quit to none of a later one's windows: the stop line names that, for the one left
  $script:askedIds = @(126); $script:sends = 0; $script:t0 = Get-Date
  function Send-AppEndSession([int[]]$Ids) { $script:sends++; if ($script:sends -eq 1) { 1 } else { 4 } }
  function Get-AppProcs { if (((Get-Date) - $script:t0).TotalSeconds -lt 2) { New-FakeProc 126 }; New-FakeProc 127 }
  $script:CloseWaitSec = 7
  Check 'the quit reached no window of the instance left: the stop line says so, with the tray steps' ((Close-AppGracefully) -eq $false -and $script:sends -ge 2 -and $script:CloseWhy -match '^agreed to quit, but Windows would not deliver it' -and $script:CloseSteps -match 'tray icon') "sends=$script:sends why=$script:CloseWhy"
  # a process that took the quit opens a window during its quit that does not answer: not a refusal, the close goes on
  $script:askedIds = @(128); $script:sends = 0; $script:second = $null
  function Send-AppEndSession([int[]]$Ids) { $script:sends++; if ($script:sends -eq 1) { 1 } else { $script:second = Get-Date; 0 } }
  $realRefuser = ${function:Get-RefuserAppId}; function Get-RefuserAppId { 128 }
  function Get-AppProcs { if (-not $script:second -or ((Get-Date) - $script:second).TotalSeconds -lt 1) { New-FakeProc 128 } }     # quits 1 s after the second look
  $script:CloseWaitSec = 30
  Check 'a window opened during the quit does not answer: not a refusal, the close goes on' ((Close-AppGracefully) -eq $true -and $script:sends -ge 2) "sends=$script:sends why=$script:CloseWhy"
  # the same, but the new window answers no: the process changed its mind, so the close stops at once with the refusal line
  $script:sends = 0; $script:second = $null; $t0 = Get-Date
  $realAnswered = ${function:Test-RefuserAnswered}; function Test-RefuserAnswered { $true }
  function Get-AppProcs { New-FakeProc 128 }
  Check 'a process that took the quit then answers no: stops at once with the refusal line, no reopen' ((Close-AppGracefully) -eq $false -and $script:CloseWhy -match '^refused to quit' -and -not $script:CloseAppGone -and ((Get-Date) - $t0).TotalSeconds -lt 20) "why=$script:CloseWhy gone=$script:CloseAppGone"
  Set-Item function:Test-RefuserAnswered $realAnswered
  Set-Item function:Get-RefuserAppId $realRefuser     # back to the rotator's own
  # the last helper exits while the helper check runs, after it was confirmed: the close goes on, nothing is reopened
  $script:askedIds = @(130); $script:looks = 0; $script:allGone = $false
  function Send-AppEndSession([int[]]$Ids) { 1 }
  function Get-AppProcs { $script:looks++; if ($script:allGone) { return }; if ($script:looks -le 2) { New-FakeProc 130 }; New-FakeProc 131 }
  $realCount = ${function:Get-AppWindowCount}; function Get-AppWindowCount { 0 }
  $realHelpers = ${function:Test-AppHelpers}; function Test-AppHelpers { $script:allGone = $true; $true }
  $script:CloseAskSec = 0; $script:CloseWaitSec = 1
  Check 'the helper exits during the helper check: the close goes on, not reopened' ((Close-AppGracefully) -eq $true -and -not $script:CloseAppGone) "gone=$script:CloseAppGone why=$script:CloseWhy"
  Set-Item function:Get-AppWindowCount $realCount; Set-Item function:Test-AppHelpers $realHelpers; $script:CloseAskSec = 60
  # a new instance starts while the helper check runs: not reopened over, and the stop line names it
  $script:askedIds = @(132); $script:looks = 0; $script:checked = $false
  function Send-AppEndSession([int[]]$Ids) { 1 }
  function Get-AppProcs { $script:looks++; if ($script:checked) { New-FakeProc 134; return }; if ($script:looks -le 2) { New-FakeProc 132 }; New-FakeProc 133 }
  $realCount = ${function:Get-AppWindowCount}; function Get-AppWindowCount { 0 }
  $realHelpers = ${function:Test-AppHelpers}; function Test-AppHelpers { $script:checked = $true; $true }
  $script:CloseAskSec = 0; $script:CloseWaitSec = 1
  Check 'a new instance starts during the helper check: not reopened, its PID named' ((Close-AppGracefully) -eq $false -and -not $script:CloseAppGone -and ($script:CloseLeft -join ',') -eq '134') "gone=$script:CloseAppGone left=$($script:CloseLeft -join ',')"
  Set-Item function:Get-AppWindowCount $realCount; Set-Item function:Test-AppHelpers $realHelpers; $script:CloseAskSec = 60
  # a new instance appears only at the very last look, after the helper checks: not reopened over, and the PIDs named are the last ones seen
  $script:askedIds = @(150); $script:looks = 0; $script:checked = $false; $script:post = 0
  function Send-AppEndSession([int[]]$Ids) { 1 }
  function Get-AppProcs { $script:looks++; if ($script:checked) { $script:post++; New-FakeProc 151; if ($script:post -ge 2) { New-FakeProc 152 }; return }; if ($script:looks -le 2) { New-FakeProc 150 }; New-FakeProc 151 }
  $realCount = ${function:Get-AppWindowCount}; function Get-AppWindowCount { 0 }
  $realHelpers = ${function:Test-AppHelpers}; function Test-AppHelpers { $script:checked = $true; $true }
  $script:CloseAskSec = 0; $script:CloseWaitSec = 1
  Check 'a new instance at the last look: not reopened, the PIDs named are the ones seen last' ((Close-AppGracefully) -eq $false -and -not $script:CloseAppGone -and ($script:CloseLeft -join ',') -eq '151,152' -and $script:CloseWhy -match 'too late to be asked') "gone=$script:CloseAppGone left=$($script:CloseLeft -join ',')"
  Set-Item function:Get-AppWindowCount $realCount; Set-Item function:Test-AppHelpers $realHelpers; $script:CloseAskSec = 60
  # a window misses the quit (2), a later look delivers it: the stop line no longer says a window missed it
  $script:sends = 0; $script:askedIds = @(135)
  $realMissed = ${function:Get-MissedAppIds}; function Get-MissedAppIds { if ($script:sends -eq 1) { 135 } }
  function Send-AppEndSession([int[]]$Ids) { $script:sends++; if ($script:sends -eq 1) { 2 } elseif ($script:sends -eq 2) { 1 } else { -1 } }     # -1 once every window was told: no deadline renewal
  function Get-AppProcs { New-FakeProc 135 }
  $script:CloseWaitSec = 7
  Check 'a missed quit delivered on a later look: the stop line does not say a window missed it' ((Close-AppGracefully) -eq $false -and $script:sends -ge 2 -and $script:CloseWhy -match 'after it was asked to quit') "sends=$script:sends why=$script:CloseWhy"
  Set-Item function:Get-MissedAppIds $realMissed
  # an instance started after the looks ended is the only one left: the line says it was never asked, with the tray steps
  $script:askedIds = @(136); $script:looks = 0
  function Send-AppEndSession([int[]]$Ids) { 1 }
  function Get-AppProcs { $script:looks++; if ($script:looks -le 2) { New-FakeProc 136 } else { New-FakeProc 137 } }
  $script:CloseAskSec = 0; $script:CloseWaitSec = 1
  Check 'only a late instance left: the line says it was started too late to be asked, with the tray steps' ((Close-AppGracefully) -eq $false -and $script:CloseWhy -match 'too late to be asked' -and $script:CloseSteps -match 'tray icon' -and -not $script:CloseAppGone) "why=$script:CloseWhy"; Keep-AbortLine
  $realCount = ${function:Get-AppWindowCount}; function Get-AppWindowCount { 0 }
  $realHelpers = ${function:Test-AppHelpers}; function Test-AppHelpers { $true }
  $script:looks = 0
  Check 'only a helper spawned during the quit left: not called started again' ((Close-AppGracefully) -eq $false -and $script:CloseWhy -notmatch 'too late' -and -not $script:CloseAppGone) "why=$script:CloseWhy"
  Set-Item function:Get-AppWindowCount $realCount; Set-Item function:Test-AppHelpers $realHelpers
  $script:CloseAskSec = 60
  # one window takes the quit and another of the same process misses it: the miss is kept, and the line says so
  $script:askedIds = @(138)
  $realMissed = ${function:Get-MissedAppIds}; function Get-MissedAppIds { 138 }
  function Send-AppEndSession([int[]]$Ids) { 2 }
  function Get-AppProcs { New-FakeProc 138 }
  $script:CloseAskSec = 0; $script:CloseWaitSec = 1
  Check 'a process with one window told and one missed: the miss is kept' ((Close-AppGracefully) -eq $false -and $script:CloseWhy -match 'one window missed the quit') "why=$script:CloseWhy"
  Set-Item function:Get-MissedAppIds $realMissed; $script:CloseAskSec = 60
  # the last process (a helper spawned during shutdown) exits during its final lookup: the close goes on
  $script:askedIds = @(140); $script:looks = 0; $script:endAt = $false
  function Send-AppEndSession([int[]]$Ids) { 1 }
  $realCount = ${function:Get-AppWindowCount}; function Get-AppWindowCount { 0 }
  $realHelpers = ${function:Test-AppHelpers}; function Test-AppHelpers([int[]]$Ids) { $script:endAt = ($Ids -join ',') -eq '142'; $true }
  function Get-AppProcs { $script:looks++; if ($script:endAt) { return }; if ($script:looks -le 2) { New-FakeProc 140 } else { New-FakeProc 142 } }
  $script:CloseAskSec = 0; $script:CloseWaitSec = 1
  Check 'the last process exits during the helper lookup: the close goes on' ((Close-AppGracefully) -eq $true -and $script:endAt -and -not $script:CloseAppGone -and -not $script:CloseLeft.Count) "why=$script:CloseWhy left=$script:CloseLeft"
  Set-Item function:Get-AppWindowCount $realCount; Set-Item function:Test-AppHelpers $realHelpers; $script:CloseAskSec = 60
  # a PID Windows reuses for a new instance during the wait is a new process: it is asked
  $t1 = (Get-Date).AddMinutes(-5); $t2 = Get-Date; $script:looks = 0; $script:sends = 0; $script:askedIds = @(122)
  function Send-AppEndSession([int[]]$Ids) { $script:sends++; 1 }
  function Get-AppProcs { $script:looks++; if ($script:sends -ge 2) { return }; [pscustomobject]@{ Id = 122; StartTime = $(if ($script:looks -le 2) { $t1 } else { $t2 }) } }
  $script:CloseWaitSec = 30
  Check 'a reused PID: the new instance behind it is asked too' ((Close-AppGracefully) -eq $true -and $script:sends -eq 2) "sends=$script:sends"
  Set-Item function:Get-AskedAppIds $realAsked     # back to the rotator's own
  # seat identity is ordinal: a soft hyphen makes another seat, case does not
  Check 'R30b-3: Test-SeatName refuses a label starting with "-" (--yes, -x, --): a flag never becomes a seat; a dash inside a name is fine' (-not (Test-SeatName '--yes') -and -not (Test-SeatName '-x') -and -not (Test-SeatName '--') -and (Test-SeatName 'work-2'))
  $savedRootN = $SeatRoot; $SeatRoot = Join-Path ([IO.Path]::GetTempPath()) ('sn' + [guid]::NewGuid().ToString('N').Substring(0, 8)); New-Item -ItemType Directory -Path "$SeatRoot\.hidden", "$SeatRoot\-odd" -Force | Out-Null; 'f' | Set-Content "$SeatRoot\-file"
  $mn = @(& { Test-SwitchTarget '-odd' } 6>&1 | ForEach-Object { "$_" }) -join ' '
  $mn2 = @(& { Test-SwitchTarget '-nothere' } 6>&1 | ForEach-Object { "$_" }) -join ' '
  $mn3 = @(& { Test-SwitchTarget '-file' } 6>&1 | ForEach-Object { "$_" }) -join ' '; $mn4 = @(& { Test-SwitchTarget '..' } 6>&1 | ForEach-Object { "$_" }) -join ' '
  Remove-Item $SeatRoot -Recurse -Force -ErrorAction SilentlyContinue; $SeatRoot = $savedRootN
  Check 'R32-4: the invalid-seat-name message says "no leading dot or ''-''", and adds "rename the folder" when a folder with that name exists' ($mn -match "no leading dot or '-'" -and $mn -match 'rename the folder\.' -and $mn2 -match "no leading dot or '-'" -and $mn2 -notmatch 'rename the folder' -and $mn3 -notmatch 'rename the folder' -and $mn4 -notmatch 'rename the folder') "$mn | $mn2 | $mn3 | $mn4"
  Check 'R30b-2: the LastWarn string is the real one: it ends "run --clear-install-failed --yes."' ($script:ClearRecordWarn -eq 'Could not remove .install-failed.json: run --clear-install-failed --yes.')
  Check 'Test-SeatName: COM0 and LPT0 are plain names, COM1 and LPT¹ are devices' ((Test-SeatName 'COM0') -and (Test-SeatName 'LPT0') -and -not (Test-SeatName 'COM1') -and -not (Test-SeatName "LPT$([char]0xB9)"))
  # a helper is known by its --type= switch; a main process, a switch inside another argument, or an unreadable command line is not one
  function Get-CimInstance { if ($script:cl -eq 'throw') { throw 'WMI' }; if ($script:cl -eq 'gone') { return }; [pscustomobject]@{ CommandLine = $script:cl } }
  $script:cl = '"C:\A\claude.exe" --type=crashpad-handler --database=x'; $isHelper = Test-AppHelpers @(1)
  $script:cl = '"C:\A\claude.exe"'; $main = Test-AppHelpers @(1)
  $script:cl = '"C:\A\claude.exe" claude://open?x=--type=y'; $url = Test-AppHelpers @(1)
  $script:cl = 'throw'; $err = Test-AppHelpers @(1)
  $script:cl = '"C:\A\claude.exe" --user-data-dir="C:\P\Work --type=qa"'; $quoted = Test-AppHelpers @(1)     # a --type= inside a quoted path
  $script:cl = '"C:\A\claude.exe" "note\" --type=example"'; $escq = Test-AppHelpers @(1)     # inside a quoted argument after an escaped quote
  $script:cl = '"C:\A\claude.exe" --type='; $emptyT = Test-AppHelpers @(1)     # an empty process type
  $script:cl = '"C:\A\claude.exe" -- --type=renderer'; $afterDD = Test-AppHelpers @(1)     # after the -- terminator: an argument, not a switch
  $script:cl = 'gone'; $gone = Test-AppHelpers @(1)     # exited since it was listed: nothing confirmed
  Remove-Item function:Get-CimInstance     # only this stand-in: the cmdlet is back
  Check 'Test-AppHelpers: a process that exited meanwhile is not confirmed as a helper' (-not $gone)
  Check 'Test-AppHelpers: the crash reporter is a helper; a main process, an embedded switch, an error or no PID is not' ($isHelper -and -not $main -and -not $url -and -not $err -and -not $quoted -and -not $escq -and -not $emptyT -and -not $afterDD -and -not (Test-AppHelpers @())) "helper=$isHelper main=$main url=$url err=$err quoted=$quoted escq=$escq empty=$emptyT afterDD=$afterDD"
  # command lines split as Windows splits them
  $sp = { param($l) (Split-CommandLine $l) -join '|' }
  Check 'Split-CommandLine: quotes, escaped quotes and backslashes as Windows reads them' (
    (& $sp 'a "b c" d') -eq 'a|b c|d' -and (& $sp '"note\" --type=example"') -eq 'note" --type=example' -and
    (& $sp 'x\\"y z"') -eq 'x\y z' -and (& $sp 'C:\a\b "C:\p q\"') -eq 'C:\a\b|C:\p q"' -and (& $sp '  ') -eq '' -and (& $sp '""') -eq '' -and (& $sp '"a""b c" d') -eq 'a"b|c d') "got: $(& $sp '"note\" --type=example"') / $(& $sp 'x\\"y z"')"
  Check 'Test-SameSeat: ordinal, ignoring case' ((Test-SameSeat 'b' 'B') -and -not (Test-SameSeat "$([char]0xAD)P" 'P'))
  # Find-SeatByUuid: the owner uuid decides for an owned seat; meta.txt is only the fallback for a seat that has no owner file
  $savedSeatRoot = $SeatRoot; $SeatRoot = Join-Path $root 'find-seat'
  foreach ($m in @(@('A', 'uuid-a', 'uuid=uuid-b label=A'), @('B', 'uuid-b', 'uuid=uuid-b label=B'), @('L', $null, 'uuid=uuid-l label=L'))) {
    $d = Join-Path $SeatRoot $m[0]; New-Item -ItemType Directory -Path $d -Force | Out-Null
    if ($m[1]) { Set-Content (Join-Path $d 'owner-uuid.txt') $m[1] }
    Set-Content (Join-Path $d 'meta.txt') $m[2]
  }
  Check 'Find-SeatByUuid: a seat whose meta.txt names the live uuid but whose owner is another account (A) is not the live seat; the owner (B) is' ((Find-SeatByUuid 'uuid-b') -eq 'B') "got $(Find-SeatByUuid 'uuid-b')"
  Check 'Find-SeatByUuid: a seat with no owner file is still found by its meta.txt' ((Find-SeatByUuid 'uuid-l') -eq 'L')
  Check 'Find-SeatByUuid: an owner uuid still finds its seat' ((Find-SeatByUuid 'uuid-a') -eq 'A')
  Check 'Find-SeatByUuid: an unknown uuid finds nothing' ((Find-SeatByUuid 'uuid-x') -eq '')
  # Get-LastVerifyNote: only the newest earlier generation that STARTED a check (has install.json) counts; a pending check says nothing
  $SidebarWorkSaved = $SidebarWork; $SidebarWork = Join-Path $root 'verify-note-work'
  function Put-Verify([string]$g, $text, [bool]$install = $true) {
    $d = Join-Path $SidebarWork $g; New-Item -ItemType Directory -Path $d -Force | Out-Null
    if ($install) { Set-Content -LiteralPath (Join-Path $d 'install.json') -Value '{}' }
    if ($null -ne $text) { Set-Content -LiteralPath (Join-Path $d 'verify.txt') -Value $text }
  }
  $nv = { param($g) Get-LastVerifyNote $g 6>$null }
  Put-Verify '20261101-100000' "seat A`ngen x`ndifferences=3`nLocal Storage: DIFFERS"       # old, with differences
  Put-Verify '20261102-100000' $null $false                                                   # a generation that never started a check (skipped stage): no install.json, passed over
  Put-Verify '20261103-100000' "seat B`ngen y`ndifferences=-`ncould not check (no install record for this switch)"
  Check 'Get-LastVerifyNote: a newest check that could not check says " last check failed", never an older numeric result' ((& $nv '20261104-100000') -eq ' last check failed') "got '$(& $nv '20261104-100000')'"
  Put-Verify '20261103-100000' "seat B`ngen y`ndifferences=-`nsuperseded: the app is no longer on this seat's login from this switch"
  Check 'Get-LastVerifyNote: a superseded newest check says nothing and does not fall through to older ones' ((& $nv '20261104-100000') -eq '')
  Put-Verify '20261103-100000' "seat B`ngen y`ndifferences=-`nthe app did not start within 30 s"
  Check 'Get-LastVerifyNote: "the app did not start" says nothing' ((& $nv '20261104-100000') -eq '')
  Put-Verify '20261103-100000' $null                                                          # install.json but no verify.txt: the check is still pending
  Check 'Get-LastVerifyNote: a pending check (install.json, no verify.txt yet) says nothing and never falls through to an older generation' ((& $nv '20261104-100000') -eq '')
  Put-Verify '20261103-100000' "seat B`ngen y`ndifferences=0"
  Check 'Get-LastVerifyNote: a newest clean check says nothing (no older result is dug up)' ((& $nv '20261104-100000') -eq '')
  Put-Verify '20261103-100000' "seat B`ngen y`ndifferences=2`nconfig: DIFFERS"
  Check 'Get-LastVerifyNote: a newest check with differences is reported with its count' ((& $nv '20261104-100000') -eq ' last check: 2 differences')
  Check 'Get-LastVerifyNote: the generation being switched is skipped; the next older one with install.json counts (20261102 has none)' ((& $nv '20261103-100000') -eq ' last check: 3 differences')
  # the verify note joins the sidebar note inside the 80-character cap, so the dashboard's 200 characters still hold the whole last line
  $script:SidebarNote = 'Sidebar: edits on C, E not synced; partial (config not changed (refused: config not changed (x' * 2; $script:SidebarWarn = $true
  Add-VerifyNote '20261104-100000' 6>$null
  $fl = Format-LastLine 'Switched to seat D; reopening deferred: history sync busy, open the app yourself.'
  Check 'Add-VerifyNote: a long note plus the verify note is cut to 80 characters, keeps the verify tail, and the whole exit-3 last line fits in 200' ($script:SidebarNote.Length -le 80 -and $script:SidebarNote.EndsWith(' last check: 2 differences') -and $script:SidebarNote -match '\.\.\. last check' -and $fl.Length -le 200 -and $fl.EndsWith('open the app yourself.')) "len=$($script:SidebarNote.Length) $fl"
  $script:SidebarNote = ''; $script:SidebarWarn = $false
  # a note that was shown is not repeated by the next switch (the generation gets a `reported` file); an unreported one is still shown
  Put-Verify '20261103-100000' "seat B`ngen y`ndifferences=2`nconfig: DIFFERS"
  Remove-Item (Join-Path $SidebarWork '20261103-100000\reported') -ErrorAction SilentlyContinue
  $script:SidebarNote = 'Sidebar: nothing to sync.'; Add-VerifyNote '20261104-100000' 6>$null; $n1 = $script:SidebarNote
  $markedBeforePrint = Test-Path (Join-Path $SidebarWork '20261103-100000\reported')
  $line1 = Format-LastLine 'Now reopen the Claude desktop app.'                                  # the mark is written where the last line is built
  $script:SidebarNote = 'Sidebar: nothing to sync.'; Add-VerifyNote '20261105-100000' 6>$null; $n2 = $script:SidebarNote
  Check 'Add-VerifyNote: the first switch shows the last check (marked as shown only when its last line is built), the next one does not repeat it (and does not fall through to an older generation)' ($n1 -eq 'Sidebar: nothing to sync. last check: 2 differences' -and -not $markedBeforePrint -and $line1 -match 'last check: 2 differences' -and $n2 -eq 'Sidebar: nothing to sync.' -and (Test-Path (Join-Path $SidebarWork '20261103-100000\reported'))) "n1=[$n1] n2=[$n2] marked=$markedBeforePrint"
  $script:SidebarNote = ''
  # R12-1: the RENDERED note (what Set-SidebarNote leaves in SidebarNote, after its 80-character cut) still carries its key words, with a 16-character seat name
  $lab16 = 'seat-sixteen-chr1'.Substring(0, 16)
  foreach ($redo in @($true, $false)) {
    $script:LostDepartures = @(); $script:LostWhy = @(); $script:TwoVisits = @()
    Set-SidebarNote (Get-FailedInstallPinNote $lab16 $redo) '' '' 6>$null
    $rn = $script:SidebarNote
    $kw = if ($redo) { 'redo pins made on ' + $lab16 } else { 'pins from ' + $lab16 + ': see report.txt' }
    Check "R12-1: the rendered failed-install pin note ($(if ($redo) { 'redo' } else { 'no redo' })) is at most 80 characters, ends with its key words, and is not cut ('$rn')" ($rn.Length -le 80 -and $rn.Contains($kw) -and $rn -notmatch '\.\.\.$' -and $rn -match 'install failed') "len=$($rn.Length) [$rn]"
  }
  # R13-4: the length guarantee holds for ANY seat name (30 characters here): the pin note cuts the name, and the combined repair-path note keeps BOTH seats (10 characters each)
  $lab30 = 'abcdefghijklmnopqrstuvwxyz0123'
  foreach ($redo in @($true, $false)) {
    $script:LostDepartures = @(); $script:LostWhy = @(); $script:TwoVisits = @()
    Set-SidebarNote (Get-FailedInstallPinNote $lab30 $redo) '' '' 6>$null
    $rn = $script:SidebarNote
    Check "R13-4: the rendered pin note for a 30-character seat name ($(if ($redo) { 'redo' } else { 'no redo' })) is at most 80 characters, not cut, and still names the seat's start" ($rn.Length -le 80 -and $rn -notmatch '\.\.\.$' -and $rn.Contains('abcdefghijkl') -and $rn -match 'install failed') "len=$($rn.Length) [$rn]"
    $cn = Get-CombinedPinNote $lab30 ($lab30 + 'x') $redo
    Check "R13-4: the combined repair-path note ($(if ($redo) { 'redo' } else { 'no redo' })), 30-character names: at most 80 characters, both seats named, the redo/pins wording and report.txt kept ('$cn')" ($cn.Length -le 80 -and $cn.StartsWith('Sidebar: edits on abcdefg... not synced; ') -and ([regex]::Matches($cn, 'abcdefg\.\.\.')).Count -eq 2 -and $cn -match $(if ($redo) { 'redo pins on' } else { 'pins from' }) -and $cn.EndsWith('see report.txt')) "len=$($cn.Length) [$cn]"
  }
  $cn1 = Get-CombinedPinNote 'D' 'C' $true
  Check 'R13-4: the combined note with short names reads "Sidebar: edits on D not synced; redo pins on C; see report.txt"' ($cn1 -eq 'Sidebar: edits on D not synced; redo pins on C; see report.txt') $cn1
  # P3-2: a seat name that looks like a regex substitution ('$0', '$&') is carried into the note as it is (concatenation, not -replace)
  $script:LostDepartures = @('a$0b', 'c$&d'); $script:LostWhy = @(); $script:TwoVisits = @()
  Set-SidebarNote 'Sidebar: nothing to sync.' '' '' 6>$null
  Check 'P3-2: seat names with $0 and $& are named literally in the rendered note' ($script:SidebarNote -eq 'Sidebar: edits on a$0b, c$&d not synced; nothing to sync.') $script:SidebarNote
  Check 'P3-2: Add-NotePrefix keeps a prefix with $0 literal and leaves a note without the Sidebar: start alone' ((Add-NotePrefix 'Sidebar: x' 'edits on $0 not synced; ') -eq 'Sidebar: edits on $0 not synced; x' -and (Add-NotePrefix 'other' 'p; ') -eq 'other')
  # R20/R21/R27: Remove-EmptySwapBackup removes a copies-only backup folder (no sub-folder), and keeps one with a sub-folder, one whose sentinel could not be read, and one a still-present sentinel names
  $rsRoot = Join-Path ([IO.Path]::GetTempPath()) ('rsb' + [guid]::NewGuid().ToString('N').Substring(0, 8)); New-Item -ItemType Directory -Path $rsRoot -Force | Out-Null
  $savedSeatRoot = $SeatRoot; $SeatRoot = $rsRoot; $savedPrev = $script:SentinelPrev
  function New-Bk([string]$n, [switch]$Sub) { $d = Join-Path $rsRoot $n; New-Item -ItemType Directory -Path $d -Force | Out-Null; 'x' | Set-Content "$d\config.json"; if ($Sub) { New-Item -ItemType Directory -Path "$d\Local Storage" -Force | Out-Null }; $d }
  $script:SentinelPrev = $null
  $b1 = New-Bk 'g1'; Remove-EmptySwapBackup $b1 'g1'
  $b2 = New-Bk 'g2' -Sub; 'moved' | Set-Content "$b2\Local Storage\marker.txt"; Remove-EmptySwapBackup $b2 'g2'
  $b2e = New-Bk 'g2e' -Sub; Remove-EmptySwapBackup $b2e 'g2e'          # login folders are renamed whole: ANY sub-folder in the backup is a moved login folder
  Check 'R27-2: a copies-only backup folder is removed; one that holds a sub-folder (a login folder moved into it, empty or not) is kept' ((-not (Test-Path $b1)) -and (Test-Path $b2e) -and (Test-Path "$b2\Local Storage\marker.txt"))
  $script:SentinelPrev = $false
  $b3 = New-Bk 'g3'; Remove-EmptySwapBackup $b3 'g3'
  Check 'R21-3: the failed-install sentinel that was there could not be read ($SentinelPrev is a bool): the folder is kept' (Test-Path $b3)
  $script:SentinelPrev = $null
  '{"state":"in-progress","gen":"g4","backup":"x"}' | Set-Content "$rsRoot\.install-failed.json"
  $b4 = New-Bk 'g4'; Remove-EmptySwapBackup $b4 'g4'
  $b5 = New-Bk 'g5'; Remove-EmptySwapBackup $b5 'g5'
  Check 'R21-3: a sentinel still on disk that names this generation keeps the folder (repair advice never points at a deleted folder); one naming another generation does not' ((Test-Path $b4) -and -not (Test-Path $b5))
  # R27-3: the failed-install record holds FACTS only and the advice is fixed wording plus recorded values: four lines (backups, re-capture / live login / unreadable record, the repair, the by-hand route)
  $bkp = { param($g) "$rsRoot\.swap-backups\$g" }
  $g1 = '20261125-120000-aaaaaaaa'; $g2 = '20261125-130000-bbbbbbbb'
  $reset = { Remove-Item -LiteralPath (Get-InstallFailedPath) -Force -ErrorAction SilentlyContinue; Get-ChildItem -LiteralPath (Split-Path (Get-InstallFailedPath)) -Filter '.install-failed.json.unreadable*' -Force -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue; $script:Uncaptured = $false }
  $long16 = 'Seat-Name-16-Char'.Substring(0, 16)
  $banned = 'original|whole copy|intact|part of'
  & $reset
  [void](Set-InstallSentinel 'failed' 'D' 'C' $g1 (& $bkp $g1) '')
  [void](Set-InstallSentinel 'failed' 'E' 'C' $g2 (& $bkp $g2) '')
  $fa = Read-InstallFailed; $adv = Get-RepairAdvice
  Check 'R27-3: the record keeps only state, seat, gen, backup, attempts[{gen,seat,backup}], leaving, recaptureFailed, uncaptured, backupUnknown, unreadableKept (no half-move fields)' ($fa.ok -and -not $fa.ContainsKey('halfMoved') -and -not $fa.ContainsKey('notPutBack') -and @($fa.attempts).Count -eq 2 -and $fa.leaving -eq 'C' -and $fa.backup -eq (& $bkp $g1) -and ((Get-Content (Get-InstallFailedPath) -Raw) -notmatch 'halfMoved|notPutBack|movedAside|original|installOf'))
  Check 'R27-3: line 1 of the advice: "Failed attempts'' backups, oldest first: <list>. Each login folder that was live is either still live or whole in one of them."' ($adv.StartsWith("Failed attempts' backups, oldest first: $(& $bkp $g1), $(& $bkp $g2). Each login folder that was live is either still live or whole in one of them.")) $adv
  Check 'R27-3: line 2 (leaving re-captured): "Seat C was re-captured before the first attempt." and line 3 "Run --switch C to repair; details: --status." plus the by-hand sentence' ($adv -match ' Seat C was re-captured before the first attempt\. Run --switch C to repair; details: --status\. If you restored the login by hand instead, run --clear-install-failed --yes\.$') $adv
  Check 'R27-3: the advice never says original, whole copy, intact or part of' ($adv -notmatch $banned) $adv
  & $reset
  [void](Set-InstallSentinel 'failed' 'D' '' $g1 (& $bkp $g1) 'C')
  $adv2 = Get-RepairAdvice
  Check 'R27-3: line 2 (re-capture failed): "The re-capture of seat C failed; its stash may be stale."' ($adv2 -match ' The re-capture of seat C failed; its stash may be stale\. Run --switch <seat> to repair; details: --status\.' -and $adv2 -notmatch $banned) $adv2
  & $reset
  $script:Uncaptured = $true
  [void](Set-InstallSentinel 'failed' 'D' '' $g1 (& $bkp $g1) '')
  $script:Uncaptured = $false
  $adv3 = Get-RepairAdvice; $f3 = Read-InstallFailed
  Check 'R27-3: line 2 (nothing captured): "The live login matched no captured seat." (uncaptured is carried by a second attempt)' ($f3.uncaptured -and $adv3 -match ' The live login matched no captured seat\. Run --switch <seat> to repair' -and $adv3 -notmatch $banned) $adv3
  & $reset
  Set-Content -LiteralPath (Get-InstallFailedPath) -Value '{ not json'
  [void](Set-InstallSentinel 'failed' 'D' 'C' $g2 (& $bkp $g2) '')
  $adv4 = Get-RepairAdvice; $f4 = Read-InstallFailed
  Check 'R27-3: line 2 (backupUnknown): "An earlier record was unreadable (kept as <file>); its backups are not listed." and no other line-2 claim' ($f4.backupUnknown -and $adv4 -match [regex]::Escape("An earlier record was unreadable (kept as $($f4.unreadableKept)); its backups are not listed.") -and $f4.unreadableKept -like "*.install-failed.json.unreadable-$g2" -and $adv4 -notmatch 're-captured before|matched no captured|re-capture of seat' -and $adv4 -notmatch $banned) $adv4
  Check 'R28-4: backupUnknown keeps the listed backups and says the folders are whole in one of them OR in a backup the unreadable record named' ($adv4 -match 'whole in one of them or in a backup the unreadable record named\.' -and $adv4.Contains((& $bkp $g2))) $adv4
  Set-Content -LiteralPath (Get-InstallFailedPath) -Value '{ not json'
  $advU = Get-RepairAdvice
  Check 'R28-4: an unreadable record says only "The record could not be read; its backups are not known." (no claim about folders being live or whole)' ($advU.StartsWith('The record could not be read; its backups are not known.') -and $advU -notmatch 'whole in one of them|still live') $advU
  & $reset
  [void](Set-InstallSentinel 'failed' 'D' 'C' $g1 (& $bkp $g1) '')
  $advS = Get-RepairAdvice -Status
  Check 'R28-7: the --status advice does not point at --status ("Run --switch C to repair." and no "details: --status")' ($advS -match ' Run --switch C to repair\. If you restored' -and $advS -notmatch 'details: --status') $advS
  & $reset
  # R30-2: a record written before the per-gen names (unreadableKept: true) reads as the old fixed name
  & $reset
  @{ state = 'failed'; seat = 'D'; leaving = 'C'; gen = $g1; backup = ''; backupUnknown = $true; unreadableKept = $true; attempts = @() } | ConvertTo-Json -Compress | Set-Content (Get-InstallFailedPath)
  Check 'R30-2: unreadableKept: true (older record) maps to "<record path>.unreadable", and the facts line prints that name' ((Read-InstallFailed).unreadableKept -eq ((Get-InstallFailedPath) + '.unreadable') -and (Get-RepairAdvice) -match [regex]::Escape("kept as $((Get-InstallFailedPath)).unreadable)")) (Get-RepairAdvice)
  # R29-4: each unreadable record is kept under its own name and never overwritten (also for the same gen twice)
  & $reset
  Set-Content -LiteralPath (Get-InstallFailedPath) -Value 'garbage one'
  [void](Set-InstallSentinel 'failed' 'D' 'C' $g1 (& $bkp $g1) '')
  $k1 = (Read-InstallFailed).unreadableKept
  Set-Content -LiteralPath (Get-InstallFailedPath) -Value 'garbage two'
  [void](Set-InstallSentinel 'failed' 'D' 'C' $g2 (& $bkp $g2) '')
  $k2 = (Read-InstallFailed).unreadableKept
  Set-Content -LiteralPath (Get-InstallFailedPath) -Value 'garbage three'
  [void](Set-InstallSentinel 'failed' 'D' 'C' $g2 (& $bkp $g2) '')
  $k3 = (Read-InstallFailed).unreadableKept
  Check 'R29-4: three successive unreadable records are kept as three different files (.unreadable-<gen>, a counter when the name exists), each with its own text, and the record names that exact file' ($k1 -and $k2 -and $k3 -and @($k1, $k2, $k3 | Select-Object -Unique).Count -eq 3 -and (Get-Content -LiteralPath $k1 -Raw).Trim() -eq 'garbage one' -and (Get-Content -LiteralPath $k2 -Raw).Trim() -eq 'garbage two' -and (Get-Content -LiteralPath $k3 -Raw).Trim() -eq 'garbage three' -and $k1 -like "*.unreadable-$g1" -and $k2 -like "*.unreadable-$g2") "$k1 | $k2 | $k3"
  & $reset
  # the last line: a short constant sentence and the seat name, within 167 characters (200 with the 33-character prefix) for a 16-character name; the details are in --status
  & $reset
  [void](Set-InstallSentinel 'failed' $long16 $long16 $g1 (& $bkp $g1) '')
  $note = Get-RepairNote 'x'
  Check 'R27-3: Get-RepairNote is "Run --switch <seat> to repair; details: --status." with the seat name, and with a 16-character name the whole last line is at most 200 characters' ($note -eq "Run --switch $long16 to repair; details: --status." -and ('Switch failed, app NOT reopened. ' + $note).Length -le 200) $note
  & $reset
  Check 'R27-3: Get-RepairNote with no seat on record: "Run a seat switch to repair; details: --status."' ((Get-RepairNote 'x') -eq 'Run a seat switch to repair; details: --status.')
  # Get-BackupLine: this switch's backup plus the backups of the record it cleared (from $script:SentinelPrev, the text before the write-ahead), neutral wording
  $script:SentinelPrev = $null
  Check 'R27-3: Get-BackupLine with no earlier record is the plain line' ((Get-BackupLine 'X:\bk\now') -eq 'Backup of what was live in this switch: X:\bk\now')
  $script:SentinelPrev = (@{ state = 'failed'; seat = 'D'; leaving = 'C'; gen = 'g1'; backup = 'X:\bk\one'; attempts = @(@{ gen = 'g1'; seat = 'D'; backup = 'X:\bk\one' }, @{ gen = 'g2'; seat = 'E'; backup = 'X:\bk\two' }) } | ConvertTo-Json -Depth 5 -Compress)
  $bl = Get-BackupLine 'X:\bk\now'
  Check 'R27-3: Get-BackupLine names this switch''s backup and the backups of the cleared record: "(the failed install this switch repaired recorded these backups: <backups>)", neutral wording only' ($bl -eq 'Backup of what was live in this switch: X:\bk\now (the failed install this switch repaired recorded these backups: X:\bk\one, X:\bk\two)' -and $bl -notmatch $banned -and $bl -notmatch 'Previous login|moved folders into') $bl
  Check 'R27-3: a recorded backup that is this switch''s own folder is not listed as another' ((Get-BackupLine 'X:\bk\one') -eq 'Backup of what was live in this switch: X:\bk\one (the failed install this switch repaired recorded these backups: X:\bk\two)') (Get-BackupLine 'X:\bk\one')
  $script:SentinelPrev = $false
  Check 'R27-3: an unreadable earlier record ($SentinelPrev is a bool) lists nothing' ((Get-BackupLine 'X:\bk\now') -eq 'Backup of what was live in this switch: X:\bk\now')
  $script:SentinelPrev = $null
  & $reset
  # R29-7: Remove-SidebarDirs removes only the folders Install-SidebarPair created in this switch; a folder at a final path that is not in the list stays
  $savedApp = $AppDir; $AppDir = Join-Path $rsRoot 'app'
  New-Item -ItemType Directory -Path "$AppDir\Local Storage", "$AppDir\IndexedDB.new", "$AppDir\IndexedDB" -Force | Out-Null
  'foreign' | Set-Content "$AppDir\Local Storage\f.txt"; 'ours' | Set-Content "$AppDir\IndexedDB.new\o.txt"
  $script:SidebarCreated = New-Object System.Collections.Generic.List[string]; $script:SidebarCreated.Add("$AppDir\IndexedDB.new"); $script:SidebarCreated.Add("$AppDir\IndexedDB")
  Remove-SidebarDirs
  Check 'R29-7: Remove-SidebarDirs removes the folders this switch created (a .new copy, a placed final) and leaves a final folder it did not create' (-not (Test-Path "$AppDir\IndexedDB.new") -and -not (Test-Path "$AppDir\IndexedDB") -and (Test-Path "$AppDir\Local Storage\f.txt"))
  Check 'R30-3: Remove-SidebarDirs drops each removed path from the list, so a folder something else recreates there later is never deleted' ($script:SidebarCreated.Count -eq 0)
  New-Item -ItemType Directory -Path "$AppDir\IndexedDB" -Force | Out-Null; 'later' | Set-Content "$AppDir\IndexedDB\l.txt"
  Remove-SidebarDirs
  Check 'R30-3: ...and a second Remove-SidebarDirs leaves it' (Test-Path "$AppDir\IndexedDB\l.txt")
  # R31-1: Remove-StagedSidebarCopies removes only the two staged folders of a generation directly under $SidebarWork; nothing for an empty or foreign path
  $savedWork = $SidebarWork; $SidebarWork = Join-Path $rsRoot 'work'
  $gdx = Join-Path $SidebarWork 'g1'
  New-Item -ItemType Directory -Path "$gdx\Local Storage", "$gdx\IndexedDB" -Force | Out-Null; 'r' | Set-Content "$gdx\result.json"; 'b' | Set-Content "$gdx\baseline.json"
  $foreign = Join-Path $rsRoot 'foreign'; New-Item -ItemType Directory -Path "$foreign\Local Storage" -Force | Out-Null
  Remove-StagedSidebarCopies $foreign; Remove-StagedSidebarCopies ''; Remove-StagedSidebarCopies $null
  $keptForeign = Test-Path "$foreign\Local Storage"
  Remove-StagedSidebarCopies $gdx
  Check 'R31-1: Remove-StagedSidebarCopies removes the two staged folders and keeps the small files; it leaves a path that is not a generation folder under the work folder, and does nothing for an empty path' ($keptForeign -and -not (Test-Path "$gdx\Local Storage") -and -not (Test-Path "$gdx\IndexedDB") -and (Test-Path "$gdx\result.json") -and (Test-Path "$gdx\baseline.json"))
  $SidebarWork = $savedWork
  $AppDir = $savedApp
  $SeatRoot = $savedSeatRoot; $script:SentinelPrev = $savedPrev; Remove-Item $rsRoot -Recurse -Force -ErrorAction SilentlyContinue
  $script:LostDepartures = @()
  $script:SidebarNote = ''
  # R11-4: the mark is written only when the FINAL note still carries the verify fragment: a note rewritten by the late-error path, or cut by the 200-character fit, did not show the check
  Put-Verify '20261103-100000' "seat B`ngen y`ndifferences=2`nconfig: DIFFERS"
  Remove-Item (Join-Path $SidebarWork '20261103-100000\reported') -ErrorAction SilentlyContinue
  $script:SidebarNote = 'Sidebar: nothing to sync.'; Add-VerifyNote '20261104-100000' 6>$null
  $script:SidebarNote = 'Sidebar: skipped (an earlier install failed; no baseline for this visit)'          # rewritten after Add-VerifyNote, as the late-error path does
  $null = Format-LastLine 'Now reopen the Claude desktop app.'
  $m1 = Test-Path (Join-Path $SidebarWork '20261103-100000\reported')
  $script:SidebarNote = 'Sidebar: nothing to sync.'; Add-VerifyNote '20261104-100000' 6>$null
  $null = Format-LastLine ('x' * 190)                                                              # the note no longer fits: it is dropped, so it was not shown
  $m2 = Test-Path (Join-Path $SidebarWork '20261103-100000\reported')
  $script:SidebarNote = 'Sidebar: nothing to sync.'; Add-VerifyNote '20261104-100000' 6>$null
  $null = Format-LastLine 'Now reopen the Claude desktop app.'
  Check 'Format-LastLine: a rewritten or dropped note is NOT marked as reported; the unchanged note is' (-not $m1 -and -not $m2 -and (Test-Path (Join-Path $SidebarWork '20261103-100000\reported'))) "m1=$m1 m2=$m2"
  $script:SidebarNote = ''
  # a verify.txt with no `differences=` line (half written) is still pending: nothing is said and nothing is marked
  Put-Verify '20261103-100000' "seat B`ngen y"
  Remove-Item (Join-Path $SidebarWork '20261103-100000\reported') -ErrorAction SilentlyContinue
  $script:SidebarNote = 'Sidebar: nothing to sync.'; Add-VerifyNote '20261104-100000' 6>$null
  Check 'Get-LastVerifyNote: a partial verify.txt (no differences= line) is pending: no note, no reported mark, no fall-through to an older generation' ($script:SidebarNote -eq 'Sidebar: nothing to sync.' -and -not (Test-Path (Join-Path $SidebarWork '20261103-100000\reported'))) $script:SidebarNote
  $script:SidebarNote = ''
  # generations are ordered by CREATION time, not by name (the names come from the local clock: at the DST fall-back a later switch has an EARLIER name)
  $SidebarWork = Join-Path $root 'order-work'
  Put-Verify '20261105-010000' "seat B`ngen y`ndifferences=5`nconfig: DIFFERS"        # the later name, created FIRST
  Put-Verify '20261105-003000' "seat B`ngen y`ndifferences=2`nconfig: DIFFERS"        # the earlier name (clock set back), created LAST: it is the newest check
  (Get-Item (Join-Path $SidebarWork '20261105-010000')).CreationTimeUtc = [DateTime]::new(2026, 11, 5, 5, 0, 0, [DateTimeKind]::Utc)
  (Get-Item (Join-Path $SidebarWork '20261105-003000')).CreationTimeUtc = [DateTime]::new(2026, 11, 5, 5, 30, 0, [DateTimeKind]::Utc)
  Check 'Get-LastVerifyNote: the newest check is the one created last, even when its NAME sorts earlier (DST fall-back)' ((& $nv '20261106-000000') -eq ' last check: 2 differences') "got '$(& $nv '20261106-000000')'"
  $keepSaved = $SidebarKeep; $SidebarKeep = 1
  Remove-OldGens $SidebarWork 6>$null
  $SidebarKeep = $keepSaved
  Check 'Remove-OldGens keeps the generation created last (not the one whose name sorts last) and removes the older one' ((Test-Path (Join-Path $SidebarWork '20261105-003000')) -and -not (Test-Path (Join-Path $SidebarWork '20261105-010000')))
  $SeatRoot = $savedSeatRoot; $SidebarWork = $SidebarWorkSaved
  # a name that reaches a folder not listed by it (an 8.3 short name of another seat) is an alias; a missing one is not
  function Test-Path { $true }     # stands in for Windows resolving the short name
  Check 'Test-SeatAlias: a short name that reaches another folder' (Test-SeatAlias 'WORKSE~1')
  Remove-Item function:Test-Path     # only this stand-in: the cmdlet is back
  Check 'Test-SeatAlias: a name that reaches nothing is no alias' (-not (Test-SeatAlias 'NOPE~1'))
  # no app window to ask (a crash reporter still exiting, or the app quit meanwhile) is not a refusal: it waits, and goes on once nothing is left
  function Send-AppEndSession([int[]]$Ids) { -1 }
  $script:CloseWaitSec = 30; $script:looks = 0
  function Get-AppProcs { $script:looks++; if ($script:looks -le 3) { New-FakeProc 103 } }     # still there for the first two polls of the wait
  $t0 = Get-Date
  Check 'no app window: Close-AppGracefully waits, then goes on once nothing is left' ((Close-AppGracefully) -eq $true -and ((Get-Date) - $t0).TotalSeconds -ge 0.9)
  $script:CloseWaitSec = 1
  function Get-AppProcs { New-FakeProc 104 }
  Check 'no app window, still running: aborts after the wait, saying no window was asked' ((Close-AppGracefully) -eq $false -and $script:CloseWhy -match '^had no window to ask' -and ($script:CloseLeft -join ',') -eq '104') "why=$script:CloseWhy left=$($script:CloseLeft -join ',')"; Keep-AbortLine
  # a helper that failed and returned nothing aborts at once, never waits, and says the app was not asked
  function Send-AppEndSession([int[]]$Ids) { }
  $script:CloseWaitSec = 30; $t0 = Get-Date
  Check 'helper returned nothing: aborts at once' ((Close-AppGracefully) -eq $false -and ((Get-Date) - $t0).TotalSeconds -lt 10 -and $script:CloseWhy -match '^was not asked to quit: the quit helper failed' -and $script:CloseSteps -notmatch 'wait a minute'); Keep-AbortLine
  $script:CloseWaitSec = 1
  # run from a session inside the app: abort before anything is sent, with its own advice
  function Test-InsideApp { $true }
  function Send-AppEndSession([int[]]$Ids) { $script:closed += $Ids; 1 }     # records a send, so asking first would show
  $script:closed = @()
  Check 'inside the app: aborts before asking it to quit' ((Close-AppGracefully) -eq $false -and $script:closed.Count -eq 0 -and $script:CloseWhy -match '^started this run' -and $script:CloseSteps -match 'outside the Claude app') "closed=$($script:closed -join ',') why=$script:CloseWhy"; Keep-AbortLine
  function Test-InsideApp { $false }
  # an app process in another Windows session: stop before asking anything, naming it
  $script:closed = @()
  function Get-AppProcs { [pscustomobject]@{ Id = 301; SessionId = (Get-Process -Id $PID).SessionId }, [pscustomobject]@{ Id = 302; SessionId = 2147483000 } }
  Check 'app in another Windows session: aborts before asking it to quit, naming that process' ((Close-AppGracefully) -eq $false -and $script:closed.Count -eq 0 -and $script:CloseWhy -match 'another Windows session' -and ($script:CloseLeft -join ',') -eq '302') "closed=$($script:closed -join ',') why=$script:CloseWhy left=$($script:CloseLeft -join ',')"; Keep-AbortLine
  function Get-AppProcs { $script:procs }
  # the real parent walk, on the real process table: this test's own parent is "the app", an unused PID is not
  $mine = (Get-Process -Id $PID).Parent
  # (a launcher with no readable parent or grandparent, e.g. one that has exited, cannot show these: SKIP, not FAIL)
  if ($mine) { Check 'Test-InsideApp: a parent of this run counts' (& $realInside @($mine.Id)) "parent=$($mine.Id)" } else { Write-Host '  SKIP  Test-InsideApp parent check: this run has no readable parent' -ForegroundColor DarkYellow }
  if ($mine.Parent) { Check 'Test-InsideApp: a grandparent counts too' (& $realInside @($mine.Parent.Id)) "grandparent=$($mine.Parent.Id)" } else { Write-Host '  SKIP  Test-InsideApp grandparent check: this run has no readable grandparent' -ForegroundColor DarkYellow }
  Check 'Test-InsideApp: a process that is not a parent does not' (-not (& $realInside @(2147483000)))
  # a process this run cannot open: .Parent is $null and its handle throws; the walk must say it could not check, not answer silently
  if (-not ('RotatorTestShutProc' -as [type])) {
    Add-Type -TypeDefinition 'public class RotatorTestShutProc { public int Id { get { return 4242; } } public string ProcessName { get { return "shut"; } } public object Parent { get { return null; } } public System.IntPtr Handle { get { throw new System.UnauthorizedAccessException("Access is denied"); } } }'
  }
  function Get-Process { param($Id, $ErrorAction) [RotatorTestShutProc]::new() }
  $said = & $realInside @(1) 6>&1
  Remove-Item function:Get-Process
  Check 'Test-InsideApp: an unreadable process in the chain is reported, and is not a match' ((@($said)[-1] -eq $false) -and ("$said" -match 'Could not check past shut 4242')) "said=$said"
  # every abort reason the rotator printed above, with its retry steps, fits in the dashboard's 200 characters (PIDs aside)
  Check 'abort lines: one kept per abort case, and the five reopen lines' ($script:abortLines.Count -eq 15) "kept=$($script:abortLines.Count)"
  foreach ($line in $script:abortLines) { Check "abort line fits in 200 characters: $line" ($line.Length -le 200) "$($line.Length)" }
  # the PID re-check matches the app's exe, never the CLI's claude.exe
  Check 'Test-AppProc: Squirrel app' (Test-AppProc ([pscustomobject]@{ Path = 'C:\Users\u\AppData\Local\AnthropicClaude\app-1.2.3\claude.exe' }))
  Check 'Test-AppProc: MSIX app' (Test-AppProc ([pscustomobject]@{ Path = 'C:\Program Files\WindowsApps\Claude_1.2.3.0_x64__abc\app\Claude.exe' }))
  Check 'Test-AppProc: the CLI is not the app' (-not (Test-AppProc ([pscustomobject]@{ Path = 'C:\Users\u\.local\bin\claude.exe' })))
  Check 'Test-AppProc: no path is not the app' (-not (Test-AppProc ([pscustomobject]@{ Path = $null })))
  # a claude.exe running as administrator has no .Path here: its exe is read another way (this test's own PID stands in), so a CLI session in an admin
  # terminal does not block a switch. One that still cannot be read (no such PID) stops the run.
  function Get-Process { [pscustomobject]@{ Id = $script:adminPid; Path = $null; HasExited = $false } }
  $script:adminPid = $PID; $got = try { "ok:$(@(& $realProcs).Count)" } catch { "$_" }
  Check 'Get-AppProcs: a process with a hidden .Path that is not the app does not block' ($got -eq 'ok:0') "got=$got"
  $script:adminPid = 2147483000; $got = try { "ok:$(@(& $realProcs).Count)" } catch { "$_" }
  Check 'Get-AppProcs: a process that cannot be read at all still blocks' ($got -match 'Cannot verify Claude process 2147483000') "got=$got"
  Remove-Item function:Get-Process
  $script:procs = @((New-FakeProc 101), (New-FakeProc 102))
  function Get-AppProcs { $script:procs }
  function Send-AppEndSession([int[]]$Ids) { $script:closed += $Ids; 1 }
  $script:CloseWaitSec = 1

  # the real window messages, against a hidden test window that answers the quit query with 1 or 0, or (2) only after 8 s; (4) is one
  # process with two windows that both refuse and record every quit message they get. (A window busy just after agreeing is not tested:
  # its thread's own hidden windows are asked too, in an order Windows picks, and would time out while it is busy.)
  if ($IsWindows) {   # (the body below is not re-indented: it holds here-strings)
  $qf = Join-Path $root 'qform.ps1'
  @'
param([int]$Answer, [string]$Log)
$ErrorActionPreference = 'Stop'     # a setup error ends this window before it can say it is ready
Add-Type -AssemblyName System.Windows.Forms
$refs = [System.Windows.Forms.Form], [System.Windows.Forms.Message], [System.ComponentModel.Component], [System.Drawing.Size], [object], [System.IO.File], [System.ComponentModel.IComponent] | ForEach-Object { $_.Assembly.Location } | Select-Object -Unique
Add-Type -ReferencedAssemblies ($refs + 'System.Threading.Thread.dll') @"
using System.Windows.Forms;
public class QForm : Form {
  public int Answer; public string Log; public string Mark;
  protected override void WndProc(ref Message m) {
    if (Mark != null && (m.Msg == 0x11 || m.Msg == 0x16)) System.IO.File.AppendAllText(Mark, m.Msg.ToString("x") + " ");
    if (m.Msg == 0x11) { if (Answer == 2) { System.Threading.Thread.Sleep(8000); m.Result = (System.IntPtr)1; } else m.Result = (System.IntPtr)Answer; return; }
    if (m.Msg == 0x16) { System.IO.File.WriteAllText(Log, m.WParam.ToString()); if (Mark == null) Application.ExitThread(); return; }   // (4) keeps running: the driver stops it
    base.WndProc(ref m);
  }
}
"@
if ($Answer -eq 5) { $f = [QForm]::new(); $f.Answer = 1; $f.Log = $Log; $f.Mark = "$Log.m1"; $null = $f.Handle }     # says yes and stays open (the driver stops it)
elseif ($Answer -eq 4) { $forms = foreach ($n in 1, 2) { $g = [QForm]::new(); $g.Answer = 0; $g.Log = $Log; $g.Mark = "$Log.m$n"; $null = $g.Handle; $g } }     # both kept alive
else { $f = [QForm]::new(); $f.Answer = $Answer; $f.Log = $Log; $null = $f.Handle }
# ready only once the message loop runs (Idle fires from inside it), so the driver's 5 s query never starts before the window can answer
[System.Windows.Forms.Application]::add_Idle({ if (-not (Test-Path "$Log.ready")) { Set-Content "$Log.ready" 1 } }.GetNewClosure())
[System.Windows.Forms.Application]::Run()
'@ | Set-Content $qf
  # the paths reach the child as data (environment), never inside its source: a temp path can hold a quote
  $child = @'
. $env:RELAUNCH_TEST_SCRIPT
[void](Send-AppEndSession @())
foreach ($a in 1, 0, 2, 4, 5) {
  $log = Join-Path $env:RELAUNCH_TEST_ROOT "qform$a.txt"; $c = $null
  try {
    $c = Start-Process pwsh -ArgumentList '-NoProfile', '-File', "`"$env:RELAUNCH_TEST_QF`"", $a, "`"$log`"" -PassThru -WindowStyle Hidden     # quoted: a temp path can hold spaces
    $t = Get-Date; while (-not (Test-Path "$log.ready") -and -not $c.HasExited -and ((Get-Date) - $t).TotalSeconds -lt 120) { Start-Sleep 1 }
    if (-not (Test-Path "$log.ready")) { "R $a fixture-not-ready exited=$($c.HasExited)"; continue }     # a window that never came up is not a message failure
    if ($a -eq 1) { "R recheck $(Send-AppEndSession @($c.Id))" }     # the PID re-check: a pwsh test window is not the app, so nothing is sent
    if ($a -eq 0) { "R count $([RotatorEndSession]::Windows([int[]]@($c.Id)) -ge 1)" }     # the window count sees the test window
    # (1) goes through Send-AppEndSession, with the fixture standing in for the app, so the pin and exe check are on the path that consents
    if ($a -eq 5) {     # told once: a second Send asks it nothing (-1); after Reset (a new close attempt) it is asked again
      "R again $([RotatorEndSession]::Send(@($c.Id))) $([RotatorEndSession]::Send(@($c.Id)))"; [RotatorEndSession]::Reset(); "R reset $([RotatorEndSession]::Send(@($c.Id)))"; continue
    }     # told once: a second Send asks it nothing (-1)
    $sent = if ($a -eq 1) { function Test-AppProc($p) { $p.Id -eq $c.Id }; Send-AppEndSession @($c.Id) } else { [RotatorEndSession]::Send(@($c.Id)) }
    if ($a -eq 4) {     # (4) does not exit on the cancel: wait until the asked window records it (an Idle window can be slow), then a grace second for any other
      $t = Get-Date; while (-not (Get-ChildItem "$log.m*" | Where-Object { (Get-Content $_.FullName -Raw) -match '16' }) -and ((Get-Date) - $t).TotalSeconds -lt 30) { Start-Sleep -Milliseconds 250 }
      Start-Sleep 1
    }
    else { $t = Get-Date; while (-not $c.HasExited -and ((Get-Date) - $t).TotalSeconds -lt 30) { Start-Sleep 1 } }
    $wp = if (Test-Path $log) { (Get-Content $log -Raw).Trim() } else { 'none' }
    if ($a -eq 4) { $wp = "$(@(Get-ChildItem "$log.m*").Count) $((Get-ChildItem "$log.m*" | ForEach-Object { (Get-Content $_.FullName -Raw).Trim() }) -join '|')" }
    if ($a -eq 0) { "R asked $([RotatorEndSession]::Asked -contains $c.Id)" }     # the window owner is recorded as asked
    "R $a $sent $wp"
  } finally { if ($c -and -not $c.HasExited) { Stop-Process -Id $c.Id } }     # only the PID this test started, even when interrupted
}
"R nowin $([RotatorEndSession]::Send([int[]]@()))"     # no PID: no window to ask
'@
  $env:RELAUNCH_TEST_SCRIPT = $script_; $env:RELAUNCH_TEST_ROOT = $root; $env:RELAUNCH_TEST_QF = $qf
  try { $out = & pwsh -NoProfile -Command $child 2>&1 | Out-String }
  finally { Remove-Item env:RELAUNCH_TEST_SCRIPT, env:RELAUNCH_TEST_ROOT, env:RELAUNCH_TEST_QF -ErrorAction SilentlyContinue }
  # the test windows run at Idle, like every test process: on a fully busy machine one can miss the 5 s answer and read 'R 1 0 0'; rerun when idle
  Check 'real messages, window answers 1: Send returns 1, WM_ENDSESSION carries 1' ($out -match 'R 1 1 1') $out
  Check 'real messages, window answers 0: Send returns 0, WM_ENDSESSION carries 0' ($out -match 'R 0 0 0') $out
  Check 'real messages, window answers only after the 5 s timeout: a refusal, never consent, and the cancel still arrives' ($out -match 'R 2 0 0') $out
  Check 'real messages: no window at all returns -1 (nothing to ask)' ($out -match 'R nowin -1') $out
  Check 'real messages: the window count sees the test window, and its PID is recorded as asked' ($out -match 'R count True' -and $out -match 'R asked True') $out
  Check 'real messages: a window already told the quit is not asked again' ($out -match 'R again 1 -1' -and $out -match 'R reset 1') $out
  Check 'real messages, two refusing windows: only the first is asked, and only it gets the cancel' ($out -match 'R 4 0 1 11 16') $out
  Check 'real messages: the PID re-check sends nothing to a process that is not the app' ($out -match 'R recheck -1') $out
  } else { Write-Host '  SKIP  real window messages (Windows only)' -ForegroundColor DarkYellow }

  # Copy-SeatSessions: a session the seat left showed reaches the new seat's bucket (sandbox APPDATA); a bad uuid runs nothing
  $ua, $ub = '11111111-1111-1111-1111-111111111111', '22222222-2222-2222-2222-222222222222'
  $ccs = Join-Path $env:APPDATA 'Claude\claude-code-sessions'
  New-Item -ItemType Directory -Path (Join-Path $ccs "$ua\W") -Force | Out-Null
  '{"sessionId":"local_s1","cliSessionId":"c1","title":"open on A"}' | Set-Content (Join-Path $ccs "$ua\W\local_s1.json")
  New-Item -ItemType Directory -Path (Join-Path $root '.claude-app-seats') -Force | Out-Null
  $said = @(Copy-SeatSessions $ua '(unknown)' 6>&1 | ForEach-Object { "$_" }) -join "`n"
  Check 'Copy-SeatSessions: a bad uuid copies nothing and says why' (@(Get-ChildItem $ccs -Directory).Count -eq 1 -and $said -match 'unknown account id for this or the previous seat') $said
  # the app reopened while the switch waited for the history-sync lock: nothing is carried, the lock is released, the skip is said
  $uc = '33333333-3333-3333-3333-333333333333'
  New-Item -ItemType Directory -Path (Join-Path $root '.claude-app-seats') -Force | Out-Null
  function Get-AppProcs { New-FakeProc 140 }
  $said = @(Copy-SeatSessions $ua $uc 6>&1 | ForEach-Object { "$_" }) -join "`n"
  Check 'Copy-SeatSessions: with the app reopened nothing is carried and the skip is said' (-not (Test-Path (Join-Path $ccs $uc)) -and $said -match 'reopened during the switch' -and $said -match 'switch back to the previous seat') $said
  $lk = $null
  try { $lk = [IO.File]::Open((Join-Path $SeatRoot '.sync-history.lock'), 'OpenOrCreate', 'ReadWrite', 'None') } catch {}
  Check 'Copy-SeatSessions: the lock is released after that skip' ($null -ne $lk)
  if ($lk) { $lk.Dispose() }
  # the app check itself throws: the carry is skipped with a line saying why, and the lock is still released
  function Get-AppProcs { throw 'process list unavailable' }
  $said = @(Copy-SeatSessions $ua $uc 6>&1 | ForEach-Object { "$_" }) -join "`n"
  Check 'Copy-SeatSessions: an app check that throws skips the carry with a line saying so' (-not (Test-Path (Join-Path $ccs $uc)) -and $said -match 'carrying the previous seat''s sessions skipped: process list unavailable') $said
  $lk = $null
  try { $lk = [IO.File]::Open((Join-Path $SeatRoot '.sync-history.lock'), 'OpenOrCreate', 'ReadWrite', 'None') } catch {}
  Check 'Copy-SeatSessions: the lock is released after a throwing app check' ($null -ne $lk)
  if ($lk) { $lk.Dispose() }
  function Get-AppProcs { }      # closed again, for the carry below
  $env:LOCALAPPDATA, $env:USERPROFILE = $envSnap['LOCALAPPDATA'], $envSnap['USERPROFILE']     # the py launcher finds Python through them; the folder is passed as --root
  New-Item -ItemType Directory -Path (Join-Path $root '.claude-app-seats') -Force | Out-Null
  try { $null = Copy-SeatSessions $ua $ub } finally { $env:LOCALAPPDATA, $env:USERPROFILE = (Join-Path $root 'Local'), $root }
  $got = @(Get-ChildItem (Join-Path $ccs "$ub\W") -Filter 'local_*.json' -ErrorAction SilentlyContinue)
  Check 'Copy-SeatSessions: the open session is copied to the new seat, under a new id' ($got.Count -eq 1 -and $got[0].Name -ne 'local_s1.json' -and (Get-Content $got[0].FullName -Raw) -match '"cliSessionId":"c1"') "$($got.Name)"

  # the whole --relaunch path with a stuck app, in a child pwsh: ABORTED, exit 1, nothing switched, nothing launched
  $seat = Join-Path $root '.claude-app-seats\B'
  New-Item -ItemType Directory -Path $seat -Force | Out-Null
  '{"lastKnownAccountUuid":"u-b"}' | Set-Content (Join-Path $seat 'config.json')
  $child = @"
. '$script_'
`$script:CloseWaitSec = 1
function Get-AppProcs { [pscustomobject]@{ Id = 7 } }
function Send-AppEndSession { 1 }
function Stop-Process { Write-Host 'KILLED' }
function Start-Process { Write-Host 'LAUNCHED' }
function Invoke-Switch { Write-Host 'SWITCHED' }
Invoke-SwitchRelaunch B
"@
  $out = & pwsh -NoProfile -Command $child 2>&1 | Out-String
  Check 'stuck app: --relaunch aborts with exit 1' ($LASTEXITCODE -eq 1 -and $out -match 'ABORTED') "rc=$LASTEXITCODE out=$out"
  Check 'stuck app: no switch, no kill, no launch' ($out -cnotmatch 'SWITCHED|KILLED|LAUNCHED') $out
  Check 'stuck app: the abort says to quit it from the tray and retry' ($out -match 'system tray' -and $out -match 'tray icon') $out
  $abort = ($out -split "`r?`n" | Where-Object { $_ -match '^ABORTED: ' } | Select-Object -First 1)
  # usage-history.py switch_outcome shows "Failed (exit 1): " + the line's first 200 characters
  # the reason and the retry steps fit even with a 3-digit wait; only the PID list may be cut
  $long = "$abort" -replace 'still ran 1 s', "still ran $realWait s"
  Check 'stuck app: the reason and the retry steps (wait, or quit from the tray) fit in the dashboard''s 200 characters' ($abort -and $long.IndexOf(' PIDs left: ') -le 200 -and $abort -match 'still ran 1 s after it was asked to quit' -and $abort -match 'still closing, wait a minute') $abort
  Check 'stuck app: the PIDs left follow the retry steps on the same line' ($abort -match 'run this again\. PIDs left: 7\.') $abort
  # the app quit but a windowless helper of it (its crash reporter) outlived the wait: nothing switched, the app reopened on its old login
  $out = & pwsh -NoProfile -Command ($child -replace 'function Send-AppEndSession \{ 1 \}', "function Send-AppEndSession { 1 }`nfunction Get-AppWindowCount { 0 }`nfunction Get-AskedAppIds { 5 }`nfunction Test-AppHelpers { `$true }`nfunction Get-AppProcs { `$script:n++; if (`$script:n -le 2) { [pscustomobject]@{ Id = 5 } }; [pscustomobject]@{ Id = 7 } }`nfunction Find-AppLauncher { @{ file = 'claude.exe'; args = @() } }") 2>&1 | Out-String
  Check 'only a helper left: aborts with exit 1, nothing switched, the app reopened on its old login' ($LASTEXITCODE -eq 1 -and $out -cnotmatch 'SWITCHED|KILLED' -and $out -cmatch 'LAUNCHED' -and $out -match 'a helper of it still ran 1 s' -and $out -match 'Reopened it on the old login') "rc=$LASTEXITCODE out=$out"
  # what is left is in the start snapshot and has no window, but is not a helper (an instance stuck before its first window): not reopened
  $out = & pwsh -NoProfile -Command ($child -replace 'function Send-AppEndSession \{ 1 \}', "function Send-AppEndSession { 1 }`nfunction Get-AppWindowCount { 0 }`nfunction Get-AskedAppIds { 5 }`nfunction Test-AppHelpers { `$false }`nfunction Get-AppProcs { `$script:n++; if (`$script:n -le 2) { [pscustomobject]@{ Id = 5 } }; [pscustomobject]@{ Id = 7 } }`nfunction Find-AppLauncher { @{ file = 'claude.exe'; args = @() } }") 2>&1 | Out-String
  Check 'a windowless survivor that is no helper: aborts with exit 1, not reopened' ($LASTEXITCODE -eq 1 -and $out -cnotmatch 'SWITCHED|KILLED|LAUNCHED') "rc=$LASTEXITCODE out=$out"
  # the process whose window was asked is still there, its windows already closed (a main process still exiting): not reopened
  $out = & pwsh -NoProfile -Command ($child -replace 'function Send-AppEndSession \{ 1 \}', "function Send-AppEndSession { 1 }`nfunction Get-AppWindowCount { 0 }`nfunction Get-AskedAppIds { 7 }`nfunction Find-AppLauncher { @{ file = 'claude.exe'; args = @() } }") 2>&1 | Out-String
  Check 'the asked process still exiting with no window: aborts with exit 1, not reopened' ($LASTEXITCODE -eq 1 -and $out -cnotmatch 'SWITCHED|KILLED|LAUNCHED' -and $out -match 'still ran 1 s after it was asked to quit') "rc=$LASTEXITCODE out=$out"
  # the asked process is gone but what is left owns a window (a second instance, not a helper): not reopened
  $out = & pwsh -NoProfile -Command ($child -replace 'function Send-AppEndSession \{ 1 \}', "function Send-AppEndSession { 1 }`nfunction Get-AppWindowCount { 1 }`nfunction Get-AskedAppIds { 5 }`nfunction Test-AppHelpers { `$true }`nfunction Get-AppProcs { `$script:n++; if (`$script:n -le 2) { [pscustomobject]@{ Id = 5 } }; [pscustomobject]@{ Id = 7 } }`nfunction Find-AppLauncher { @{ file = 'claude.exe'; args = @() } }") 2>&1 | Out-String
  Check 'the asked process gone, but what is left owns a window: aborts with exit 1, not reopened' ($LASTEXITCODE -eq 1 -and $out -cnotmatch 'SWITCHED|KILLED|LAUNCHED' -and $out -match 'still ran 1 s after it was asked to quit') "rc=$LASTEXITCODE out=$out"
  # only a helper left, and the app cannot be reopened: the last line says so, not "quit it from the tray"
  $out = & pwsh -NoProfile -Command ($child -replace 'function Send-AppEndSession \{ 1 \}', "function Send-AppEndSession { 1 }`nfunction Get-AppWindowCount { 0 }`nfunction Get-AskedAppIds { 5 }`nfunction Test-AppHelpers { `$true }`nfunction Get-AppProcs { `$script:n++; if (`$script:n -le 2) { [pscustomobject]@{ Id = 5 } }; [pscustomobject]@{ Id = 7 } }`nfunction Find-AppLauncher { `$null }") 2>&1 | Out-String
  $last = ($out.Trim() -split "`r?`n")[-1]
  Check 'only a helper left, reopen fails: exit 1, the last line says to open it from the Start menu' ($LASTEXITCODE -eq 1 -and $out -cnotmatch 'SWITCHED|KILLED|LAUNCHED' -and $last -match 'Could not reopen it; it is on the old login: open it from the Start menu') "rc=$LASTEXITCODE out=$out"
  # the seat gates (Test-SwitchTarget): an unknown seat, and one whose snapshot holds another account, are refused before the app is asked to
  # quit (--relaunch) and before anything is switched (plain switch). Seat B passing the gate shows the stand-in Assert-Closed is reached.
  $poison = Join-Path $root '.claude-app-seats\P'
  New-Item -ItemType Directory -Path $poison -Force | Out-Null
  '{"lastKnownAccountUuid":"u-other"}' | Set-Content (Join-Path $poison 'config.json')
  'u-p' | Set-Content (Join-Path $poison 'owner-uuid.txt')
  'B' | Set-Content (Join-Path $root '.claude-app-seats\.active')     # a file in the seat root, and a dot-folder: neither is a seat
  New-Item -ItemType Directory -Path (Join-Path $root '.claude-app-seats\.swap-backups') -Force | Out-Null
  $gate = @'
. $env:RELAUNCH_TEST_SCRIPT
function Get-AppProcs { [pscustomobject]@{ Id = 7 } }
function Send-AppEndSession { Write-Host 'ASKED'; 0 }     # a refusal, so a gate that wrongly asks fails at once, not after the 150 s wait
function Start-Process { Write-Host 'LAUNCHED' }
function Assert-Closed { Write-Host 'PASSEDGATE'; exit 9 }
& $env:RELAUNCH_TEST_CMD $env:RELAUNCH_TEST_SEAT
'@
  $env:RELAUNCH_TEST_SCRIPT = $script_     # as data, not in the source: a path can hold a quote
  try {
    foreach ($g in @(@('Invoke-SwitchRelaunch', 'NoSuchSeat', 1, "No captured profile 'NoSuchSeat'"),
                     @('Invoke-SwitchRelaunch', 'P', 1, "REFUSED: seat 'P' snapshot holds account uuid u-other"),
                     @('Invoke-Switch', 'NoSuchSeat', 1, "No captured profile 'NoSuchSeat'"),
                     @('Invoke-Switch', 'P', 1, "REFUSED: seat 'P' snapshot holds account uuid u-other"),
                     @('Invoke-SwitchRelaunch', '.active', 1, "'.active' is not a seat name"),
                     @('Invoke-SwitchRelaunch', '.swap-backups', 1, "'.swap-backups' is not a seat name"),
                     @('Invoke-SwitchRelaunch', 'B\Network', 1, "'B\Network' is not a seat name"),
                     @('Invoke-SwitchRelaunch', 'Work[1]', 1, "'Work[1]' is not a seat name"),
                     @('Invoke-SwitchRelaunch', 'Work1', 1, "No captured profile 'Work1'"),
                     @('Invoke-SwitchRelaunch', 'B.', 1, "'B.' is not a seat name"),
                     @('Invoke-SwitchRelaunch', 'B ', 1, "'B ' is not a seat name"),
                     @('Invoke-SwitchRelaunch', 'W``x', 1, '''W``x'' is not a seat name'),
                     @('Invoke-SwitchRelaunch', 'NUL', 1, "'NUL' is not a seat name"),
                     @('Invoke-SwitchRelaunch', 'con.txt', 1, "'con.txt' is not a seat name"),
                     @('Invoke-SwitchRelaunch', 'CONIN$', 1, "'CONIN$' is not a seat name"),
                     @('Invoke-SwitchRelaunch', "COM$([char]0xB9)", 1, "'COM$([char]0xB9)' is not a seat name"),
                     @('Invoke-SwitchRelaunch', 'nul .txt', 1, "'nul .txt' is not a seat name"),
                     @('Invoke-SwitchRelaunch', "$([char]0xAD)P", 1, "No captured profile"),     # a soft hyphen: an ordinal match, so not seat P
                     @('Invoke-Switch', 'B', 9, 'PASSEDGATE'),
                     @('Invoke-Switch', 'b', 9, 'PASSEDGATE'))) {     # a seat name in another case still finds its folder
      $env:RELAUNCH_TEST_CMD = $g[0]; $env:RELAUNCH_TEST_SEAT = $g[1]
      $out = & pwsh -NoProfile -Command $gate 2>&1 | Out-String
      $clean = if ($g[2] -eq 1) { $out -cnotmatch 'ASKED|LAUNCHED|PASSEDGATE' } else { $out -cnotmatch 'ASKED|LAUNCHED' }
      Check "seat gate: $($g[0]) $($g[1]) exits $($g[2]) ($($g[3]))$(if ($g[2] -eq 1) { ', the app never asked to quit and nothing switched' })" ($LASTEXITCODE -eq $g[2] -and $out.Contains($g[3]) -and $clean) "rc=$LASTEXITCODE out=$out"
    }
  } finally { Remove-Item env:RELAUNCH_TEST_SCRIPT, env:RELAUNCH_TEST_CMD, env:RELAUNCH_TEST_SEAT -ErrorAction SilentlyContinue }
  # a seat root whose path holds a [ (a profile folder like Sam[1]) or a backtick: refused before anything, never a switch that copies nothing
  foreach ($bn in @('Sam[1]', 'Sam``1')) {
  $bracket = Join-Path $root $bn
  New-Item -ItemType Directory -Path (Join-Path $bracket '.claude-app-seats\B') -Force | Out-Null
  $env:RELAUNCH_TEST_SCRIPT = $script_; $env:RELAUNCH_TEST_CMD = 'Invoke-SwitchRelaunch'; $env:RELAUNCH_TEST_SEAT = 'B'
  $cmd = ("`$env:USERPROFILE = '{0}'; " -f ($bracket -replace "'", "''")) + $gate
  try { $out = & pwsh -NoProfile -Command $cmd 2>&1 | Out-String; $relRc = $LASTEXITCODE }
  finally { Remove-Item env:RELAUNCH_TEST_SCRIPT, env:RELAUNCH_TEST_CMD, env:RELAUNCH_TEST_SEAT -ErrorAction SilentlyContinue }
  $capOut = & pwsh -NoProfile -Command (("`$env:USERPROFILE = '{0}'; " -f ($bracket -replace "'", "''")) + ("& '{0}' --capture B" -f ($script_ -replace "'", "''"))) 2>&1 | Out-String
  $capRc = $LASTEXITCODE
  Check "seat root $bn`: --capture refuses before writing" ($capRc -eq 1 -and $capOut -match 'cannot copy to or from' -and -not (Test-Path -LiteralPath (Join-Path $bracket '.claude-app-seats\B\config.json'))) "rc=$capRc out=$capOut"
  Check "seat root $bn`: refused before the app is asked to quit" ($relRc -eq 1 -and $out -match 'cannot copy to or from' -and $out -cnotmatch 'ASKED|LAUNCHED|PASSEDGATE') "rc=$relRc out=$out"
  }
  # a redirected APPDATA holding a [ under a clean profile: the live app folder is copied the same way, so it is refused too
  $env:RELAUNCH_TEST_SCRIPT = $script_; $env:RELAUNCH_TEST_CMD = 'Invoke-SwitchRelaunch'; $env:RELAUNCH_TEST_SEAT = 'B'
  try { $out = & pwsh -NoProfile -Command (("`$env:APPDATA = '{0}'; " -f ((Join-Path $root 'Roam[1]') -replace "'", "''")) + $gate) 2>&1 | Out-String; $relRc = $LASTEXITCODE }
  finally { Remove-Item env:RELAUNCH_TEST_SCRIPT, env:RELAUNCH_TEST_CMD, env:RELAUNCH_TEST_SEAT -ErrorAction SilentlyContinue }
  Check 'APPDATA with [ ] in its path: refused before the app is asked to quit' ($relRc -eq 1 -and $out -match 'Roam\[1\]' -and $out -match 'cannot copy to or from' -and $out -cnotmatch 'ASKED|LAUNCHED|PASSEDGATE') "rc=$relRc out=$out"
  # --capture refuses a name that is not a seat name before writing anything (a capture into .swap-backups could never be switched to)
  $out = & pwsh -NoProfile -File $script_ --capture .swap-backups 2>&1 | Out-String
  Check '--capture .swap-backups: refused, nothing written' ($LASTEXITCODE -eq 1 -and $out -match "'\.swap-backups' is not a seat name" -and -not (Test-Path (Join-Path $root '.claude-app-seats\.swap-backups\config.json'))) "rc=$LASTEXITCODE out=$out"

  # an app that closes: returns $true
  $script:closed = @()
  $script:procs = @((New-FakeProc 201))
  function Get-AppProcs { $p = $script:procs; $script:procs = @(); $p }     # gone after the first look
  Check 'closing app: returns $true' ((Close-AppGracefully) -eq $true)
  $script:closed = @()
  Check 'not running: returns $true, nothing closed' ((Close-AppGracefully) -eq $true -and $script:closed.Count -eq 0)

  # success and failure relaunch, in a child pwsh with Invoke-Switch replaced
  foreach ($case in @(@{ name = 'switch ok'; body = "`$script:SwitchDone = `$true"; want = 'Relaunched the Claude app on seat B'; rc = 0 },
                      @{ name = 'switch refused'; body = 'exit 1'; want = 'Switch failed; relaunched the Claude app on its old login'; rc = 1 })) {
    $child = @"
. '$script_'
`$script:n = 0; `$script:StartWaitSec = 2
function Get-AppProcs { `$script:n++; if (`$script:n -eq 1 -or `$script:launched) { [pscustomobject]@{ Id = 7 } } }
function Send-AppEndSession { 1 }
function Start-Process { param(`$FilePath, `$WorkingDirectory) `$script:launched = `$true; Write-Host "LAUNCHED `$FilePath" }
function Find-AppLauncher { @{ file = 'fake-claude.exe'; args = @() } }
function Invoke-Switch { $($case.body) }
Invoke-SwitchRelaunch B
"@
    $out = & pwsh -NoProfile -Command $child 2>&1 | Out-String
    Check "$($case.name): exit $($case.rc), relaunched" ($LASTEXITCODE -eq $case.rc -and $out -match 'LAUNCHED fake-claude.exe' -and $out -match [regex]::Escape($case.want)) "rc=$LASTEXITCODE out=$out"
  }

  # switch ok but the app cannot be reopened (no launcher found): exit 3 and a line that says the switch stood, not a plain success
  $child = @"
. '$script_'
`$script:n = 0; `$script:StartWaitSec = 2
function Get-AppProcs { `$script:n++; if (`$script:n -eq 1 -or `$script:launched) { [pscustomobject]@{ Id = 7 } } }
function Send-AppEndSession { 1 }
function Start-Process { param(`$FilePath, `$WorkingDirectory) `$script:launched = `$true; Write-Host "LAUNCHED `$FilePath" }
function Find-AppLauncher { `$null }
function Invoke-Switch { `$script:SwitchDone = `$true }
Invoke-SwitchRelaunch B
"@
  $out = & pwsh -NoProfile -Command $child 2>&1 | Out-String
  Check 'switch ok, relaunch failed: exit 3, says the switch stood' ($LASTEXITCODE -eq 3 -and $out -match 'Switched to seat B, but the Claude app could not be reopened' -and $out -notmatch 'LAUNCHED') "rc=$LASTEXITCODE out=$out"

  # switch refused AND the app cannot be reopened: the refusal's exit code, and a last line that still says the switch failed
  $child = @"
. '$script_'
`$script:n = 0; `$script:StartWaitSec = 2
function Get-AppProcs { `$script:n++; if (`$script:n -eq 1 -or `$script:launched) { [pscustomobject]@{ Id = 7 } } }
function Send-AppEndSession { 1 }
function Find-AppLauncher { `$null }
function Invoke-Switch { Write-Host 'REFUSED: seat B'; exit 1 }
Invoke-SwitchRelaunch B
"@
  $out = & pwsh -NoProfile -Command $child 2>&1 | Out-String
  $last = @($out -split "`r?`n" | Where-Object { $_ -and $_ -notmatch '^\s' })[-1]
  Check 'switch refused, reopen failed: exit 1, last line says the switch failed' ($LASTEXITCODE -eq 1 -and $last -match '^Switch failed') "rc=$LASTEXITCODE last=$last"

  # launcher: Squirrel stub first, then Update.exe --processStart, else none
  $sq = Join-Path $env:LOCALAPPDATA 'AnthropicClaude'
  New-Item -ItemType Directory -Path $sq -Force | Out-Null
  function Get-AppxPackage { $null }
  Check 'no install: no launcher' ($null -eq (Find-AppLauncher))
  'x' | Set-Content (Join-Path $sq 'Update.exe')
  $l = Find-AppLauncher
  Check 'Update.exe --processStart claude.exe' ($l.file -eq (Join-Path $sq 'Update.exe') -and ($l.args -join ' ') -eq '--processStart claude.exe')
  'x' | Set-Content (Join-Path $sq 'claude.exe')
  $l = Find-AppLauncher
  Check 'Squirrel stub preferred' ($l.file -eq (Join-Path $sq 'claude.exe') -and $l.args.Count -eq 0)
  $script:started = @()
  Check 'Start-ClaudeApp launches the stub' ((Start-ClaudeApp) -and $script:started.Count -eq 1 -and $script:started[0][0] -eq (Join-Path $sq 'claude.exe'))

  # the app must not be started at this shell's Idle class: Normal while Start-Process runs, the old class restored after (even when it throws)
  function Start-Process { param($FilePath, $ArgumentList, $WorkingDirectory) $script:classAtStart = "$((Get-Process -Id $PID).PriorityClass)"; $script:appWd = $WorkingDirectory }
  Check 'test shell is Idle' ("$((Get-Process -Id $PID).PriorityClass)" -eq 'Idle')
  $script:classAtStart = $null
  Check 'Start-ClaudeApp from an Idle shell: Start-Process runs at Normal' ((Start-ClaudeApp) -and $script:classAtStart -eq 'Normal') "class=$($script:classAtStart)"
  $ndApp = if ($env:SystemRoot) { $env:SystemRoot } else { $env:TEMP }
  Check 'Start-ClaudeApp starts the app in the launcher''s own folder (not the neutral folder)' ($script:appWd -eq $sq) "wd=$($script:appWd) sq=$sq"
  $savedFAL = ${function:Find-AppLauncher}
  function Find-AppLauncher { @{ file = (Join-Path (Join-Path $root 'no-such-launcher-dir') 'claude.exe'); args = @() } }
  $script:appWd = 'unset'; [void](Start-ClaudeApp)
  Set-Item -Path Function:\Find-AppLauncher -Value $savedFAL
  Check 'Start-ClaudeApp falls back to the neutral folder (SystemRoot, else TEMP) when the launcher''s folder is missing' ($script:appWd -eq $ndApp) "wd=$($script:appWd) nd=$ndApp"
  Check 'Start-ClaudeApp restores Idle afterwards' ("$((Get-Process -Id $PID).PriorityClass)" -eq 'Idle')
  function Start-Process { param($FilePath, $ArgumentList, $WorkingDirectory) throw 'no such launcher' }
  Check 'a failed launch returns $false and still restores Idle' ((-not (Start-ClaudeApp 6>$null)) -and "$((Get-Process -Id $PID).PriorityClass)" -eq 'Idle')
  # the app must not inherit a Claude session's environment: each session name gets what a Start-menu launch would
  # (user scope, else machine scope, else nothing) while Start-Process runs, and this process's values come back after
  # (even when it throws). The scope reads are mocked: UV = user scope, MV = machine scope.
  $script:UV = @{ CLAUDE_CODE_GIT_BASH_PATH = 'user-gb'; CLAUDE_CODE_OAUTH_TOKEN = 'user-tok'; CLAUDE_CODE_ENTRYPOINT = 'cli'
                  CLAUDE_CODE_ONLY_AT_USER = 'user-only' }
  $script:MV = @{ CLAUDE_CODE_GIT_BASH_PATH = 'machine-gb'; CLAUDE_CODE_USE_BEDROCK = 'machine-1' }
  function Get-ScopeEnv([string]$name) { if ($script:UV[$name]) { $script:UV[$name] } elseif ($script:MV[$name]) { $script:MV[$name] } else { $null } }
  function Get-ScopeEnvNames { @($script:UV.Keys) + @($script:MV.Keys) }
  $gone = [ordered]@{ CLAUDECODE = '1'; AI_AGENT = 'x'; CLAUDE_PID = '9'; CLAUDE_EFFORT = 'high'; TRACEPARENT = 't'; TRACESTATE = 'ts'
    CLAUDE_PLUGIN_DATA = 'p'; CLAUDE_CONFIG_DIR = 'd'; PR_REVIEW_CHILD = '1'; ORCHESTRATOR_SESSION = '1'; SHELL = '/usr/bin/bash'
    GIT_EDITOR = 'true'; TMPDIR = 'tmp'; TMPPREFIX = 'tp'
    MERGE_PR_SESSION = '1'; MERGE_PR_LOCK = 'l'; CODEX_COMPANION_SESSION = 'c'; ANTHROPIC_BASE_URL = 'http://127.0.0.1:18484' }
  foreach ($n in 'ENTRYPOINT', 'SESSION_ID', 'CHILD_SESSION', 'SSE_PORT', 'EXECPATH', 'USE_POWERSHELL_TOOL', 'DISABLE_AUTO_MEMORY',
                 'SESSION_ATTENDED', 'LAUNCHED_BY_SESSION_IDS', 'CHILD_NOTES_DIR', 'MESSAGING_SOCKET', 'MESSAGING_TOKEN',
                 'STARTER_MAY_HOLD_CONNECTOR_FILE', 'BRIDGE_SESSION_ID', 'BRIDGE_CHILD_HELD_TO_AUTO', 'HOST_WORKTREE',
                 'HOST_WORKTREE_FENCE') { $gone["CLAUDE_CODE_$n"] = "v-$n" }
  # session value -> the value the launch must see
  $swapped = [ordered]@{ CLAUDE_CODE_GIT_BASH_PATH = @('session-gb', 'user-gb'); CLAUDE_CODE_OAUTH_TOKEN = @('session-tok', 'user-tok')
                         CLAUDE_CODE_USE_BEDROCK = @('session-0', 'machine-1') }
  $added = [ordered]@{ CLAUDE_CODE_ONLY_AT_USER = 'user-only' }      # not set in this process: set for the launch, removed after
  $kept = [ordered]@{ KEEP_ME = 'k'; ANTHROPIC_DEFAULT_HAIKU_MODEL = 'h' }
  $all = @($gone.Keys) + @($swapped.Keys) + @($added.Keys) + @($kept.Keys)
  function Set-All { foreach ($k in $gone.Keys) { Set-Item "Env:\$k" $gone[$k] }; foreach ($k in $swapped.Keys) { Set-Item "Env:\$k" $swapped[$k][0] }
                     foreach ($k in $kept.Keys) { Set-Item "Env:\$k" $kept[$k] }; foreach ($k in $added.Keys) { Remove-Item "Env:\$k" -ErrorAction SilentlyContinue } }
  function Get-Wrong {   # names whose current value is not this process's own
    @($all | Where-Object { $want = if ($gone.Contains($_)) { $gone[$_] } elseif ($swapped.Contains($_)) { $swapped[$_][0] }
                                    elseif ($kept.Contains($_)) { $kept[$_] } else { $null }
                            [Environment]::GetEnvironmentVariable($_) -ne $want }) }
  Set-All
  function Start-Process { param($FilePath, $ArgumentList, $WorkingDirectory)
    $script:envAtStart = @{}; foreach ($k in $all) { $script:envAtStart[$k] = [Environment]::GetEnvironmentVariable($k) } }
  $script:envAtStart = $null
  $ok = Start-ClaudeApp
  $leaked = @($gone.Keys | Where-Object { $null -ne $script:envAtStart[$_] })
  $notScope = @($swapped.Keys | Where-Object { $script:envAtStart[$_] -ne $swapped[$_][1] })
  $notAdded = @($added.Keys | Where-Object { $script:envAtStart[$_] -ne $added[$_] })
  $lost = @($kept.Keys | Where-Object { $script:envAtStart[$_] -ne $kept[$_] })
  Check 'Start-ClaudeApp: no session-only variables while Start-Process runs (the entrypoint even with a user-scope value)' ($ok -and -not $leaked.Count) "leaked=$($leaked -join ',')"
  Check 'Start-ClaudeApp: a session name launches with its user-scope, else machine-scope, value' (-not $notScope.Count) "wrong=$($notScope -join ',')"
  Check 'Start-ClaudeApp: a user-scope name this process lacks is set for the launch' (-not $notAdded.Count) "wrong=$($notAdded -join ',')"
  Check 'Start-ClaudeApp: other settings pass through' (-not $lost.Count) "lost=$($lost -join ',')"
  $wrong = Get-Wrong
  Check 'Start-ClaudeApp restores this process''s values afterwards' (-not $wrong.Count) "wrong=$($wrong -join ',')"
  $env:ANTHROPIC_BASE_URL = 'https://gateway.example'
  Start-ClaudeApp | Out-Null
  Check 'an ANTHROPIC_BASE_URL that is not the rotate proxy passes through' ($script:envAtStart['ANTHROPIC_BASE_URL'] -eq 'https://gateway.example')
  $proxyYes = @('http://127.0.0.1:18484', 'http://localhost:18484/v1', 'http://[::1]:18484/', 'HTTP://LOCALHOST:18484',
                'http://u:p@127.0.0.1:18484/x', 'http://a@b@127.0.0.1:18484', '//127.0.0.1:18484', 'http://127.0.0.1:18484?x', ' http://127.0.0.1:18484 ', "http://127.0.0.1:18484/`nfoo", "http://127.0.0.1`t:18484")
  $proxyNo = @('https://gateway.example', 'http://127.0.0.1:8080', 'http://127.0.0.1', 'http://127.0.0.1:18484.evil.example', 'not a url', '',
               '127.0.0.1:18484', 'http://127.1:18484', 'http://2130706433:18484', 'http://[0:0:0:0:0:0:0:1]:18484', 'http://127.0.0.1:18484@evil.example/', "`u{212A}ttp://localhost:18484")
  $bad = @($proxyYes | Where-Object { -not (Test-RotateProxyUrl $_) }) + @($proxyNo | Where-Object { Test-RotateProxyUrl $_ })
  Check 'Test-RotateProxyUrl follows via_proxy()''s URL rule: loopback host at the proxy port, any path' (-not $bad.Count) "wrong=$($bad -join ', ')"
  $env:CLAUDE_ROTATE_PROXY_PORT = '19000'
  Check 'Test-RotateProxyUrl honours CLAUDE_ROTATE_PROXY_PORT, and still knows the 18484 URL the rotator writes' ((Test-RotateProxyUrl 'http://127.0.0.1:19000') -and (Test-RotateProxyUrl 'http://127.0.0.1:18484') -and -not (Test-RotateProxyUrl 'http://127.0.0.1:19001'))
  Remove-Item Env:\CLAUDE_ROTATE_PROXY_PORT
  $script:UV['CLAUDE_ROTATE_PROXY_PORT'] = '19500'
  Check 'Test-RotateProxyUrl also honours a CLAUDE_ROTATE_PROXY_PORT persisted at user scope' (Test-RotateProxyUrl 'http://127.0.0.1:19500')
  $script:UV.Remove('CLAUDE_ROTATE_PROXY_PORT')
  Remove-Item Env:\ANTHROPIC_BASE_URL; $script:UV['ANTHROPIC_BASE_URL'] = 'http://127.0.0.1:18484'
  Start-ClaudeApp | Out-Null
  Check 'a proxy ANTHROPIC_BASE_URL set only at user scope is given to the app' ($script:envAtStart['ANTHROPIC_BASE_URL'] -eq 'http://127.0.0.1:18484')
  Check '... and removed again after' ($null -eq $env:ANTHROPIC_BASE_URL)
  $env:ANTHROPIC_BASE_URL = 'https://gateway.example'
  Start-ClaudeApp | Out-Null
  Check 'a process gateway URL gives way to a user-scope proxy URL, as on a Start-menu launch' ($script:envAtStart['ANTHROPIC_BASE_URL'] -eq 'http://127.0.0.1:18484')
  Check '... and the gateway URL comes back after' ($env:ANTHROPIC_BASE_URL -eq 'https://gateway.example')
  $script:UV.Remove('ANTHROPIC_BASE_URL')
  Set-All
  function Start-Process { param($FilePath, $ArgumentList, $WorkingDirectory) throw 'no such launcher' }
  $failed = -not (Start-ClaudeApp 6>$null); $wrong = Get-Wrong
  Check 'a failed launch still restores this process''s values' ($failed -and -not $wrong.Count) "wrong=$($wrong -join ',')"
  Remove-Item Function:\Get-ScopeEnv, Function:\Get-ScopeEnvNames; . $script_   # back to the real ones
  Check 'the real Get-ScopeEnv returns $null for an unset name' ($null -eq (Get-ScopeEnv 'APP_RELAUNCH_TEST_NO_SUCH_VAR'))
  $threw = $false; try { $sn = @(Get-ScopeEnvNames) } catch { $threw = $true }
  Check 'the real Get-ScopeEnvNames returns a list without throwing' (-not $threw -and $sn -is [array])
  if ($env:OS -eq 'Windows_NT') {   # off Windows .NET has no user or machine scope, so the list is empty there
    Check 'the real Get-ScopeEnvNames finds Path at machine scope' ($sn -contains 'Path')
  }
  foreach ($k in $all) { Remove-Item "Env:\$k" -ErrorAction SilentlyContinue }
  # (a real launched child is not started here: it would run at Normal, and every test process stays at Idle. The mocked Start-Process above
  # already proves Start-Process runs while this shell is at Normal, which is the class a child inherits.)

  # ======================= sidebar pins sync (agent-dashboard #10): the rotator's part =======================
  # Each scenario is a child pwsh with its own temp profile root (USERPROFILE/APPDATA), the rotator's functions dot-sourced, history sync and the
  # box publish replaced, and a STUB in place of python that writes the files sidebar-sync.py would (the engine itself is tested by
  # test-sidebar-sync.py). The real Move/robocopy/Start-Process run, on temp dirs.
  $stub = Join-Path $root 'stage-stub.ps1'
  @'
param([Parameter(ValueFromRemainingArguments=$true)]$a)
function Arg($n) { $a[[array]::IndexOf($a, $n) + 1] }
$gen = Arg '--gen'; $seats = Arg '--seats'; $app = Arg '--app'; $target = Arg '--target'; $leaving = Arg '--leaving'
$g = Join-Path $seats ".sidebar-sync-work\$gen"
Add-Content $env:STUB_LOG ("STAGE leaving=$leaving target=$target gen=$gen baseline=" + (Get-Content (Join-Path $seats "$target\sidebar-baseline.json") -Raw -ErrorAction SilentlyContinue))
if ($env:STUB_PRIO_FILE) { (Get-Process -Id $PID).PriorityClass.ToString() | Set-Content $env:STUB_PRIO_FILE }
if ($env:STUB_MODE -eq 'sleep') { $PID | Set-Content $env:STUB_PIDFILE; Start-Sleep -Seconds 120; exit 0 }
if ($env:STUB_MODE -eq 'exit1') { exit 1 }
New-Item -ItemType Directory -Path $g -Force | Out-Null
function Cfg($file, $pair, $bad) {
  $live = Join-Path $app 'claude_desktop_config.json'
  $sha = if ($bad) { 'DEADBEEF' } else { (Get-FileHash $live -Algorithm SHA256).Hash }
  $b64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes('{"new":true}'))
  ('{"sha256":"' + $sha + '","pair":"' + $pair + '","b64":"' + $b64 + '"}') | Set-Content (Join-Path $g $file)
}
$staged = $env:STUB_MODE -eq 'staged'
$cfgenv = $env:STUB_CONFIG
# the stash pair's baseline, config outcome and stash-result.json come FIRST, before anything that can skip or run long
$gf = if ($env:STUB_GROUPS) { ',"g":{"S":{"groups":{"gs":{"name":"fromstash","pos":0}},"assign":{}}},"gscope":null,"gconf":{"S":false},"gconfirmed":false,"gtouched":{},"gdisp":{}' } else { '' }
'{"gen":"' + $gen + '","pins":["stash"],"manifest":{"ls":1,"idb":1}' + $gf + '}' | Set-Content (Join-Path $g 'baseline-stash.json')
$sco = 'match'
if ($staged -and $env:STUB_STASHCFG) { $sco = 'prepared'; Cfg 'config-stash.json' 'stash' ($env:STUB_STASHCFG -eq 'badhash') }
if (-not $staged -and $cfgenv) { if ($cfgenv -eq 'refused') { $sco = 'refused: config not changed (boom)' } else { $sco = 'prepared'; Cfg 'config-stash.json' 'stash' ($cfgenv -eq 'badhash') } }
$mok = if ($env:STUB_MARKER_REJECTED) { 'false' } else { 'true' }      # the stage's verdict on the target's own departure marker against the installed stash
('{"target":"' + $target + '","gen":"' + $gen + '","config":"' + $sco + '","config_pair":"stash","marker_ok":' + $mok + '}') | Set-Content (Join-Path $g 'stash-result.json')
if ($env:STUB_MODE -eq 'exit1late') { exit 1 }      # fails AFTER the stash files were written
if ($env:STUB_MODE -eq 'sleep2') { $PID | Set-Content $env:STUB_PIDFILE; Start-Sleep -Seconds 120; exit 0 }
if ($env:STUB_MODE -eq 'skipstage') {
  ('{"status":"skipped","n":0,"reason":"the sidebar state file is unreadable (test)","target":"' + $target + '","gen":"' + $gen + '","pair":"stash","config":"' + $sco + '","config_pair":"stash"}') | Set-Content (Join-Path $g 'result.json')
  'report' | Set-Content (Join-Path $g 'report.txt')
  exit 0
}
if ($staged) {
  foreach ($rel in 'Local Storage\leveldb', 'IndexedDB\https_claude.ai_0.indexeddb.leveldb') {
    New-Item -ItemType Directory -Path (Join-Path $g $rel) -Force | Out-Null
    'STAGED' | Set-Content (Join-Path $g "$rel\marker.txt")
  }
  if ($env:STUB_LEFTOVER) { 'x' | Set-Content (Join-Path $g 'Local Storage\leftover.txt') }
  '{"gen":"' + $gen + '","pins":["staged"],"manifest":{"ls":1,"idb":1}}' | Set-Content (Join-Path $g 'baseline.json')
}
$co = $sco
if ($staged) {
  $co = 'match'
  if ($cfgenv -eq 'refused') { $co = 'refused: config not changed (boom)' } elseif ($cfgenv) { $co = 'prepared'; Cfg 'config.json' 'staged' ($cfgenv -eq 'badhash') }
}
$n = if ($staged) { 1 } else { 0 }
$rg = if ($env:STUB_RESULT -eq 'wronggen') { 'some-other-gen' } else { $gen }
$rp = if ($staged) { 'staged' } else { 'stash' }
$cf = if ($env:STUB_NOCONFIG) { '' } else { ',"config":"' + $co + '","config_pair":"' + $rp + '"' }
$ns = if ($env:STUB_NOTSYNCED) { ',"not_synced":["' + $env:STUB_NOTSYNCED + '"]' } else { '' }
$ge = if ($env:STUB_GERROR) { ',"gerror":"UnicodeEncodeError: boom"' } else { '' }
('{"status":"' + $(if ($n) { 'synced' } else { 'nothing' }) + '","n":' + $n + ',"reason":"","target":"' + $target + '","gen":"' + $rg + '","pair":"' + $rp + '"' + $cf + $ns + $ge + '}') | Set-Content (Join-Path $g 'result.json')
'report' | Set-Content (Join-Path $g 'report.txt')
'done'
'@ | Set-Content $stub

  $sleeper = Join-Path $root 'sleeper.ps1'
  '$PID | Set-Content $env:SLEEPER_PIDFILE; Start-Sleep -Seconds 45' | Set-Content $sleeper

  function New-Scenario([string]$name, [bool]$legacyTarget = $false) {
    $sc = Join-Path $root $name
    $st = Join-Path $sc '.claude-app-seats'; $app = Join-Path $sc 'AppData\Claude'
    function Put($p, $t) { New-Item -ItemType Directory -Path (Split-Path $p) -Force | Out-Null; Set-Content -LiteralPath $p -Value $t }
    $ls = 'Local Storage\leveldb'; $idb = 'IndexedDB\https_claude.ai_0.indexeddb.leveldb'
    foreach ($m in @(@('C', 'uc', 'C-stash'), @('D', 'ud', 'D-stash'))) {
      $d = Join-Path $st $m[0]
      if (-not ($legacyTarget -and $m[0] -eq 'D')) { Put (Join-Path $d 'owner-uuid.txt') $m[1] }
      if (-not ($legacyTarget -and $m[0] -eq 'D')) { Put (Join-Path $d 'config.json') ('{"lastKnownAccountUuid":"' + $m[1] + '"}') }
      else { Put (Join-Path $d 'config.json') '{"lastKnownAccountUuid":"ud"}' }
      Put (Join-Path $d "$ls\marker.txt") $m[2]; Put (Join-Path $d "$idb\marker.txt") $m[2]
      Put (Join-Path $d 'Session Storage\marker.txt') $m[2]; Put (Join-Path $d 'Network\marker.txt') $m[2]
    }
    Put (Join-Path $app 'config.json') '{"lastKnownAccountUuid":"uc"}'
    Put (Join-Path $app "$ls\marker.txt") 'live-C'; Put (Join-Path $app "$idb\marker.txt") 'live-C'
    Put (Join-Path $app 'Session Storage\marker.txt') 'live-C'; Put (Join-Path $app 'Network\marker.txt') 'live-C'
    Put (Join-Path $app 'claude_desktop_config.json') '{"old":true}'
    Set-Content (Join-Path $st '.active') 'C'
    $sc
  }
  $gen = '20261125-120000'
  function Invoke-Scenario([string]$sc, [string]$body, [hashtable]$vars = @{}) {
    $pre = @"
`$env:USERPROFILE = '$sc'; `$env:APPDATA = '$sc\AppData'; `$env:LOCALAPPDATA = '$sc\Local'
. '$script_'
`$stamp = '$gen'
`$script:StartWaitSec = 2
`$script:RotatorLocalJson = '$sc\rotator.local.json'     # never this checkout's own machine settings
if (-not `$env:REAL_GEN) { function New-SwitchGen { `$g = '$gen'; `$null = New-Item -ItemType Directory -Path (Join-Path `$SidebarWork `$g) -Force; `$g } }
function Invoke-AppHistorySync {}
function Invoke-AppSeatPublish {}
function Send-AppEndSession { 1 }
if (-not `$env:REAL_HEARTBEAT) { function Start-AppSeatHeartbeat { } }          # the real one starts the box's scheduled task or app-seat-publish.ps1 (gh): a scenario that needs it sets REAL_HEARTBEAT, or defines its own stub
if (-not `$env:REAL_VERIFY) { function Start-SidebarVerify { param(`$l, `$g) Write-Host "VERIFY `$l `$g" } }
function Find-AppLauncher { @{ file = 'fake-claude.exe'; args = @() } }
function Test-RealChildLaunch(`$FilePath, `$ArgumentList, `$Stub) {
  # a scenario must never start a REAL child by accident: cmd/pwsh/powershell/python/py running one of the repo's scripts (the publisher, the history sync, the keep-alive, the rotator, sidebar-sync.py) is a trip; only the test's own stage stub passes
  `$al = (@(`$ArgumentList) -join ' ')
  ((`$FilePath -match '(^|[\\/])(cmd|pwsh|powershell|py(thon[0-9.]*w?|w)?)(\.exe)?`$') -and (`$al -match '(app-seat-publish|sync-app-history|claude-app-seat-keepalive|app-login-token|usage-app-install|sidebar-sync\.py|claude-app-rotator)') -and (`$al -notmatch [regex]::Escape(`$Stub)))
}
function Start-Process {
  param(`$FilePath, `$ArgumentList, [switch]`$PassThru, `$WindowStyle, `$RedirectStandardOutput, `$RedirectStandardError, `$WorkingDirectory)
  if (`$FilePath -eq 'fake-claude.exe') { `$script:launched = `$true; Write-Host 'LAUNCHED' }
  else {
    if (Test-RealChildLaunch `$FilePath `$ArgumentList '$stub') {
      # the marker survives the rotator's own catch {}: Invoke-Scenario fails the scenario when it exists
      `$msg = "TEST GUARD: a scenario tried to start a real child: `$FilePath " + (@(`$ArgumentList) -join ' ')
      try { Set-Content -LiteralPath (Join-Path `$env:USERPROFILE 'GUARD-TRIPPED.txt') -Value `$msg } catch {}
      throw `$msg
    }
    Microsoft.PowerShell.Management\Start-Process @PSBoundParameters
  }
}
function Get-AppProcs { if (`$script:launched) { [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]::Zero } } }
function Get-SidebarSyncCommand { @{ file = 'pwsh'; args = @('-NoProfile', '-File', '$stub') } }
"@
    $saved = @{}
    foreach ($k in $vars.Keys) { $saved[$k] = [Environment]::GetEnvironmentVariable($k); [Environment]::SetEnvironmentVariable($k, $vars[$k]) }
    $guardFile = Join-Path $sc 'GUARD-TRIPPED.txt'; Remove-Item -LiteralPath $guardFile -Force -ErrorAction SilentlyContinue
    try {
      $o = & pwsh -NoProfile -Command ($pre + "`n" + $body) 2>&1 | Out-String; $rcRun = $LASTEXITCODE
      if (Test-Path -LiteralPath $guardFile) { Check "TEST GUARD: scenario $(Split-Path -Leaf $sc) did not try to start a real child" $false (Get-Content -LiteralPath $guardFile -Raw) }
      @{ rc = $rcRun; out = $o }
    }
    finally { foreach ($k in $saved.Keys) { [Environment]::SetEnvironmentVariable($k, $saved[$k]) } }
  }
  function Rdf($p) { if (Test-Path -LiteralPath $p) { "$(Get-Content -LiteralPath $p -Raw)".Trim() } else { '<missing>' } }
  $ls = 'Local Storage\leveldb\marker.txt'; $idb = 'IndexedDB\https_claude.ai_0.indexeddb.leveldb\marker.txt'

  # 1) staged pair in: the staged databases are the copy-in source; the baseline is written once, after the install; the marker of the leaving seat stays
  $sc = New-Scenario 's1'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = '1' }
  $st = Join-Path $sc '.claude-app-seats'; $app = Join-Path $sc 'AppData\Claude'
  Check 'staged: the staged pair is the copy-in source for both sidebar dirs' ((Rdf "$app\$ls") -eq 'STAGED' -and (Rdf "$app\$idb") -eq 'STAGED') "rc=$($r.rc) out=$($r.out)"
  Check 'staged: the other login dirs come from the stash' ((Rdf "$app\Network\marker.txt") -eq 'D-stash' -and (Rdf "$app\Session Storage\marker.txt") -eq 'D-stash')
  $mk = Get-Content "$st\C\sidebar-departure.json" -Raw | ConvertFrom-Json
  Check 'staged: the leaving seat has ONE departure marker {dep, at, baseline, created} written after the re-capture, dep = this switch''s generation' ($mk.dep -eq $gen -and $mk.at -gt 0 -and $mk.created.ls -gt 0 -and $mk.created.idb -gt 0 -and $mk.PSObject.Properties.Name -contains 'baseline' -and (Rdf "$st\C\Local Storage\leveldb\marker.txt") -eq 'live-C') (Rdf "$st\C\sidebar-departure.json")
  $log = Rdf $env:STUB_LOG
  Check 'staged: the stage ran for the right seats, and the target baseline was NOT invalidated beforehand' ($log -match 'leaving=C target=D' -and $log -notmatch '"valid"') $log
  Check 'staged: the target baseline is the staged one, carrying the gen, with no valid flag' ((Rdf "$st\D\sidebar-baseline.json") -match '"pins":\["staged"\]' -and (Rdf "$st\D\sidebar-baseline.json") -match $gen -and (Rdf "$st\D\sidebar-baseline.json") -notmatch '"valid"')
  Check 'staged: the baseline carries the creation time of the install (F1d), in it and nowhere else' ((Rdf "$st\D\sidebar-baseline.json") -match '"created":\{[^}]*"(ls|idb)":\d+' -and -not (Test-Path "$st\D\sidebar-installed.json")) (Rdf "$st\D\sidebar-baseline.json")
  Check 'staged: the rotator publishes and deletes nothing: the marker stays (the stage''s state records that it was merged), no state file of its own' ((Test-Path "$st\C\sidebar-departure.json") -and -not (Test-Path "$st\.sidebar-sync-state.json") -and -not (Test-Path "$st\.sidebar-sync-work\$gen\consumed.txt")) (Get-ChildItem $st -Force | Out-String)
  Check 'staged: config committed by the rotator, preimage saved' ((Rdf "$app\claude_desktop_config.json") -eq '{"new":true}' -and (Rdf "$st\.sidebar-sync-backups\$gen\claude_desktop_config.json") -eq '{"old":true}') (Rdf "$app\claude_desktop_config.json")
  Check 'staged: verify was scheduled for the new gen after a valid baseline' ($r.out -match "VERIFY D $gen")
  Check 'staged: after the install the full staged copies are removed from the generation; the small files (baseline.json, report.txt, install.json) stay' (-not (Test-Path "$st\.sidebar-sync-work\$gen\Local Storage") -and -not (Test-Path "$st\.sidebar-sync-work\$gen\IndexedDB") -and (Test-Path "$st\.sidebar-sync-work\$gen\baseline.json") -and (Test-Path "$st\.sidebar-sync-work\$gen\report.txt") -and (Test-Path "$st\.sidebar-sync-work\$gen\install.json") -and (Rdf "$app\$ls") -eq 'STAGED') $r.out
  Check 'staged: .active moved, the previous login is backed up' ((Rdf "$st\.active") -eq 'D' -and (Rdf "$st\.swap-backups\$gen\Local Storage\leveldb\marker.txt") -eq 'live-C')
  Check 'staged: the last unindented line carries the sidebar result' ((@($r.out -split "`r?`n" | Where-Object { $_ -and $_ -notmatch '^\s' })[-1]) -match '^Now reopen the Claude desktop app\. Sidebar: synced 1 pins\.$') $r.out

  # 1b) the .swap-backups prune keeps the newest 10 by CREATION time, not by name (the names come from the local clock and break at the DST fall-back):
  # 11 older backups whose creation order is the REVERSE of their name order, plus the one this switch writes = 12; the two created first must go
  $sc = New-Scenario 's1b'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $swp = Join-Path $sc '.claude-app-seats\.swap-backups'
  foreach ($n in 1..11) {
    $d = New-Item -ItemType Directory -Path (Join-Path $swp ('20201101-0000{0:d2}-0000000{1}' -f $n, ($n % 10))) -Force
    $d.CreationTimeUtc = [DateTime]::new(2020, 12, 1, 0, 0, 0, [DateTimeKind]::Utc).AddHours(-$n)      # name 01 = the newest of them, name 11 = the oldest
  }
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = '1' }
  $left = @(Get-ChildItem $swp -Directory | ForEach-Object { $_.Name })
  Check 'swap-backups prune: 10 kept of 12, the two CREATED first (names 11 and 10, the highest) are removed, the lowest names (created last) and the new backup stay' ($left.Count -eq 10 -and -not ($left -like '20201101-000011-*') -and -not ($left -like '20201101-000010-*') -and ($left -like '20201101-000001-*') -and ($left -like '20201101-000002-*') -and ($left -contains $gen)) "left=$($left -join ',') rc=$($r.rc)"

  # R25: a switch that CLEARS a failed-install record never prunes, in that run, the backup the record named: 11 older backups + the new one = 12, the record names the OLDEST-created one (name 11)
  $sc = New-Scenario 's1c'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $swp = Join-Path $sc '.claude-app-seats\.swap-backups'
  foreach ($n in 1..11) {
    $d = New-Item -ItemType Directory -Path (Join-Path $swp ('20201101-0000{0:d2}-0000000{1}' -f $n, ($n % 10))) -Force
    $d.CreationTimeUtc = [DateTime]::new(2020, 12, 1, 0, 0, 0, [DateTimeKind]::Utc).AddHours(-$n)
  }
  $oldest = Join-Path $swp '20201101-000011-00000001'
  @{ state = 'failed'; seat = 'D'; leaving = 'C'; gen = '20261001-000000'; backup = $oldest; at = 1; attempts = @() } | ConvertTo-Json -Compress | Set-Content "$sc\.claude-app-seats\.install-failed.json"
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = '1'; REAL_GEN = '1' }
  $left = @(Get-ChildItem $swp -Directory | ForEach-Object { $_.Name })
  Check 'R25-5: the switch that clears a failed-install record keeps the backup the record named (the oldest, otherwise pruned) in that run, and the "backed up at" line names it' ($r.rc -eq 0 -and ($left -contains '20201101-000011-00000001') -and -not ($left -like '20201101-000010-*') -and -not (Test-Path "$sc\.claude-app-seats\.install-failed.json") -and $r.out.Contains($oldest)) "rc=$($r.rc) left=$($left -join ',') $($r.out)"

  # 2) the checkpoint is written after a good re-capture only (a live database dir missing -> none)
  $sc = New-Scenario 's2'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  Remove-Item -LiteralPath (Join-Path $sc 'AppData\Claude\IndexedDB') -Recurse -Force
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  $mk2 = Get-Content "$sc\.claude-app-seats\C\sidebar-departure.json" -Raw | ConvertFrom-Json
  Check 'no FULL marker when a live sidebar database is missing and the seat has no baseline: the DISMISSED form {dep, dismissed:true} is left (silent)' ($mk2.dep -and $mk2.PSObject.Properties.Name -notcontains 'baseline' -and $mk2.dismissed -eq $true) $r.out
  # R13-3: the same, but the seat HAS a baseline: its marker stays STARTED {dep} (no dismissed) and the seat is reported as not synced
  $sc = New-Scenario 's2b'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  Remove-Item -LiteralPath (Join-Path $sc 'AppData\Claude\IndexedDB') -Recurse -Force
  Set-Content "$sc\.claude-app-seats\C\sidebar-baseline.json" '{"gen":"b","pins":[],"manifest":{"ls":1,"idb":1},"created":{"ls":1,"idb":1}}'
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  $mk2 = Get-Content "$sc\.claude-app-seats\C\sidebar-departure.json" -Raw | ConvertFrom-Json
  Check 'R13-3: a seat WITH a baseline and no live creation times keeps the STARTED marker {dep} (no dismissed) and is reported as not synced' ($mk2.dep -and $mk2.PSObject.Properties.Name -notcontains 'baseline' -and $mk2.PSObject.Properties.Name -notcontains 'dismissed' -and $r.out -match 'Sidebar: edits on C not synced') $r.out
  $sc = New-Scenario 's2b'
  $r = Invoke-Scenario $sc "Write-DepartureMarker 'C' @{ dep = 'g1' }; Write-DepartureMarker 'C' @{ dep = 'g2'; at = 5; baseline = `$null; created = @{ ls = 1; idb = 2 } }" @{}
  $mj = Get-Content "$sc\.claude-app-seats\C\sidebar-departure.json" -Raw | ConvertFrom-Json
  Check 'a departure marker is REPLACED, never appended: one object, the latest dep, no entries list' ($mj.dep -eq 'g2' -and $mj.at -eq 5 -and $mj.PSObject.Properties.Name -notcontains 'entries' -and $mj.created.ls -eq 1) (Get-Content "$sc\.claude-app-seats\C\sidebar-departure.json" -Raw)

  # 3) stash pair when python produced no staged copy; baseline-stash used; config pair mismatch is not committed
  $sc = New-Scenario 's3'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = '1' }
  $st = Join-Path $sc '.claude-app-seats'; $app = Join-Path $sc 'AppData\Claude'
  Check 'stash pair: the seat''s own databases go in, its stash baseline is recorded, a stash-pair config repair is committed' ((Rdf "$app\$ls") -eq 'D-stash' -and (Rdf "$st\D\sidebar-baseline.json") -match '"pins":\["stash"\]' -and (Rdf "$app\claude_desktop_config.json") -eq '{"new":true}') $r.out
  $sc = New-Scenario 's3b'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = 'badhash' }
  Check 'config refused after a staged install: NO baseline is written (a stale one cannot match the new databases) and the note says partial, not synced' (-not (Test-Path "$sc\.claude-app-seats\D\sidebar-baseline.json") -and $r.out -match 'Sidebar: partial \(config not changed: it differs' -and $r.out -notmatch 'synced' -and $r.out -notmatch 'VERIFY') $r.out
  Check 'config refused when the live file is not the one that was read: left alone, reported' ((Rdf "$sc\AppData\Claude\claude_desktop_config.json") -eq '{"old":true}' -and (Rdf "$sc\.claude-app-seats\.sidebar-sync-work\$gen\report.txt") -match 'config not changed: it differs') (Rdf "$sc\.claude-app-seats\.sidebar-sync-work\$gen\report.txt")

  # 4) one staged copy failing: the stash PAIR and its baseline go in, a `pair: staged` config is NOT committed (S74); both failing: stop, no relaunch
  $sc = New-Scenario 's4'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $body = '$orig = ${function:Mirror-Dir}; function Mirror-Dir($s, $d) { & $orig $s $d; if ($s -like ''*sidebar-sync-work*IndexedDB*'') { $script:RobocopyRc = 8 } }' + "`nInvoke-Switch 'D'"
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = '1' }
  $st = Join-Path $sc '.claude-app-seats'; $app = Join-Path $sc 'AppData\Claude'
  Check 'staged IndexedDB copy fails: BOTH sidebar dirs come from the stash, and the stash pair gets ITS OWN baseline and config outcome (the staged config is not committed)' ((Rdf "$app\$ls") -eq 'D-stash' -and (Rdf "$app\$idb") -eq 'D-stash' -and (Rdf "$st\D\sidebar-baseline.json") -match '"created":' -and (Rdf "$st\D\sidebar-baseline.json") -match '"pins":\["stash"\]') $r.out
  Check 'staged copy failed: the staged-pair config is not committed (S74), the note says skipped' ((Rdf "$app\claude_desktop_config.json") -eq '{"old":true}' -and $r.out -match 'Sidebar: skipped \(the staged copy could not be installed') $r.out
  $sc = New-Scenario 's4b'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $body = '$orig = ${function:Mirror-Dir}; function Mirror-Dir($s, $d) { & $orig $s $d; if ($d -like ''*IndexedDB.new'') { $script:RobocopyRc = 8 } }' + "`nInvoke-SwitchRelaunch 'D'"
  $r = Invoke-Scenario $sc ("function Get-AppProcs { if (`$script:launched -or `$script:n++ -lt 1) { [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]::Zero } } }`n" + $body) @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; REAL_GEN = '1' }
  Check 'both sidebar copies fail: exit nonzero naming the backup, no relaunch' ($r.rc -eq 1 -and $r.out -match 'FAILED: could not copy the sidebar databases' -and $r.out -match 'swap-backups' -and $r.out -notmatch 'LAUNCHED' -and $r.out -match 'NOT reopened') "rc=$($r.rc) $($r.out)"
  $last = @($r.out -split "`r?`n" | Where-Object { $_.Trim() -and $_ -notmatch '^\s' }) | Select-Object -Last 1
  Check 'both sidebar copies fail: the LAST unindented line is "Switch failed, app NOT reopened. Run --switch C to repair; details: --status." (at most 200 characters, no seat path); the backup path and the reason are in the output above it' ($last.Length -le 200 -and $last -match 'NOT reopened' -and $last.Contains('Run --switch C to repair; details: --status.') -and $last -notmatch [regex]::Escape($sc) -and $r.out -match '\.swap-backups\\' -and $r.out -match 'could not copy the sidebar databases') "last=[$last] len=$($last.Length)"
  $sc = New-Scenario 's4c'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $body = @'
function Copy-Item { [CmdletBinding()] param([Parameter(Position=0)]$Path, [Parameter(Position=1)]$Destination, $LiteralPath, [switch]$Force, [switch]$Recurse)
  if ($Destination -like '*AppData\Claude\config.json') { Write-Error 'access denied' } else { Microsoft.PowerShell.Management\Copy-Item @PSBoundParameters } }
Invoke-SwitchRelaunch 'D'
'@
  $r = Invoke-Scenario $sc ("function Get-AppProcs { if (`$script:launched -or `$script:n++ -lt 1) { [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]::Zero } } }`n" + $body) @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; REAL_GEN = '1' }
  $last = @($r.out -split "`r?`n" | Where-Object { $_.Trim() -and $_ -notmatch '^\s' }) | Select-Object -Last 1
  Check 'config.json cannot be installed after the directories moved: exit 1, no relaunch, and the last line (200 characters at most) says the app was not reopened and to run --switch <leaving> to repair, details in --status (the details are not in the line)' ($r.rc -eq 1 -and $r.out -notmatch 'LAUNCHED' -and $last -match 'NOT reopened' -and $last.Length -le 200 -and $last.Contains("Run --switch C to repair; details: --status.") -and $last -notmatch [regex]::Escape($sc)) "rc=$($r.rc) last=[$last] len=$($last.Length)"

  # 4d) a FAILED install leaves a sentinel (.install-failed.json): the live profile is T's login without its sidebar databases. A retry of the SAME switch is a full
  # install from the seat copy (not "already the live login: nothing to swap"), it saves the broken profile over no seat, and it removes the sentinel
  $sc = New-Scenario 'r7a'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'; $app = Join-Path $sc 'AppData\Claude'
  $body = '$orig = ${function:Mirror-Dir}; function Mirror-Dir($s, $d) { & $orig $s $d; if ($d -like ''*IndexedDB.new'') { $script:RobocopyRc = 8 } }' + "`nInvoke-Switch 'D'"
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG }
  $sj = if (Test-Path "$st\.install-failed.json") { Get-Content "$st\.install-failed.json" -Raw | ConvertFrom-Json } else { $null }
  Check 'a failed sidebar install leaves the sentinel in state failed (seat, leaving seat, gen, first backup, one attempt)' ($r.rc -eq 1 -and $sj -and $sj.state -eq 'failed' -and $sj.seat -eq 'D' -and $sj.leaving -eq 'C' -and $sj.gen -eq $gen -and $sj.backup -match 'swap-backups' -and @($sj.attempts).Count -eq 1) "rc=$($r.rc) $($r.out)"
  Check 'the FAILED message gives the repair "Run --switch C to repair; details: --status.", names the first backup path, and mentions --clear-install-failed (for someone who restored by hand)' ($r.out -match 'Run --switch C to repair; details: --status\.' -and $r.out.Contains($sj.backup) -and $r.out -match '--clear-install-failed') $r.out
  $gd7 = "$st\.sidebar-sync-work\$gen"
  Check 'R31-1: after the FAILED install the staged Local Storage and IndexedDB copies are gone, result.json and the small files stay' ((Test-Path "$gd7\result.json") -and -not (Test-Path "$gd7\Local Storage") -and -not (Test-Path "$gd7\IndexedDB")) ((Get-ChildItem $gd7 -Force -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Name) -join ',')
  Check 'after the failed install the live profile is D''s login without its sidebar databases' ((Rdf "$app\config.json") -match 'ud' -and -not (Test-Path "$app\Local Storage") -and -not (Test-Path "$app\IndexedDB"))
  Set-Content "$app\Network\marker.txt" 'live-broken'                      # what a leaving switch would otherwise save over the stash
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; REAL_GEN = '1'; STUB_CONFIG = '1' }
  Check 'a retry of the same switch is a FULL install from the seat copy, not "nothing to swap", and the sentinel is removed' ($r.rc -eq 0 -and $r.out -notmatch 'nothing to swap' -and $r.out -match 'FAILED or was cut short and may have left the live profile incomplete' -and (Rdf "$app\$ls") -eq 'D-stash' -and (Rdf "$app\$idb") -eq 'D-stash' -and (Rdf "$app\Network\marker.txt") -eq 'D-stash' -and -not (Test-Path "$st\.install-failed.json")) "rc=$($r.rc) $($r.out)"
  Check 'the retry did not save the broken live profile over the seat''s stash (its Network folder is still the good copy) and wrote no departure marker for it' ((Rdf "$st\D\Network\marker.txt") -eq 'D-stash' -and -not (Test-Path "$st\D\sidebar-departure.json")) (Rdf "$st\D\Network\marker.txt")
  Check 'the retry says the sidebar was skipped because an earlier install failed, and says the pin changes made on C were handed to the sync and reach D at its next switch in unless that sync reports them (a note that promises nothing, and does not say they were lost)' ($r.out -match 'Sidebar: skipped \(install failed; pins from C: see report.txt\)' -and ((Rdf "$st\.sidebar-sync-work\$(@(Get-ChildItem "$st\.sidebar-sync-work" -Directory | Sort-Object CreationTimeUtc)[-1].Name)\report.txt") -replace '\r?\n', ' ') -match 'pin changes made on C were handed to the sync by the failed switch; D gets them at its next switch in unless that sync reports them as not synced') $r.out
  # a switch AWAY from the broken seat does not re-capture it either
  $sc = New-Scenario 'r7b'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'; $app = Join-Path $sc 'AppData\Claude'
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG }
  Set-Content "$app\Network\marker.txt" 'live-broken'
  $r = Invoke-Scenario $sc "Invoke-Switch 'C'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; REAL_GEN = '1' }
  Check 'a switch away from the broken seat saves nothing from the live profile over D''s stash (no /MIR, no departure marker), installs C in full from C''s stash (re-captured as live-C by the FIRST switch), clears the sentinel, and does not tell the user to redo pin changes on C (the seat it enters IS the one that was left)' ($r.rc -eq 0 -and (Rdf "$st\D\Network\marker.txt") -eq 'D-stash' -and -not (Test-Path "$st\D\sidebar-departure.json") -and (Rdf "$app\Network\marker.txt") -eq 'live-C' -and -not (Test-Path "$st\.install-failed.json") -and $r.out -notmatch 'redo pin changes' -and $r.out -match 'no baseline for this visit') "rc=$($r.rc) $($r.out)"
  # --relaunch is never reopened while the sentinel exists and no install has completed since: a refused switch (move-aside failure, profile put back) used to reopen
  $sc = New-Scenario 'r7c'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'
  New-Item -ItemType Directory -Path $st -Force | Out-Null
  @{ state = 'failed'; seat = 'D'; leaving = 'C'; gen = $gen; backup = "$st\.swap-backups\$gen"; at = 1; attempts = @() } | ConvertTo-Json -Compress | Set-Content "$st\.install-failed.json"
  $lockf = "$sc\AppData\Claude\Session Storage\marker.txt"
  $body2 = "`$fs = [IO.File]::Open('$lockf', 'Open', 'Read', 'Read')`n" + "function Get-AppProcs { if (`$script:launched -or `$script:n++ -lt 1) { [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]::Zero } } }`ntry { Invoke-SwitchRelaunch 'D' } finally { `$fs.Dispose() }"
  $r = Invoke-Scenario $sc $body2 @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  $last = @($r.out -split "`r?`n" | Where-Object { $_.Trim() -and $_ -notmatch '^\s' }) | Select-Object -Last 1
  Check 'while the failed-install sentinel exists a refused --relaunch does NOT reopen the app, and its last line says how to repair' ($r.rc -eq 1 -and $r.out -notmatch 'LAUNCHED' -and $last -match 'NOT reopened' -and $last.Contains('Run --switch C to repair; details: --status.') -and $last.Length -le 200) "rc=$($r.rc) last=[$last] $($r.out)"
  # an UNPARSABLE sentinel is present too (fail closed): the refused relaunch is not reopened, exits non-zero and prints no success line
  $sc = New-Scenario 'r7g'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'
  Set-Content "$st\.install-failed.json" '{ "seat": "D", this is not json \. '
  $lockf = "$sc\AppData\Claude\Session Storage\marker.txt"
  $body2 = "`$fs = [IO.File]::Open('$lockf', 'Open', 'Read', 'Read')`n" + "function Get-AppProcs { if (`$script:launched -or `$script:n++ -lt 1) { [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]::Zero } } }`ntry { Invoke-SwitchRelaunch 'D' } finally { `$fs.Dispose() }"
  $r = Invoke-Scenario $sc $body2 @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  $last = @($r.out -split "`r?`n" | Where-Object { $_.Trim() -and $_ -notmatch '^\s' }) | Select-Object -Last 1
  Check 'an unparsable sentinel: the refused --relaunch exits non-zero, does not reopen the app, and prints no success line' ($r.rc -ne 0 -and $r.out -notmatch 'LAUNCHED' -and $r.out -notmatch 'Now reopen' -and $r.out -notmatch 'Relaunched' -and $r.out -notmatch 'Switched the Claude app login' -and $last -match 'NOT reopened' -and $last.Length -le 200) "rc=$($r.rc) last=[$last] $($r.out)"
  # an unparsable sentinel, a plain switch: read as a failed install (no re-capture, the seat copy is installed in full) and cleared by the complete install
  $sc = New-Scenario 'r7h'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'; $app = Join-Path $sc 'AppData\Claude'
  Set-Content "$st\.install-failed.json" 'garbage {'
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = '1' }
  Check 'an unparsable sentinel, a plain switch: it says the file cannot be read, installs the seat copy in full, and the complete install removes it' ($r.rc -eq 0 -and $r.out -match 'cannot be read: treated as a failed install' -and (Rdf "$app\$ls") -eq 'D-stash' -and -not (Test-Path "$st\.install-failed.json") -and -not (Test-Path "$st\C\sidebar-departure.json")) "rc=$($r.rc) $($r.out)"
  # WRITE AHEAD: an error that ends the switch after the move-aside has started (here Install-SidebarPair hitting a statement-terminating error: a `throw` would end the whole script, this falls through to the code after the try) leaves the in-progress sentinel, exits 1 and never reaches the success tail
  $sc = New-Scenario 'r7i'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'; $app = Join-Path $sc 'AppData\Claude'
  $r = Invoke-Scenario $sc "function Install-SidebarPair { `$x = `$null; `$x.Boom() }`nInvoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG }
  $sj = if (Test-Path "$st\.install-failed.json") { Get-Content "$st\.install-failed.json" -Raw | ConvertFrom-Json } else { $null }
  Check 'an unexpected error after the move-aside: exit 1 with the in-progress sentinel in place, a FAILED line, and none of the success tail (no "Now reopen", no "Switched")' ($r.rc -eq 1 -and $sj -and $sj.state -eq 'in-progress' -and $sj.gen -eq $gen -and $r.out -match 'FAILED: the switch stopped on an unexpected error' -and $r.out -notmatch 'Now reopen' -and $r.out -notmatch 'Switched the Claude app login') "rc=$($r.rc) $($r.out)"
  # the write-ahead cannot be written: nothing is moved
  $sc = New-Scenario 'r7j'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'; $app = Join-Path $sc 'AppData\Claude'
  $r = Invoke-Scenario $sc "function Write-JsonAtomic { param(`$p, `$o) if (`$p -like '*install-failed*') { throw 'disk full' } else { Set-Content `$p (`$o | ConvertTo-Json -Depth 9) } }`nInvoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG }
  Check 'the write-ahead sentinel cannot be written: REFUSED, nothing was switched (the live profile is untouched), exit 1' ($r.rc -eq 1 -and $r.out -match 'REFUSED: could not record this switch as in progress' -and (Rdf "$app\$ls") -eq 'live-C' -and (Rdf "$app\config.json") -match 'uc' -and -not (Test-Path "$st\.install-failed.json")) "rc=$($r.rc) $($r.out)"
  Check 'R20-4: the refused write-ahead leaves no swap backup folder behind (copies of login files only, nothing moved)' (@(Get-ChildItem "$st\.swap-backups" -Directory -ErrorAction SilentlyContinue).Count -eq 0) ((Get-ChildItem "$st\.swap-backups" -Force -Recurse -ErrorAction SilentlyContinue | Out-String))
  # a refusal AFTER the re-capture and the stage (the move-aside could not go through, everything put back): the NEW departure marker is kept (the state the stage committed
  # references its dep), and no sentinel is left (none before)
  foreach ($pre in @($true, $false)) {
    $sc = New-Scenario $(if ($pre) { 'r7k' } else { 'r7l' }); $env:STUB_LOG = Join-Path $sc 'stub.log'
    $st = Join-Path $sc '.claude-app-seats'; $app = Join-Path $sc 'AppData\Claude'
    if ($pre) { Set-Content "$st\C\sidebar-departure.json" '{"dep":"old1"}' -NoNewline }
    $lockf = "$sc\AppData\Claude\Session Storage\marker.txt"
    $body2 = "`$fs = [IO.File]::Open('$lockf', 'Open', 'Read', 'Read')`n" + "function Get-AppProcs { if (`$script:launched -or `$script:n++ -lt 1) { [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]::Zero } } }`ntry { Invoke-SwitchRelaunch 'D' } finally { `$fs.Dispose() }"
    $r = Invoke-Scenario $sc $body2 @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG }
    $mk = if (Test-Path "$st\C\sidebar-departure.json") { Get-Content "$st\C\sidebar-departure.json" -Raw | ConvertFrom-Json } else { $null }
    Check "a refusal after the re-capture and the stage ($(if ($pre) { 'a marker existed' } else { 'no marker before' })): the NEW marker (dep = this gen, the one the committed state references) is kept, and no sentinel is left" ($r.rc -eq 1 -and $r.out -match 'REFUSED: could not move the current login' -and $mk -and $mk.dep -eq $gen -and -not (Test-Path "$st\.install-failed.json")) "rc=$($r.rc) marker=[$(Rdf "$st\C\sidebar-departure.json")] $($r.out)"
  }
  # a refusal BEFORE the re-capture (the leaving login's config.json cannot be saved): nothing of the seat was touched, so the previous marker (or absence) is unchanged
  foreach ($pre in @($true, $false)) {
    $sc = New-Scenario $(if ($pre) { 'r9a' } else { 'r9b' }); $env:STUB_LOG = Join-Path $sc 'stub.log'
    $st = Join-Path $sc '.claude-app-seats'
    if ($pre) { Set-Content "$st\C\sidebar-departure.json" '{"dep":"old1"}' -NoNewline }
    $shadow = "function Copy-Item { [CmdletBinding()] param([Parameter(Position=0)]`$Path, [Parameter(Position=1)]`$Destination, `$LiteralPath, [switch]`$Force, [switch]`$Recurse) if (`"`$Destination`" -like '*.recapture-work*next*config.json') { throw 'access denied' }; Microsoft.PowerShell.Management\Copy-Item @PSBoundParameters }`n"
    $r = Invoke-Scenario $sc ($shadow + "Invoke-Switch 'D'") @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
    Check "a refusal before the re-capture ($(if ($pre) { 'a marker existed' } else { 'no marker before' })): the departure marker is what it was before the switch" ($r.rc -eq 1 -and $r.out -match 'REFUSED: could not re-capture' -and $(if ($pre) { (Rdf "$st\C\sidebar-departure.json") -eq '{"dep":"old1"}' } else { -not (Test-Path "$st\C\sidebar-departure.json") })) "rc=$($r.rc) marker=[$(Rdf "$st\C\sidebar-departure.json")] $($r.out)"
  }
  # a second failed attempt keeps the ORIGINAL backup and leaving seat and adds itself to attempts; the FAILED line still names the original backup
  $sc = New-Scenario 'r7m'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'; $app = Join-Path $sc 'AppData\Claude'
  $r1 = Invoke-Scenario $sc $body @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG }
  $sj1 = Get-Content "$st\.install-failed.json" -Raw | ConvertFrom-Json
  $r2 = Invoke-Scenario $sc $body @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; REAL_GEN = '1' }
  $sj2 = Get-Content "$st\.install-failed.json" -Raw | ConvertFrom-Json
  Check 'a second failed attempt keeps the original backup and leaving seat, adds itself to attempts, and its FAILED line names the ORIGINAL backup' ($r2.rc -eq 1 -and $sj2.backup -eq $sj1.backup -and $sj2.leaving -eq 'C' -and $sj2.gen -ne $sj1.gen -and @($sj2.attempts).Count -eq 2 -and $r2.out.Contains($sj1.backup)) "rc=$($r2.rc) $($r2.out)"
  # --capture refuses while the sentinel exists; --clear-install-failed says what it removes and removes it
  $r = Invoke-Scenario $sc "Invoke-Capture 'E'" @{}
  Check '--capture is refused while a failed install is on record, and says how to repair' ($r.rc -eq 1 -and $r.out -match 'REFUSED: an earlier install failed; capturing the live login could save a broken one\.' -and $r.out -match 'Run --switch C to repair; details: --status\.') "rc=$($r.rc) $($r.out)"
  # R30-1: WITHOUT --yes nothing is cleared (exit 1): the facts and the warning are printed; WITH --yes the record is removed and the text after it does not tell anyone to "run --switch ... instead"
  $r = Invoke-Scenario $sc "Invoke-ClearInstallFailed" @{}
  Check 'R30-1: --clear-install-failed without --yes: exit 1, the record stays, the facts and the "Not cleared. ... To clear: --clear-install-failed --yes" warning are shown' ($r.rc -eq 1 -and (Test-Path "$st\.install-failed.json") -and $r.out -match "Failed-install record .*install-failed\.json: state failed, seat 'D'" -and $r.out -match 'Failed attempts'' backups' -and $r.out -match 'Not cleared\. Clear this only after restoring the live profile by hand: once it is gone, the next switch to a different seat saves the live profile over the seat it is logged in as \(if that login matches a captured seat\)\. If you have not restored it, run --switch <seat> instead: it does not save a profile while this record exists\. To clear: --clear-install-failed --yes') "rc=$($r.rc) $($r.out)"
  $r = Invoke-Scenario $sc "Invoke-ClearInstallFailed -Yes" @{}
  $post = @($r.out -split "`r?`n" | Where-Object { $_ -match '^Cleared\.' })
  Check 'R30-1: --clear-install-failed --yes prints what it removes, removes the sentinel, and its post-clear text is only "Cleared. The next switch to a different seat saves the live profile over the seat it is logged in as (if that login matches a captured seat)." (no "--switch ... instead")' ($r.rc -eq 0 -and $r.out -match "Removing .*install-failed\.json: state failed, seat 'D'" -and -not (Test-Path "$st\.install-failed.json") -and $post.Count -eq 1 -and $post[0].Trim() -eq 'Cleared. The next switch to a different seat saves the live profile over the seat it is logged in as (if that login matches a captured seat).' -and $post[0] -notmatch 'instead') "rc=$($r.rc) $($r.out)"
  $r = Invoke-Scenario $sc "Invoke-ClearInstallFailed" @{}
  $r3 = Invoke-Scenario $sc "Invoke-ClearInstallFailed -Yes" @{}
  Check 'R30-1: with no record, --clear-install-failed (with or without --yes) says there is nothing to clear and exits 0' ($r.rc -eq 0 -and $r3.rc -eq 0 -and $r.out -match 'nothing to clear' -and $r3.out -match 'nothing to clear') "$($r.out) | $($r3.out)"
  # R30-4: the capture refusal is state-aware: an in-progress record (a switch cut short) says so
  @{ state = 'in-progress'; seat = 'D'; leaving = 'C'; gen = '20261001-000000'; backup = "$st\.swap-backups\20261001-000000"; at = 1; attempts = @() } | ConvertTo-Json -Compress | Set-Content "$st\.install-failed.json"
  $r = Invoke-Scenario $sc "Invoke-Capture 'E'" @{}
  Check 'R30-4: --capture with an in-progress record: "REFUSED: an earlier switch was cut short; capturing the live login could save a broken one."' ($r.rc -eq 1 -and $r.out -match 'REFUSED: an earlier switch was cut short; capturing the live login could save a broken one\.') "rc=$($r.rc) $($r.out)"
  Set-Content "$st\.install-failed.json" 'garbage { not json' -NoNewline
  $r = Invoke-Scenario $sc "Invoke-Capture 'E'" @{}
  Check 'R30b-3: --capture with an UNREADABLE record: "REFUSED: an earlier install may have failed; capturing the live login could save a broken one."' ($r.rc -eq 1 -and $r.out -match 'REFUSED: an earlier install may have failed; capturing the live login could save a broken one\.') "rc=$($r.rc) $($r.out)"
  Remove-Item "$st\.install-failed.json" -Force -ErrorAction SilentlyContinue
  # --relaunch: an error that ends the switch early used to unwind through Invoke-SwitchRelaunch's try/finally and the script exited 0 ("Done" on the dashboard): it is caught in
  # Invoke-Switch, so the guard runs and exits 1 in both modes (here after the move-aside: the in-progress sentinel is in place and the app is not reopened)
  $sc = New-Scenario 'r9c'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'
  $body3 = "function Install-SidebarPair { `$x = `$null; `$x.Boom() }`nfunction Get-AppProcs { if (`$script:launched -or `$script:n++ -lt 1) { [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]::Zero } } }`nInvoke-SwitchRelaunch 'D'"
  $r = Invoke-Scenario $sc $body3 @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG }
  $last = @($r.out -split "`r?`n" | Where-Object { $_.Trim() -and $_ -notmatch '^\s' }) | Select-Object -Last 1
  Check 'an unexpected error inside Invoke-SwitchRelaunch: rc is NOT 0, no "Done"/success line, the app is not reopened, the in-progress sentinel stays, the FAILED line carries a short message' ($r.rc -eq 1 -and $r.out -notmatch 'LAUNCHED' -and $r.out -notmatch 'Relaunched' -and $r.out -notmatch 'Now reopen' -and (Test-Path "$st\.install-failed.json") -and $r.out -match 'FAILED: the switch stopped on an unexpected error \(.{1,63}\)' -and $last -match 'NOT reopened' -and $last.Length -le 200) "rc=$($r.rc) last=[$last] $($r.out)"
  # a `throw` is caught the same way (the FAILED line, rc 1)
  $r = Invoke-Scenario $sc ("function Install-SidebarPair { throw 'boom   with`nnewline' }`nInvoke-Switch 'D'") @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; REAL_GEN = '1' }
  Check 'a throw inside the switch: the FAILED line (the message collapsed to one line) and rc 1' ($r.rc -eq 1 -and $r.out -match 'FAILED: the switch stopped on an unexpected error \(boom with newline\)') "rc=$($r.rc) $($r.out)"
  # an error AFTER the install completed (here while the staged copies are removed): the switch stands, it says which step failed, exits 1, and --relaunch reopens the app on the target
  $sc = New-Scenario 'r9d'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'
  $body3 = "`$orig = `${function:Remove-DirStrict}; function Remove-DirStrict(`$p) { if (`$p -like '*sidebar-sync-work*') { `$x = `$null; `$x.Boom() } else { & `$orig `$p } }`nfunction Get-AppProcs { if (`$script:launched -or `$script:n++ -lt 1) { [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]::Zero } } }`nfunction Invoke-AppHistorySync { Write-Host 'HISTSYNC-RAN' }`nfunction Start-AppSeatHeartbeat { Write-Host 'HEARTBEAT-STARTED' }`nInvoke-SwitchRelaunch 'D'"
  $r = Invoke-Scenario $sc $body3 @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; REAL_GEN = '1' }
  # the heartbeat stub prints AFTER the switch's own last line (R10-4 starts it before exit 1): judge the line that carries the message, not the literal last output line
  $msgLine = @($r.out -split "`r?`n" | Where-Object { $_ -match 'Switched to seat D; .* failed' -and $_ -notmatch '^\s' }) | Select-Object -Last 1
  $last = @($r.out -split "`r?`n" | Where-Object { $_ -match 'Relaunched the Claude app on seat D' -and $_ -notmatch '^\s' }) | Select-Object -Last 1          # the relaunch's own last line (it may start with 'Sidebar:')
  Check 'an error after the install completed: "Switched to seat D; <step> failed: <why>", rc 1, the app IS reopened on the target, the history sync and the heartbeat still ran, .active is D, no sentinel' ($r.rc -eq 1 -and $r.out -match 'Switched to seat D; .* failed: ' -and $r.out -match 'LAUNCHED' -and (Rdf "$st\.active") -eq 'D' -and -not (Test-Path "$st\.install-failed.json") -and $r.out -match 'HISTSYNC-RAN' -and $r.out -match 'HEARTBEAT-STARTED' -and $msgLine -match 'removing the staged sidebar copies failed' -and $last -and $last -match 'failed' -and $last.Length -le 200) "rc=$($r.rc) msg=[$msgLine] last=[$last] $($r.out)"
  # an UNREADABLE existing sentinel followed by a failed install: it is kept as .unreadable-<gen>, the original backup is recorded as UNKNOWN and this attempt's backup is never called the old login
  $sc = New-Scenario 'r9e'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'
  Set-Content "$st\.install-failed.json" 'garbage { not json'
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; REAL_GEN = '1' }
  $sj = if (Test-Path "$st\.install-failed.json") { Get-Content "$st\.install-failed.json" -Raw | ConvertFrom-Json } else { $null }
  Check 'an unreadable sentinel then a failed install: the old file is kept as .unreadable-<gen> (the exact name is in unreadableKept), backupUnknown is set and backup empty, and the advice says the original backup is unknown (it does not call this attempt''s backup the old login)' ($r.rc -eq 1 -and $sj -and $sj.backupUnknown -eq $true -and -not $sj.backup -and $sj.unreadableKept -like '*install-failed.json.unreadable-*' -and (Rdf $sj.unreadableKept) -eq 'garbage { not json' -and $r.out -match 'An earlier record was unreadable \(kept as .*install-failed\.json\.unreadable-[^)]*\); its backups are not listed\.' -and $r.out -notmatch 'The old login is in') "rc=$($r.rc) $($r.out)"
  # the repair path ENTERS a seat with an unmerged pending marker: it is dismissed and reported now (never later claimed "merged")
  $sc = New-Scenario 'r9g'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'
  @{ state = 'failed'; seat = 'C'; leaving = 'D'; gen = '20261001-000000'; backup = "$st\.swap-backups\20261001-000000"; at = 1; attempts = @() } | ConvertTo-Json -Compress | Set-Content "$st\.install-failed.json"
  '{"dep":"x1","at":1,"baseline":{"gen":"b","pins":[],"manifest":{"ls":1,"idb":1},"created":{"ls":1,"idb":1}},"created":{"ls":1,"idb":1}}' | Set-Content "$st\D\sidebar-departure.json"
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = '1' }
  $mk = Get-Content "$st\D\sidebar-departure.json" -Raw | ConvertFrom-Json
  Check 'entering a seat on the repair path: its unmerged pending marker is DISMISSED ({dep, dismissed:true}, no baseline) and its edits are reported as not synced, not later as "merged"' ($r.rc -eq 0 -and $mk.dep -eq $gen -and -not $mk.baseline -and $mk.dismissed -eq $true -and $r.out -match 'Sidebar: edits on D not synced' -and (Rdf "$st\.sidebar-sync-work\$gen\report.txt") -match 'pending departure was dismissed') "rc=$($r.rc) marker=[$(Rdf "$st\D\sidebar-departure.json")] $($r.out)"
  # the same repair path with groups on and ONLY the group log lagging (the pin state merged that departure): the wording says the group edits may be pending, never that pins were lost
  $sc = New-Scenario 'r9g2'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'
  @{ state = 'failed'; seat = 'C'; leaving = 'D'; gen = '20261001-000000'; backup = "$st\.swap-backups\20261001-000000"; at = 1; attempts = @() } | ConvertTo-Json -Compress | Set-Content "$st\.install-failed.json"
  '{"dep":"x1","at":1,"baseline":{"gen":"b","pins":[],"manifest":{"ls":1,"idb":1},"created":{"ls":1,"idb":1}},"created":{"ls":1,"idb":1}}' | Set-Content "$st\D\sidebar-departure.json"
  '{"version":2,"gen":"g0","pins":[],"seats":{"D":{"dep":"x1"}}}' | Set-Content "$st\.sidebar-sync-state.json"
  '{"version":1,"head":0,"ops":[],"cursor":{},"deferred":{},"gdeps":{},"gids":{},"names":{},"dead":{},"gpending":{}}' | Set-Content "$st\.sidebar-groups-state.json"
  '{"sidebarGroups":true}' | Set-Content "$sc\rotator.local.json"
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = '1'; STUB_GROUPS = '1' }
  $mk = Get-Content "$st\D\sidebar-departure.json" -Raw | ConvertFrom-Json
  $rep = Rdf "$st\.sidebar-sync-work\$gen\report.txt"
  Check 'repair path, only the group log lagging: the marker is dismissed as before, and the report says the group edits may be pending (pins merged), not that edits were not synced' ($r.rc -eq 0 -and $mk.dismissed -eq $true -and $rep -match 'group edits on D from before its last departure may still be pending' -and $rep -match 'its pins were merged' -and $rep -notmatch 'were not synced' -and $r.out -match 'Sidebar: group edits on D pending' -and $r.out -notmatch 'edits on D not synced') "rc=$($r.rc) report=[$rep] $($r.out)"
  # groups on, and the failed switch's stage dropped group edits of the seat that was left (groups_redo in its result.json): the call sites pass the right seat and the right loss.
  # D is entered in every case; `left` is the seat that was left, `pinDep` the departure of D the pin state has (x1 = only the group log lags).
  foreach ($gc in @(
      @{ n = 'r9g3'; what = 'back into the seat that was left, its pins lost too'; left = 'D'; ns = '["D"]'; marker = $false; pinDep = 'x1'; note = 'Sidebar: edits on D not synced; install failed: see report.txt'; rep = 'pin and group edits made on D before the failed switch were not synced: switch to a seat' },
      @{ n = 'r9g4'; what = 'another seat, whose group log lags'; left = 'C'; ns = '[]'; marker = $true; pinDep = 'x1'; note = 'Sidebar: groups on D pending; groups on C not synced; see report.txt'; rep = 'group edits made on C before the failed switch were not synced: switch to a seat' },
      @{ n = 'r9g6'; what = 'another seat, whose group log lags, the left seat''s pins lost too'; left = 'C'; ns = '["C"]'; marker = $true; pinDep = 'x1'; note = 'Sidebar: groups on D pending; edits on C not synced; see report.txt'; rep = 'pin changes made on C before the failed switch were not synced: redo them; group edits made on C' },
      @{ n = 'r9g5'; what = 'another seat, whose departure nothing acknowledged'; left = 'C'; ns = '[]'; marker = $true; pinDep = 'x0'; note = 'Sidebar: edits on D, groups on C not synced; see report.txt'; rep = 'pending departure was dismissed; group edits the sync had saved are applied at the next switch, for any others switch to a seat' })) {
    $sc = New-Scenario $gc.n; $env:STUB_LOG = Join-Path $sc 'stub.log'
    $st = Join-Path $sc '.claude-app-seats'
    @{ state = 'failed'; seat = $(if ($gc.left -ceq 'D') { 'C' } else { 'D' }); leaving = $gc.left; gen = '20261001-000000'; backup = "$st\.swap-backups\20261001-000000"; at = 1; attempts = @() } | ConvertTo-Json -Compress | Set-Content "$st\.install-failed.json"
    New-Item -ItemType Directory -Path "$st\.sidebar-sync-work\20261001-000000" -Force | Out-Null
    ('{"not_synced":' + $gc.ns + ',"dismissed":[],"groups_redo":["' + $gc.left + '"]}') | Set-Content "$st\.sidebar-sync-work\20261001-000000\result.json"
    if ($gc.marker) { '{"dep":"x1","at":1,"baseline":{"gen":"b","pins":[],"manifest":{"ls":1,"idb":1},"created":{"ls":1,"idb":1}},"created":{"ls":1,"idb":1}}' | Set-Content "$st\D\sidebar-departure.json" }
    ('{"version":2,"gen":"g0","pins":[],"seats":{"D":{"dep":"' + $gc.pinDep + '"}}}') | Set-Content "$st\.sidebar-sync-state.json"
    '{"version":1,"head":0,"ops":[],"cursor":{},"deferred":{},"gdeps":{},"gids":{},"names":{},"dead":{},"gpending":{}}' | Set-Content "$st\.sidebar-groups-state.json"
    '{"sidebarGroups":true}' | Set-Content "$sc\rotator.local.json"
    $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = '1'; STUB_GROUPS = '1' }
    $rep = Rdf "$st\.sidebar-sync-work\$gen\report.txt"
    Check "repair path with dropped group edits, $($gc.what): the last line and report.txt name the seat and the loss" ($r.rc -eq 0 -and $r.out.Contains($gc.note) -and "$rep".Contains($gc.rep) -and "$rep".Contains("If you changed no groups on $($gc.left), leave the groups on $($gc.left) as they are")) "rc=$($r.rc) report=[$rep] $($r.out)"
  }
  # a sentinel that cannot be removed after a COMPLETE install: red line, and the relaunch's last line says so (200 characters at most)
  $sc = New-Scenario 'r9h'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'
  @{ state = 'failed'; seat = 'C'; leaving = 'D'; gen = '20261001-000000'; backup = "$st\.swap-backups\20261001-000000"; at = 1; attempts = @() } | ConvertTo-Json -Compress | Set-Content "$st\.install-failed.json"
  $body5 = "function Remove-Item { [CmdletBinding()] param([Parameter(Position=0)]`$Path, `$LiteralPath, [switch]`$Recurse, [switch]`$Force) if (`"`$LiteralPath`" -like '*install-failed*') { throw 'locked' }; Microsoft.PowerShell.Management\Remove-Item @PSBoundParameters }`nfunction Get-AppProcs { if (`$script:launched -or `$script:n++ -lt 1) { [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]::Zero } } }`nInvoke-SwitchRelaunch 'D'"
  $r = Invoke-Scenario $sc $body5 @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; REAL_GEN = '1'; STUB_CONFIG = '1' }
  $last = @($r.out -split "`r?`n" | Where-Object { $_.Trim() -and $_ -notmatch '^\s' }) | Select-Object -Last 1
  Check 'the sentinel cannot be removed after a complete install: a red line names --clear-install-failed and the relaunch''s last line carries it (200 characters at most)' ($r.out -match 'could not be removed: run --clear-install-failed' -and $last -match '--clear-install-failed' -and $last.Length -le 200) "rc=$($r.rc) last=[$last] $($r.out)"
  # the redo note is said ONLY when the failed gen's result.json lists the leaving seat as not synced; otherwise the changes reach the entered seat at its next switch in
  $sc = New-Scenario 'r10b'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG }
  $rjp = "$st\.sidebar-sync-work\$gen\result.json"
  $rj = Get-Content $rjp -Raw | ConvertFrom-Json -AsHashtable; $rj['not_synced'] = @('C'); $rj | ConvertTo-Json -Depth 9 | Set-Content $rjp
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; REAL_GEN = '1'; STUB_CONFIG = '1' }
  Check 'the failed gen''s result.json lists C as not synced: the retry says "redo pins made on C"' ($r.rc -eq 0 -and $r.out -match 'Sidebar: skipped \(install failed; redo pins made on C\)') "rc=$($r.rc) $($r.out)"
  # R11-1: TWO failed attempts; the stage that handled the leaving seat ran in the FIRST one, so only the first gen's result.json lists C: the retry still says "redo"
  $sc = New-Scenario 'r11a'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'
  $r1 = Invoke-Scenario $sc $body @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG }
  $sj1 = Get-Content "$st\.install-failed.json" -Raw | ConvertFrom-Json
  $r2 = Invoke-Scenario $sc $body @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; REAL_GEN = '1' }
  $sj2 = Get-Content "$st\.install-failed.json" -Raw | ConvertFrom-Json
  $rjp = "$st\.sidebar-sync-work\$($sj1.gen)\result.json"
  $rj = Get-Content $rjp -Raw | ConvertFrom-Json -AsHashtable; $rj['not_synced'] = @('C'); $rj | ConvertTo-Json -Depth 9 | Set-Content $rjp
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; REAL_GEN = '1'; STUB_CONFIG = '1' }
  Check 'two failed attempts, only the FIRST attempt''s result.json lists C as not synced: the retry still says "redo pins made on C"' (@($sj2.attempts).Count -eq 2 -and $sj2.gen -ne $sj1.gen -and $r.rc -eq 0 -and $r.out -match 'Sidebar: skipped \(install failed; redo pins made on C\)') "rc=$($r.rc) $($r.out)"
  # the same with a first departure dismissed for want of a baseline (result.json `dismissed`): also "redo"
  $sc = New-Scenario 'r11b'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'
  $r1 = Invoke-Scenario $sc $body @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG }
  $sj1 = Get-Content "$st\.install-failed.json" -Raw | ConvertFrom-Json
  $rjp = "$st\.sidebar-sync-work\$($sj1.gen)\result.json"
  $rj = Get-Content $rjp -Raw | ConvertFrom-Json -AsHashtable; $rj['dismissed'] = @('C'); $rj | ConvertTo-Json -Depth 9 | Set-Content $rjp
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; REAL_GEN = '1'; STUB_CONFIG = '1' }
  Check 'result.json `dismissed` lists C (a first departure without a baseline): the retry says "redo pins made on C"' ($r.rc -eq 0 -and $r.out -match 'redo pins made on C\)') "rc=$($r.rc) $($r.out)"
  # a repair switch REFUSED after the generation was allocated (the move-aside cannot go through) leaves the target's pending full marker exactly as it was (the dismissal comes only after a complete install)
  $sc = New-Scenario 'r10a'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'
  @{ state = 'failed'; seat = 'C'; leaving = 'D'; gen = '20261001-000000'; backup = "$st\.swap-backups\20261001-000000"; at = 1; attempts = @() } | ConvertTo-Json -Compress | Set-Content "$st\.install-failed.json"
  $mraw = '{"dep":"x1","at":1,"baseline":{"gen":"b","pins":[],"manifest":{"ls":1,"idb":1},"created":{"ls":1,"idb":1}},"created":{"ls":1,"idb":1}}'
  Set-Content "$st\D\sidebar-departure.json" $mraw -NoNewline
  $lockf = "$sc\AppData\Claude\Session Storage\marker.txt"
  $body2 = "`$fs = [IO.File]::Open('$lockf', 'Open', 'Read', 'Read')`n" + "function Get-AppProcs { if (`$script:launched -or `$script:n++ -lt 1) { [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]::Zero } } }`ntry { Invoke-SwitchRelaunch 'D' } finally { `$fs.Dispose() }"
  $r = Invoke-Scenario $sc $body2 @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG }
  Check 'a repair switch refused at the move-aside: the target''s pending full marker is untouched (the dismissal comes only after a complete install)' ($r.rc -eq 1 -and $r.out -match 'REFUSED: could not move the current login' -and (Rdf "$st\D\sidebar-departure.json") -eq $mraw) "rc=$($r.rc) marker=[$(Rdf "$st\D\sidebar-departure.json")] $($r.out)"
  # R11-3: a repair whose install FAILS after the move-aside (the dismissal is after a complete install only) leaves the target's pending full marker byte-identical
  $sc = New-Scenario 'r11c'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'
  @{ state = 'failed'; seat = 'C'; leaving = 'D'; gen = '20261001-000000'; backup = "$st\.swap-backups\20261001-000000"; at = 1; attempts = @() } | ConvertTo-Json -Compress | Set-Content "$st\.install-failed.json"
  Set-Content "$st\D\sidebar-departure.json" $mraw -NoNewline
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG }
  Check 'a repair whose install fails after the move-aside: rc 1, the sentinel stays, and the target''s pending full marker is byte-identical (not dismissed)' ($r.rc -eq 1 -and (Test-Path "$st\.install-failed.json") -and (Rdf "$st\D\sidebar-departure.json") -eq $mraw) "rc=$($r.rc) marker=[$(Rdf "$st\D\sidebar-departure.json")] $($r.out)"
  # an unreadable sentinel whose .unreadable copy cannot be made: the write-ahead REFUSES (nothing switched) and the original is never overwritten
  $sc = New-Scenario 'r10c'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'; $app = Join-Path $sc 'AppData\Claude'
  Set-Content "$st\.install-failed.json" 'garbage { original' -NoNewline
  $shadow = "function Copy-Item { [CmdletBinding()] param([Parameter(Position=0)]`$Path, [Parameter(Position=1)]`$Destination, `$LiteralPath, [switch]`$Force, [switch]`$Recurse) if (`"`$Destination`" -like '*.unreadable*') { throw 'denied' }; Microsoft.PowerShell.Management\Copy-Item @PSBoundParameters }`n"
  $r = Invoke-Scenario $sc ($shadow + "Invoke-Switch 'D'") @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG }
  Check 'the .unreadable copy fails: REFUSED (nothing was switched, live profile untouched) and the unreadable original is still there, unchanged' ($r.rc -eq 1 -and $r.out -match 'REFUSED: could not record this switch as in progress' -and (Rdf "$st\.install-failed.json") -eq 'garbage { original' -and (Rdf "$app\$ls") -eq 'live-C') "rc=$($r.rc) $($r.out)"
  # an EMPTY owner-uuid.txt (and meta.txt, .active) in an unrelated seat must not abort the switch
  $sc = New-Scenario 'r10d'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'
  New-Item -ItemType Directory -Path "$st\E" -Force | Out-Null
  [IO.File]::WriteAllText("$st\E\owner-uuid.txt", ''); [IO.File]::WriteAllText("$st\E\meta.txt", ''); [IO.File]::WriteAllText("$st\E\config.json", '{}')
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = '1' }
  Check 'an empty owner-uuid.txt / meta.txt in an unrelated seat: the switch still succeeds (no error from the empty read)' ($r.rc -eq 0 -and $r.out -match 'Switched the Claude app login to profile ''D''' -and $r.out -notmatch 'stopped on an unexpected error') "rc=$($r.rc) $($r.out)"
  # R11-6: a target whose owner-uuid.txt EXISTS but is empty is refused (not a legacy seat); a seat with NO owner-uuid.txt (legacy) is still switchable (S76 above)
  $sc = New-Scenario 'r11d'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'
  [IO.File]::WriteAllText("$st\D\owner-uuid.txt", '')
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = '1' }
  $r2 = Invoke-Scenario $sc "Invoke-SwitchRelaunch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = '1' }
  Check 'a target whose owner-uuid.txt exists but is empty is refused ("owner-uuid.txt is empty: ... re-capture"), switch and relaunch, and nothing is switched' ($r.rc -ne 0 -and $r.out -match 'owner-uuid.txt is empty' -and $r.out -notmatch 'Switched the Claude app login' -and $r2.rc -ne 0 -and $r2.out -match 'owner-uuid.txt is empty' -and $r2.out -notmatch 'LAUNCHED') "rc=$($r.rc) $($r.out) | rc2=$($r2.rc) $($r2.out)"
  # a late error in a PLAIN --switch: the tail still runs (history sync), the last line carries the note and says what to do, exit 1
  $sc = New-Scenario 'r10e'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'
  $body6 = "`$orig = `${function:Remove-DirStrict}; function Remove-DirStrict(`$p) { if (`$p -like '*sidebar-sync-work*') { `$x = `$null; `$x.Boom() } else { & `$orig `$p } }`nfunction Invoke-AppHistorySync { Write-Host 'HISTSYNC-RAN' }`nInvoke-Switch 'D'"
  $r = Invoke-Scenario $sc $body6 @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; REAL_GEN = '1' }
  $last = @($r.out -split "`r?`n" | Where-Object { $_.Trim() -and $_ -notmatch '^\s' }) | Select-Object -Last 1
  Check 'a late error in a plain --switch: exit 1, the post-install tail still ran, and the LAST line carries the note and "Now reopen" (200 characters at most)' ($r.rc -eq 1 -and $r.out -match 'HISTSYNC-RAN' -and $last -match 'failed' -and $last -match 'Now reopen' -and $last.Length -le 200 -and (Rdf "$st\.active") -eq 'D') "rc=$($r.rc) last=[$last] $($r.out)"
  # a leaving seat with no owner-uuid.txt: the sync does not read it, so no departure marker is written and its edits are reported as not synced
  $sc = New-Scenario 'r7d'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'
  Remove-Item "$st\C\owner-uuid.txt"; Set-Content "$st\C\meta.txt" 'captured=x account=c uuid=uc label=C'
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = '1' }
  $rep = Rdf "$st\.sidebar-sync-work\$gen\report.txt"
  Check 'a leaving seat with no owner-uuid.txt: no departure marker, the seat is re-captured, and the edits are reported as not synced (on the line and in report.txt, with the reason)' ($r.rc -eq 0 -and -not (Test-Path "$st\C\sidebar-departure.json") -and $r.out -match 'Sidebar: edits on C not synced' -and $rep -match 'edits on C not synced: the seat has no owner-uuid\.txt') "rc=$($r.rc) report=[$rep] $($r.out)"
  # R13-2: the FULL marker write fails after a good re-capture: the marker stays STARTED {dep} (not dismissed), and the seat is reported as not synced
  $sc = New-Scenario 'r13b'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'
  $body = '$orig = ${function:Write-DepartureMarker}; function Write-DepartureMarker($seat, $marker) { if ($marker.Contains(''baseline'')) { throw ''disk full'' }; & $orig $seat $marker @args }' + "`nInvoke-Switch 'D'"
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = '1' }
  $mk = if (Test-Path "$st\C\sidebar-departure.json") { Get-Content "$st\C\sidebar-departure.json" -Raw | ConvertFrom-Json } else { $null }
  Check 'R13-2: the full-marker write fails: the marker stays STARTED {dep} (no baseline, no dismissed) and the seat is reported as not synced' ($mk -and $mk.dep -eq $gen -and $mk.PSObject.Properties.Name -notcontains 'baseline' -and $mk.PSObject.Properties.Name -notcontains 'dismissed' -and $r.out -match 'Sidebar: edits on C not synced') "rc=$($r.rc) marker=[$mk] $($r.out)"
  # P3-3: the DISMISSED marker cannot be written (no live databases, no baseline): the STARTED marker is removed instead (no baseline = nothing to merge)
  $sc = New-Scenario 'r14a'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'
  Remove-Item -LiteralPath (Join-Path $sc 'AppData\Claude\IndexedDB') -Recurse -Force
  $body = '$orig = ${function:Write-DepartureMarker}; function Write-DepartureMarker($seat, $marker) { if ($marker.Contains(''dismissed'')) { throw ''disk full'' }; & $orig $seat $marker @args }' + "`nInvoke-Switch 'D'"
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  Check 'P3-3: the dismissed marker write fails: the STARTED marker is removed, nothing is reported as lost' (-not (Test-Path "$st\C\sidebar-departure.json") -and $r.out -notmatch 'Sidebar: edits on C not synced') "rc=$($r.rc) $($r.out)"
  # item 9: the state file exists but cannot be read: the seat counts as having a record, so it is reported, never silently dismissed
  $sc = New-Scenario 'r14b'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'
  Remove-Item -LiteralPath (Join-Path $sc 'AppData\Claude\IndexedDB') -Recurse -Force
  Set-Content "$st\.sidebar-sync-state.json" 'garbage {' -NoNewline
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  $mk = if (Test-Path "$st\C\sidebar-departure.json") { Get-Content "$st\C\sidebar-departure.json" -Raw | ConvertFrom-Json } else { $null }
  Check 'item 9: an unreadable state file: no silent dismissed marker, the seat is reported as not synced' ($mk -and $mk.PSObject.Properties.Name -notcontains 'dismissed' -and $r.out -match 'Sidebar: edits on C not synced') "rc=$($r.rc) marker=[$mk] $($r.out)"
  # P3-4: an old unmerged FULL marker is replaced, the new FULL marker cannot be written: reported as lost, NOT "from two visits merged"
  $sc = New-Scenario 'r14c'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'
  Set-Content "$st\C\sidebar-departure.json" '{"dep":"x1","at":1,"baseline":{"gen":"b","pins":[],"manifest":{"ls":1,"idb":1},"created":{"ls":1,"idb":1}},"created":{"ls":1,"idb":1}}' -NoNewline
  $body = '$orig = ${function:Write-DepartureMarker}; function Write-DepartureMarker($seat, $marker) { if ($marker.Contains(''baseline'')) { throw ''disk full'' }; & $orig $seat $marker @args }' + "`nInvoke-Switch 'D'"
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = '1' }
  Check 'P3-4: the old unmerged marker was replaced and the new FULL marker was not written: C is reported as not synced, and "two visits merged" is NOT said' ($r.out -match 'Sidebar: edits on C not synced' -and $r.out -notmatch 'two visits merged') "rc=$($r.rc) $($r.out)"
  # R12-3: a leaving seat whose owner-uuid.txt EXISTS but is empty is called "an empty owner-uuid.txt", not "no owner-uuid.txt"
  $sc = New-Scenario 'r12a'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'
  [IO.File]::WriteAllText("$st\C\owner-uuid.txt", ''); Set-Content "$st\C\meta.txt" 'captured=x account=c uuid=uc label=C'          # a seat with an empty owner file is found through meta.txt (Find-SeatByUuid), as a real one is
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = '1' }
  $rep = Rdf "$st\.sidebar-sync-work\$gen\report.txt"
  Check 'R12-3: a leaving seat with an EMPTY owner-uuid.txt: the line and report.txt say "empty owner-uuid.txt", no departure marker' ($r.rc -eq 0 -and $r.out -match 'has an empty owner-uuid\.txt' -and $rep -match 'edits on C not synced: the seat has an empty owner-uuid\.txt' -and -not (Test-Path "$st\C\sidebar-departure.json")) "rc=$($r.rc) report=[$rep] $($r.out)"
  # R12-3: --rotate skips a seat whose owner-uuid.txt is empty (one printed line), so the rotation is not stuck on a seat every switch would refuse
  $sc = New-Scenario 'r12b'
  $st = Join-Path $sc '.claude-app-seats'
  New-Item -ItemType Directory -Path "$st\E" -Force | Out-Null
  [IO.File]::WriteAllText("$st\E\config.json", '{}'); [IO.File]::WriteAllText("$st\E\owner-uuid.txt", '')
  $r = Invoke-Scenario $sc '$rs = @(Get-RotationSeats); Write-Host ("SEATS=" + ($rs -join ","))' @{}
  Check 'R12-3: Get-RotationSeats leaves out a captured seat whose owner-uuid.txt is empty, with one printed line, and keeps the others' ($r.out -match 'SEATS=C,D\b' -and $r.out -match 'Skipping seat ''E'': its owner-uuid\.txt is empty') "rc=$($r.rc) $($r.out)"
  # #91: a real Windows sharing conflict during the outgoing mirror cannot publish any of the candidate.
  $sc = New-Scenario 'partial-departure'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'; $app = Join-Path $sc 'AppData\Claude'
  'new-indexeddb-file' | Set-Content "$app\IndexedDB\https_claude.ai_0.indexeddb.leveldb\first.ldb"
  '{"dep":"old","dismissed":true}' | Set-Content "$st\C\sidebar-departure.json" -NoNewline
  $oldHash = (Get-FileHash "$st\C\sidebar-departure.json").Hash
  $body = @'
$fs = [IO.File]::Open((Join-Path $AppDir 'IndexedDB\https_claude.ai_0.indexeddb.leveldb\marker.txt'), 'Open', 'Read', 'None')
try { Invoke-Switch 'D' } finally { $fs.Dispose() }
'@
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG }
  Check '#91 outgoing copy: sharing failure stops before stage; old stash, marker and live login are intact' ($r.rc -eq 1 -and $r.out -match "REFUSED: could not re-capture 'C'.*IndexedDB" -and
    (Rdf "$st\C\$ls") -eq 'C-stash' -and (Rdf "$st\C\$idb") -eq 'C-stash' -and (Get-FileHash "$st\C\sidebar-departure.json").Hash -eq $oldHash -and
    (Rdf "$st\.active") -eq 'C' -and (Rdf "$app\$ls") -eq 'live-C' -and -not (Test-Path $env:STUB_LOG) -and
    -not (Test-Path "$st\.install-failed.json") -and -not (Test-Path "$st\.recapture-work")) "rc=$($r.rc) $($r.out)"

  # A real partial /E copy (one of two files is locked) must not count as an install.
  $sc = New-Scenario 'partial-install'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'; $app = Join-Path $sc 'AppData\Claude'
  'other D data' | Set-Content "$st\D\Network\auxiliary.txt"
  $body = @'
$fs = [IO.File]::Open((Join-Path $SeatRoot 'D\Network\marker.txt'), 'Open', 'Read', 'None')
function Get-AppProcs { if ($script:launched -or $script:n++ -lt 1) { [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]::Zero } } }
try { Invoke-SwitchRelaunch 'D' } finally { $fs.Dispose() }
'@
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  $sj = if (Test-Path "$st\.install-failed.json") { Get-Content "$st\.install-failed.json" -Raw | ConvertFrom-Json } else { $null }
  Check '#91 incoming copy: real robocopy error leaves failed record, backup and original target stash; no reopen or active-seat change' ($r.rc -eq 1 -and $sj.state -eq 'failed' -and $sj.leaving -eq 'C' -and
    $r.out -match "could not copy the login folder 'Network'" -and $r.out -match 'NOT reopened' -and $r.out -notmatch 'LAUNCHED|Switched the Claude app login' -and
    (Rdf "$st\.active") -eq 'C' -and (Rdf "$($sj.backup)\Network\marker.txt") -eq 'live-C' -and (Rdf "$st\D\Network\marker.txt") -eq 'D-stash' -and
    (Rdf "$app\Network\auxiliary.txt") -eq 'other D data' -and -not (Test-Path "$app\Network\marker.txt")) "rc=$($r.rc) $($r.out)"
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG; REAL_GEN = '1' }
  Check '#91 incoming copy: same-seat retry repairs without first mirroring the partial profile over D' ($r.rc -eq 0 -and (Rdf "$app\Network\marker.txt") -eq 'D-stash' -and
    (Rdf "$st\D\Network\marker.txt") -eq 'D-stash' -and (Rdf "$st\.active") -eq 'D' -and -not (Test-Path "$st\.install-failed.json")) "rc=$($r.rc) $($r.out)"

  # Cut only this synthetic child after the first of the two real stash renames.
  $sc = New-Scenario 'interrupted-recapture'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'; $app = Join-Path $sc 'AppData\Claude'
  '{"dep":"old"}' | Set-Content "$st\C\sidebar-departure.json" -NoNewline
  $body = @'
$orig = ${function:Move-DirAtomic}
function Move-DirAtomic($src,$dst) {
  & $orig $src $dst
  if ($dst -like '*\.recapture-work\prior') { [Environment]::Exit(73) }
}
Invoke-Switch 'D'
'@
  $r = Invoke-Scenario $sc $body @{}
  $work = "$st\.recapture-work"
  Check '#91 interrupted re-capture: old copy and record exist, no partial stash or live-profile change' ($r.rc -eq 73 -and
    -not (Test-Path "$st\C") -and (Rdf "$work\prior\$ls") -eq 'C-stash' -and (Test-Path "$work\transaction.json") -and (Test-Path "$work\next") -and
    (Rdf "$app\$ls") -eq 'live-C' -and -not (Test-Path "$st\.install-failed.json")) "rc=$($r.rc) $($r.out)"
  $r = Invoke-Scenario $sc "Invoke-Switch 'C'" @{}
  Check '#91 re-capture recovery: switching to the moved-aside seat restores its old copy and marker before target validation' ($r.rc -eq 0 -and
    $r.out -match 'Restored the saved copy' -and (Rdf "$st\C\$ls") -eq 'C-stash' -and (Rdf "$st\C\sidebar-departure.json") -eq '{"dep":"old"}' -and
    (Rdf "$app\$ls") -eq 'live-C' -and -not (Test-Path $work)) "rc=$($r.rc) $($r.out)"

  # The occupied path is not proof of a publish, even if the candidate was moved out of the work tree.
  $sc = New-Scenario 'unproven-publication'; $st = Join-Path $sc '.claude-app-seats'; $app = Join-Path $sc 'AppData\Claude'
  $r = Invoke-Scenario $sc $body @{}
  $work = Join-Path $st '.recapture-work'; $parked = Join-Path $sc 'parked-candidate'
  if ($r.rc -ne 73) { throw "Expected a process interruption before publication: $($r.rc) $($r.out)" }
  [IO.Directory]::Move("$work\next", $parked)
  New-Item -ItemType Directory -Path "$st\C" | Out-Null
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{}
  Check '#91 recovery: a recreated seat without the candidate keeps the old stash and journal' ($r.rc -eq 1 -and
    $r.out -match 'Cannot establish which re-capture copy is current' -and (Rdf "$work\prior\$ls") -eq 'C-stash' -and
    (Rdf "$parked\$ls") -eq 'live-C' -and (Test-Path "$work\transaction.json") -and (Rdf "$app\$ls") -eq 'live-C' -and
    (Rdf "$st\.active") -eq 'C' -and -not (Test-Path "$st\.install-failed.json")) "rc=$($r.rc) $($r.out)"

  # Conversely an actual second rename preserves the candidate identity across process exit.
  $sc = New-Scenario 'proven-publication'; $st = Join-Path $sc '.claude-app-seats'; $app = Join-Path $sc 'AppData\Claude'
  $publish = @'
$orig = ${function:Move-DirAtomic}
function Move-DirAtomic($src,$dst) {
  & $orig $src $dst
  if ($src -like '*\.recapture-work\next') { [Environment]::Exit(76) }
}
Invoke-Switch 'D'
'@
  $r = Invoke-Scenario $sc $publish @{}
  $work = Join-Path $st '.recapture-work'
  Check '#91 published re-capture: process exit leaves both whole copies' ($r.rc -eq 76 -and
    (Rdf "$st\C\$ls") -eq 'live-C' -and (Rdf "$work\prior\$ls") -eq 'C-stash' -and
    (Test-Path "$work\transaction.json")) "rc=$($r.rc) $($r.out)"
  $r = Invoke-Scenario $sc "Invoke-Switch 'C'" @{}
  Check '#91 published re-capture: verified identity keeps the published stash and finishes cleanup' ($r.rc -eq 0 -and
    (Rdf "$st\C\$ls") -eq 'live-C' -and (Rdf "$app\$ls") -eq 'live-C' -and
    -not (Test-Path -LiteralPath $work)) "rc=$($r.rc) $($r.out)"

  # Even a directory with the right ID must still have the published file set.
  $sc = New-Scenario 'incomplete-publication'; $st = Join-Path $sc '.claude-app-seats'
  $r = Invoke-Scenario $sc $publish @{}
  $work = Join-Path $st '.recapture-work'
  if ($r.rc -ne 76) { throw "Expected an interruption after publication: $($r.rc) $($r.out)" }
  Remove-Item -LiteralPath "$st\C\$ls"
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{}
  Check '#91 recovery: missing files in a published seat keep the previous saved copy' ($r.rc -eq 1 -and
    $r.out -match 'no longer matches the recorded file set' -and (Rdf "$work\prior\$ls") -eq 'C-stash' -and
    (Test-Path "$work\transaction.json") -and (Rdf "$st\.active") -eq 'C') "rc=$($r.rc) $($r.out)"

  # A journal left by an older build cannot establish which occupied folder is the candidate.
  $sc = New-Scenario 'legacy-recapture-record'; $st = Join-Path $sc '.claude-app-seats'
  $work = Join-Path $st '.recapture-work'
  New-Item -ItemType Directory -Path "$work\prior" -Force | Out-Null
  Set-Content -LiteralPath "$work\prior\marker.txt" -Value 'old stash' -NoNewline
  Set-Content -LiteralPath "$work\transaction.json" -Value '{"seat":"C","gen":"20261125-120000","archive":false}' -NoNewline
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{}
  Check '#91 recovery: older records without directory identity cannot authorize cleanup' ($r.rc -eq 1 -and
    $r.out -match 'no reliable directory identities' -and (Rdf "$work\prior\marker.txt") -eq 'old stash' -and
    (Test-Path "$work\transaction.json") -and (Rdf "$st\C\$ls") -eq 'C-stash') "rc=$($r.rc) $($r.out)"

  # An interrupted transaction folder is not a license to delete unrelated files.
  $sc = New-Scenario 'unknown-recapture-content'; $st = Join-Path $sc '.claude-app-seats'
  $work = Join-Path $st '.recapture-work'
  New-Item -ItemType Directory -Path "$work\next", "$work\manually-saved" -Force | Out-Null
  Set-Content -LiteralPath "$work\manually-saved\note.txt" -Value 'keep me' -NoNewline
  Set-Content -LiteralPath "$work\next\marker.txt" -Value 'candidate' -NoNewline
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{}
  Check '#91 recovery: unfamiliar contents refuse without deleting the saved file or candidate' ($r.rc -eq 1 -and
    $r.out -match 'Unexpected entry in the re-capture folder' -and (Rdf "$work\manually-saved\note.txt") -eq 'keep me' -and
    (Rdf "$work\next\marker.txt") -eq 'candidate' -and (Rdf "$st\.active") -eq 'C') "rc=$($r.rc) $($r.out)"

  # A crash while writing transaction.json can leave the writer's known temp file.
  $sc = New-Scenario 'temp-recapture-record'; $st = Join-Path $sc '.claude-app-seats'
  $work = Join-Path $st '.recapture-work'
  New-Item -ItemType Directory -Path "$work\next" -Force | Out-Null
  Set-Content -LiteralPath "$work\transaction.json.tmp" -Value '{' -NoNewline
  $r = Invoke-Scenario $sc "Invoke-Switch 'C'" @{}
  Check '#91 recovery: interrupted record write discards only the unfinished candidate' ($r.rc -eq 0 -and
    -not (Test-Path -LiteralPath $work) -and (Rdf "$st\C\$ls") -eq 'C-stash' -and (Rdf "$st\.active") -eq 'C') "rc=$($r.rc) $($r.out)"

  # Detected recreation: retain just the old sidebar pair under the existing backup retention.
  $sc = New-Scenario 'recreated-stores'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'
  '{"gen":"old","pins":[],"manifest":{"ls":1,"idb":1},"created":{"ls":1,"idb":2}}' | Set-Content "$st\C\sidebar-baseline.json"
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  $archive = "$st\.sidebar-sync-backups\$gen\before-recreation"
  Check '#91 recreated databases: the old saved pair is archived without retaining other login data' ($r.rc -eq 0 -and
    (Rdf "$archive\$ls") -eq 'C-stash' -and (Rdf "$archive\$idb") -eq 'C-stash' -and -not (Test-Path "$archive\Network") -and
    -not (Test-Path "$archive\config.json") -and (Rdf "$st\C\$ls") -eq 'live-C' -and -not (Test-Path "$st\.recapture-work")) "rc=$($r.rc) $($r.out)"
  # a live login that is no captured seat: this visit's edits will not sync, said in report.txt
  $sc = New-Scenario 'r7e'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  Set-Content "$sc\AppData\Claude\config.json" '{"lastKnownAccountUuid":"stranger"}'
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = '1' }
  $rep = Rdf "$sc\.claude-app-seats\.sidebar-sync-work\$gen\report.txt"
  Check 'the live login is no captured seat: report.txt says the edits of this visit will not sync (no baseline is written)' ($rep -match 'edits made on seat D during this visit will not sync') "report=[$rep] $($r.out)"
  # the last line keeps the ACTION text within 200 characters when LastWarn, a warning note of 80 characters and the deferred / exit-3 message all coincide: the note is the one that is cut
  foreach ($m in @('Switched to seat Personal; reopening deferred: history sync busy, open the app yourself.', 'Switched to seat Personal, but the Claude app could not be reopened; open it from the Start menu.')) {
    $script:LastWarn = $script:ClearRecordWarn; $script:SidebarNote = 'Sidebar: ' + ('x' * 71); $script:SidebarWarn = $true
    $ll = Format-LastLine $m
    Check "Format-LastLine with LastWarn + an 80-character warning note + '$($m.Substring(0, 30))...': at most 200 characters, the action text and --clear-install-failed intact" ($ll.Length -le 200 -and $ll.Contains($m) -and $ll.Contains('--clear-install-failed')) "len=$($ll.Length) [$ll]"
  }
  $script:LastWarn = ''; $script:SidebarNote = 'Sidebar: nothing to sync.'; $script:SidebarWarn = $false
  Check 'Format-LastLine without LastWarn keeps its two forms (a plain note follows the message; a warning note comes first)' ((Format-LastLine 'Done.') -eq 'Done. Sidebar: nothing to sync.')
  $script:SidebarNote = ''; $script:LastWarn = ''
  # the long-lived detached children (stage, verify, heartbeat) start in a neutral folder: the system folder, else the temp folder (not the caller's, not the seat root); the reopened app starts in its launcher's own folder (tested above)
  $script:startedWd = $null; $savedSP = ${function:Start-Process}
  function Start-Process { param($FilePath, $ArgumentList, $WindowStyle, $WorkingDirectory) $script:startedWd = $WorkingDirectory }
  [void](Start-IdleProcess @{ FilePath = 'cmd.exe'; ArgumentList = '/c exit' })
  Set-Item -Path Function:\Start-Process -Value $savedSP
  $nd = if ($env:SystemRoot) { $env:SystemRoot } else { $env:TEMP }
  Check 'Start-IdleProcess starts its child in the neutral folder (SystemRoot, else TEMP), not the seat root' ($script:startedWd -eq $nd -and $script:startedWd -ne $SeatRoot) "wd=$($script:startedWd) nd=$nd"

  # 5) stage over its time: that PID is stopped, nothing published, the checkpoint stays; the next switch consumes it (S73)
  $sc = New-Scenario 's5'; $env:STUB_LOG = Join-Path $sc 'stub.log'; $pidf = Join-Path $sc 'stub.pid'
  $t0 = Get-Date
  $r = Invoke-Scenario $sc "`$script:StageTimeoutSec = 25; Invoke-Switch 'D'" @{ STUB_MODE = 'sleep'; STUB_LOG = $env:STUB_LOG; STUB_PIDFILE = $pidf }
  $st = Join-Path $sc '.claude-app-seats'
  $spid = if (Test-Path $pidf) { [int](Rdf $pidf) } else { 0 }
  Check 'timed-out stage: the stub started (its PID is on record)' ($spid -gt 0)
  Start-Sleep -Milliseconds 500
  Check 'timed-out stage: that PID was stopped' (-not (Get-Process -Id $spid -ErrorAction SilentlyContinue)) "pid=$spid"
  if (Get-Process -Id $spid -ErrorAction SilentlyContinue) { Stop-Process -Id $spid }       # only the PID the stub wrote, and only if the check above failed
  Check 'timed-out stage: the marker is intact, the stash pair is installed and NO baseline is written (the stage left no files)' (-not (Test-Path "$st\.sidebar-sync-state.json") -and (Test-Path "$st\C\sidebar-departure.json") -and (Rdf "$sc\AppData\Claude\$ls") -eq 'D-stash' -and -not (Test-Path "$st\D\sidebar-baseline.json")) (Get-ChildItem $st -Force | Out-String)
  Check 'timed-out stage: the note says skipped with the reason, with NO path in it; the report path is on an indented line before it' ($r.out -match 'Sidebar: skipped \(the stage did not finish in 25 s\)' -and $r.out -notmatch 'in 25 s\) - see' -and $r.out -match '(?m)^  sidebar report: .*report\.txt') $r.out
  Check 'timed-out stage: no verify (no baseline)' ($r.out -notmatch 'VERIFY')

  # 6) a stage that fails (exit 1): the switch goes on with the stash pair, nothing published
  $sc = New-Scenario 's6'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'exit1'; STUB_LOG = $env:STUB_LOG }
  Check 'stage exit 1: switch completes on the stash pair, nothing published, note says the stage failed' ((Rdf "$sc\AppData\Claude\$ls") -eq 'D-stash' -and -not (Test-Path "$sc\.claude-app-seats\.sidebar-sync-state.json") -and $r.out -match 'Sidebar: skipped \(the stage failed \(exit 1\)\)') $r.out

  # 7) move-aside failure: what was moved goes back, nothing cleared, the old login is intact and the relaunch reopens it only once verified (S75)
  $sc = New-Scenario 's7'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $lockf = "$sc\AppData\Claude\Session Storage\marker.txt"
  $body = "`$fs = [IO.File]::Open('$lockf', 'Open', 'Read', 'Read')`n" + "function Get-AppProcs { if (`$script:launched -or `$script:n++ -lt 1) { [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]::Zero } } }`ntry { Invoke-SwitchRelaunch 'D' } finally { `$fs.Dispose() }"
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  $app = "$sc\AppData\Claude"; $st = "$sc\.claude-app-seats"
  Check 'move-aside fails on the second dir: the first is moved back, live login intact, nothing cleared' ($r.rc -eq 1 -and $r.out -match 'REFUSED: could not move the current login' -and (Rdf "$app\$ls") -eq 'live-C' -and (Rdf "$app\Session Storage\marker.txt") -eq 'live-C' -and (Rdf "$st\.active") -eq 'C') "rc=$($r.rc) $($r.out)"
  Check 'R20-4: the move-aside refusal (everything put back) leaves no swap backup folder behind (it would count against the 10 kept)' (@(Get-ChildItem "$st\.swap-backups" -Directory -ErrorAction SilentlyContinue).Count -eq 0) ((Get-ChildItem "$st\.swap-backups" -Force -Recurse -ErrorAction SilentlyContinue | Select-Object -ExpandProperty FullName | Out-String) + $r.out)
  Check 'move-aside refusal: the app is reopened on the old login only because it was verified intact' ($r.out -match 'LAUNCHED' -and $r.out -match 'Switch failed; relaunched the Claude app on its old login') $r.out

  # R27-2: the locked file sorts AFTER another file in the folder (shared for reading so the re-capture of C completes). Login folders are RENAMED (Move-DirAtomic), never copied and
  # deleted: the rename of Session Storage throws with nothing moved, so there is exactly ONE outcome: the clean REFUSED, exit 1, no sentinel, no backup holding a moved file, and the live Session
  # Storage tree exactly as before (both files live).
  foreach ($nm in @('s7b', 's7c')) {
    $sc = New-Scenario $nm; $env:STUB_LOG = Join-Path $sc 'stub.log'
    Set-Content -LiteralPath "$sc\AppData\Claude\Session Storage\000001.ldb" -Value 'early'
    $lockf = "$sc\AppData\Claude\Session Storage\marker.txt"
    $body = "`$fs = [IO.File]::Open('$lockf', 'Open', 'Read', 'Read')`n" + $(if ($nm -eq 's7b') { "function Get-AppProcs { if (`$script:launched -or `$script:n++ -lt 1) { [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]::Zero } } }`n" } else { '' }) + "try { " + $(if ($nm -eq 's7b') { "Invoke-SwitchRelaunch 'D'" } else { "Invoke-Switch 'D'" }) + " } finally { `$fs.Dispose() }"
    $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
    $app = "$sc\AppData\Claude"; $st = "$sc\.claude-app-seats"
    $bkFiles = @(Get-ChildItem "$st\.swap-backups" -Recurse -File -Force -ErrorAction SilentlyContinue | Where-Object { $_.Directory.Parent -and $_.Directory.Parent.Name -ne '.swap-backups' })
    $listing = ((Get-ChildItem "$st\.swap-backups" -Force -Recurse -ErrorAction SilentlyContinue | Select-Object -ExpandProperty FullName | Out-String) + $r.out)
    Check "R27-2: $nm : a locked file in Session Storage: the clean REFUSED (exit 1), no failed-install record, no moved file left in any swap backup, the live Session Storage untouched (000001.ldb and marker.txt both live)" ($r.rc -eq 1 -and $r.out -match 'REFUSED: could not move the current login' -and $r.out -notmatch 'FAILED:' -and -not (Test-Path "$st\.install-failed.json") -and $bkFiles.Count -eq 0 -and (Rdf "$app\Session Storage\marker.txt") -eq 'live-C' -and (Rdf "$app\Session Storage\000001.ldb") -eq 'early' -and (Rdf "$app\$ls") -eq 'live-C') $listing
  }

  # R31-1: a REFUSED switch (the move-aside fails on a locked file) after the stage built its staged copies: the two staged folders are removed in the finally, result.json stays
  $sc = New-Scenario 'r31a'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $lockf = "$sc\AppData\Claude\Session Storage\marker.txt"
  $body = "`$fs = [IO.File]::Open('$lockf', 'Open', 'Read', 'Read')`n" + "try { Invoke-Switch 'D' } finally { `$fs.Dispose() }"
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG }
  $gd = "$sc\.claude-app-seats\.sidebar-sync-work\$gen"
  Check 'R31-1: a REFUSED switch removes the staged Local Storage and IndexedDB copies and keeps result.json' ($r.rc -eq 1 -and $r.out -match 'REFUSED: could not move the current login' -and (Test-Path "$gd\result.json") -and -not (Test-Path "$gd\Local Storage") -and -not (Test-Path "$gd\IndexedDB")) "rc=$($r.rc) $((Get-ChildItem $gd -Force -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Name) -join ',') $($r.out)"

  # R23/R28-6: Install-SidebarPair: a final rename that throws moved nothing (nothing at the final path to remove): the function returns $false, no final folder exists and no .new is left
  $sc = New-Scenario 'r23a'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $body = "Remove-Item -LiteralPath '$sc\AppData\Claude\Local Storage', '$sc\AppData\Claude\IndexedDB' -Recurse -Force`n" +
    "function Move-DirAtomic([string]`$src, [string]`$dst) { if (`$dst -like '*\Local Storage' -and `$src -like '*.new') { throw 'locked' }; [System.IO.Directory]::Move(`$src, `$dst) }`n" +
    "`$ok = Install-SidebarPair '$sc\.claude-app-seats\D'; Write-Host ('RESULT=' + `$ok); Write-Host ('LSFINAL=' + (Test-Path -LiteralPath '$sc\AppData\Claude\Local Storage')); Write-Host ('LSNEW=' + (Test-Path -LiteralPath '$sc\AppData\Claude\Local Storage.new')); Write-Host ('IDBNEW=' + (Test-Path -LiteralPath '$sc\AppData\Claude\IndexedDB.new'))"
  $r = Invoke-Scenario $sc $body @{ STUB_LOG = $env:STUB_LOG }
  Check 'R23-3: a final rename that throws: Install-SidebarPair returns False, no final folder and no .new folder is left' ($r.out -match 'RESULT=False' -and $r.out -match 'LSFINAL=False' -and $r.out -match 'LSNEW=False' -and $r.out -match 'IDBNEW=False') $r.out

  # R21 P2-2: the app recreates a moved folder before the put-back: moving the backup into it would nest it. Now it is NOT moved, counts as not put back, and everything is kept
  # (the failed sentinel, the backup folder with its subfolder), with the repair message
  $sc = New-Scenario 'r21a'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $lockf = "$sc\AppData\Claude\Session Storage\marker.txt"
  $body = "`$fs = [IO.File]::Open('$lockf', 'Open', 'Read', 'Read')`n" +
    "function Move-DirAtomic([string]`$src, [string]`$dst) { if (`$src -like '*\AppData\Claude\Session Storage') { New-Item -ItemType Directory -Path '$sc\AppData\Claude\Local Storage' -Force | Out-Null; 'recreated' | Set-Content '$sc\AppData\Claude\Local Storage\recreated.txt' }; [System.IO.Directory]::Move(`$src, `$dst) }`n" +
    "try { Invoke-Switch 'D' } finally { `$fs.Dispose() }"
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  $app = "$sc\AppData\Claude"; $st = "$sc\.claude-app-seats"
  $bkd = @(Get-ChildItem "$st\.swap-backups" -Directory -ErrorAction SilentlyContinue)
  $sjn = if (Test-Path "$st\.install-failed.json") { Get-Content "$st\.install-failed.json" -Raw | ConvertFrom-Json } else { $null }
  Check 'R21-2: a folder recreated before the put-back is not moved into: refused with the keep-everything message, the failed sentinel kept, the backup folder kept WITH its subfolder, nothing nested' ($r.rc -eq 1 -and $r.out -match 'could not move the current login aside and could not put back: Local Storage' -and $sjn -and $sjn.state -eq 'failed' -and $bkd.Count -eq 1 -and (Test-Path "$($bkd[0].FullName)\Local Storage") -and -not (Test-Path "$app\Local Storage\Local Storage")) "rc=$($r.rc) $($r.out) bk=$($bkd.Count)"
  $printed = @([regex]::Matches($r.out, '[A-Za-z]:\\[^\s,]*\.swap-backups\\[0-9A-Za-z-]+') | ForEach-Object { $_.Value } | Select-Object -Unique)
  Check 'R27-3: every backup path the failed switch prints exists (the advice never points at a deleted folder), and at least one is printed' ($printed.Count -ge 1 -and -not @($printed | Where-Object { -not (Test-Path -LiteralPath $_) })) "$($printed -join ' | ') $($r.out)"
  # R27-1: ...and a RETRY then succeeds: every login folder (the recreated one included) is renamed into a fresh backup, the seat copy installed, the record cleared, the app reopened
  $r2 = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG; REAL_GEN = '1' }
  Check 'R27-1: after the blocked put-back, a retry switch succeeds: exit 0, the failed-install record is cleared, the live login is seat D''s, and the first backup is still there' ($r2.rc -eq 0 -and -not (Test-Path "$st\.install-failed.json") -and (Rdf "$st\.active") -eq 'D' -and (Test-Path "$($bkd[0].FullName)\Local Storage")) "rc=$($r2.rc) $($r2.out)"

  # R28-3: the rename of Local Storage goes through and the live path is recreated at once: the folder is whole in the backup, the live path is taken, so it is NOT put back: FAILED, the record kept
  # naming the backup, the app not reopened, the backup holding the original. Never "everything moved so far was put back".
  $sc = New-Scenario 'r28a'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $body = "function Move-DirAtomic([string]`$src, [string]`$dst) { [System.IO.Directory]::Move(`$src, `$dst); if (`$src -like '*\AppData\Claude\Local Storage') { New-Item -ItemType Directory -Path `$src -Force | Out-Null; 'recreated' | Set-Content (Join-Path `$src 'recreated.txt') } }`n" + "Invoke-Switch 'D'"
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  $app = "$sc\AppData\Claude"; $st = "$sc\.claude-app-seats"
  $bkd = @(Get-ChildItem "$st\.swap-backups" -Directory -ErrorAction SilentlyContinue)
  $sja = if (Test-Path "$st\.install-failed.json") { Get-Content "$st\.install-failed.json" -Raw | ConvertFrom-Json } else { $null }
  Check 'R28-3: the live path recreated right after its rename: FAILED naming Local Storage, never "put back"; the record is kept and names the backup, which holds the original; the app is not reopened' ($r.rc -eq 1 -and $r.out -match 'FAILED: could not move the current login aside and could not put back: .*Local Storage' -and $r.out -notmatch 'everything moved so far was put back' -and $r.out -notmatch 'LAUNCHED' -and $sja -and $sja.state -eq 'failed' -and $bkd.Count -eq 1 -and $sja.backup -eq $bkd[0].FullName -and (Rdf "$($bkd[0].FullName)\$ls") -eq 'live-C' -and (Test-Path "$app\Local Storage\recreated.txt")) "rc=$($r.rc) $($r.out) bk=$($bkd.Count)"
  # R28-8: the same, and the FAILED record cannot be written: the output says so and names the backup the folders not put back are whole in
  $sc = New-Scenario 'r28b'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $body = "`$origSet = `${function:Set-InstallSentinel}`nfunction Set-InstallSentinel { if (`$args[0] -eq 'failed') { return `$false }; & `$origSet @args }`n" + "function Move-DirAtomic([string]`$src, [string]`$dst) { [System.IO.Directory]::Move(`$src, `$dst); if (`$src -like '*\AppData\Claude\Local Storage') { New-Item -ItemType Directory -Path `$src -Force | Out-Null } }`n" + "Invoke-Switch 'D'"
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  $st = "$sc\.claude-app-seats"
  $bkd = @(Get-ChildItem "$st\.swap-backups" -Directory -ErrorAction SilentlyContinue)
  Check 'R28-8: the FAILED record cannot be written: the line says "the failed-install record could not be updated; the folders not put back are whole in <backup>" with the existing backup path, the app is not reopened' ($r.rc -eq 1 -and $bkd.Count -eq 1 -and $r.out.Contains("the failed-install record could not be updated; the folders not put back are whole in $($bkd[0].FullName)") -and $r.out -notmatch 'LAUNCHED') "rc=$($r.rc) $($r.out)"

  # 8) same-seat switch stages nothing and swaps nothing (it used to reload the older stash over the live profile)
  $sc = New-Scenario 's8'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $r = Invoke-Scenario $sc "Invoke-Switch 'C'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG }
  Check 'same-seat switch: live profile untouched, nothing staged, .active written, says so' ((Rdf "$sc\AppData\Claude\$ls") -eq 'live-C' -and -not (Test-Path $env:STUB_LOG) -and (Rdf "$sc\.claude-app-seats\.active") -eq 'C' -and $r.out -match 'nothing to swap' -and $r.out -match 'Sidebar: nothing to sync\.') $r.out

  # 9) the relaunch checks the live identity in both branches, its wait is bounded, the lock is released, exit 3 is kept (S68, S69, S75, S76)
  $sc = New-Scenario 's9'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $pre9 = "function Get-AppProcs { if (`$script:launched -or `$script:n++ -lt 1) { [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]::Zero } } }`nfunction Invoke-Switch { `$script:SwitchDone = `$true }`n"
  $r = Invoke-Scenario $sc ($pre9 + "Invoke-SwitchRelaunch 'D'") @{}
  Check 'switched, but the live login is not the target''s: not reopened, exit 3 (S68)' ($r.rc -eq 3 -and $r.out -notmatch 'LAUNCHED' -and $r.out -match 'could not be reopened') "rc=$($r.rc) $($r.out)"
  Check 'the seat lock is released afterwards' (-not (Test-Path "$sc\.claude-app-seats\.seat-write.lock"))
  '{"lastKnownAccountUuid":"ud"}' | Set-Content "$sc\AppData\Claude\config.json"
  $r = Invoke-Scenario $sc ($pre9 + "Invoke-SwitchRelaunch 'D'") @{}
  Check 'switched and the live login is the target''s: reopened on it' ($r.rc -eq 0 -and $r.out -match 'LAUNCHED' -and $r.out -match 'Relaunched the Claude app on seat D') "rc=$($r.rc) $($r.out)"
  $t0 = Get-Date
  $r = Invoke-Scenario $sc ($pre9 + "function Get-AppProcs { if (`$script:n++ -lt 1) { [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]::Zero } } }`nInvoke-SwitchRelaunch 'D'") @{}
  Check 'the app never appears: the wait is bounded (2 s here, 30 s in use) and exit 3 is kept' ($r.rc -eq 3 -and $r.out -match 'could not be reopened' -and $r.out -match 'LAUNCHED') "rc=$($r.rc) $($r.out)"
  $pre9r = "function Get-AppProcs { if (`$script:launched -or `$script:n++ -lt 1) { [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]::Zero } } }`nfunction Invoke-Switch { Write-Host 'REFUSED: x'; exit 1 }`n"
  $r = Invoke-Scenario $sc ($pre9r + "`$script:ProfileIntact = `$false`nInvoke-SwitchRelaunch 'D'") @{}
  Check 'refused with the old profile NOT verified intact: not reopened' ($r.rc -eq 1 -and $r.out -notmatch 'LAUNCHED' -and (@($r.out -split "`r?`n" | Where-Object { $_ -and $_ -notmatch '^\s' })[-1]) -match '^Switch failed') "rc=$($r.rc) $($r.out)"
  $r = Invoke-Scenario $sc ($pre9r + "Invoke-SwitchRelaunch 'D'") @{}
  Check 'refused and the old login is still the live one: reopened' ($r.rc -eq 1 -and $r.out -match 'LAUNCHED') "rc=$($r.rc) $($r.out)"
  # legacy capture (no owner-uuid.txt) and an empty seat chosen to reach the sign-in prompt still reopen (S76)
  $sc = New-Scenario 's9b' $true
  $r = Invoke-Scenario $sc ($pre9 + "Invoke-SwitchRelaunch 'D'") @{}
  Check 'legacy seat (no owner-uuid.txt): still reopened' ($r.rc -eq 0 -and $r.out -match 'LAUNCHED') "rc=$($r.rc) $($r.out)"
  New-Item -ItemType Directory -Path "$sc\.claude-app-seats\E" -Force | Out-Null
  $r = Invoke-Scenario $sc ($pre9 + "Invoke-SwitchRelaunch 'E'") @{}
  Check 'empty seat chosen to reach the sign-in prompt: still reopened' ($r.rc -eq 0 -and $r.out -match 'LAUNCHED') "rc=$($r.rc) $($r.out)"

  # R37-2: a plain switch INTO a seat without an owner-uuid.txt skips the sidebar stage and says why accurately (it is not a stash-login mismatch: that case is refused before anything moves)
  $sc = New-Scenario 'r37a' $true; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = '1' }
  $rep = Rdf "$sc\.claude-app-seats\.sidebar-sync-work\$gen\report.txt"
  Check 'R37-2: a switch into a seat without owner-uuid.txt: report.txt says "seat D has no owner-uuid.txt (captured before owner files; re-capture it to sync its pins)", not a stash-login mismatch' ($rep -match 'skipped: seat D has no owner-uuid\.txt \(captured before owner files; re-capture it to sync its pins\)' -and $rep -notmatch 'holds no login that matches') "rc=$($r.rc) report=[$rep] out=$($r.out)"
  Check 'R37-2: ... the note on the dashboard line says the same, and the stage was not run' ($r.out -match 'Sidebar: skipped \(seat D has no owner-uuid\.txt; re-capture it\)' -and -not (Test-Path -LiteralPath $env:STUB_LOG)) "out=$($r.out)"

  # 10) the verify spawn: both streams redirected to files, started detached through cmd.exe, and it does NOT keep the caller's stdout pipe open
  $sc = New-Scenario 's10'; $pidf = Join-Path $sc 'sleeper.pid'; New-Item -ItemType Directory -Path "$sc\.claude-app-seats\.sidebar-sync-work\$gen" -Force | Out-Null
  $body = "(Get-Process -Id `$PID).PriorityClass = 'Normal'`nfunction Start-Process { param(`$FilePath, `$ArgumentList, `$WindowStyle, `$WorkingDirectory) Write-Host `"SPAWN `$FilePath :: `$ArgumentList :: `$WindowStyle :: CLASS=`$((Get-Process -Id `$PID).PriorityClass) :: WD=`$WorkingDirectory`" }`nfunction Get-SidebarSyncCommand { @{ file = 'C:\py\python.exe'; args = @('-I', 'C:\r\sidebar-sync.py') } }`nStart-SidebarVerify 'D' '$gen'"
  $pre = (Invoke-Scenario $sc $body @{ REAL_VERIFY = '1' }).out
  $r = Invoke-Scenario $sc ($body -replace 'function Start-Process.*?\n', '') @{}
  Check 'verify spawn: cmd.exe, hidden, in the neutral folder, --verify with gen and target, stdout AND stderr redirected to files in the gen dir' ($pre -match 'SPAWN cmd.exe' -and $pre.Contains('WD=' + $(if ($env:SystemRoot) { $env:SystemRoot } else { $env:TEMP })) -and $pre -match 'CLASS=Idle' -and $pre -match 'Hidden' -and $pre -match '--verify" "--gen" "20261125-120000" "--target" "D"' -and $pre -match '> "[^"]*verify\.out"' -and $pre -match '2> "[^"]*verify\.err"') $pre
  $t0 = Get-Date
  $body2 = "function Get-SidebarSyncCommand { @{ file = 'pwsh'; args = @('-NoProfile', '-File', '$sleeper') } }`nStart-SidebarVerify 'D' '$gen'"
  $r = Invoke-Scenario $sc $body2 @{ SLEEPER_PIDFILE = $pidf; REAL_VERIFY = '1' }
  $alive = $false
  for ($i = 0; $i -lt 60 -and -not (Test-Path $pidf); $i++) { Start-Sleep -Milliseconds 500 }
  if (Test-Path $pidf) { $spid = [int](Rdf $pidf); $alive = [bool](Get-Process -Id $spid -ErrorAction SilentlyContinue); if ($alive) { Stop-Process -Id $spid } }
  Check 'verify spawn: the caller''s output pipe closed while the spawned child was still running (it holds no inherited pipe)' ($alive -and $r.out -notmatch 'not started') "alive=$alive out=$($r.out)"

  # 11) review round 1: unique generation, result identity, ONE lock for --relaunch, checks under the lock, partial installs
  $sc = New-Scenario 'r1a'
  $body = "`$script:rs = 0; function Get-Random { param(`$Maximum) `$script:rs++; if (`$script:rs -le 2) { 5 } else { 6 } }`n`$g1 = New-SwitchGen; `$g2 = New-SwitchGen; Write-Host `"GENS `$g1 `$g2`"; Write-Host ('EXIST ' + (Test-Path (Join-Path `$SidebarWork `$g1)) + ' ' + (Test-Path (Join-Path `$SidebarWork `$g2)))"
  $r = Invoke-Scenario $sc $body @{ REAL_GEN = '1' }
  $m = [regex]::Match($r.out, 'GENS (\S+) (\S+)')
  Check 'two switches in the same second get different generations, both directories created (a collision is retried)' ($m.Success -and $m.Groups[1].Value -ne $m.Groups[2].Value -and $m.Groups[1].Value -match '^\d{8}-\d{6}-[0-9a-f]{8}$' -and $r.out -match 'EXIST True True') $r.out
  $sc = New-Scenario 'r1b'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_RESULT = 'wronggen' }
  Check 'a stage result naming another generation: the staged pair is NOT installed, skipped' ((Rdf "$sc\AppData\Claude\$ls") -eq 'D-stash' -and -not (Test-Path "$sc\.claude-app-seats\.sidebar-sync-state.json") -and $r.out -match 'Sidebar: skipped \(the stage result does not belong to this switch\)') $r.out
  $sc = New-Scenario 'r1c'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; REAL_GEN = '1' }
  $gl = @(Get-ChildItem "$sc\.claude-app-seats\.sidebar-sync-work" -Directory)
  Check 'the real allocator names the work dir, the swap backup and the verify call with the same generation' ($gl.Count -eq 1 -and $gl[0].Name -match '^20\d{6}-\d{6}-[0-9a-f]{8}$' -and (Test-Path "$sc\.claude-app-seats\.swap-backups\$($gl[0].Name)") -and $r.out -match "VERIFY D $($gl[0].Name)" -and $r.out -match "sidebar gen: $($gl[0].Name)") $r.out

  # ONE seat lock from before the app is closed to after it is up again; Invoke-Switch neither takes it again nor releases it early
  $sc = New-Scenario 'r1d'
  '{"lastKnownAccountUuid":"ud"}' | Set-Content "$sc\AppData\Claude\config.json"      # the stubbed switch leaves the target's login live
  $lk = '$SeatRoot\.seat-write.lock'
  $body = "function Get-AppProcs { if (`$script:launched -or `$script:n++ -lt 1) { Write-Host ('LOCK_IN_PROCS=' + (Test-Path `"$lk`")); [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]::Zero } } }`n" +
          "function Invoke-Switch { Write-Host ('LOCK_IN_SWITCH=' + (Test-Path `"$lk`")); `$script:SwitchDone = `$true }`n" +
          "function Start-ClaudeApp { Write-Host ('LOCK_AT_LAUNCH=' + (Test-Path `"$lk`")); `$script:launched = `$true; `$true }`n" +
          "Invoke-SwitchRelaunch 'D'; Write-Host ('LOCK_AFTER=' + (Test-Path `"$lk`"))"
  $r = Invoke-Scenario $sc $body @{}
  Check 'relaunch: the lock is held while the app is looked at and closed, in the switch, at the launch and the wait, and gone afterwards' ($r.out -match 'LOCK_IN_PROCS=True' -and $r.out -match 'LOCK_IN_SWITCH=True' -and $r.out -match 'LOCK_AT_LAUNCH=True' -and $r.out -match 'LOCK_AFTER=False' -and $r.out -notmatch '=False[^`n]*LOCK_IN_SWITCH') $r.out
  $sc = New-Scenario 'r1e'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $body = "`$script:ac = 0; function Assert-Closed { `$script:ac++; if (`$script:ac -ge 2) { Write-Host 'BLOCKED-UNDER-LOCK'; exit 1 } }`nInvoke-Switch 'D'"
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG }
  Check 'the app is running by the time the lock is held: nothing is re-captured, staged, published or swapped' ($r.rc -eq 1 -and $r.out -match 'BLOCKED-UNDER-LOCK' -and (Rdf "$sc\.claude-app-seats\C\Local Storage\leveldb\marker.txt") -eq 'C-stash' -and -not (Test-Path $env:STUB_LOG) -and -not (Test-Path "$sc\.claude-app-seats\C\sidebar-departure.json") -and -not (Test-Path "$sc\.claude-app-seats\.swap-backups") -and -not (Test-Path "$sc\.claude-app-seats\.seat-write.lock")) "rc=$($r.rc) $($r.out)"
  $sc = New-Scenario 'r1f'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $body = "`$script:tc = 0; `$orig = `${function:Test-SwitchTarget}; function Test-SwitchTarget(`$l) { `$script:tc++; if (`$script:tc -ge 2) { Write-Host 'REFUSED-UNDER-LOCK'; exit 1 }; & `$orig `$l }`nInvoke-Switch 'D'"
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG }
  Check 'the target snapshot check is repeated under the lock, before anything is re-captured or staged' ($r.rc -eq 1 -and $r.out -match 'REFUSED-UNDER-LOCK' -and -not (Test-Path $env:STUB_LOG) -and (Rdf "$sc\.claude-app-seats\C\Local Storage\leveldb\marker.txt") -eq 'C-stash') "rc=$($r.rc) $($r.out)"
  $sc = New-Scenario 'r1g'
  $r = Invoke-Scenario $sc "function Assert-Closed { Write-Host 'app is running'; exit 1 }`nInvoke-SwitchRelaunch 'D'" @{}
  Check 'relaunch: the app-closed check made inside the acquired lock refuses the switch, and the lock is released afterwards' ($r.rc -eq 1 -and $r.out -match 'app is running' -and -not (Test-Path "$sc\.claude-app-seats\.seat-write.lock")) $r.out
  # the lock itself cannot be acquired (Try-EnterSeatLock returns $null): BLOCKED, exit 1, and the app is neither closed, switched nor launched
  $sc = New-Scenario 'r1g2'
  $body = "function Try-EnterSeatLock { `$null }`nfunction Close-AppGracefully { Write-Host 'CLOSE-CALLED'; `$true }`nfunction Invoke-Switch { Write-Host 'SWITCH-CALLED' }`n" +
          "function Start-ClaudeApp { Write-Host 'LAUNCH-CALLED'; `$true }`nfunction Open-ClaudeAppLocked { Write-Host 'LAUNCH-CALLED'; 'up' }`nInvoke-SwitchRelaunch 'D'"
  $r = Invoke-Scenario $sc $body @{}
  Check 'relaunch: a seat lock that cannot be acquired refuses at once (BLOCKED, exit 1): the app is not closed, nothing is switched, nothing is launched, the live login is untouched' ($r.rc -eq 1 -and $r.out -match 'BLOCKED: .*seat-write\.lock.* is held' -and $r.out -notmatch 'CLOSE-CALLED|SWITCH-CALLED|LAUNCH-CALLED|LAUNCHED' -and (Rdf "$sc\AppData\Claude\$ls") -eq 'live-C') "rc=$($r.rc) $($r.out)"

  # partial installs: the config is settled first; the baseline is written ONCE, last, only after a match or a committed config
  $sc = New-Scenario 'r1h'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $body = "`$orig = `${function:Write-JsonAtomic}; function Write-JsonAtomic(`$path, `$obj) { if (`$path -like '*sidebar-baseline.json' -and `$obj.ContainsKey('pins')) { throw 'disk full' }; & `$orig `$path `$obj }`nInvoke-Switch 'D'"
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = '1' }
  Check 'the baseline write fails AFTER the config was committed: no baseline, the note says partial (the config and the databases agree; the next departure has no baseline and is reported)' ((Rdf "$sc\AppData\Claude\claude_desktop_config.json") -eq '{"new":true}' -and -not (Test-Path "$sc\.claude-app-seats\D\sidebar-baseline.json") -and $r.out -match 'Sidebar: partial \(the baseline could not be saved\)' -and $r.out -notmatch 'VERIFY') $r.out
  # the same failed baseline write for the STASH pair (no staged copy was installed): partial too, and the reason is in report.txt
  $sc = New-Scenario 'r1h2'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  Check 'the baseline write fails for the stash pair: no baseline, the note says partial, report.txt names it, no verify' (-not (Test-Path "$sc\.claude-app-seats\D\sidebar-baseline.json") -and $r.out -match 'Sidebar: partial \(the baseline could not be saved\)' -and (Rdf "$sc\.claude-app-seats\.sidebar-sync-work\$gen\report.txt") -match 'the baseline could not be saved: disk full' -and $r.out -notmatch 'VERIFY') $r.out
  $sc = New-Scenario 'r1i'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = 'badhash' }
  Check 'a stash-pair install that needed the config and could not get it: partial, no baseline written' (-not (Test-Path "$sc\.claude-app-seats\D\sidebar-baseline.json") -and $r.out -match 'Sidebar: partial' -and $r.out -notmatch 'VERIFY') $r.out
  $sc = New-Scenario 'r1j'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = '1' }
  Check 'config committed, then the baseline written once: synced, verify scheduled' ((Rdf "$sc\AppData\Claude\claude_desktop_config.json") -eq '{"new":true}' -and (Rdf "$sc\.claude-app-seats\D\sidebar-baseline.json") -match '"created":' -and $r.out -match 'Sidebar: synced 1 pins' -and $r.out -match 'VERIFY D') $r.out

  # the config backup fails (ErrorActionPreference is Continue here, as in a plain run): the live config must NOT be replaced, nothing counts as committed
  $sc = New-Scenario 'r1k'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $body = @'
function Copy-Item { [CmdletBinding()] param([Parameter(Position=0)]$Path, [Parameter(Position=1)]$Destination, $LiteralPath, [switch]$Force, [switch]$Recurse)
  if ($Destination -like '*sidebar-sync-backups*') { Write-Error 'disk full' } else { Microsoft.PowerShell.Management\Copy-Item @PSBoundParameters } }
Invoke-Switch 'D'
'@
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = '1' }
  Check 'the config backup fails: the live config is left as it was, no baseline is written, the note says partial (never committed)' ((Rdf "$sc\AppData\Claude\claude_desktop_config.json") -eq '{"old":true}' -and -not (Test-Path "$sc\.claude-app-seats\D\sidebar-baseline.json") -and $r.out -match 'Sidebar: partial \(config not changed: disk full' -and $r.out -notmatch 'VERIFY') $r.out

  # 12) review round 2: explicit config outcome and baseline order, capture under the lock, history/heartbeat around the relaunch lock
  $sc = New-Scenario 'r2a'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = 'refused' }
  Check 'a config the stage REFUSED to read (explicit outcome, not an omitted file): not replaced, no baseline, partial, no verify' ((Rdf "$sc\AppData\Claude\claude_desktop_config.json") -eq '{"old":true}' -and -not (Test-Path "$sc\.claude-app-seats\D\sidebar-baseline.json") -and $r.out -match 'Sidebar: partial \(config not changed \(refused: config not changed \(boom\)\)\)' -and $r.out -notmatch 'VERIFY') $r.out
  $sc = New-Scenario 'r2b'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  '{"gen":"old","pins":["old"],"manifest":{"ls":1,"idb":1},"created":{"ls":1,"idb":2}}' | Set-Content "$sc\.claude-app-seats\D\sidebar-baseline.json"
  $body = "function Commit-SidebarConfig { Write-Host 'COMMIT-REACHED'; exit 5 }`nInvoke-Switch 'D'"
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = '1' }
  Check 'interrupted between the install and the baseline write (at the config commit): the OLD baseline is untouched (its created cannot match the new databases) and the config was not replaced' ($r.rc -eq 5 -and $r.out -match 'COMMIT-REACHED' -and (Rdf "$sc\.claude-app-seats\D\sidebar-baseline.json") -match '"gen":"old"' -and (Rdf "$sc\AppData\Claude\claude_desktop_config.json") -eq '{"old":true}') "rc=$($r.rc) $($r.out)"
  $sc = New-Scenario 'r2c'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = '1' }
  Check 'match/committed: the baseline is written once, at the end, after the config was replaced' ((Rdf "$sc\.claude-app-seats\D\sidebar-baseline.json") -match '"created":' -and (Rdf "$sc\AppData\Claude\claude_desktop_config.json") -eq '{"new":true}') $r.out

  # capture: every check inside the seat lock
  $sc = New-Scenario 'r2d'
  '{"lastKnownAccountUuid":"unew"}' | Set-Content "$sc\AppData\Claude\config.json"          # the live login matches no seat: the pre-lock checks of the old code passed
  $body = "`$real = `${function:Enter-SeatLock}; function Enter-SeatLock { '{""lastKnownAccountUuid"":""ud""}' | Set-Content (Join-Path `$AppDir 'config.json'); & `$real }`nInvoke-Capture 'X'"
  $r = Invoke-Scenario $sc $body @{}
  Check 'a capture queued behind a lock while the live login changes to ANOTHER seat is refused, nothing copied' ($r.rc -eq 1 -and $r.out -match "already captured as seat 'D'" -and -not (Test-Path "$sc\.claude-app-seats\X") -and -not (Test-Path "$sc\.claude-app-seats\.seat-write.lock")) "rc=$($r.rc) $($r.out)"
  $sc = New-Scenario 'r2e'
  '{"lastKnownAccountUuid":"unew"}' | Set-Content "$sc\AppData\Claude\config.json"
  $body = "`$real = `${function:Enter-SeatLock}; function Enter-SeatLock { `$script:up = `$true; & `$real }`nfunction Get-AppProcs { if (`$script:up) { [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]::Zero } } }`nInvoke-Capture 'X'"
  $r = Invoke-Scenario $sc $body @{}
  Check 'a capture queued behind a lock while the app is started is refused by the app-closed check made inside the lock' ($r.rc -eq 1 -and $r.out -match 'BLOCKED' -and -not (Test-Path "$sc\.claude-app-seats\X") -and -not (Test-Path "$sc\.claude-app-seats\.seat-write.lock")) "rc=$($r.rc) $($r.out)"
  $sc = New-Scenario 'r2f'
  '{"lastKnownAccountUuid":"unew"}' | Set-Content "$sc\AppData\Claude\config.json"
  $r = Invoke-Scenario $sc "Invoke-Capture 'X'" @{}
  Check 'an ordinary capture still works and releases the lock' ($r.rc -eq 0 -and $r.out -match "Captured current login as profile 'X'" -and (Rdf "$sc\.claude-app-seats\X\owner-uuid.txt") -eq 'unew' -and -not (Test-Path "$sc\.claude-app-seats\.seat-write.lock")) "rc=$($r.rc) $($r.out)"

  # history sync is quiet while the relaunch lock is held; the heartbeat runs after the app is up and the lock is released; a plain switch keeps today's order
  $sc = New-Scenario 'r2g'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $lk2 = '$SeatRoot\.seat-write.lock'
  $hs = "function Invoke-AppHistorySync([switch]`$Quiet) { Write-Host ('HIST quiet=' + [bool]`$Quiet + ' lock=' + (Test-Path `"$lk2`")) }`nfunction Invoke-AppSeatPublish { Write-Host ('PUBLISH lock=' + (Test-Path `"$lk2`")) }`nfunction Start-AppSeatHeartbeat { Write-Host ('PUBLISH lock=' + (Test-Path `"$lk2`")) }`n"
  $body = $hs + "function Get-AppProcs { if (`$script:launched -or `$script:n++ -lt 1) { [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]::Zero } } }`nInvoke-SwitchRelaunch 'D'"
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  Check 'relaunch: the history sync runs -Quiet inside the lock; the heartbeat runs AFTER the app is up, with the lock released' ($r.out -match 'HIST quiet=True lock=True' -and $r.out -match 'PUBLISH lock=False' -and $r.out.IndexOf('PUBLISH') -gt $r.out.IndexOf('Relaunched the Claude app') -and $r.out -notmatch 'PUBLISH lock=True') $r.out
  $sc = New-Scenario 'r2h'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $r = Invoke-Scenario $sc ($hs + "Invoke-Switch 'D'") @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  Check 'a plain --switch keeps today''s order: history sync (not quiet) then the heartbeat, before the last line' ($r.out -match 'HIST quiet=False lock=False' -and $r.out.IndexOf('HIST') -lt $r.out.IndexOf('PUBLISH') -and $r.out.IndexOf('PUBLISH') -lt $r.out.IndexOf('Now reopen')) $r.out

  # 13) round 3: F1a stash baseline when the stage is skipped/killed, F1c not-synced on the line, F1d created in the baseline, C1 history lock, C2 heartbeat, C3 in-memory result
  $sc = New-Scenario 'r3a'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'skipstage'; STUB_LOG = $env:STUB_LOG }
  Check 'F1a: a SKIPPED stage still gives the stash pair its baseline (edits made on the entered seat are not forfeited); the note says skipped' ((Rdf "$sc\.claude-app-seats\D\sidebar-baseline.json") -match '"created":' -and (Rdf "$sc\.claude-app-seats\D\sidebar-baseline.json") -match '"created":' -and $r.out -match 'Sidebar: skipped \(the sidebar state file is unreadable \(test\)\)' -and $r.out -match 'VERIFY D' -and -not (Test-Path "$sc\.claude-app-seats\.sidebar-sync-state.json")) $r.out
  $sc = New-Scenario 'r3b'; $env:STUB_LOG = Join-Path $sc 'stub.log'; $pidf = Join-Path $sc 'stub.pid'
  $r = Invoke-Scenario $sc "`$script:StageTimeoutSec = 25; Invoke-Switch 'D'" @{ STUB_MODE = 'sleep2'; STUB_LOG = $env:STUB_LOG; STUB_PIDFILE = $pidf }
  $spid = if (Test-Path $pidf) { [int](Rdf $pidf) } else { 0 }
  if ($spid -gt 0 -and (Get-Process -Id $spid -ErrorAction SilentlyContinue)) { Stop-Process -Id $spid }       # only the PID the stub wrote
  Check 'F1a: a stage KILLED at its deadline after it wrote the stash files: the stash pair goes in WITH its baseline (from stash-result.json); the note says the stage did not finish' ((Rdf "$sc\.claude-app-seats\D\sidebar-baseline.json") -match '"created":' -and -not (Test-Path "$sc\.claude-app-seats\.sidebar-sync-state.json") -and (Test-Path "$sc\.claude-app-seats\C\sidebar-departure.json") -and $r.out -match 'Sidebar: skipped \(the stage did not finish in 25 s\)') $r.out
  $sc = New-Scenario 'r3c'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_NOTSYNCED = 'C' }
  Check 'F1c/item 7: a departure that was not synced is FIRST on the last line, with no path in it; the report path is on an indented line before it' (@($r.out -split "`r?`n" | Where-Object { $_ -and $_ -notmatch '^\s' })[-1] -match '^Sidebar: edits on C not synced; synced 1 pins\. Now reopen the Claude desktop app\.$' -and $r.out -match '(?m)^  sidebar report: .*report\.txt') $r.out

  # R13-1: the SAME seat in the rotator's own list (a leaving seat with no owner file) and in the stage's not_synced: the note names it once
  $sc = New-Scenario 'r13a'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'
  Remove-Item "$st\C\owner-uuid.txt"; Set-Content "$st\C\meta.txt" 'captured=x account=c uuid=uc label=C'
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = '1'; STUB_NOTSYNCED = 'C' }
  $ln = @($r.out -split "`r?`n" | Where-Object { $_ -and $_ -notmatch '^\s' })[-1]
  Check 'R13-1: a seat in both the rotator''s lost list and the stage''s not_synced is named ONCE on the last line' ($ln -match 'edits on C not synced' -and ([regex]::Matches($ln, 'edits on')).Count -eq 1 -and ([regex]::Matches($ln, 'not synced')).Count -eq 1) "last=[$ln] $($r.out)"
  # R17 P2-1 / R19: a stage that failed after the decision (before or after its state commit) left <gen>\decision.json: its not-synced seats are on the skipped note too; a file of another target/gen or a malformed one changes nothing
  foreach ($dc in @(@('r17a', '{"target":"D","gen":"GEN","not_synced":["C"],"dismissed":[]}', $true), @('r17b', '{"target":"E","gen":"GEN","not_synced":["C"],"dismissed":[]}', $false),
                    @('r17c', '{"target":"D","gen":"OTHER","not_synced":["C"],"dismissed":[]}', $false), @('r17d', '{"target":"D","gen":"GEN","not_synced":', $false))) {
    $sc = New-Scenario $dc[0]; $env:STUB_LOG = Join-Path $sc 'stub.log'
    New-Item -ItemType Directory -Path "$sc\.claude-app-seats\.sidebar-sync-work\$gen" -Force | Out-Null
    ($dc[1] -creplace 'GEN', $gen) | Set-Content "$sc\.claude-app-seats\.sidebar-sync-work\$gen\decision.json" -NoNewline
    $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'exit1'; STUB_LOG = $env:STUB_LOG }
    $ln = @($r.out -split "`r?`n" | Where-Object { $_ -and $_ -notmatch '^\s' })[-1]
    $rep = Rdf "$sc\.claude-app-seats\.sidebar-sync-work\$gen\report.txt"
    if ($dc[2]) { Check 'R17 P2-1: a stage cut short (its state commit may not have happened): decision.json''s not-synced seat C is on the skipped note and in report.txt' ($ln -match 'Sidebar: edits on C not synced; skipped' -and $rep -match 'edits on C were not synced') "last=[$ln] report=[$rep]" }
    else { Check "R17 P2-1: decision.json that is not this switch's ($($dc[0])): the skipped note is unchanged (no `"edits on`")" ($ln -match 'Sidebar: skipped' -and $ln -notmatch 'edits on') "last=[$ln]" }
  }
  # C3: the result is validated ONCE and kept in memory; an outcome the stage did not state is never read as a match
  $sc = New-Scenario 'r3d'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $body = "`$script:rr = 0; `$orig = `${function:Read-JsonFile}; function Read-JsonFile(`$p) { if (`$p -like '*result.json' -and `$p -notlike '*stash-result.json') { `$script:rr++ }; & `$orig `$p }`nInvoke-Switch 'D'; Write-Host ('RESULT_READS=' + `$script:rr)"
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG }
  Check 'C3: result.json is read exactly once (no re-read after the install)' ($r.out -match 'RESULT_READS=1\b') $r.out
  $sc = New-Scenario 'r3e'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_NOCONFIG = '1' }
  Check 'C3: a result with NO config outcome is not a match: no baseline, partial, no verify' (-not (Test-Path "$sc\.claude-app-seats\D\sidebar-baseline.json") -and $r.out -match 'Sidebar: partial \(config not changed: the stage reported no config outcome\)' -and $r.out -notmatch 'VERIFY') $r.out
  $sc = New-Scenario 'r3f'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $body = "`$script:cnt = 0; `$orig = `${function:Read-JsonFile}; function Read-JsonFile(`$p) { if (`$p -like '*result.json' -and `$p -notlike '*stash-result.json') { `$script:cnt++; if (`$script:cnt -ge 2) { return `$null } }; & `$orig `$p }`nInvoke-Switch 'D'"
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = 'refused' }
  Check 'C3: even if a later read of result.json would fail, the refused outcome validated before the install stays refused (no baseline)' (-not (Test-Path "$sc\.claude-app-seats\D\sidebar-baseline.json") -and $r.out -match 'Sidebar: partial') $r.out

  # C1: the history lock is held across the launch and the startup wait; a busy history sync defers the reopening
  $sc = New-Scenario 'r3g'
  '{"lastKnownAccountUuid":"ud"}' | Set-Content "$sc\AppData\Claude\config.json"
  $hl = "$sc\.claude-app-seats\.sync-history.lock"
  New-Item -ItemType Directory -Path "$sc\.claude-app-seats" -Force | Out-Null
  $held = [IO.File]::Open($hl, 'OpenOrCreate', 'ReadWrite', 'None')
  try {
    $body = "`$script:HistoryLockWaitSec = 3`nfunction Get-AppProcs { if (`$script:launched -or `$script:n++ -lt 1) { [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]::Zero } } }`nfunction Invoke-Switch { `$script:SwitchDone = `$true }`nInvoke-SwitchRelaunch 'D'"
    $r = Invoke-Scenario $sc $body @{}
  } finally { $held.Dispose() }
  Check 'C1: a history sync that still holds its lock after the deadline: the app is NOT launched, last line says reopening deferred, exit 3' ($r.rc -eq 3 -and $r.out -notmatch 'LAUNCHED' -and (@($r.out -split "`r?`n" | Where-Object { $_ -and $_ -notmatch '^\s' })[-1]) -match 'Switched to seat D; reopening deferred: history sync busy') "rc=$($r.rc) $($r.out)"
  $sc = New-Scenario 'r3h'
  '{"lastKnownAccountUuid":"ud"}' | Set-Content "$sc\AppData\Claude\config.json"
  $hl2 = '$SeatRoot\.sync-history.lock'
  $body = "function Get-AppProcs { if (`$script:launched -or `$script:n++ -lt 1) { [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]::Zero } } }`nfunction Invoke-Switch { `$script:SwitchDone = `$true }`n" +
          "function Test-HistLockHeld { try { `$x = [IO.File]::Open(`"$hl2`", 'OpenOrCreate', 'ReadWrite', 'None'); `$x.Dispose(); `$false } catch { `$true } }`n" +
          "function Start-ClaudeApp { Write-Host ('HISTLOCK_AT_LAUNCH=' + (Test-HistLockHeld)); `$script:launched = `$true; `$true }`n" +
          "Invoke-SwitchRelaunch 'D'; Write-Host ('HISTLOCK_AFTER=' + (Test-HistLockHeld))"
  $r = Invoke-Scenario $sc $body @{}
  Check 'C1: the history lock is held while the app is launched and released afterwards' ($r.out -match 'HISTLOCK_AT_LAUNCH=True' -and $r.out -match 'HISTLOCK_AFTER=False' -and $r.rc -eq 0) $r.out

  # C2: the heartbeat is started off the critical path (relaunch only); the last line stays the relaunch + sidebar result
  $sc = New-Scenario 'r3i'
  '{"lastKnownAccountUuid":"ud"}' | Set-Content "$sc\AppData\Claude\config.json"
  $base = "function Get-AppProcs { if (`$script:launched -or `$script:n++ -lt 1) { [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]::Zero } } }`nfunction Invoke-Switch { `$script:SwitchDone = `$true; `$script:SidebarNote = 'Sidebar: nothing to sync.' }`nfunction Invoke-AppSeatPublish { Write-Host 'SYNC-PUBLISH-RAN' }`n"
  $r = Invoke-Scenario $sc ($base + "function Get-ScheduledTask { param(`$TaskName) if (`$TaskName -eq 'Claude app-seat heartbeat') { [pscustomobject]@{ TaskName = `$TaskName } } }`nfunction Start-ScheduledTask { param(`$TaskName) Write-Host ('HB-TASK ' + `$TaskName) }`nInvoke-SwitchRelaunch 'D'") @{ REAL_HEARTBEAT = '1' }
  Check 'C2: the existing heartbeat scheduled task is started; the publisher is NOT run synchronously; the last line is still the relaunch + sidebar result' ($r.out -match 'HB-TASK Claude app-seat heartbeat' -and $r.out -notmatch 'SYNC-PUBLISH-RAN' -and (@($r.out -split "`r?`n" | Where-Object { $_ -and $_ -notmatch '^\s' })[-1]) -match '^(Relaunched the Claude app on seat D\. Sidebar: nothing to sync\.|HB-TASK .*)$' -and $r.out.IndexOf('HB-TASK') -gt $r.out.IndexOf('Relaunched the Claude app')) $r.out
  $r = Invoke-Scenario $sc ($base + "function Get-ScheduledTask { `$null }`nfunction Start-Process { param(`$FilePath, `$ArgumentList, `$WindowStyle, [switch]`$PassThru, `$RedirectStandardOutput, `$RedirectStandardError, `$WorkingDirectory) if (`$FilePath -eq 'fake-claude.exe') { `$script:launched = `$true; Write-Host 'LAUNCHED' } else { Write-Host ('DETACHED ' + `$FilePath + ' :: ' + `$ArgumentList + ' :: WD=' + `$WorkingDirectory) } }`nInvoke-SwitchRelaunch 'D'") @{ REAL_HEARTBEAT = '1' }
  Check 'C2: with no scheduled task the publisher is started detached through cmd.exe with its output in a file, after the relaunch line' ($r.out -match 'DETACHED cmd.exe :: /d /c ".*app-seat-publish\.ps1.*> ".*\.app-seat-publish\.out" 2>&1"' -and $r.out -notmatch 'SYNC-PUBLISH-RAN' -and $r.out.Contains(' :: WD=' + $(if ($env:SystemRoot) { $env:SystemRoot } else { $env:TEMP }))) $r.out
  $sc = New-Scenario 'r3j'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $r = Invoke-Scenario $sc ("function Invoke-AppSeatPublish { Write-Host 'SYNC-PUBLISH-RAN' }`nfunction Start-AppSeatHeartbeat { Write-Host 'HEARTBEAT-STARTED' }`nInvoke-Switch 'D'") @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  Check 'C2: a plain --switch keeps today''s order: the synchronous publish, no heartbeat start' ($r.out -match 'SYNC-PUBLISH-RAN' -and $r.out -notmatch 'HEARTBEAT-STARTED') $r.out

  # 14) review round 4 and the marker design: whole-or-nothing sidebar install, reopen path, Idle children, owner check, login file copies
  # a switch whose install fails leaves the marker in place (the rotator publishes and deletes nothing)
  $sc = New-Scenario 'r4b'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $body = "`$orig = `${function:Mirror-Dir}; function Mirror-Dir(`$s, `$d) { & `$orig `$s `$d; if (`$d -like '*.new') { `$script:RobocopyRc = 8 } }`nInvoke-Switch 'D'"
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG }
  Check 'a switch whose install fails (both pairs): exit 1 and the departure marker is still there' ($r.rc -eq 1 -and $r.out -match 'FAILED: could not copy the sidebar databases' -and -not (Test-Path "$sc\.claude-app-seats\.sidebar-sync-state.json") -and (Test-Path "$sc\.claude-app-seats\C\sidebar-departure.json")) "rc=$($r.rc) $($r.out)"
  $sc = New-Scenario 'r4c'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  '{"dep":"earlier"}' | Set-Content "$sc\.claude-app-seats\C\sidebar-departure.json"      # a pending marker (the successful re-capture replaces it before the move-aside fails)
  $lockf = "$sc\AppData\Claude\Session Storage\marker.txt"
  $body = "`$fs = [IO.File]::Open('$lockf', 'Open', 'Read', 'Read')`ntry { Invoke-Switch 'D' } finally { `$fs.Dispose() }"
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  Check 'a REFUSED switch (move-aside failure) after the stage ran leaves the marker in place' ($r.rc -eq 1 -and -not (Test-Path "$sc\.claude-app-seats\.sidebar-sync-state.json") -and (Test-Path "$sc\.claude-app-seats\C\sidebar-departure.json")) "rc=$($r.rc) $($r.out)"

  # whole-or-nothing: a leftover staged file cannot survive a fallback to the stash
  $sc = New-Scenario 'r4d'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $body = "`$orig = `${function:Mirror-Dir}; function Mirror-Dir(`$s, `$d) { & `$orig `$s `$d; if (`$s -like '*sidebar-sync-work*IndexedDB*') { `$script:RobocopyRc = 8 } }`nInvoke-Switch 'D'"
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_LEFTOVER = '1' }
  $app = "$sc\AppData\Claude"
  Check 'staged IndexedDB fails (staged Local Storage carries a leftover file): the stash pair goes in whole; the leftover is NOT in the live profile; no .new directory remains' ((Rdf "$app\$ls") -eq 'D-stash' -and -not (Test-Path "$app\Local Storage\leftover.txt") -and -not (Test-Path "$app\Local Storage.new") -and -not (Test-Path "$app\IndexedDB.new") -and (Rdf "$app\$idb") -eq 'D-stash') $r.out
  Check 'the stash pair''s own baseline is written only after that install was checked' ((Rdf "$sc\.claude-app-seats\D\sidebar-baseline.json") -match '"created":' -and (Rdf "$sc\.claude-app-seats\D\sidebar-baseline.json") -match '"pins":\["stash"\]') $r.out
  $sc = New-Scenario 'r4e'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $body = "`$orig = `${function:Mirror-Dir}; function Mirror-Dir(`$s, `$d) { & `$orig `$s `$d; if (`$s -like '*sidebar-sync-work*IndexedDB*') { `$script:RobocopyRc = 8 } }`n" +
          "`$origR = `${function:Remove-DirStrict}; function Remove-DirStrict(`$p) { if (`$p -like '*Local Storage.new') { return `$false }; & `$origR `$p }`nInvoke-Switch 'D'"
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_LEFTOVER = '1' }
  Check 'a staged copy that cannot be cleaned up stops the switch (FAILED, exit 1) rather than letting the stash be installed over it: no mixed database in place' ($r.rc -eq 1 -and $r.out -match 'FAILED: could not copy the sidebar databases' -and -not (Test-Path "$sc\AppData\Claude\Local Storage\leftover.txt")) "rc=$($r.rc) $($r.out)"

  # a refused switch reopens the old login through the same history-locked path
  $sc = New-Scenario 'r4f'
  $hl = "$sc\.claude-app-seats\.sync-history.lock"
  New-Item -ItemType Directory -Path "$sc\.claude-app-seats" -Force | Out-Null
  $held = [IO.File]::Open($hl, 'OpenOrCreate', 'ReadWrite', 'None')
  try {
    $body = "`$script:HistoryLockWaitSec = 3`nfunction Get-AppProcs { if (`$script:launched -or `$script:n++ -lt 1) { [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]::Zero } } }`nfunction Invoke-Switch { Write-Host 'REFUSED: x'; exit 1 }`nInvoke-SwitchRelaunch 'D'"
    $r = Invoke-Scenario $sc $body @{}
  } finally { $held.Dispose() }
  Check 'a REFUSED switch does not reopen the old login while a history sync holds its lock (same path as a successful relaunch)' ($r.rc -eq 1 -and $r.out -notmatch 'LAUNCHED' -and $r.out -match 'history sync is still running') "rc=$($r.rc) $($r.out)"
  $sc = New-Scenario 'r4g'
  $hl2 = '$SeatRoot\.sync-history.lock'
  $body = "function Get-AppProcs { if (`$script:launched -or `$script:n++ -lt 1) { [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]::Zero } } }`nfunction Invoke-Switch { Write-Host 'REFUSED: x'; exit 1 }`n" +
          "function Test-HistLockHeld { try { `$x = [IO.File]::Open(`"$hl2`", 'OpenOrCreate', 'ReadWrite', 'None'); `$x.Dispose(); `$false } catch { `$true } }`n" +
          "function Start-ClaudeApp { Write-Host ('HISTLOCK_AT_LAUNCH=' + (Test-HistLockHeld)); `$script:launched = `$true; `$true }`nInvoke-SwitchRelaunch 'D'"
  $r = Invoke-Scenario $sc $body @{}
  Check 'a refused switch reopens the old login WITH the history lock held, and says so' ($r.out -match 'HISTLOCK_AT_LAUNCH=True' -and $r.out -match 'Switch failed; relaunched the Claude app on its old login') $r.out

  # priority: the stage child runs at BelowNormal, the other children at Idle, whatever the rotator was started at; this shell's class is restored afterwards
  $sc = New-Scenario 'r4h'; $env:STUB_LOG = Join-Path $sc 'stub.log'; $prio = Join-Path $sc 'stub.prio'
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG; STUB_PRIO_FILE = $prio }
  Check 'the stage child of a whole switch (the scenario itself at Idle) runs at BelowNormal, above other idle work' ((Rdf $prio) -eq 'BelowNormal') "prio=$(Rdf $prio) $($r.out)"
  $sc = New-Scenario 'r4i'
  $body = "(Get-Process -Id `$PID).PriorityClass = 'Normal'`nfunction Start-Process { param(`$FilePath, `$ArgumentList, `$WorkingDirectory) Write-Host ('STUB-CHILD-STARTED-AT=' + (Get-Process -Id `$PID).PriorityClass) }`nStart-IdleProcess @{ FilePath = 'x'; ArgumentList = 'y' }; Write-Host ('SHELL-AFTER=' + (Get-Process -Id `$PID).PriorityClass)"
  $r = Invoke-Scenario $sc $body @{}
  Check 'Start-IdleProcess directly: the child is launched while this shell is at Idle (a child starts at its parent''s class) and the shell''s own class (Normal here) is restored' ($r.out -match 'STUB-CHILD-STARTED-AT=Idle' -and $r.out -match 'SHELL-AFTER=Normal') $r.out

  # the stash pair's baseline: the lineage continues when the target's pending marker belongs to the baseline on disk; otherwise the stage's own baseline-stash.json
  $sc = New-Scenario 'r5a'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  '{"gen":"bX","pins":["old"],"manifest":{"ls":7,"idb":8},"dropped":["gone1"],"dropped_created":{"ls":5,"idb":6},"created":{"ls":5,"idb":6}}' | Set-Content "$sc\.claude-app-seats\D\sidebar-baseline.json"
  '{"dep":"d0","at":1,"baseline":{"gen":"bX","pins":["old"],"manifest":{"ls":7,"idb":8},"created":{"ls":5,"idb":6}},"created":{"ls":5,"idb":6}}' | Set-Content "$sc\.claude-app-seats\D\sidebar-departure.json"
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  $bl = Get-Content "$sc\.claude-app-seats\D\sidebar-baseline.json" -Raw | ConvertFrom-Json
  Check 'stash install with a matching pending marker: the lineage continues (gen, pins, manifest kept, `created` renewed) and the verifier''s `dropped` list is carried while the marker is unmerged' ($bl.gen -eq 'bX' -and $bl.pins -contains 'old' -and $bl.manifest.ls -eq 7 -and $bl.created.ls -gt 6 -and @($bl.dropped) -contains 'gone1') (Get-Content "$sc\.claude-app-seats\D\sidebar-baseline.json" -Raw)
  Check 'continuation, the marker NOT merged (no state file: stage skipped or killed): `dropped` stays and is tied to THIS activation (dropped_created = the new created), so its departure still subtracts it' ($bl.dropped_created.ls -eq $bl.created.ls -and $bl.dropped_created.idb -eq $bl.created.idb -and $bl.dropped_created.ls -gt 6) (Get-Content "$sc\.claude-app-seats\D\sidebar-baseline.json" -Raw)
  # R15-3: a drop recorded in dropped-pending.json (verify could not narrow the baseline) is carried across a stash-install continuation like `dropped`: into the list, out of `pins`
  $sc = New-Scenario 'r15a'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $st = Join-Path $sc '.claude-app-seats'
  '{"gen":"bX","pins":["old","gone2","n1","n2","n3"],"manifest":{"ls":7,"idb":8},"created":{"ls":5,"idb":6}}' | Set-Content "$st\D\sidebar-baseline.json"
  '{"dep":"d0","at":1,"baseline":{"gen":"bX","pins":["old","gone2","n1","n2","n3"],"manifest":{"ls":7,"idb":8},"created":{"ls":5,"idb":6}},"created":{"ls":5,"idb":6}}' | Set-Content "$st\D\sidebar-departure.json"
  foreach ($pj in @(@('vold', '{"target":"D","baseline_gen":"bX","created":{"ls":5,"idb":6},"dropped":["gone2"]}'),
                    @('vold2', '{"target":"D","baseline_gen":"bOTHER","created":{"ls":5,"idb":6},"dropped":["n1"]}'),          # another baseline gen
                    @('vold3', '{"target":"D","baseline_gen":"bX","created":{"ls":9,"idb":9},"dropped":["n2"]}'),              # another activation (created)
                    @('vold4', '{"target":"E","baseline_gen":"bX","created":{"ls":5,"idb":6},"dropped":["n3"]}'))) {          # another target
    New-Item -ItemType Directory -Path "$st\.sidebar-sync-work\$($pj[0])" -Force | Out-Null
    $pj[1] | Set-Content "$st\.sidebar-sync-work\$($pj[0])\dropped-pending.json"
  }
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  $bl = Get-Content "$st\D\sidebar-baseline.json" -Raw | ConvertFrom-Json
  Check 'R15-3: a pending drop of the same target + baseline gen + created is carried into `dropped` and out of `pins` at a lineage continuation, tied to the new activation' ($bl.gen -eq 'bX' -and @($bl.dropped) -contains 'gone2' -and @($bl.pins) -notcontains 'gone2' -and @($bl.pins) -contains 'old' -and $bl.dropped_created.ls -eq $bl.created.ls) (Get-Content "$st\D\sidebar-baseline.json" -Raw)
  Check 'R16-5: records for another baseline gen (vold2), another activation (vold3) and another target (vold4) are NOT folded in: their ids stay in `pins` and are not in `dropped`' (@($bl.pins) -contains 'n1' -and @($bl.pins) -contains 'n2' -and @($bl.pins) -contains 'n3' -and @($bl.dropped) -notcontains 'n1' -and @($bl.dropped) -notcontains 'n2' -and @($bl.dropped) -notcontains 'n3') (Get-Content "$st\D\sidebar-baseline.json" -Raw)
  # a state that records the target's marker (same dep, same baseline gen) as merged: the merge consumed the drop, both fields go
  foreach ($c in @(@('r5k', '{"version":2,"gen":"g0","pins":{},"seats":{"D":{"dep":"d0","base":"bX","observed":["old"]}}}', $true), @('r5l', '{"version":2,"gen":"g0","pins":{},"seats":{"D":{"dep":"older","base":"bX","observed":["old"]}}}', $false), @('r5m', '{"version":2,"gen":"g0","pins":{},"seats":{"D":{"dep":"d0"}}}', $false))) {
    $sc = New-Scenario $c[0]; $env:STUB_LOG = Join-Path $sc 'stub.log'
    '{"gen":"bX","pins":["old"],"manifest":{"ls":7,"idb":8},"dropped":["gone1"],"dropped_created":{"ls":5,"idb":6},"created":{"ls":5,"idb":6}}' | Set-Content "$sc\.claude-app-seats\D\sidebar-baseline.json"
    '{"dep":"d0","at":1,"baseline":{"gen":"bX","pins":["old"],"manifest":{"ls":7,"idb":8},"created":{"ls":5,"idb":6}},"created":{"ls":5,"idb":6}}' | Set-Content "$sc\.claude-app-seats\D\sidebar-departure.json"
    $c[1] | Set-Content "$sc\.claude-app-seats\.sidebar-sync-state.json"
    $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
    $bl = Get-Content "$sc\.claude-app-seats\D\sidebar-baseline.json" -Raw | ConvertFrom-Json
    if ($c[2]) { Check 'continuation, the marker (same dep and baseline gen) IS merged in the state: the drop is consumed, `dropped` and `dropped_created` are removed, the lineage continues' ($bl.gen -eq 'bX' -and -not ($bl.PSObject.Properties.Name -contains 'dropped') -and -not ($bl.PSObject.Properties.Name -contains 'dropped_created')) (Get-Content "$sc\.claude-app-seats\D\sidebar-baseline.json" -Raw) }
    else { Check "continuation, state $($c[0]) does not show this marker as merged (another dep, or only dismissed): the drop is kept for this activation" ($bl.gen -eq 'bX' -and @($bl.dropped) -contains 'gone1' -and $bl.dropped_created.ls -eq $bl.created.ls) (Get-Content "$sc\.claude-app-seats\D\sidebar-baseline.json" -Raw) }
  }
  # an unmerged continuation: a pin the installed stash already holds (the stub's stash holds "stash") is no longer `dropped`; what is left stays tied to this activation
  foreach ($c in @(@('r5n', '["stash","gone1"]'), @('r5o', '["stash"]'))) {
    $sc = New-Scenario $c[0]; $env:STUB_LOG = Join-Path $sc 'stub.log'
    ('{"gen":"bX","pins":["old"],"manifest":{"ls":7,"idb":8},"dropped":' + $c[1] + ',"dropped_created":{"ls":5,"idb":6},"created":{"ls":5,"idb":6}}') | Set-Content "$sc\.claude-app-seats\D\sidebar-baseline.json"
    '{"dep":"d0","at":1,"baseline":{"gen":"bX","pins":["old"],"manifest":{"ls":7,"idb":8},"created":{"ls":5,"idb":6}},"created":{"ls":5,"idb":6}}' | Set-Content "$sc\.claude-app-seats\D\sidebar-departure.json"
    $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
    $bl = Get-Content "$sc\.claude-app-seats\D\sidebar-baseline.json" -Raw | ConvertFrom-Json
    if ($c[0] -eq 'r5n') { Check 'unmerged continuation: a dropped pin that the installed stash holds leaves `dropped` and goes back into `pins` (once, no duplicate); the other stays, tied to the new activation' ((@($bl.dropped) -join ',') -eq 'gone1' -and $bl.dropped_created.ls -eq $bl.created.ls -and (@($bl.pins) -ccontains 'stash') -and (@($bl.pins) -ccontains 'old') -and @($bl.pins).Count -eq 2) (Get-Content "$sc\.claude-app-seats\D\sidebar-baseline.json" -Raw) }
    else { Check 'unmerged continuation: when every dropped pin is held by the installed stash, `dropped` and `dropped_created` are removed' ($bl.gen -eq 'bX' -and -not ($bl.PSObject.Properties.Name -contains 'dropped') -and -not ($bl.PSObject.Properties.Name -contains 'dropped_created') -and (@($bl.pins) -ccontains 'stash')) (Get-Content "$sc\.claude-app-seats\D\sidebar-baseline.json" -Raw) }
  }
  $sc = New-Scenario 'r5d2'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  '{"gen":"bX","pins":["old"],"manifest":{"ls":7,"idb":8},"created":{"ls":5,"idb":6}}' | Set-Content "$sc\.claude-app-seats\D\sidebar-baseline.json"
  '{"dep":"d0","at":1,"baseline":{"gen":"bX","pins":["old"],"manifest":{"ls":7,"idb":8},"created":{"ls":5,"idb":6}},"created":{"ls":5,"idb":6}}' | Set-Content "$sc\.claude-app-seats\D\sidebar-departure.json"
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG; STUB_MARKER_REJECTED = '1' }
  $bl = Get-Content "$sc\.claude-app-seats\D\sidebar-baseline.json" -Raw | ConvertFrom-Json
  Check 'stash install whose marker the STAGE rejected (marker_ok false, e.g. its manifest is newer than the stash''s): the lineage is NOT continued, baseline-stash.json is used' ($bl.gen -ne 'bX' -and $bl.pins -contains 'stash' -and $bl.manifest.ls -eq 1) (Get-Content "$sc\.claude-app-seats\D\sidebar-baseline.json" -Raw)
  $sc = New-Scenario 'r5b'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  '{"gen":"bX","pins":["old"],"manifest":{"ls":7,"idb":8},"created":{"ls":5,"idb":6}}' | Set-Content "$sc\.claude-app-seats\D\sidebar-baseline.json"
  '{"dep":"d0","at":1,"baseline":{"gen":"bX","pins":["old"],"manifest":{"ls":7,"idb":8},"created":{"ls":5,"idb":6}},"created":{"ls":99,"idb":99}}' | Set-Content "$sc\.claude-app-seats\D\sidebar-departure.json"
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  $bl = Get-Content "$sc\.claude-app-seats\D\sidebar-baseline.json" -Raw | ConvertFrom-Json
  Check 'stash install whose pending marker does NOT match its baseline (created differs): the stage''s own baseline-stash.json is used instead' ($bl.gen -ne 'bX' -and $bl.pins -contains 'stash' -and $bl.created.ls -gt 6) (Get-Content "$sc\.claude-app-seats\D\sidebar-baseline.json" -Raw)
  $sc = New-Scenario 'r5c'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  $bl = Get-Content "$sc\.claude-app-seats\D\sidebar-baseline.json" -Raw | ConvertFrom-Json
  Check 'stash install with no marker at all: baseline-stash.json plus created' ($bl.pins -contains 'stash' -and $bl.created.ls -gt 0) (Get-Content "$sc\.claude-app-seats\D\sidebar-baseline.json" -Raw)

  # the GROUP fields of a continued lineage (agent-dashboard #10, fix round 1): the stash baseline's six fields only for an ACKNOWLEDGED departure; otherwise the previous baseline's stay
  foreach ($c in @(@('r5g1', 'acked', '"d0"', '{"gen":"bX","pins":["old"],"manifest":{"ls":7,"idb":8},"created":{"ls":5,"idb":6}}'),
                   @('r5g2', 'unacked', '"dZ"', '{"gen":"bX","pins":["old"],"manifest":{"ls":7,"idb":8},"created":{"ls":5,"idb":6},"g":{"S":{"groups":{"go":{"name":"old","pos":0}},"assign":{}}},"gscope":"S","gconf":{"S":true},"gconfirmed":true,"gtouched":{"S":{"gids":["go"]}},"gdisp":{}}'),
                   @('r5g3', 'acked-with-prior-groups', '"d0"', '{"gen":"bX","pins":["old"],"manifest":{"ls":7,"idb":8},"created":{"ls":5,"idb":6},"g":{"S":{"groups":{"go":{"name":"old","pos":0}},"assign":{}}},"gscope":"S","gconf":{"S":true},"gconfirmed":true,"gtouched":{"S":{"gids":["go"]}},"gdisp":{"S":{}}}'))) {
    $sc = New-Scenario $c[0]; $env:STUB_LOG = Join-Path $sc 'stub.log'; $st = Join-Path $sc '.claude-app-seats'
    $c[3] | Set-Content "$st\D\sidebar-baseline.json"
    ('{"dep":"d0","at":1,"baseline":' + $c[3] + ',"created":{"ls":5,"idb":6}}') | Set-Content "$st\D\sidebar-departure.json"
    ('{"version":1,"head":0,"ops":[],"cursor":{},"deferred":{},"gdeps":{"D":' + $c[2] + '},"gids":{},"names":{},"dead":{},"gpending":{}}') | Set-Content "$st\.sidebar-groups-state.json"
    '{"sidebarGroups":true}' | Set-Content "$sc\rotator.local.json"
    $r = Invoke-Scenario $sc ("`$script:RotatorLocalJson = '$sc\rotator.local.json'`nInvoke-Switch 'D'") @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG; STUB_GROUPS = '1' }
    $bl = Get-Content "$st\D\sidebar-baseline.json" -Raw | ConvertFrom-Json -AsHashtable
    $pinsKept = ($bl['gen'] -eq 'bX' -and @($bl['pins']) -contains 'old' -and $bl['manifest']['ls'] -eq 7 -and $bl['created']['ls'] -gt 0)
    if ($c[1] -eq 'acked') { Check 'groups, continued lineage, departure ACKNOWLEDGED: the stash baseline''s six group fields are copied in (gconf reset to false); gen, pins, manifest are the old lineage''s; a pin-only old baseline still produces a baseline' ($pinsKept -and $bl['g'].ContainsKey('S') -and $bl['g']['S']['groups'].ContainsKey('gs') -and $bl['gconf']['S'] -eq $false -and $bl['gconfirmed'] -eq $false -and $bl.ContainsKey('gtouched') -and $bl.ContainsKey('gscope')) (Get-Content "$st\D\sidebar-baseline.json" -Raw) }
    elseif ($c[1] -eq 'unacked') { Check 'groups, continued lineage, departure NOT acknowledged: the PREVIOUS baseline''s group fields stay (so its edits are still a delta at the next departure); gconf reset to false; touched / scope as they were' ($pinsKept -and $bl['g']['S']['groups'].ContainsKey('go') -and -not $bl['g']['S']['groups'].ContainsKey('gs') -and $bl['gconf']['S'] -eq $false -and $bl['gconfirmed'] -eq $false -and $bl['gscope'] -eq 'S' -and $bl['gtouched']['S']['gids'][0] -eq 'go') (Get-Content "$st\D\sidebar-baseline.json" -Raw) }
    else { Check 'groups, continued lineage, ACKNOWLEDGED with an older group part: the stash baseline replaces it (touched / disputed lists reset)' ($pinsKept -and $bl['g']['S']['groups'].ContainsKey('gs') -and -not $bl['g']['S']['groups'].ContainsKey('go') -and $bl['gscope'] -eq $null -and $bl['gtouched'].Count -eq 0 -and $bl['gdisp'].Count -eq 0) (Get-Content "$st\D\sidebar-baseline.json" -Raw) }
  }
  $sc = New-Scenario 'r5g4'; $env:STUB_LOG = Join-Path $sc 'stub.log'; $st = Join-Path $sc '.claude-app-seats'
  '{"gen":"bX","pins":["old"],"manifest":{"ls":7,"idb":8},"created":{"ls":5,"idb":6}}' | Set-Content "$st\D\sidebar-baseline.json"
  '{"dep":"d0","at":1,"baseline":{"gen":"bX","pins":["old"],"manifest":{"ls":7,"idb":8},"created":{"ls":5,"idb":6}},"created":{"ls":5,"idb":6}}' | Set-Content "$st\D\sidebar-departure.json"
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG; STUB_GROUPS = '1' }
  $bl = Get-Content "$st\D\sidebar-baseline.json" -Raw | ConvertFrom-Json -AsHashtable
  Check 'groups OFF: a continued lineage carries no group field at all (exactly the pin sync)' ($bl['gen'] -eq 'bX' -and -not $bl.ContainsKey('g') -and -not $bl.ContainsKey('gconf')) (Get-Content "$st\D\sidebar-baseline.json" -Raw)

  # The switch was on earlier. A pin-only continued lineage neither erases nor invalidates the earlier group confirmation.
  $sc = New-Scenario 'r5g6-off'; $env:STUB_LOG = Join-Path $sc 'stub.log'; $st = Join-Path $sc '.claude-app-seats'
  $prior = '{"gen":"bX","pins":["old"],"manifest":{"ls":7,"idb":8},"created":{"ls":5,"idb":6},"g":{"S":{"groups":{},"assign":{}}},"gconf":{"S":true},"gconfirmed":true}'
  $prior | Set-Content "$st\D\sidebar-baseline.json"
  ('{"dep":"d0","at":1,"baseline":' + $prior + ',"created":{"ls":5,"idb":6}}') | Set-Content "$st\D\sidebar-departure.json"
  '{"sidebarGroups":false}' | Set-Content "$sc\rotator.local.json"
  $r = Invoke-Scenario $sc ("`$script:RotatorLocalJson = '$sc\rotator.local.json'`nInvoke-Switch 'D'") @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG; STUB_GROUPS = '1' }
  $bl = Get-Content "$st\D\sidebar-baseline.json" -Raw | ConvertFrom-Json -AsHashtable
  Check 'groups OFF: a continued lineage preserves prior confirmations' ($r.rc -eq 0 -and $bl['gen'] -eq 'bX' -and $bl['created']['ls'] -ne 5 -and $bl['gconf']['S'] -eq $true -and $bl['gconfirmed'] -eq $true) (Get-Content "$st\D\sidebar-baseline.json" -Raw)

  # a group error the stage survived (result.gerror): the pins synced, the last line is a WARNING, not the clean "synced N pins."
  $sc = New-Scenario 'r5g5'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'staged'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = '1'; STUB_GERROR = '1' }
  Check 'a group error the stage survived: the last line says "synced 1 pins; groups skipped (see report)." (a warning), never the clean "synced 1 pins."' ((@($r.out -split "`r?`n" | Where-Object { $_ -and $_ -notmatch '^\s' })[-1]) -match 'Sidebar: synced 1 pins; groups skipped \(see report\)\. Now reopen') $r.out

  # an owner's login must be live after the install; the login file copies must succeed
  $sc = New-Scenario 'r5d'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $body = "`$origI = `${function:Install-SidebarPair}; function Install-SidebarPair(`$f) { `$ok = & `$origI `$f; Set-Content (Join-Path `$AppDir 'config.json') '{`"lastKnownAccountUuid`":`"zz`"}'; `$ok }`nInvoke-Switch 'D'"
  $r = Invoke-Scenario $sc $body @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  Check 'after the install the live login is not the owner''s account: FAILED, exit 1, nothing marked as switched (.active unchanged)' ($r.rc -eq 1 -and $r.out -match 'is not the account of seat .D.' -and (Rdf "$sc\.claude-app-seats\.active") -eq 'C' -and -not (Test-Path "$sc\.claude-app-seats\D\sidebar-baseline.json")) "rc=$($r.rc) $($r.out)"
  $sc = New-Scenario 'r5e'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $shadow = "function Copy-Item { [CmdletBinding()] param([Parameter(Position=0)]`$Path, [Parameter(Position=1)]`$Destination, `$LiteralPath, [switch]`$Force, [switch]`$Recurse) if (`"`$Destination`" -like '*swap-backups*config.json') { throw 'access denied' }; Microsoft.PowerShell.Management\Copy-Item @PSBoundParameters }`n"
  $r = Invoke-Scenario $sc ($shadow + "Invoke-Switch 'D'") @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  Check 'the backup copy of config.json fails: REFUSED before anything is moved (exit 1, live login untouched)' ($r.rc -eq 1 -and $r.out -match 'REFUSED: could not back up the current login' -and (Rdf "$sc\AppData\Claude\$ls") -eq 'live-C') "rc=$($r.rc) $($r.out)"
  Check 'R21-4: the refused login-file backup leaves no swap backup folder behind' (@(Get-ChildItem "$sc\.claude-app-seats\.swap-backups" -Directory -ErrorAction SilentlyContinue).Count -eq 0) ((Get-ChildItem "$sc\.claude-app-seats\.swap-backups" -Force -Recurse -ErrorAction SilentlyContinue | Out-String))
  $sc = New-Scenario 'r5f'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $shadow = "function Copy-Item { [CmdletBinding()] param([Parameter(Position=0)]`$Path, [Parameter(Position=1)]`$Destination, `$LiteralPath, [switch]`$Force, [switch]`$Recurse) if (`"`$Destination`" -like '*AppData*Claude*config.json' -and `"`$Path`" -like '*claude-app-seats*D*') { throw 'access denied' }; Microsoft.PowerShell.Management\Copy-Item @PSBoundParameters }`n"
  $r = Invoke-Scenario $sc ($shadow + "Invoke-Switch 'D'") @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  Check 'the apply copy of config.json fails: FAILED naming the backup, exit 1, .active unchanged' ($r.rc -eq 1 -and $r.out -match 'FAILED: could not copy the login file config.json' -and $r.out -match 'swap-backups' -and (Rdf "$sc\.claude-app-seats\.active") -eq 'C') "rc=$($r.rc) $($r.out)"
  $sc = New-Scenario 'r5g'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $shadow = "function Copy-Item { [CmdletBinding()] param([Parameter(Position=0)]`$Path, [Parameter(Position=1)]`$Destination, `$LiteralPath, [switch]`$Force, [switch]`$Recurse) if (`"`$Destination`" -like '*.recapture-work*next*config.json') { throw 'access denied' }; Microsoft.PowerShell.Management\Copy-Item @PSBoundParameters }`n"
  $r = Invoke-Scenario $sc ($shadow + "Invoke-Switch 'D'") @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  Check 'the re-capture copy of the leaving login''s config.json fails: REFUSED BEFORE the /MIR of the databases, nothing switched' ($r.rc -eq 1 -and $r.out -match 'REFUSED: could not re-capture' -and (Rdf "$sc\.claude-app-seats\C\$ls") -eq 'C-stash' -and (Rdf "$sc\.claude-app-seats\.active") -eq 'C') "rc=$($r.rc) $($r.out)"

  # the sidebar note on the last line is capped (the full reason is in report.txt)
  $sc = New-Scenario 'r5h'
  $r = Invoke-Scenario $sc "Set-SidebarNote ('Sidebar: partial (' + ('x' * 200) + ')') `$null ''; Write-Host ('NOTELEN=' + `$script:SidebarNote.Length); Write-Host ('WARN=' + `$script:SidebarWarn)" @{}
  Check 'a long sidebar note is cut to 80 characters (and still counts as a warning)' ($r.out -match 'NOTELEN=80' -and $r.out -match 'WARN=True') $r.out
  # report.txt keeps EVERY line: the config outcome is appended to it before the note's own report line is written
  $sc = New-Scenario 'r5i'; $gd = "$sc\.claude-app-seats\.sidebar-sync-work\$gen"
  $r = Invoke-Scenario $sc ("New-Item -ItemType Directory -Path '$gd' -Force | Out-Null; Set-Content '$gd\report.txt' 'config line'; Set-SidebarNote 'Sidebar: skipped (x)' '$gd' 'skipped: the reason'; Set-SidebarNote 'Sidebar: skipped (x)' '$gd' 'skipped: the reason'") @{}
  Check 'Set-SidebarNote appends its report line to an existing report.txt (once, however often it runs)' (((@(Get-Content "$gd\report.txt")) -join '|') -eq 'config line|skipped: the reason') ((@(Get-Content "$gd\report.txt")) -join '|')
  $sc = New-Scenario 'r5j'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'exit1late'; STUB_LOG = $env:STUB_LOG; STUB_CONFIG = 'badhash' }
  $rl = @(Get-Content "$sc\.claude-app-seats\.sidebar-sync-work\$gen\report.txt") -join '|'
  Check 'a stage that fails after its stash files, with a config that cannot be committed: report.txt holds BOTH the config reason and "skipped: the stage failed"' ($rl -match 'config not changed' -and $rl -match 'skipped: the stage failed \(exit 1\)') "$rl  $($r.out)"
  # r6 (1a): the STARTED marker cannot be written -> nothing of the seat is mirrored: its stash and its old marker stay, the line says not synced
  $sc = New-Scenario 'r6a'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  '{"dep":"old1","at":1,"baseline":{"gen":"b","pins":["p"],"created":{"ls":1,"idb":2}},"created":{"ls":3,"idb":4}}' | Set-Content "$sc\.claude-app-seats\C\sidebar-departure.json"
  $before = Rdf "$sc\.claude-app-seats\C\sidebar-departure.json"
  $r = Invoke-Scenario $sc "function Write-DepartureMarker(`$seat, `$m) { throw 'disk full' }`nInvoke-Switch 'D'" @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  Check 'a failed departure marker preserves the live login and stash' ($r.rc -eq 1 -and (Rdf "$sc\.claude-app-seats\C\$ls") -eq 'C-stash' -and (Rdf "$sc\.claude-app-seats\C\sidebar-departure.json") -eq $before -and $r.out -match 'Departure marker failed' -and (Rdf "$sc\AppData\Claude\$ls") -eq 'live-C') "rc=$($r.rc) $($r.out)"

  # r6 (1b): replacing a FULL marker the state has not merged folds two visits into one delta: the line warns
  $sc = New-Scenario 'r6b'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  '{"dep":"old1","at":1,"baseline":{"gen":"b","pins":["p"],"created":{"ls":1,"idb":2}},"created":{"ls":3,"idb":4}}' | Set-Content "$sc\.claude-app-seats\C\sidebar-departure.json"
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  Check 'an unmerged marker replaced at the next departure: "edits on C from two visits merged; check its pins" leads the line' ($r.rc -eq 0 -and $r.out -match 'Sidebar: edits on C from two visits merged; check its pins') "rc=$($r.rc) $($r.out)"
  $sc = New-Scenario 'r6c'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  '{"dep":"old1","at":1,"baseline":{"gen":"b","pins":["p"],"created":{"ls":1,"idb":2}},"created":{"ls":3,"idb":4}}' | Set-Content "$sc\.claude-app-seats\C\sidebar-departure.json"
  '{"version":2,"gen":"x","pins":[],"seats":{"C":{"dep":"old1"}}}' | Set-Content "$sc\.claude-app-seats\.sidebar-sync-state.json"
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  Check 'a marker the state already merged is replaced without the two-visits warning' ($r.rc -eq 0 -and $r.out -notmatch 'two visits') "rc=$($r.rc) $($r.out)"

  # r6 (2): a stash-lineage switch (the baseline keeps an older gen) writes the install record and IS verified
  $sc = New-Scenario 'r6d'; $env:STUB_LOG = Join-Path $sc 'stub.log'
  '{"gen":"bX","pins":["old"],"manifest":{"ls":7,"idb":8},"created":{"ls":5,"idb":6}}' | Set-Content "$sc\.claude-app-seats\D\sidebar-baseline.json"
  '{"dep":"d0","at":1,"baseline":{"gen":"bX","pins":["old"],"manifest":{"ls":7,"idb":8},"created":{"ls":5,"idb":6}},"created":{"ls":5,"idb":6}}' | Set-Content "$sc\.claude-app-seats\D\sidebar-departure.json"
  $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'stash'; STUB_LOG = $env:STUB_LOG }
  $bl = Get-Content "$sc\.claude-app-seats\D\sidebar-baseline.json" -Raw | ConvertFrom-Json
  $ij = Get-Content "$sc\.claude-app-seats\.sidebar-sync-work\$gen\install.json" -Raw | ConvertFrom-Json
  Check 'stash-lineage switch: the baseline keeps gen bX, the install record carries THIS gen, the installed pair''s pins and the baseline''s created, and the verifier is started for it' ($bl.gen -eq 'bX' -and $ij.gen -eq $gen -and $ij.target -eq 'D' -and $ij.pair -eq 'stash' -and $ij.pins -contains 'stash' -and $ij.created.ls -eq $bl.created.ls -and $r.out -match "VERIFY D $gen") "rc=$($r.rc) $($r.out)"

  # r6 (3): a known-owner target without a readable config.json holding the owner's uuid is refused BEFORE anything moves
  foreach ($case in @('missing', 'noaccount', 'unreadable')) {
    $sc = New-Scenario "r6e$case"
    $cj = "$sc\.claude-app-seats\D\config.json"
    if ($case -eq 'missing') { Remove-Item -LiteralPath $cj } elseif ($case -eq 'noaccount') { '{"other":1}' | Set-Content $cj } else { 'not json {' | Set-Content $cj }
    $r = Invoke-Scenario $sc "Invoke-Switch 'D'" @{ STUB_MODE = 'stash' }
    Check "preflight ($case config.json of a known-owner target): REFUSED before the move, live login and backups untouched" ($r.rc -eq 1 -and $r.out -match 'REFUSED: seat .D. has no readable config.json' -and (Rdf "$sc\AppData\Claude\$ls") -eq 'live-C' -and -not (Test-Path "$sc\.claude-app-seats\.swap-backups\$gen") -and (Rdf "$sc\.claude-app-seats\C\$ls") -eq 'C-stash') "rc=$($r.rc) $($r.out)"
  }
} catch {
  $fail++; Write-Host "  FAIL  the test run stopped early: $($_.Exception.Message)" -ForegroundColor Red     # an aborted run is never 'all passed'
} finally {
  try {
    # One variable that will not restore must not stop the rest, but it is reported and fails the run.
    $unrestored = @()
    foreach ($k in @(Get-ChildItem Env: | ForEach-Object Name)) {
      if (-not $k.StartsWith('=') -and -not $envSnap.ContainsKey($k)) {
        try { Remove-Item -LiteralPath "Env:\$k" -ErrorAction Stop } catch { $unrestored += $k }
      }
    }
    foreach ($k in $envSnap.Keys) {
      try { Set-Item -LiteralPath "Env:\$k" -Value $envSnap[$k] -ErrorAction Stop } catch { $unrestored += $k }
    }
    if ($unrestored.Count) { $fail++; Write-Host "  FAIL  environment not restored: $($unrestored -join ', ')" -ForegroundColor Red }
  } finally {
    Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
  }
}
if ($fail) { Write-Host "$fail FAILED" -ForegroundColor Red; exit 1 }
Write-Host 'test-app-relaunch: all passed' -ForegroundColor Green
