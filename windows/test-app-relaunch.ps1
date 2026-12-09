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
  function Start-Process { param($FilePath, $ArgumentList) $script:started += , @($FilePath, @($ArgumentList)) }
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
`$script:n = 0
function Get-AppProcs { `$script:n++; if (`$script:n -eq 1) { [pscustomobject]@{ Id = 7 } } }
function Send-AppEndSession { 1 }
function Start-Process { param(`$FilePath) Write-Host "LAUNCHED `$FilePath" }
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
`$script:n = 0
function Get-AppProcs { `$script:n++; if (`$script:n -eq 1) { [pscustomobject]@{ Id = 7 } } }
function Send-AppEndSession { 1 }
function Start-Process { param(`$FilePath) Write-Host "LAUNCHED `$FilePath" }
function Find-AppLauncher { `$null }
function Invoke-Switch { `$script:SwitchDone = `$true }
Invoke-SwitchRelaunch B
"@
  $out = & pwsh -NoProfile -Command $child 2>&1 | Out-String
  Check 'switch ok, relaunch failed: exit 3, says the switch stood' ($LASTEXITCODE -eq 3 -and $out -match 'Switched to seat B, but the Claude app could not be reopened' -and $out -notmatch 'LAUNCHED') "rc=$LASTEXITCODE out=$out"

  # switch refused AND the app cannot be reopened: the refusal's exit code, and a last line that still says the switch failed
  $child = @"
. '$script_'
`$script:n = 0
function Get-AppProcs { `$script:n++; if (`$script:n -eq 1) { [pscustomobject]@{ Id = 7 } } }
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
  function Start-Process { param($FilePath, $ArgumentList) $script:classAtStart = "$((Get-Process -Id $PID).PriorityClass)" }
  Check 'test shell is Idle' ("$((Get-Process -Id $PID).PriorityClass)" -eq 'Idle')
  $script:classAtStart = $null
  Check 'Start-ClaudeApp from an Idle shell: Start-Process runs at Normal' ((Start-ClaudeApp) -and $script:classAtStart -eq 'Normal') "class=$($script:classAtStart)"
  Check 'Start-ClaudeApp restores Idle afterwards' ("$((Get-Process -Id $PID).PriorityClass)" -eq 'Idle')
  function Start-Process { param($FilePath, $ArgumentList) throw 'no such launcher' }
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
  function Start-Process { param($FilePath, $ArgumentList)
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
  function Start-Process { param($FilePath, $ArgumentList) throw 'no such launcher' }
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
