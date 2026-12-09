<#
claude-app-rotator.ps1  — switch the Claude DESKTOP app between Anthropic accounts,
by swapping the app's login state. (Separate from the CLI rotator,
claude-cli-account.ps1, which swaps the token CLI *sessions* use.)

WHY THIS EXISTS
  On this machine the app login is owned by the desktop app: the OAuth token
  lives in %APPDATA%\Claude\config.json (oauth:tokenCacheV2) plus the Electron web
  session (Local Storage / Session Storage / Network / Partitions / IndexedDB).
  CLAUDE_CONFIG_DIR (the CLI rotator) CANNOT switch the app account — only this can.

SAFETY CONTRACT
  - Copy-only. The ONLY "removal" on switch is a MOVE-ASIDE of the current login
    dirs into a timestamped backup (fully reversible) before the new ones are copied
    in. Nothing is ever deleted. Caches / vm_bundles are never touched.
  - REQUIRES the desktop app fully quit (capture + switch/rotate). Quitting the app
    also ends any CLI session bridged through it, so RUN THIS FROM A PLAIN TERMINAL,
    NOT from inside a Claude session.

USAGE  (run in normal PowerShell, app CLOSED for capture/switch/rotate)
  claude-app-rotator.ps1 --status            # app state, live account + UUID, profiles
  claude-app-rotator.ps1 --list              # list captured account profiles
  claude-app-rotator.ps1 --switch <label>    # back up current login, load profile <label>
  claude-app-rotator.ps1 --switch <label> --relaunch
                                             # refuses an unknown or poisoned seat before touching the app; then
                                             # closes the running app (gracefully; aborts if it
                                             # is still running 150 s after it was asked to quit, or at once if a window
                                             # refuses or does not answer, if the quit helper fails, or if the app started this run;
                                             # each app window first gets up to 5 s to answer), switch, reopen the app;
                                             # exit 3 if the switch stood but the app could not be reopened
  claude-app-rotator.ps1 --rotate [label]    # cycle to the next profile (or switch to <label>)
  claude-app-rotator.ps1 --capture <label>   # save the CURRENT login as profile <label>
  claude-app-rotator.ps1 --usage [--refresh]  # per-account usage incl. Fable (app seats = the
                                              # same Anthropic accounts; delegates to the CLI rotator)
  aliases: --toggle/--swap/--next = --rotate ; --use/--to = --switch ; --save/--add = --capture

  After a successful --switch/--rotate this also copies the sessions the seat you left was
  showing onto the new seat (app-seat-mirror.py), then runs sync-app-history.ps1, so the
  account you land on shows your app sessions from the other seats. Not carried: records in the
  shape the history sync writes for terminal-only sessions (unless pinned, or a real un-archived
  record on the seat you left names one as its parent or chain root: it is then carried); sessions the new seat has archived (if the history sync runs next, it
  un-archives them on every seat if they were un-archived since its last run, else they stay
  archived); sessions with no session id; sessions whose copy fails, or that wait for a parent
  whose copy failed (printed); a session whose damaged record on the new seat still names its session id (a damaged record
  that names none does not stop a copy); and the whole
  carry when the new seat's folder or a record there can't be listed or opened (a folder that does
  not exist, or a plain file in its place, does not count). The carry waits up to
  3 min for a running history sync (scheduled, hook or manual), then is skipped; the sync that follows is then
  skipped too if that lock is still held. The carry is also skipped if the Claude app was reopened
  meanwhile (it is checked again once the lock is taken), or if checking for the app fails (a line says why).
  Then reopen the app.

TYPICAL SETUP
  1) Log into account A in the app. Quit app. Run: --capture A
  2) Log into account B in the app (Settings > Log out > log in as B). Quit. --capture B
  3) Thereafter: quit app, run --switch A / --switch B / --rotate, reopen app.
#>

param([Parameter(ValueFromRemainingArguments=$true)][string[]]$Args)

$ErrorActionPreference = 'Continue'
$AppDir    = "$env:APPDATA\Claude"
$SeatRoot  = "$env:USERPROFILE\.claude-app-seats"
$HomeState = "$env:USERPROFILE\.claude.json"
$LoginFiles = @('config.json')
$LoginDirs  = @('Local Storage','Session Storage','Network','Partitions','IndexedDB')
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'

function Test-AppProc($p) {
  # The desktop app's own exe (either install flavour), never the CLI, which is also named claude.exe.
  try {
    $p.Path -like '*\WindowsApps\Claude_*\app\Claude.exe' -or
    $p.Path -like '*\AnthropicClaude\*\claude.exe'
  } catch { $false }
}
function Get-AppProcs {
  # Match BOTH desktop-app install flavours. The MSIX (WindowsApps) build was removed
  # on 2026-08-09 after Windows flagged it Modified/NeedsRemediation and refused to
  # activate it; the app now ships as a Squirrel install under %LOCALAPPDATA%.
  # Matching only the MSIX path made this return nothing, so Assert-Closed silently
  # passed and a switch would have swapped Local Storage / Network / IndexedDB out
  # from under a RUNNING app. Keep both patterns so either install is detected.
  # Both executables are named claude(.exe): filter by name first, so the path (slow to read on a loaded machine) is read only for those.
  Get-Process -Name claude -ErrorAction SilentlyContinue | Where-Object { Test-AppProc $_ }
}
function Get-LiveAccountEmail {
  if (Test-Path $HomeState) {
    try { $j = Get-Content $HomeState -Raw | ConvertFrom-Json -AsHashtable
      if ($j.ContainsKey('oauthAccount')) { return $j['oauthAccount']['emailAddress'] } } catch {}
  }
  return '(unknown)'
}
function Get-AppAccountUuid {
  $cfg = Join-Path $AppDir 'config.json'
  if (Test-Path $cfg) {
    try { $j = Get-Content $cfg -Raw | ConvertFrom-Json -AsHashtable
      if ($j.ContainsKey('lastKnownAccountUuid')) { return $j['lastKnownAccountUuid'] } } catch {}
  }
  return '(unknown)'
}
function Get-SeatOwnerUuid([string]$name) {
  # owner-uuid.txt = which account this seat IS, written at --capture and never touched
  # by re-capture. The permanent anchor every integrity check compares against.
  $f = Join-Path (Join-Path $SeatRoot $name) 'owner-uuid.txt'
  if (Test-Path $f) { (Get-Content $f -Raw).Trim() } else { '' }
}
function Find-SeatByUuid([string]$uuid) {
  # Which captured seat is this account? The uuid in the live config.json is the ONLY
  # ground truth for what's logged in; .active and ~/.claude.json both drift when the
  # user logs in/out manually inside the app.
  if (-not $uuid -or $uuid -eq '(unknown)') { return '' }
  foreach ($p in Get-ChildItem $SeatRoot -Directory -ErrorAction SilentlyContinue | Where-Object { $_.Name -notmatch '^\.' }) {
    if ((Get-SeatOwnerUuid $p.Name) -eq $uuid) { return $p.Name }
    $m = Join-Path $p.FullName 'meta.txt'   # fallback for seats captured before owner files
    if ((Test-Path $m) -and ((Get-Content $m -Raw) -match [regex]::Escape("uuid=$uuid"))) { return $p.Name }
  }
  return ''
}
function Get-ProfileEmail([string]$name) {
  # Prefer the correct email from the CLI account of the same label; fall back to meta.
  $cli = Join-Path (Join-Path (Join-Path $env:USERPROFILE '.claude-cli-accounts') $name) 'email.txt'
  if (Test-Path $cli) { return (Get-Content $cli -Raw).Trim() }
  $meta = Join-Path (Join-Path $SeatRoot $name) 'meta.txt'
  if (Test-Path $meta) { return ((Get-Content $meta -Raw) -replace '.*account=([^ ]+).*', '$1').Trim() }
  return '(no email)'
}
function Test-SameSeat([string]$a, [string]$b) { [string]::Equals($a, $b, [StringComparison]::OrdinalIgnoreCase) }     # ordinal, as Resolve-Label matches
function Test-SeatAlias([string]$l) {
  # $true when <label> reaches an existing folder under the seat root that is not listed by that name: an 8.3 short name (WORKSE~1)
  # of another seat. A switch or capture through it would act on that other seat's folder.
  (Test-Path -LiteralPath (Join-Path $SeatRoot $l)) -and -not @(Get-ChildItem -LiteralPath $SeatRoot -Force -ErrorAction SilentlyContinue |
    Where-Object { [string]::Equals($_.Name, $l, [StringComparison]::OrdinalIgnoreCase) }).Count
}
function Resolve-Label([string]$l) {
  # Canonicalize to the seat dir's real name: NTFS is case-insensitive, so '--rotate a'
  # switches into the A dir but would record 'a' -- which the case-SENSITIVE IndexOf in
  # rotate then can't find, breaking the cycle. Resolve once at every entry point.
  if (-not $l) { return $l }
  $hit = Get-ChildItem -LiteralPath $SeatRoot -Directory -Force -ErrorAction SilentlyContinue |     # hidden seat folders too
    Where-Object { $_.Name -notmatch '^\.' -and [string]::Equals($_.Name, $l, [StringComparison]::OrdinalIgnoreCase) } | Select-Object -First 1     # ordinal: a culture match ignores a soft hyphen
  if ($hit) { $hit.Name } else { $l }
}
function Assert-Closed {
  $p = @(Get-AppProcs)
  if ($p.Count -gt 0) {
    Write-Host "BLOCKED: the Claude desktop app is RUNNING (PIDs: $($p.Id -join ', '))." -ForegroundColor Red
    Write-Host "Fully quit it first (tray icon > Quit; closing its windows only hides it to the tray), then re-run." -ForegroundColor Yellow
    Write-Host "Note: quitting the app also ends any CLI session bridged through it." -ForegroundColor DarkGray
    exit 1
  }
}
function Test-AppRunning { @(Get-AppProcs).Count -gt 0 }      # Assert-Closed's check, without the exit
function Enter-SeatLock {
  # Shared with claude-app-seat-keepalive.ps1: it refreshes IDLE seats' tokens in place, so a
  # switch/capture must never interleave with it (a refresh rotates the server-side token; losing
  # the race would copy a just-revoked token into the app). DeleteOnClose = a crash can't wedge it.
  $p = Join-Path $SeatRoot '.seat-write.lock'
  for ($i = 0; $i -lt 90; $i++) {
    try { return [IO.FileStream]::new($p, 'CreateNew', 'Write', 'None', 1, [IO.FileOptions]::DeleteOnClose) } catch { Start-Sleep 1 }
  }
  Write-Host "BLOCKED: $p is held (the seat keep-alive is refreshing a seat). Re-run in a minute." -ForegroundColor Red
  exit 1
}
$script:CloseAskSec = 60      # how long the wait keeps looking for a first window of an app instance not yet asked (one still starting)
$script:CloseWaitSec = 150    # usually ~15 s, but the app's own quit can take ~100 s (cleanup cap 75 s + watchdog, app 6.28899.6), not counting its
                              # crash reporter, which can outlive it; a reporter still there at 150 s aborts the run naming its PID, and a retry a minute later usually works
function Send-AppEndSession([int[]]$Ids) {
  # Asks the app to quit with the end-session messages Windows sends at log-off, flagged ENDSESSION_CLOSEAPP as the Restart Manager
  # sends them to close an app for an installer (not ENDSESSION_LOGOFF): WM_QUERYENDSESSION, then WM_ENDSESSION, to the top-level
  # windows of those PIDs, hidden ones included. After a refusal only the windows already asked get the cancel (WM_ENDSESSION, wParam 0),
  # posted so it waits behind a query the window is still handling. A plain window close only hides
  # the app to the tray, and a tray-hidden app has no MainWindowHandle at all (verified on a second app instance, 2026-11-27).
  # The app runs its own quit, the same code as its tray Exit; nothing is force-killed. NO quit of the app flushes cookies set in the
  # last ~30 s (measured 2026-11-27; it never calls cookies.flushStore on quit), so a login refreshed just before can reach the stash as the older copy.
  # -> 1: every window agreed. 0: a window refused or did not answer; like Windows, the query stops there and the quit is cancelled.
  # -> -1: no app window to ask (a crash reporter still exiting, or the app already gone); nothing was sent.
  # -> 2: every window agreed, but Windows would not take the quit for one of them. 3: a refusal, and Windows would not take the cancel for one.
  # -> 4: every window agreed, but Windows would not take the quit for any of them: nothing was asked to quit, so the wait asks again.
  if (-not ('RotatorEndSession' -as [type])) {
    Add-Type @'
using System; using System.Collections.Generic; using System.Runtime.InteropServices;
public static class RotatorEndSession {
  delegate bool EnumProc(IntPtr h, IntPtr l);
  [DllImport("user32.dll", SetLastError = true)] static extern bool EnumWindows(EnumProc cb, IntPtr l);
  [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
  [DllImport("user32.dll")] static extern bool IsWindow(IntPtr h);
  [DllImport("user32.dll")] static extern IntPtr SendMessageTimeout(IntPtr h, uint m, IntPtr w, IntPtr l, uint flags, uint ms, out IntPtr r);
  [DllImport("user32.dll")] static extern bool PostMessage(IntPtr h, uint m, IntPtr w, IntPtr l);
  [DllImport("user32.dll")] static extern bool SendNotifyMessage(IntPtr h, uint m, IntPtr w, IntPtr l);
  [DllImport("kernel32.dll")] static extern IntPtr OpenProcess(uint access, bool inherit, int pid);
  [DllImport("kernel32.dll")] public static extern bool CloseHandle(IntPtr h);
  // 0x1000 = PROCESS_QUERY_LIMITED_INFORMATION, the least access there is, no more than reading the exe path needs: an open handle holds the PID
  public static IntPtr Pin(int pid) { return OpenProcess(0x1000, false, pid); }
  // the PIDs the last Send delivered its quit (or cancel) to, and those it could not deliver the quit to (a window that is still theirs)
  public static int[] Asked = new int[0]; public static int[] Missed = new int[0];
  public static int Refuser = 0;   // the PID whose window refused or did not answer in the last Send (0: none)
  public static bool RefuserAnswered = false;   // that window answered no (rather than not answering)
  // windows this run already delivered a quit to: a later Send asks only windows created since, so a process asked through one window
  // (a hidden startup window, say) is asked again through a window it opens later, and a window that agreed is never asked twice
  // the processes those windows belong to, by PID and creation time, so a PID Windows reuses for a new instance is not one of them
  // told: each window handle with the process (PID, creation time) it belonged to, so a handle Windows reuses for another process is new
  static Dictionary<IntPtr, Tuple<uint, long>> told = new Dictionary<IntPtr, Tuple<uint, long>>(); static Dictionary<uint, long> quitting = new Dictionary<uint, long>();
  static bool Told(IntPtr h, uint pid) { Tuple<uint, long> t; return told.TryGetValue(h, out t) && t.Item1 == pid && t.Item2 != 0 && t.Item2 == Created(pid); }
  [DllImport("kernel32.dll")] static extern bool GetProcessTimes(IntPtr h, out long created, out long exited, out long kernel, out long user);
  static long Created(uint pid) {   // 0 when it cannot be read
    IntPtr h = OpenProcess(0x1000, false, (int)pid); if (h == IntPtr.Zero) return 0;
    try { long c, e, k, u; return GetProcessTimes(h, out c, out e, out k, out u) ? c : 0; } finally { CloseHandle(h); }
  }
  static bool Quitting(uint pid) { long c; return quitting.TryGetValue(pid, out c) && c != 0 && c == Created(pid); }
  // each close attempt starts with nothing told (a script run twice in one shell keeps this class loaded)
  public static void Reset() { told.Clear(); quitting.Clear(); }
  // how many top-level windows those PIDs own; nothing is sent. A failed enumeration throws (as in Send), so it is never read as none
  public static int Windows(int[] ids) {
    var want = new HashSet<uint>(); foreach (var i in ids) want.Add((uint)i); int n = 0;
    if (!EnumWindows((h, l) => { uint pid; GetWindowThreadProcessId(h, out pid); if (want.Contains(pid)) n++; return true; }, IntPtr.Zero))
      throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error(), "EnumWindows failed");
    return n;
  }
  public static int Send(int[] ids) {
    var want = new HashSet<uint>(); foreach (var i in ids) want.Add((uint)i);
    var hs = new List<IntPtr>(); var owner = new List<uint>(); Asked = new int[0]; Missed = new int[0]; Refuser = 0; RefuserAnswered = false;
    // the callback never stops the enumeration, so a false return is a failure: thrown, so the caller treats it as a failed helper, not "no window"
    if (!EnumWindows((h, l) => { uint pid; GetWindowThreadProcessId(h, out pid); if (want.Contains(pid) && !Told(h, pid)) { hs.Add(h); owner.Add(pid); } return true; }, IntPtr.Zero))
      throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error(), "EnumWindows failed");
    if (hs.Count == 0) return -1;
    bool ok = true; IntPtr r; var q = new List<int>();   // the windows actually queried
    var cancelMiss = new HashSet<int>();   // quitting processes whose skipped window would not take the cancel
    for (int i = 0; i < hs.Count; i++) {   // no answer from a live window is a refusal, not consent; the first refusal ends the query
      if (!Mine(hs[i], owner[i])) continue;   // closed meanwhile (its handle may even belong to another window now): nothing to ask
      q.Add(i); var h = hs[i];
      // 0x22 = SMTO_ABORTIFHUNG | SMTO_ERRORONEXIT: a window whose thread ends mid-query fails the send (then not a refusal, as it is no longer ours)
      bool answered = SendMessageTimeout(h, 0x11, IntPtr.Zero, (IntPtr)1, 0x22, 5000, out r) != IntPtr.Zero;
      if (answered ? r == IntPtr.Zero : Mine(h, owner[i])) {
        // a window opened during its quit by a process that already took one, and that did not answer, is not a refusal: skip it, so the
        // windows after it are still asked. An answered no is a refusal from any window.
        // its query is withdrawn but may still be running: the cancel is posted behind it, so a late yes is not left standing
        if (!answered && Quitting(owner[i])) {
          q.RemoveAt(q.Count - 1);
          if (Mine(h, owner[i]) && !PostMessage(h, 0x16, IntPtr.Zero, (IntPtr)1) && Mine(h, owner[i])) cancelMiss.Add((int)owner[i]);   // reported as a miss
          continue;
        }
        ok = false; Refuser = (int)owner[i]; RefuserAnswered = answered; break;
      }
    }
    // WM_ENDSESSION only to the windows queried, and never with SMTO_ABORTIFHUNG, which returns without delivering to a window that looks hung.
    // A send that times out before the window takes it is withdrawn, never delivered later (so a timed-out query is simply unasked).
    // The cancel is posted, so it waits behind a query the window is still handling. The consent goes by SendNotifyMessage: a sent
    // message (as the Restart Manager sends it) that is not waited for and cannot time out, so a window busy after agreeing still gets it;
    // whether the app then exits is what the caller's process wait checks.
    // Each handle is re-checked against the process it was listed under, so a handle Windows reused for another window gets nothing.
    // A message Windows will not take (a full message queue) for a window that is still the app's is counted, not ignored.
    if (q.Count == 0) { Missed = new List<int>(cancelMiss).ToArray(); return cancelMiss.Count > 0 ? 4 : -1; }   // nothing asked (every window closed first, or skipped)
    // Asked = the processes a quit was actually delivered to: one whose queried windows all closed before the quit reached them,
    // or missed it, can be asked again (through a window it opens later); none delivered on a yes counts as nothing asked (-1)
    var who = new HashSet<int>(); var miss = new HashSet<int>(cancelMiss); int lost = 0;   // a missed cancel is listed, but no quit was missed
    foreach (int i in q) {
      if (!Mine(hs[i], owner[i])) continue;
      bool took = ok ? SendNotifyMessage(hs[i], 0x16, (IntPtr)1, (IntPtr)1) : PostMessage(hs[i], 0x16, IntPtr.Zero, (IntPtr)1);
      if (took) { who.Add((int)owner[i]); if (ok) { long c = Created(owner[i]); told[hs[i]] = Tuple.Create(owner[i], c); quitting[owner[i]] = c; } } else if (Mine(hs[i], owner[i])) { lost++; miss.Add((int)owner[i]); }
    }
    Asked = new List<int>(who).ToArray(); Missed = new List<int>(miss).ToArray();
    if (ok && who.Count == 0) return lost > 0 ? 4 : -1;   // 4: every window agreed, and Windows would not deliver the quit to any
    bool short_ = lost > 0 || (!ok && cancelMiss.Count > 0);   // after a refusal, a skipped window that missed its cancel counts too
    return !short_ ? (ok ? 1 : 0) : (ok ? 2 : 3);
  }
  static bool Mine(IntPtr h, uint pid) { uint now; return IsWindow(h) && GetWindowThreadProcessId(h, out now) != 0 && now == pid; }
}
'@
  }
  # Get-AppProcs can take minutes on a loaded machine: drop any PID that has since become something other than the app.
  # Each PID is pinned (an open handle) before its exe is checked and stays pinned until the messages are out, so Windows cannot give it
  # to another program meanwhile. A process that cannot be pinned is not asked; the caller's wait then ends the run unswitched.
  $pins = [System.Collections.Generic.List[IntPtr]]::new()
  try {
    $keep = @(foreach ($p in @(if ($Ids) { Get-Process -Id $Ids -ErrorAction SilentlyContinue })) {
      $h = [RotatorEndSession]::Pin($p.Id); if ($h -ne [IntPtr]::Zero) { $pins.Add($h); if (Test-AppProc $p) { $p.Id } } })
    [RotatorEndSession]::Send([int[]]$keep)
  } finally { foreach ($h in $pins) { [void][RotatorEndSession]::CloseHandle($h) } }
}
function Get-AppWindowCount([int[]]$Ids) {
  # top-level windows those PIDs own (the helper is loaded by Send-AppEndSession, which always ran first); unknown counts as some
  try { [RotatorEndSession]::Windows($Ids) } catch { 1 }
}
function Split-CommandLine([string]$Line) {
  # the arguments as Windows (CommandLineToArgvW) splits them: spaces separate outside quotes; 2n backslashes before a quote give n and the
  # quote toggles quoting, 2n+1 give n and a literal quote; other backslashes are literal; "" inside quotes is a literal quote and ends the quoting
  $out = [System.Collections.Generic.List[string]]::new(); $cur = [System.Text.StringBuilder]::new(); $inQ = $false; $any = $false; $i = 0
  while ($i -lt $Line.Length) {
    $ch = $Line[$i]
    if ($ch -eq '\') {
      $n = 0; while ($i -lt $Line.Length -and $Line[$i] -eq '\') { $n++; $i++ }
      if ($i -lt $Line.Length -and $Line[$i] -eq '"') { [void]$cur.Append('\', [int][math]::Floor($n / 2)); if ($n % 2) { [void]$cur.Append('"'); $i++ } }
      else { [void]$cur.Append('\', $n) }
      $any = $true; continue
    }
    if ($ch -eq '"') {
      if ($inQ -and $i + 1 -lt $Line.Length -and $Line[$i + 1] -eq '"') { [void]$cur.Append('"'); $inQ = $false; $i += 2; continue }     # "" in quotes: a quote, and the quoted run ends
      $inQ = -not $inQ; $any = $true; $i++; continue
    }
    if (-not $inQ -and ($ch -eq ' ' -or $ch -eq "`t")) { if ($any) { $out.Add($cur.ToString()); [void]$cur.Clear(); $any = $false }; $i++; continue }
    [void]$cur.Append($ch); $any = $true; $i++
  }
  if ($any) { $out.Add($cur.ToString()) }
  , $out.ToArray()
}
function Test-AppHelpers([int[]]$Ids) {
  # $true only when every one of those PIDs is an Electron helper of the app (its command line carries --type=, as the crash reporter's
  # --type=crashpad-handler does); a main process has none. Unreadable counts as not a helper, so a stuck instance is never reopened over.
  try {
    $seen = 0
    foreach ($i in $Ids) {
      $w = Get-CimInstance Win32_Process -Filter "ProcessId=$i" -OperationTimeoutSec 10 -ErrorAction Stop
      if (-not $w) { continue }     # exited since it was listed: gone, not a stuck instance (the caller looks again)
      # whole arguments, as Windows splits them (quoted runs kept together), so a --type= inside a quoted path is not the switch
      $argv = Split-CommandLine "$($w.CommandLine)"
      $sw = @(foreach ($x in $argv) { if ($x -eq '--') { break }; $x })     # switches only: nothing after the -- terminator
      if (-not @($sw | Where-Object { $_ -like '--type=?*' }).Count) { return $false }     # and a process type that is not empty
      $seen++
    }
    $seen -gt 0     # every one exited meanwhile: nothing confirmed, so no reopen (the caller finds nothing left)
  } catch { $false }
}
function Get-RefuserAppId {
  # the PID whose window refused or did not answer in the last Send-AppEndSession; 0 when unknown
  try { [RotatorEndSession]::Refuser } catch { 0 }
}
function Test-RefuserAnswered {
  # $true when the refusing window of the last Send-AppEndSession answered no (rather than not answering); $false when unknown
  try { [RotatorEndSession]::RefuserAnswered } catch { $false }
}
function Get-MissedAppIds {
  # the PIDs the last Send-AppEndSession could not deliver its quit to; empty when unknown
  try { @([RotatorEndSession]::Missed) } catch { @() }
}
function Get-AskedAppIds {
  # the PIDs the last Send-AppEndSession delivered its quit to; empty when unknown
  try { @([RotatorEndSession]::Asked) } catch { @() }
}
function Test-InsideApp([int[]]$AppIds) {
  # $true when one of those app processes is a parent (at any depth) of this run, as when it runs from a session the app started:
  # the app's quit could then end this run before it switched or reopened anything. Only process parentage is seen. pwsh's
  # Process.Parent (no WMI) skips a parent PID that was reused by a newer process; Windows PowerShell has no .Parent and sees none.
  try {
    $p = Get-Process -Id $PID -ErrorAction Stop; $via = @()
    for ($n = 0; $n -lt 64; $n++) {
      # .Parent is $null at the top of the chain, for a process this run cannot open with full rights (warned
      # below), and for a live parent it cannot open even to read its start time (not warned): in the last two cases the answer is unsure
      # (get_Handle(), not .Handle: PowerShell turns a throwing property getter into $null, so only the method call reaches the catch)
      $q = $p.Parent
      if (-not $q) { try { $null = $p.get_Handle() } catch { Write-Host "Could not check past $($p.ProcessName) $($p.Id) whether the Claude app started this run: $($_.Exception.Message)" -ForegroundColor DarkYellow }; break }
      $p = $q
      if ($AppIds -contains $p.Id) { Write-Host "This run was started by the Claude app (PID $($p.Id)), through: $(if ($via) { $via -join ' <- ' } else { 'nothing in between' })." -ForegroundColor DarkYellow; return $true }
      $via += "$($p.ProcessName) $($p.Id)"
    }
  } catch { Write-Host "Could not check whether the Claude app started this run: $($_.Exception.Message)" -ForegroundColor DarkYellow }
  $false
}
function Format-AbortLine([string]$Why, [string]$Steps, [string]$Pids = '') {
  # the line --relaunch prints when the app would not close; the dashboard shows its first 200 characters, so the PID list goes last
  "ABORTED: the Claude app $Why. Nothing switched or force-closed. $Steps$Pids"
}
function Close-AppGracefully {
  # --relaunch: ask the app to quit (Send-AppEndSession), then wait. Never force-kills: a kill mid-write can tear
  # the login storage this script is about to move aside. Returns $true once no app process is left.
  $p = @(Get-AppProcs)
  if ($p.Count -eq 0) { return $true }
  try { [RotatorEndSession]::Reset() } catch {}     # nothing told yet in this attempt (the helper is not loaded before the first ask: nothing to clear)
  $script:CloseWhy = ''; $script:CloseLeft = @(); $script:CloseAppGone = $false; $script:CloseGoneWhy = ''; $script:CloseGoneSteps = ''; $script:CloseSteps = 'If still closing, wait a minute; else quit it from its system tray icon, then run this again.'
  # an app process in another Windows session (another sign-in to this account) has no window this run can reach: asking only the
  # local one would close it and then wait 150 s for the other. Stop before asking anything.
  $here = try { (Get-Process -Id $PID -ErrorAction Stop).SessionId } catch { $null }
  $awayIn = {     # sets the stop reason and returns $true when one of these app processes is in another Windows session
    param($procs)
    $away = @(if ($null -ne $here) { $procs | Where-Object { $null -ne $_.SessionId -and $_.SessionId -ne $here } })
    if ($away.Count) {
      $script:CloseWhy = 'is also running in another Windows session, which this run cannot ask to quit'; $script:CloseSteps = 'Quit it there, then run this again.'
      $script:CloseLeft = @($away.Id)
    }
    [bool]$away.Count
  }
  if (& $awayIn $p) { return $false }
  if (Test-InsideApp @($p.Id)) {
    $script:CloseWhy = 'started this run, and its quit could end it'; $script:CloseSteps = 'Run this again from a terminal outside the Claude app.'; return $false
  }
  Write-Host "Closing the Claude app (PIDs $($p.Id -join ', '))..." -ForegroundColor DarkGray
  # -1 (no app window left to ask) is not a refusal: the wait below decides whether what is left goes away. 0 and 3 (a refusal) and
  # anything else (nothing at all because the helper failed) stop at once; 1, 2 and -1 wait.
  $sent = try { Send-AppEndSession @($p.Id) } catch { Write-Host $_.Exception.Message -ForegroundColor DarkYellow; $null }
  $refused = {     # 0 or 3: stop at once
    if ($sent -eq 3) { $script:CloseWhy = 'refused to quit or did not answer; one window missed the cancel'; $script:CloseSteps = 'If it acts oddly, quit it from its tray icon; then run this again.' }
    else { $script:CloseWhy = 'refused to quit, or did not answer' }
  }
  if ($sent -eq 0 -or $sent -eq 3) { . $refused; return $false }
  $missed = $sent -eq 4; if ($missed) { $sent = -1 }     # no quit delivered: as if no window was asked, and the stop line says why
  $failed = {     # the helper failed: the cause is on the lines above, which the dashboard drops (it keeps only the last line), so say where it is
    $script:CloseWhy = 'was not asked to quit: the quit helper failed (run this in a terminal to see why)'; $script:CloseSteps = 'Quit it from its system tray icon, then run this again.'
  }
  # 2: the windows that took the quit end the app as at 1; the wait below decides, and its stop line says a window was not told
  if ($sent -ne 1 -and $sent -ne -1 -and $sent -ne 2) { . $failed; return $false }
  # A process is known by its PID and start time, so a PID Windows reuses for a new instance during the wait is a new process.
  $key = { param($q) "$($q.Id)@$(try { $q.StartTime.Ticks } catch { '' })" }
  $initial = @($p | ForEach-Object { & $key $_ })
  # the processes a quit reached (unknown: every process asked counts, so none of them is taken for a leftover helper)
  # $asked: the processes a quit reached; $missedKeys: those Windows would not deliver one to, until a later ask reaches them.
  # $record runs after an ask of $procs that answered $r (1, 2 or 4). Unknown (no helper lists): a yes counts for every process asked.
  $asked = @(); $missedKeys = @(); $missUnknown = $false
  $record = {
    $a = @(Get-AskedAppIds); $m = @(Get-MissedAppIds)
    if ($r -eq 2 -and -not $m.Count) { $missUnknown = $true }     # a window missed the quit, but not known whose: the stop line keeps saying so
    $got = @($procs | Where-Object { $r -ne 4 -and (-not $a.Count -or $a -contains $_.Id) } | ForEach-Object { & $key $_ })
    $lostKeys = @($procs | Where-Object { if ($m.Count) { $m -contains $_.Id } else { $r -eq 4 } } | ForEach-Object { & $key $_ })
    $asked = @($asked) + $got; $missedKeys = @(@($missedKeys | Where-Object { $got -notcontains $_ }) + $lostKeys)     # a miss reported now stays, even with another window's yes
  }
  if ($sent -eq 1 -or $sent -eq 2) { $r = $sent; $procs = $p; . $record } elseif ($missed) { $r = 4; $procs = $p; . $record }
  # The wait. For its first CloseAskSec it looks every 5 s for an app instance not yet asked (one still starting had no window to ask)
  # and asks it once a window appears; each yes restarts the full CloseWaitSec for the quit, so the run ends within about CloseAskSec + CloseWaitSec,
  # plus up to 5 s for each window a late ask queries.
  $start = Get-Date; $deadline = $start.AddSeconds($script:CloseWaitSec); $askUntil = $start.AddSeconds($script:CloseAskSec); $again = $start.AddSeconds(5)
  while ((Get-Date) -lt $deadline -and @(Get-AppProcs).Count) {
    Start-Sleep -Milliseconds 500
    if ((Get-Date) -lt $askUntil -and (Get-Date) -ge $again) {
      $again = (Get-Date).AddSeconds(5)
      # every app process, asked or not: the helper asks only windows not yet told, so one already asked is asked through a new window only
      $now = @(Get-AppProcs); $new = $now
      if ($new.Count) {
        if (& $awayIn $now) { return $false }     # an instance started meanwhile in another Windows session: stop before asking more
        $r = try { Send-AppEndSession @($new.Id) } catch { Write-Host $_.Exception.Message -ForegroundColor DarkYellow; $null }
        $no = if ($r -eq 0 -or $r -eq 3) { Get-RefuserAppId } else { 0 }
        $selfNo = $no -and @($new | Where-Object { $_.Id -eq $no -and $asked -contains (& $key $_) }).Count     # the refuser had taken the quit
        $saidNo = $selfNo -and (Test-RefuserAnswered)     # and now answers no: it changed its mind, so the quit is refused
        if ($selfNo -and -not $saidNo) {
          # a process that already took the quit, asked again through a window it opened since, did not say yes: it is quitting, not refusing
          Write-Host "A window of PID $no, which is already quitting, did not answer; still waiting for the quit." -ForegroundColor DarkGray
          $r = -1     # nothing more to note for this look
        } elseif ($r -eq 0 -or $r -eq 3) {
          if (($sent -eq 1 -or $sent -eq 2) -and -not $saidNo) {     # (a process that said no is not waited for: it is not quitting)
            # an instance that said yes is already quitting: let it finish (nothing is switched), so the caller can reopen the app on its old login
            while ((Get-Date) -lt $deadline -and @(Get-AppProcs | Where-Object { $asked -contains (& $key $_) }).Count) { Start-Sleep -Milliseconds 500 }
            $rest = @(Get-AppProcs)
            if (& $awayIn $rest) { return $false }     # one in another Windows session now: its own stop line, no reopen
            if (-not @($rest | Where-Object { $asked -contains (& $key $_) }).Count) {
              $script:CloseAppGone = $true; $script:CloseGoneWhy = 'quit, but another instance refused or did not answer'
              $script:CloseGoneSteps = 'Reopened it on the old login; quit the other one from its tray icon, then retry.'
              if ($r -eq 3) {     # the refuser's window that missed the cancel may still be handling the quit: keep that warning
                $script:CloseGoneWhy = 'quit, but another refused; a window missed the cancel'     # the steps above already say to quit it from its tray icon
              }
            }
          }
          $sent = $r; . $refused; return $false
        }
        if ($r -eq 1 -or $r -eq 2) {
          if ($sent -ne 2) { $sent = $r }
          $procs = $new; . $record
          $deadline = (Get-Date).AddSeconds($script:CloseWaitSec)
        } elseif ($r -eq 4) { $procs = $new; . $record
        } elseif ($r -ne -1) {
          if ($sent -ne 1 -and $sent -ne 2) { . $failed; return $false }
          Write-Host 'Could not look for another app window; still waiting for the quit.' -ForegroundColor DarkYellow     # the app already said yes: its quit goes on
        }
      }
    }
  }
  $left = @(Get-AppProcs)
  if ($left.Count) {
    if (& $awayIn $left) { return $false }     # one started in another Windows session after the looks ended: it has no window here, but it is no helper
    # the app agreed, none of the processes a quit reached is left, and what is left has no window and was already running when this
    # run began (often its crash reporter): the app itself is gone, the caller reopens it. A main process still exiting after its windows
    # closed is one a quit reached, and an instance started during the wait was not there at the start: neither is reopened over
    $leftKeys = @($left | ForEach-Object { & $key $_ })
    $script:CloseAppGone = ($sent -eq 1 -or $sent -eq 2) -and $asked.Count -gt 0 -and -not @($leftKeys | Where-Object { $asked -contains $_ }).Count -and
                           -not @($leftKeys | Where-Object { $initial -notcontains $_ }).Count -and (Get-AppWindowCount @($left.Id)) -eq 0 -and
                           (Test-AppHelpers @($left.Id))
    if ($script:CloseAppGone) {
      $script:CloseGoneWhy = "quit, but a helper of it still ran $($script:CloseWaitSec) s"; $script:CloseGoneSteps = 'Reopened it on the old login; retry once the PIDs left have exited.'
    }
    # the helper check can take seconds: look again. Nothing left: closed after all. Anything not among the survivors just checked
    # (a new instance) is no helper of the app that quit: no reopen, and the stop line names what is there now
    $after = @(Get-AppProcs)
    if (-not $after.Count) { $script:CloseAppGone = $false; return $true }
    if (& $awayIn $after) { $script:CloseAppGone = $false; return $false }     # one started meanwhile in another Windows session: its own stop line
    if (@($after | Where-Object { $leftKeys -notcontains (& $key $_) }).Count) { $script:CloseAppGone = $false }
    $left = $after; $leftKeys = @($left | ForEach-Object { & $key $_ })
    # a survivor Windows would not deliver the quit to, and that no later ask reached: it was never told, so it is not still closing
    $undelivered = [bool]@($leftKeys | Where-Object { $missedKeys -contains $_ -and $asked -notcontains $_ }).Count
    # survivors none of which a quit reached, at least one started during the wait (after the looks ended): never asked, not still closing
    # (a helper the app spawned during its quit is not one started again: a late survivor must own a window or not be a helper)
    $lateIds = @($left | Where-Object { $initial -notcontains (& $key $_) } | ForEach-Object { $_.Id })
    $late = -not @($leftKeys | Where-Object { $asked -contains $_ }).Count -and $lateIds.Count -and
            ((Get-AppWindowCount $lateIds) -gt 0 -or -not (Test-AppHelpers $lateIds))
    if ($undelivered -or $late) { $script:CloseSteps = 'Quit it from its system tray icon, then run this again.' }
    $script:CloseWhy = if ($undelivered) { "agreed to quit, but Windows would not deliver it; still ran $($script:CloseWaitSec) s" }
                       elseif ($late -and $sent -ne -1) { "was started again during the wait, too late to be asked to quit" }
                       elseif ($sent -eq -1) { "had no window to ask and still ran $($script:CloseWaitSec) s" }
                       elseif ($sent -eq 2 -and ($missUnknown -or @($leftKeys | Where-Object { $missedKeys -contains $_ }).Count)) { "still ran $($script:CloseWaitSec) s; one window missed the quit" }
                       else { "still ran $($script:CloseWaitSec) s after it was asked to quit" }
    # the checks above can take seconds: a run whose last process exited meanwhile is closed after all, and the switch goes on
    # what is there now decides: a new instance among it is not reopened over, and the PIDs named are the ones seen last
    $final = @(Get-AppProcs)
    if (-not $final.Count) { $script:CloseAppGone = $false; return $true }
    if (& $awayIn $final) { $script:CloseAppGone = $false; return $false }
    if (@($final | Where-Object { $leftKeys -notcontains (& $key $_) }).Count) {     # never asked: the reason and steps say so
      $script:CloseAppGone = $false; $script:CloseWhy = 'was started again during the wait, too late to be asked to quit'
      $script:CloseSteps = 'Quit it from its system tray icon, then run this again.'
    }
    $script:CloseLeft = @($final.Id); return $false
  }
  $true
}
function Find-AppLauncher {
  # The installed app's launcher, as {file; args}: the Squirrel stub the Start-menu shortcut runs (it starts the newest
  # app-* build), else Squirrel's Update.exe --processStart, else the MSIX package by its AUMID. $null when none is found.
  $sq = Join-Path $env:LOCALAPPDATA 'AnthropicClaude'
  if (Test-Path (Join-Path $sq 'claude.exe')) { return @{ file = (Join-Path $sq 'claude.exe'); args = @() } }
  if (Test-Path (Join-Path $sq 'Update.exe')) { return @{ file = (Join-Path $sq 'Update.exe'); args = @('--processStart', 'claude.exe') } }
  try {
    $pkg = Get-AppxPackage -Name 'Claude' -ErrorAction Stop | Select-Object -First 1
    if ($pkg) {
      $id = @((Get-AppxPackageManifest $pkg).Package.Applications.Application)[0].Id
      if ($id) { return @{ file = "shell:AppsFolder\$($pkg.PackageFamilyName)!$id"; args = @() } }
    }
  } catch {}
  return $null
}
function Get-ScopeEnv([string]$name) {
  # What a Start-menu launch would see for $name: the user-scope value, else the machine-scope one, else $null.
  # A failed read counts as none.
  foreach ($scope in 'User', 'Machine') {
    try { $v = [Environment]::GetEnvironmentVariable($name, $scope); if ($v) { return $v } } catch {}
  }
  return $null
}
function Get-ScopeEnvNames {
  # The names set at user or machine scope (a failed read gives none).
  $names = @()
  foreach ($scope in 'User', 'Machine') { try { $names += @([Environment]::GetEnvironmentVariables($scope).Keys) } catch {} }
  return $names
}
function Test-SessionEnvName([string]$name, [string]$value) {
  # True for a variable a Claude session (or a review/orchestrator window) may put in its children's environment.
  # Every CLAUDE_CODE_* name counts, settings included: Start-ClaudeApp gives each the value a Start-menu launch would,
  # so a setting persisted at user or machine scope survives and a value only a session set does not.
  return ($name -like 'CLAUDE_CODE_*' -or $name -like 'MERGE_PR_*' -or $name -like 'CODEX_COMPANION_*' -or
          $name -in 'CLAUDECODE', 'AI_AGENT', 'CLAUDE_PID', 'CLAUDE_EFFORT', 'TRACEPARENT', 'TRACESTATE', 'CLAUDE_PLUGIN_DATA',
                    'CLAUDE_CONFIG_DIR', 'PR_REVIEW_CHILD', 'ORCHESTRATOR_SESSION', 'SHELL', 'GIT_EDITOR', 'TMPDIR', 'TMPPREFIX' -or
          ($name -eq 'ANTHROPIC_BASE_URL' -and (Test-RotateProxyUrl $value)))
}
function Test-RotateProxyUrl([string]$value) {
  # The URL rule of stopfailure-rotate.py's via_proxy() (urlsplit): a literal loopback host (127.0.0.1, localhost or [::1], after the
  # last '@') with an explicit port, any scheme, path, query or fragment. The port rule is wider than via_proxy()'s on purpose: any of
  # CLAUDE_ROTATE_PROXY_PORT in this process, CLAUDE_ROTATE_PROXY_PORT at user or machine scope, and 18484 (which
  # rotator-functions.ps1 writes whatever the variable says) counts. Read as text, not through [Uri], which fills
  # in a scheme's default port and canonicalises hosts such as 127.1 that via_proxy() does not accept.
  # Tabs, CR and LF are deleted first, as urlsplit does (Python 3.9.5+). Case is spelled out in the classes, not IgnoreCase,
  # which would also fold non-ASCII letters such as the Kelvin sign into k.
  $m = [regex]::Match((([string]$value) -replace '[\t\r\n]', '').Trim(),
         '^(?:[A-Za-z][A-Za-z0-9+.\-]*:)?//(?:[^/?#]*@)?(?:\[::1\]|127\.0\.0\.1|[Ll][Oo][Cc][Aa][Ll][Hh][Oo][Ss][Tt]):([0-9]+)(?:[/?#].*)?$')
  if (-not $m.Success) { return $false }
  # The port may be set in this process or persisted at user/machine scope (a relaunch checks a persisted URL too), so either counts.
  $ports = @(18484)
  foreach ($p in @($env:CLAUDE_ROTATE_PROXY_PORT, (Get-ScopeEnv 'CLAUDE_ROTATE_PROXY_PORT'))) {
    $n = 0; if ($p -and [int]::TryParse($p, [ref]$n)) { $ports += $n }
  }
  $got = 0
  return [int]::TryParse($m.Groups[1].Value, [ref]$got) -and ($got -in $ports)
}
function Start-ClaudeApp {
  $l = Find-AppLauncher
  if (-not $l) { Write-Host "Could not find the installed Claude app to reopen; open it from the Start menu." -ForegroundColor DarkYellow; return $false }
  try {
    # The app is a user-facing program: it must not inherit this shell's class. The dashboard server (--serve) runs this script at BelowNormal, and a
    # child starts at its parent's class, so the shell goes to Normal for the launch and back after: the reverse of Get-CliVersion (claude-cli-account.ps1).
    # Nor may it inherit a Claude session's environment. A relaunch run from a terminal session, a review window or a shell
    # that once ran the orchestrator would otherwise hand the app CLAUDE_CODE_ENTRYPOINT=cli (app-subagent-guard.py tells
    # an app session apart by that entrypoint), MERGE_PR_SESSION, ORCHESTRATOR_SESSION, session ids, or the rotate proxy's
    # ANTHROPIC_BASE_URL. For every name Test-SessionEnvName matches, in this process or at user or machine scope, the app
    # gets what a Start-menu launch would (Get-ScopeEnv); CLAUDE_CODE_ENTRYPOINT is always dropped, whatever its scope.
    # This process's own values are put back after.
    $me = Get-Process -Id $PID; $was = $me.PriorityClass
    $stash = @{}
    try {
      $names = @(@(Get-ChildItem Env: | ForEach-Object Name) + @(Get-ScopeEnvNames) | Sort-Object -Unique |
                 Where-Object { (Test-SessionEnvName $_ ([Environment]::GetEnvironmentVariable($_))) -or
                                ($_ -eq 'ANTHROPIC_BASE_URL' -and (Test-SessionEnvName $_ (Get-ScopeEnv $_))) })   # only that name's match depends on its value
      foreach ($n in $names) {
        $stash[$n] = [Environment]::GetEnvironmentVariable($n)      # $null: not set here, so removed again after
        $v = if ($n -eq 'CLAUDE_CODE_ENTRYPOINT') { $null } else { Get-ScopeEnv $n }
        if ($v) { Set-Item -LiteralPath "Env:\$n" -Value $v } else { Remove-Item -LiteralPath "Env:\$n" -ErrorAction SilentlyContinue }
      }
      if ("$was" -eq 'Idle' -or "$was" -eq 'BelowNormal') { try { $me.PriorityClass = 'Normal' } catch {} }
      if ($l.args.Count) { Start-Process -FilePath $l.file -ArgumentList $l.args } else { Start-Process -FilePath $l.file }
    } finally {
      try { $me.PriorityClass = $was } catch {}
      foreach ($k in $stash.Keys) {
        try { if ($null -eq $stash[$k]) { Remove-Item -LiteralPath "Env:\$k" -ErrorAction SilentlyContinue } else { Set-Item -LiteralPath "Env:\$k" -Value $stash[$k] } } catch {}
      }
    }
    return $true
  } catch { Write-Host "Could not reopen the Claude app: $($_.Exception.Message)" -ForegroundColor DarkYellow; return $false }
}
function Invoke-SwitchRelaunch([string]$label) {
  # --switch <label> --relaunch. Closing first, then the ordinary switch with every one of its gates; the app is reopened
  # afterwards, on the new login, or on the old one when the switch refused (Invoke-Switch exits, so this runs in finally).
  # Exit 3: switched, but the app could not be reopened.
  # the switch's own refusals that need no closed app come first: a mistyped or poisoned seat must never close the app
  if (-not (Test-SwitchTarget $label)) { exit 1 }
  $wasRunning = @(Get-AppProcs).Count -gt 0
  if (-not (Close-AppGracefully)) {
    # nothing was switched, so the app goes back on its old login when only a windowless helper of it outlived the wait
    if ($script:CloseAppGone) {
      $script:CloseWhy = $script:CloseGoneWhy
      $script:CloseSteps = if (Start-ClaudeApp) { $script:CloseGoneSteps } else { 'Could not reopen it; it is on the old login: open it from the Start menu.' }
    }
    # the dashboard shows only this line's first 200 characters: the reason and the retry steps fit in them, the PID list (it can be long) goes last
    $pids = if ($script:CloseLeft.Count) { " PIDs left: $($script:CloseLeft -join ', ')." } else { '' }
    Write-Host (Format-AbortLine $script:CloseWhy $script:CloseSteps $pids) -ForegroundColor Red
    exit 1
  }
  $script:SwitchDone = $false
  try { Invoke-Switch $label }
  finally {
    if ($script:SwitchDone) {
      if (Start-ClaudeApp) { Write-Host "Relaunched the Claude app on seat $(Resolve-Label $label)." -ForegroundColor Green }
      else {      # the switch stands; only the reopening failed. Exit 3 so a caller (the dashboard) does not report a plain success
        Write-Host "Switched to seat $(Resolve-Label $label), but the Claude app could not be reopened; open it from the Start menu." -ForegroundColor Red
        exit 3
      }
    } elseif ($wasRunning) {
      if (Start-ClaudeApp) { Write-Host "Switch failed; relaunched the Claude app on its old login." -ForegroundColor Red }
      else { Write-Host "Switch failed (the reason is above), and the Claude app could not be reopened; open it from the Start menu." -ForegroundColor Red }    # last line: a caller shows it, so it must say the switch failed
    }
  }
}
function Copy-Dir($src,$dst){ robocopy $src $dst /E /R:0 /W:0 /NFL /NDL /NJH /NJS /NC /NS /NP | Out-Null }
function Mirror-Dir($src,$dst){ robocopy $src $dst /MIR /R:0 /W:0 /NFL /NDL /NJH /NJS /NC /NS /NP | Out-Null }

function Test-SeatName([string]$l) {
  # a seat name is one plain folder name: no leading dot (.active and .swap-backups are the rotator's own), no path separator,
  # no wildcard (the copy steps read seat paths as PowerShell wildcards), and no trailing dot or space (Windows drops it: 'B.' is B).
  # No backtick either (PowerShell reads `` in a path as an escape), no control character, and no Windows device name (NUL, CON.txt, 'nul .txt', COM1, COM¹, CONIN$...). Checked before --capture writes, before a switch, and for --rotate's candidates.
  [bool]($l -and $l -notmatch '^\.' -and $l -notmatch '[\\/:*?"<>|\[\]`]' -and $l -notmatch '[. ]$' -and $l -notmatch '[\x00-\x1f]' -and $l -notmatch '^(con|prn|aux|nul|conin\$|conout\$|(com|lpt)[1-9\u00b9\u00b2\u00b3]) *(\.|$)')
}
function Test-SeatRoot {
  # the capture and switch copy steps read the seat root as a PowerShell wildcard path: a [ ] * or ? in it (a profile folder like
  # C:\Users\Sam[1]), or a backtick (read as an escape), would make them skip files and still report success, so both refuse plainly
  # the live app folder ($AppDir, under APPDATA, which can be redirected) is copied the same way, so it is checked too
  $bad = @($SeatRoot, $AppDir) | Where-Object { $_ -match '[\[\]*?`]' } | Select-Object -First 1
  if (-not $bad) { return $true }
  Write-Host "The folder $bad contains [ ] * ? or a backtick, which this script cannot copy to or from. Nothing changed." -ForegroundColor Red
  $false
}
function Test-SwitchTarget([string]$label) {
  # $true when <label> names a captured seat whose snapshot passes the integrity gate; otherwise prints why and returns $false.
  # Needs no closed app, so --relaunch runs it before asking the app to quit.
  if (-not $label) { Write-Host "Usage: --switch <label>" -ForegroundColor Red; return $false }
  if (-not (Test-SeatName $label)) { Write-Host "'$label' is not a seat name: a seat is one plain folder name, with no leading dot, path separator or wildcard." -ForegroundColor Red; return $false }
  if (-not (Test-SeatRoot)) { return $false }
  if (Test-SeatAlias $label) { Write-Host "'$label' is another name (a short name) for an existing seat folder: use the seat's own name (--list)." -ForegroundColor Red; return $false }
  $label = Resolve-Label $label
  $src = Join-Path $SeatRoot $label
  # only an existing folder directly under the seat root (hidden ones too), matched exactly (Resolve-Label returns the input unchanged when nothing matches)
  if (-not @(Get-ChildItem -LiteralPath $SeatRoot -Directory -Force -ErrorAction SilentlyContinue | Where-Object { [string]::Equals($_.Name, $label, [StringComparison]::Ordinal) }).Count) { Write-Host "No captured profile '$label'. Run --capture $label while logged into that account first." -ForegroundColor Red; return $false }
  # Integrity gate: never apply a seat whose snapshot holds a different account than the
  # seat was captured as. Catches any poisoned snapshot LOUDLY instead of logging you
  # into the wrong account.
  $owner = Get-SeatOwnerUuid $label
  if ($owner) {
    $snapUuid = try { (Get-Content (Join-Path $src 'config.json') -Raw | ConvertFrom-Json -AsHashtable)['lastKnownAccountUuid'] } catch { '' }
    if ($snapUuid -and $snapUuid -ne $owner) {
      Write-Host "REFUSED: seat '$label' snapshot holds account uuid $snapUuid, but the seat belongs to $owner." -ForegroundColor Red
      Write-Host "The snapshot is corrupted/poisoned. Log into the right account in the app, quit, then re-run --capture $label." -ForegroundColor Yellow
      return $false
    }
  }
  $true
}
function Copy-SeatSessions([string]$from, [string]$to) {
  # app-seat-mirror.py: the sessions account $from's bucket shows that $to's lacks are copied into $to's. Never fatal to the switch.
  # Returns $true only when it gave up because a history sync still held the lock (the caller then does not wait for it again); else $false.
  $mirror = Join-Path $PSScriptRoot 'app-seat-mirror.py'
  if ($from -eq $to) { return $false }
  if ($from -notmatch '^[0-9a-f-]{36}$' -or $to -notmatch '^[0-9a-f-]{36}$') { Write-Host "  (carrying the previous seat's sessions skipped: unknown account id for this or the previous seat)" -ForegroundColor DarkYellow; return $false }
  if (-not (Test-Path $mirror)) { Write-Host "  (carrying the previous seat's sessions skipped: $mirror is missing)" -ForegroundColor DarkYellow; return $false }
  [string[]]$py = if (Get-Command py -ErrorAction SilentlyContinue) { 'py', '-3' } else { 'python' }
  # the history sync's own run lock, so a sync already running (scheduled, hook or manual) can't clone a session this also copies
  $lock = $null; $until = (Get-Date).AddMinutes(3); $said = $false
  while (-not $lock) {
    try { $lock = [IO.File]::Open((Join-Path $SeatRoot '.sync-history.lock'), 'OpenOrCreate', 'ReadWrite', 'None') }
    catch [IO.IOException] {   # only a sharing violation means a sync holds it
      if (($_.Exception.HResult -band 0xFFFF) -notin 32, 33) { Write-Host "  (carrying the previous seat's sessions skipped: $($_.Exception.Message))" -ForegroundColor DarkYellow; return $false }
      if (-not $said) { Write-Host "  waiting for a running history sync to finish before carrying sessions (up to 3 min); do not reopen the app until the switch finishes..." -ForegroundColor DarkGray; $said = $true }
      if ((Get-Date) -ge $until) { Write-Host "  (carrying the previous seat's sessions skipped: a history sync is still running)" -ForegroundColor DarkYellow; return $true }
      Start-Sleep 2
    }
    catch { Write-Host "  (carrying the previous seat's sessions skipped: $($_.Exception.Message))" -ForegroundColor DarkYellow; return $false }
  }
  $global:LASTEXITCODE = 0
  $enc = $null; try { $enc = [Console]::OutputEncoding } catch {}
  try {
    if (Test-AppRunning) {      # closed when the switch began; a reopen while the carry waited for the lock would have the app rewrite its records from memory (finally releases the lock)
      Write-Host "  (carrying the previous seat's sessions skipped: the Claude app was reopened during the switch; to carry them, switch back to the previous seat and then to this one again, with the app closed)" -ForegroundColor DarkYellow
      return $false
    }
    try { [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false) } catch {}     # the mirror prints UTF-8 (a title may not be ASCII)
    & $py[0] @($py | Select-Object -Skip 1) -I $mirror $from $to --root (Join-Path $AppDir 'claude-code-sessions') 2>&1 | ForEach-Object { Write-Host "  $_" -ForegroundColor DarkGray }
    if ($LASTEXITCODE -eq 3) { Write-Host "  (carrying the previous seat's sessions skipped, not failed: the new seat's folder or record named above could not be read. Close whatever holds it (antivirus, sync tool) or fix its permissions (a broken link named like a record can be removed), then switch again. Do not delete a real record or folder: it is this seat's own data)" -ForegroundColor DarkYellow }
    elseif ($LASTEXITCODE -ne 0) { Write-Host "  (carrying the previous seat's sessions failed: the mirror exited $LASTEXITCODE; see the lines above)" -ForegroundColor DarkYellow }   # a Python traceback above is gray like any output
  }
  catch { Write-Host "  (carrying the previous seat's sessions skipped: $($_.Exception.Message))" -ForegroundColor DarkYellow }
  finally {
    if ($enc) { try { [Console]::OutputEncoding = $enc } catch {} }
    $lock.Dispose()
  }
  return $false
}
function Invoke-Switch([string]$label) {
  if (-not (Test-SwitchTarget $label)) { exit 1 }
  $label = Resolve-Label $label
  $src = Join-Path $SeatRoot $label
  Assert-Closed
  $seatLock = Enter-SeatLock
  # Re-capture the login we're LEAVING into its own profile FIRST, so returning to it later
  # doesn't force a re-sign-in. The seat to re-capture into is identified by the LIVE
  # login's account uuid, never by .active: a manual in-app log-in/out desyncs .active,
  # and a blind re-capture then writes the wrong account into a seat (that's exactly how
  # seat A once ended up holding the Noshim login).
  $liveUuid = Get-AppAccountUuid
  $prev = Find-SeatByUuid $liveUuid
  if ($prev -and -not (Test-SameSeat $prev $label)) {
    $pdst = Join-Path $SeatRoot $prev
    foreach ($f in $LoginFiles) { if (Test-Path "$AppDir\$f") { Copy-Item "$AppDir\$f" "$pdst\$f" -Force } }
    foreach ($d in $LoginDirs)  { if (Test-Path "$AppDir\$d") { Mirror-Dir "$AppDir\$d" "$pdst\$d" } }
    "captured=$stamp account=$(Get-ProfileEmail $prev) uuid=$liveUuid label=$prev" | Set-Content "$pdst\meta.txt" -Encoding UTF8
    Write-Host "Re-captured '$prev' (kept its login fresh -- no re-sign-in when you switch back)." -ForegroundColor DarkGray
  } elseif (-not $prev) {
    Write-Host "Live login (uuid $liveUuid) doesn't match any captured seat -- NOT re-capturing." -ForegroundColor DarkYellow
    Write-Host "If you logged in manually and want this login saved, quit and run --capture <label> first." -ForegroundColor DarkYellow
  }
  $bk = Join-Path $SeatRoot ".swap-backups\$stamp"
  New-Item -ItemType Directory -Path $bk -Force | Out-Null
  # 1) back up current login (files copied, dirs MOVED aside = reversible, nothing deleted)
  foreach ($f in $LoginFiles) { if (Test-Path "$AppDir\$f") { Copy-Item "$AppDir\$f" "$bk\$f" -Force } }
  foreach ($d in $LoginDirs)  { if (Test-Path "$AppDir\$d") { Move-Item "$AppDir\$d" "$bk\$d" -Force } }
  # 2) apply the chosen profile
  foreach ($f in $LoginFiles) { if (Test-Path "$src\$f") { Copy-Item "$src\$f" "$AppDir\$f" -Force } }
  foreach ($d in $LoginDirs)  { if (Test-Path "$src\$d") { Copy-Dir "$src\$d" "$AppDir\$d" } }
  $label | Set-Content "$SeatRoot\.active" -Encoding UTF8
  Write-Host "Switched the Claude app login to profile '$label' ($(Get-ProfileEmail $label))." -ForegroundColor Green
  $seatLock.Dispose()
  Write-Host "Previous login backed up at: $bk" -ForegroundColor DarkGray
  # Retention (owner-approved 2026-10-20): keep the newest 10 swap backups. With no limit this folder
  # reached 181 copies / 63 GB and filled C:. Only stamp-named dirs are touched, newest first, so the
  # backup just written above is always kept; a failed delete is reported, never fatal to the switch.
  $SwapKeep = 10
  $swaps = Get-ChildItem -LiteralPath (Join-Path $SeatRoot '.swap-backups') -Directory -ErrorAction SilentlyContinue |
           Where-Object { $_.Name -match '^\d{8}-\d{6}$' } | Sort-Object Name -Descending
  foreach ($old in ($swaps | Select-Object -Skip $SwapKeep)) {
    try { Remove-Item -LiteralPath $old.FullName -Recurse -Force -ErrorAction Stop }
    catch { Write-Host "Could not prune old swap backup $($old.Name): $($_.Exception.Message)" -ForegroundColor DarkYellow }
  }
  # 3) carry the sessions the seat left was showing, bar the exclusions in the usage header (the sync below carries only recent, substantive ones of one folder)
  $toUuid = Get-SeatOwnerUuid $label
  if (-not $toUuid) { $toUuid = Get-AppAccountUuid }      # a seat captured before owner-uuid.txt existed has none; the swap above already put its config.json live, which names the account
  $syncBusy = $false
  if ($liveUuid -notmatch '^[0-9a-f-]{36}$' -or $toUuid -notmatch '^[0-9a-f-]{36}$') {      # two '(unknown)' sentinels must not read as one account
    Write-Host "  (carrying the previous seat's sessions skipped: unknown account id for this or the previous seat)" -ForegroundColor DarkYellow
  } else {
    if ($toUuid -eq $liveUuid -and (-not $prev -or -not (Test-SameSeat $prev $label))) {   # Copy-SeatSessions stays silent for from = to, a real same-seat switch
      Write-Host "  (carrying the previous seat's sessions skipped: the new seat's account id is the same as the old one's)" -ForegroundColor DarkYellow
    }
    $syncBusy = [bool](Copy-SeatSessions $liveUuid $toUuid)   # true: a running history sync (scheduled, hook or manual) held its lock for 3 min already
  }
  # 3b) make this account's app history show the app sessions recorded on the other seats (the sync adds a terminal-shaped record only for a pin it has resolved, or when a real record on any seat, archived or not, names it as a parent or chain root: see the sync's header and its FAMILIES section)
  $sync = "$env:USERPROFILE\.grok\bin\sync-app-history.ps1"   # stays in .grok\bin (scheduled task points there)
  if (Test-Path $sync) {
    Write-Host "Syncing session history into the app index..." -ForegroundColor DarkGray
    if ($syncBusy) { Write-Host "  (a running history sync (scheduled, hook or manual) held the lock for 3 min: this one is skipped if it still does, rather than waiting another 3 min with the app closed)" -ForegroundColor DarkYellow }
    try {
      if ($syncBusy) {
        if ((Get-Command $sync).Parameters.ContainsKey('NoWait')) { & $sync -NoWait }
        else { Write-Host "  (the deployed sync-app-history.ps1 predates -NoWait: redeploy it from this repo; this run is silent)" -ForegroundColor DarkYellow; & $sync -Quiet }
      } else { & $sync }
    } catch { Write-Host "  (history sync skipped: $($_.Exception.Message))" -ForegroundColor DarkYellow }
  }
  # 4) tell the box which seat the app is on now (heartbeat issue); never fatal to the switch
  $pub = Join-Path $PSScriptRoot 'app-seat-publish.ps1'
  if (Test-Path $pub) {
    try { & $pub | Out-Null } catch { Write-Host "  (app-seat publish skipped: $($_.Exception.Message))" -ForegroundColor DarkYellow }
  }
  Write-Host "To undo: --switch <previous-label>, or restore that backup folder into $AppDir." -ForegroundColor DarkGray
  $script:SwitchDone = $true
  if (-not $Relaunch) { Write-Host "Now reopen the Claude desktop app." -ForegroundColor Cyan }
}

# ---- flag parse ----
$mode = $null; $label = $null; $Relaunch = $false
$a = @($Args | Where-Object { $_ })
for ($i=0; $i -lt $a.Count; $i++) {
  switch -regex ($a[$i]) {
    '^--?(status|st)$'        { $mode='status' }
    '^--?(usage|u)$'          { $mode='usage' }
    '^--?refresh$'            { $usageRefresh = $true }
    '^--?relaunch$'           { $Relaunch = $true }
    '^--?(list|ls)$'          { $mode='list' }
    '^--?(help|h|\?)$'        { $mode='help' }
    '^--?(capture|save|add)$' { $mode='capture'; if ($i+1 -lt $a.Count){ $label=$a[$i+1]; $i++ } }
    '^--?(switch|use|to)$'    { $mode='switch';  if ($i+1 -lt $a.Count){ $label=$a[$i+1]; $i++ } }
    '^--?(rotate|toggle|swap|next)$' { $mode='rotate'; if (($i+1 -lt $a.Count) -and ($a[$i+1] -notmatch '^-')){ $label=$a[$i+1]; $i++ } }
    default {
      Write-Host "Unknown command: $($a[$i])" -ForegroundColor Red
      Write-Host "Valid: --status | --list | --switch <label> | --rotate [label] | --capture <label> | --help" -ForegroundColor Yellow
      exit 2
    }
  }
}
if (-not $mode) { $mode='status' }
if ($Relaunch -and $mode -ne 'switch') { Write-Host "--relaunch works with --switch <label> only." -ForegroundColor Red; exit 2 }
# Dot-sourcing imports the functions for test-app-relaunch.ps1 (same pattern as claude-cli-account.ps1).
if ($MyInvocation.InvocationName -eq '.') { return }

New-Item -ItemType Directory -Path $SeatRoot -Force | Out-Null

switch ($mode) {
  'help' { $h = @(Get-Content $PSCommandPath); $end = [array]::IndexOf($h, '#>'); if ($end -lt 1) { $end = $h.Count - 1 }; $h[1..$end]; break }     # line 2 through the header's closing #>

  'status' {
    $procs = @(Get-AppProcs)
    Write-Host "Claude desktop app: " -NoNewline
    if ($procs.Count) { Write-Host "RUNNING (PIDs $($procs.Id -join ', '))" -ForegroundColor Yellow } else { Write-Host "not running" -ForegroundColor Green }
    $liveUuid = Get-AppAccountUuid
    $liveSeat = Find-SeatByUuid $liveUuid
    Write-Host "App account UUID (config.json)     : $liveUuid"
    if ($liveSeat) { Write-Host "Live login = seat                  : $liveSeat ($(Get-ProfileEmail $liveSeat))" }
    else { Write-Host "Live login = seat                  : (matches no captured seat)" -ForegroundColor DarkYellow }
    $active = if (Test-Path "$SeatRoot\.active") { Resolve-Label ((Get-Content "$SeatRoot\.active" -Raw).Trim()) } else { '(never switched via this tool)' }
    Write-Host "Last switched-to profile: $active"
    if ($liveSeat -and $active -and $liveSeat -ne $active) {
      Write-Host "NOTE: live login ($liveSeat) != last switch ($active) -- someone logged in/out manually in the app." -ForegroundColor Yellow
    }
    Write-Host "Captured profiles:"
    $profs = Get-ChildItem $SeatRoot -Directory -ErrorAction SilentlyContinue | Where-Object { $_.Name -notmatch '^\.' }
    if ($profs) {
      $profs | ForEach-Object {
        $ts = if (Test-Path "$($_.FullName)\meta.txt") { ((Get-Content "$($_.FullName)\meta.txt" -Raw) -replace '.*captured=([0-9\-]+).*', '$1').Trim() } else { '?' }
        Write-Host "  - $($_.Name)  [$(Get-ProfileEmail $_.Name)]  captured $ts"
      }
    } else { Write-Host "  (none yet - use --capture <label>)" }
    break
  }

  'usage' {
    # App seats are the same Anthropic accounts as the CLI profiles (matched by label), so the
    # per-account windows — session, weekly, and Fable — come from the CLI rotator's probe.
    $cliArgs = @('--usage'); if ($usageRefresh) { $cliArgs += '--refresh' }
    pwsh -NoProfile -File (Join-Path $PSScriptRoot 'claude-cli-account.ps1') @cliArgs
    break
  }

  'list' {
    # Mark STAGED seats (dir exists, no captured login) the way claude-cli-account.ps1 marks
    # "(NO TOKEN)". A staged seat gets its email from the synced .claude-cli-accounts entry, so
    # without this marker it looks identical to a real one -- which is the whole failure it exists
    # to prevent: knowing the seat is there AND that you still have to log into it.
    Get-ChildItem $SeatRoot -Directory -ErrorAction SilentlyContinue | Where-Object { $_.Name -notmatch '^\.' } | ForEach-Object {
      $staged = -not (Test-Path (Join-Path $_.FullName 'config.json'))
      "{0,-20} {1}{2}" -f $_.Name, (Get-ProfileEmail $_.Name), $(if ($staged) { '   (NOT CAPTURED -- run: --switch ' + $_.Name + '  to log in)' } else { '' })
    }
    break
  }

  'capture' {
    if (-not $label) { Write-Host "Usage: --capture <label>" -ForegroundColor Red; exit 1 }
    if (-not (Test-SeatName $label)) { Write-Host "'$label' is not a seat name: use one plain folder name, with no leading dot, path separator or wildcard." -ForegroundColor Red; exit 1 }
    if (-not (Test-SeatRoot)) { exit 1 }
    if (Test-SeatAlias $label) { Write-Host "'$label' is another name (a short name) for an existing seat folder: capture under the seat's own name (--list)." -ForegroundColor Red; exit 1 }
    Assert-Closed
    # Duplicate-owner gate: capturing a login already pinned to ANOTHER seat just clones
    # that seat under a new name — then "switching" to the new label silently lands on the
    # old account (how seat E got captured as a copy of c, 2026-07-07). The uuid must be
    # unique across seats; log into the target account first.
    $curUuid = Get-AppAccountUuid
    $dupe = Find-SeatByUuid $curUuid
    if ($dupe -and -not (Test-SameSeat $dupe (Resolve-Label $label))) {
      Write-Host "REFUSED: the app's current login (uuid $curUuid) is already captured as seat '$dupe' ($(Get-ProfileEmail $dupe))." -ForegroundColor Red
      Write-Host "Capturing it as '$label' would make '$label' a duplicate of '$dupe' -- switching to it would land on the same account." -ForegroundColor Yellow
      Write-Host "Open the app, log in as the '$label' account (Settings > Log out > log in), quit fully, then re-run --capture $label." -ForegroundColor Yellow
      exit 1
    }
    $seatLock = Enter-SeatLock
    $dst = Join-Path $SeatRoot $label
    New-Item -ItemType Directory -Path $dst -Force | Out-Null
    foreach ($f in $LoginFiles) { if (Test-Path "$AppDir\$f") { Copy-Item "$AppDir\$f" "$dst\$f" -Force } }
    foreach ($d in $LoginDirs)  { if (Test-Path "$AppDir\$d") { Copy-Dir "$AppDir\$d" "$dst\$d" } }
    "captured=$stamp account=$(Get-ProfileEmail $label) uuid=$(Get-AppAccountUuid) label=$label" | Set-Content "$dst\meta.txt" -Encoding UTF8
    (Get-AppAccountUuid) | Set-Content "$dst\owner-uuid.txt" -Encoding UTF8   # pins this seat to this account
    Write-Host "Captured current login as profile '$label' (uuid $(Get-AppAccountUuid)) -> $dst" -ForegroundColor Green
    $seatLock.Dispose()
    break
  }

  'switch' { if ($Relaunch) { Invoke-SwitchRelaunch $label } else { Invoke-Switch $label }; break }

  'rotate' {
    if ($label) { Invoke-Switch $label; break }
    # config.json = "this seat actually holds a captured login". Mirrors claude-cli-account.ps1's
    # Get-Candidates, which requires token.txt for exactly the same reason. Without this, an EMPTY
    # seat dir (the way you stage a seat you have not logged into yet, e.g. one that exists on the
    # other machine) joins the cycle, and --rotate silently lands on it: Invoke-Switch moves the
    # current login aside, copies nothing in, and you are logged out mid-session with no warning.
    # --switch <label> still targets an empty seat deliberately, which is how you get the login prompt.
    # (a folder whose name is not a seat name, e.g. one from before the name rule, is skipped: every switch would refuse it)
    $names = @(Get-ChildItem $SeatRoot -Directory -ErrorAction SilentlyContinue | Where-Object { (Test-SeatName $_.Name) -and (Test-Path (Join-Path $_.FullName 'config.json')) } | Select-Object -ExpandProperty Name | Sort-Object)
    if ($names.Count -lt 2) { Write-Host "Need at least 2 CAPTURED profiles to rotate (have $($names.Count)). Seats with no config.json are staged but not captured -- use --switch <label> to log into one." -ForegroundColor Red; exit 1 }
    $cur = if (Test-Path "$SeatRoot\.active") { Resolve-Label ((Get-Content "$SeatRoot\.active" -Raw).Trim()) } else { '' }
    $idx = [array]::IndexOf($names, $cur)
    $next = if ($idx -lt 0) { $names[0] } else { $names[($idx + 1) % $names.Count] }
    Write-Host "Rotating app login: $cur -> $next" -ForegroundColor Cyan
    Invoke-Switch $next
    break
  }
}
