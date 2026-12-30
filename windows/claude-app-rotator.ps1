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
  - Login folders are only RENAMED whole into a timestamped backup (reversible) before
    the new ones are copied in; caches / vm_bundles are never touched. Re-capturing the
    departing seat MIRRORS the live login over its stash (robocopy /MIR), removing
    stash files that are no longer live; the other deletions and overwrites are
    described in README-claude-rotator.md under "What it deletes". It also rewrites
    the pin list in claude_desktop_config.json, keeping the old file under
    .sidebar-sync-backups.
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
                                             # exit 3 if the switch stood but the app could not be reopened;
                                             # exit 1 after a late error (a step AFTER the install failed): the switch stands, the app is still reopened on the target
  claude-app-rotator.ps1 --rotate [label]    # cycle to the next profile (or switch to <label>)
  claude-app-rotator.ps1 --capture <label>   # save the CURRENT login as profile <label>
  claude-app-rotator.ps1 --clear-install-failed --yes  # forget a failed-install record after restoring the profile by hand (without --yes it only prints the facts and does not clear)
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

function Get-ProcPath($p) {
  # .Path is empty for a process running as administrator (a CLI session in an admin terminal); the limited query still reads its exe.
  $path = $p.Path
  if ($path) { return $path }
  if (-not ('RotatorProcPath' -as [type])) {
    Add-Type @'
using System; using System.Runtime.InteropServices; using System.Text;
public static class RotatorProcPath {
  [DllImport("kernel32.dll")] static extern IntPtr OpenProcess(uint access, bool inherit, int pid);
  [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr h);
  [DllImport("kernel32.dll", CharSet = CharSet.Unicode)] static extern bool QueryFullProcessImageNameW(IntPtr h, uint flags, StringBuilder path, ref uint size);
  public static string Get(int pid) {   // "" when it cannot be read
    IntPtr h = OpenProcess(0x1000, false, pid); if (h == IntPtr.Zero) return "";
    try { uint n = 32768; var s = new StringBuilder((int)n); return QueryFullProcessImageNameW(h, 0, s, ref n) ? s.ToString() : ""; } finally { CloseHandle(h); }
  }
}
'@
  }
  [RotatorProcPath]::Get($p.Id)
}
function Test-AppPath([string]$path) {
  # The desktop app's own exe (either install flavour), never the CLI, which is also named claude.exe.
  $path -like '*\WindowsApps\Claude_*\app\Claude.exe' -or
  $path -like '*\AnthropicClaude\*\claude.exe'
}
function Test-AppProc($p) {
  try { Test-AppPath (Get-ProcPath $p) } catch { $false }
}
function Get-AppProcs {
  # Match BOTH desktop-app install flavours. The MSIX (WindowsApps) build was removed
  # on 2026-08-09 after Windows flagged it Modified/NeedsRemediation and refused to
  # activate it; the app now ships as a Squirrel install under %LOCALAPPDATA%.
  # Matching only the MSIX path made this return nothing, so Assert-Closed silently
  # passed and a switch would have swapped Local Storage / Network / IndexedDB out
  # from under a RUNNING app. Keep both patterns so either install is detected.
  # Both executables are named claude(.exe): filter by name first, so the path (slow to read on a loaded machine) is read only for those.
  Get-Process -Name claude -ErrorAction SilentlyContinue | Where-Object {
    $path = Get-ProcPath $_
    if (-not $path -and -not $_.HasExited) { throw "Cannot verify Claude process $($_.Id). Close it before switching seats." }
    Test-AppPath $path   # classify exactly the path we checked, even if a second query would fail
  }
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
  if (Test-Path $f) { "$(Get-Content $f -Raw)".Trim() } else { '' }          # an empty file reads as no owner, never as an error
}
function Find-SeatByUuid([string]$uuid) {
  # Which captured seat is this account? The uuid in the live config.json is the ONLY
  # ground truth for what's logged in; .active and ~/.claude.json both drift when the
  # user logs in/out manually inside the app.
  if (-not $uuid -or $uuid -eq '(unknown)') { return '' }
  # An owned seat is identified by its owner uuid alone. meta.txt (rewritten at every re-capture) is only the fallback for a seat captured before owner
  # files existed, so a seat whose owner is another account is never taken for this one because its meta.txt names this uuid.
  $seats = @(Get-ChildItem $SeatRoot -Directory -ErrorAction SilentlyContinue | Where-Object { $_.Name -notmatch '^\.' })
  foreach ($p in $seats) { if ((Get-SeatOwnerUuid $p.Name) -eq $uuid) { return $p.Name } }
  foreach ($p in $seats) {
    if (Get-SeatOwnerUuid $p.Name) { continue }
    $m = Join-Path $p.FullName 'meta.txt'   # fallback for seats captured before owner files
    if ((Test-Path $m) -and ((Get-Content $m -Raw) -match [regex]::Escape("uuid=$uuid"))) { return $p.Name }
  }
  return ''
}
function Get-ProfileEmail([string]$name) {
  # Prefer the correct email from the CLI account of the same label; fall back to meta.
  $cli = Join-Path (Join-Path (Join-Path $env:USERPROFILE '.claude-cli-accounts') $name) 'email.txt'
  if (Test-Path $cli) { return "$(Get-Content $cli -Raw)".Trim() }
  $meta = Join-Path (Join-Path $SeatRoot $name) 'meta.txt'
  if (Test-Path $meta) { return ("$(Get-Content $meta -Raw)" -replace '.*account=([^ ]+).*', '$1').Trim() }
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
      # the app lives for hours and is a user-facing program: it starts in its OWN launcher's folder, not in the caller's folder (that folder could never be
      # moved or deleted meanwhile). Only when that folder is missing does it fall back to the neutral folder (Get-NeutralDir); the python / cmd children (Start-IdleProcess) always use the neutral one.
      $sp = @{ FilePath = $l.file }
      if ($l.args.Count) { $sp['ArgumentList'] = $l.args }
      $wd = $null
      try { $ld = Split-Path -Parent $l.file; if ($ld -and (Test-Path -LiteralPath $ld -PathType Container)) { $wd = $ld } } catch {}
      if (-not $wd) { $wd = Get-NeutralDir }
      if ($wd) { $sp['WorkingDirectory'] = $wd }
      Start-Process @sp
    } finally {
      try { $me.PriorityClass = $was } catch {}
      foreach ($k in $stash.Keys) {
        try { if ($null -eq $stash[$k]) { Remove-Item -LiteralPath "Env:\$k" -ErrorAction SilentlyContinue } else { Set-Item -LiteralPath "Env:\$k" -Value $stash[$k] } } catch {}
      }
    }
    return $true
  } catch { Write-Host "Could not reopen the Claude app: $($_.Exception.Message)" -ForegroundColor DarkYellow; return $false }
}
# ---- sidebar PINS follow you across seats (agent-dashboard issue #10; engine: sidebar-sync.py, design: README "Sidebar pins follow you across seats") ----
# The rotator holds the seat lock with the app closed and owns every durable step. At a switch Python only READS the seats and builds a staging copy of the
# two sidebar databases (Local Storage, IndexedDB) under .sidebar-sync-work\<gen>\ (and commits the global state file); this script installs it, and commits
# the shared config. Python's only other writes to a seat are under that same .seat-write.lock: --verify (detached, after the switch) narrows
# <seat>\sidebar-baseline.json, and --forget / --reset delete a seat's baseline and departure marker.
$SidebarDirs    = @('Local Storage', 'IndexedDB')
$SidebarWork    = Join-Path $SeatRoot '.sidebar-sync-work'
$SidebarBackups = Join-Path $SeatRoot '.sidebar-sync-backups'
$SidebarKeep    = 10
$script:StageTimeoutSec = 60
$script:StartWaitSec    = 30
$script:HistoryLockWaitSec = 30     # --relaunch: how long to wait for a running history sync before deferring the reopening
$script:SeatLockHeld    = $null
$script:LockOwnedByRelaunch = $false   # --relaunch holds ONE lock from before the app is closed to after it is up again; Invoke-Switch then neither takes nor releases it
$GenPattern = '^\d{8}-\d{6}(-[0-9a-f]{4,12})?$'
$script:ProfileIntact   = $true      # after a refusal: is the old login verified back in place? (the relaunch reopens the app only if so)
$script:RestoreNote     = ''         # after a FAILED install: how to repair it (the retry, the original backup's name without its full path) and a short reason; --relaunch repeats it on its last line (the dashboard shows only its first 200 characters)
$script:LostDepartures  = @()         # seats whose departure was not recorded, so their edits are not synced: the full marker could not be written, the required sidebar folders were missing, or the seat has no owner-uuid.txt
$script:SwitchFailedLate = $false      # an error after the install had completed: the tail still runs, then the switch exits 1 (Invoke-SwitchRelaunch exits after reopening and starting the heartbeat)
$script:SwitchError     = ''          # the message of the error that ended Invoke-Switch's try early (caught there), whitespace collapsed, cut to ~60 characters
$script:LastWarn         = ''          # a warning the LAST line must carry whatever else it says (the sentinel could not be removed after a complete install)
$script:ClearRecordWarn  = 'Could not remove .install-failed.json: run --clear-install-failed --yes.'       # the last line's warning when the record stays after a complete install (also read by the tests)
$script:SidebarCreated   = New-Object System.Collections.Generic.List[string]       # the sidebar folders Install-SidebarPair created in this switch (Remove-SidebarDirs removes only these)
$script:SentinelPrev     = $null       # the failed-install sentinel's text as it was before this switch wrote ahead ($null: none)
$script:LostWhy          = @()         # report lines for departures that were not recorded, with the reason (a seat with no owner-uuid.txt)
$script:TwoVisits        = @()         # seats whose unmerged marker was replaced: two visits are folded into one delta
$script:SidebarNote     = ''         # 'Sidebar: ...' on the last line, which the dashboard shows (200 characters): no report path in it (a reason may quote an OS error text)
$script:SidebarWarn     = $false     # a note that needs attention goes FIRST on that line, so a cut keeps it
$script:RobocopyRc      = 0

function Enter-HistoryLock([int]$sec) {
  # The existing .sync-history.lock, opened exactly the way sync-app-history.ps1 opens it (OpenOrCreate, ReadWrite, FileShare.None). Held while the app
  # is launched, so a history sync cannot be mid-write of archive/pin flags as the app loads them. -> the stream, $null when a sync still holds it after
  # $sec seconds, or $true when the lock file cannot be opened for any other reason (nothing is running that holds it).
  $p = Join-Path $SeatRoot '.sync-history.lock'
  $end = (Get-Date).AddSeconds($sec)
  while ($true) {
    try { return [IO.File]::Open($p, 'OpenOrCreate', 'ReadWrite', 'None') }
    catch [IO.IOException] {
      if (($_.Exception.HResult -band 0xFFFF) -notin 32, 33) { return $true }
      if ((Get-Date) -ge $end) { return $null }
      Start-Sleep -Milliseconds 500
    }
    catch { return $true }
  }
}
function Start-AppSeatHeartbeat {
  # --relaunch only, after the lock is released: the box heartbeat is started OFF the critical path. The existing scheduled task when it is registered;
  # else the publisher detached through cmd (ShellExecute, no handle inheritance) with its output in a file. Either way this script's last line stays
  # the relaunch + sidebar result; a missed start waits for the task's own 5-minute run.
  try {
    if (Get-ScheduledTask -TaskName 'Claude app-seat heartbeat' -ErrorAction SilentlyContinue) { Start-ScheduledTask -TaskName 'Claude app-seat heartbeat' -ErrorAction Stop; return }
  } catch {}
  try {
    $pub = Join-Path $PSScriptRoot 'app-seat-publish.ps1'
    if (-not (Test-Path -LiteralPath $pub)) { return }
    $line = '/d /c "{0} > "{1}" 2>&1"' -f (Join-Args @('pwsh', '-NoProfile', '-File', $pub)), (Join-Path $SeatRoot '.app-seat-publish.out')
    $sp = @{ FilePath = 'cmd.exe'; ArgumentList = $line; WindowStyle = 'Hidden' }
    $nd = Get-NeutralDir; if ($nd) { $sp['WorkingDirectory'] = $nd }      # not the caller's folder, not the seat root
    Start-Process @sp | Out-Null
  } catch {}
}
function Release-SwitchLock { if (-not $script:LockOwnedByRelaunch) { Release-SeatLock } }
function New-SwitchGen {
  # One generation per switch, allocated UNDER the seat lock: the second-resolution stamp plus a pid/random suffix, and New-Item (no -Force) fails
  # if the directory exists, so two switches can never share a staging directory. The same name labels the swap backup and the config backup.
  $null = New-Item -ItemType Directory -Path $SidebarWork -Force
  for ($i = 0; $i -lt 20; $i++) {
    $g = '{0}-{1:x4}{2:x4}' -f $stamp, ($PID -band 0xFFFF), (Get-Random -Maximum 65536)
    try { $null = New-Item -ItemType Directory -Path (Join-Path $SidebarWork $g) -ErrorAction Stop; return $g } catch {}
  }
  throw 'could not allocate a unique sidebar generation'
}
function Release-SeatLock { if ($script:SeatLockHeld) { try { $script:SeatLockHeld.Dispose() } catch {}; $script:SeatLockHeld = $null } }
function Try-EnterSeatLock {
  # Enter-SeatLock without the exit: the relaunch decides under the lock but must never abort a finished switch.
  $null = New-Item -ItemType Directory -Path $SeatRoot -Force -ErrorAction SilentlyContinue
  $p = Join-Path $SeatRoot '.seat-write.lock'
  for ($i = 0; $i -lt 90; $i++) {
    try { return [IO.FileStream]::new($p, 'CreateNew', 'Write', 'None', 1, [IO.FileOptions]::DeleteOnClose) } catch { Start-Sleep 1 }
  }
  return $null
}
function Write-JsonAtomic([string]$path, $obj) {
  # temp sibling, then replace: a failure leaves the old file in place
  $tmp = "$path.tmp"
  [IO.File]::WriteAllText($tmp, ($obj | ConvertTo-Json -Depth 8 -Compress), [Text.UTF8Encoding]::new($false))
  [IO.File]::Move($tmp, $path, $true)
}
function Read-JsonFile([string]$path) {
  try { Get-Content -LiteralPath $path -Raw -ErrorAction Stop | ConvertFrom-Json -AsHashtable } catch { $null }
}
function Get-LiveCreation {
  # CreationTime (Windows file time) of each live sidebar leveldb dir: copy-in creates fresh dirs, so this changes at every activation and also
  # catches a database the app recreated (sidebar-sync.py reads the same numbers).
  $o = @{}
  foreach ($k in @(@('ls', "$AppDir\Local Storage\leveldb"), @('idb', "$AppDir\IndexedDB\https_claude.ai_0.indexeddb.leveldb"))) {
    $o[$k[0]] = if (Test-Path -LiteralPath $k[1]) { (Get-Item -LiteralPath $k[1]).CreationTimeUtc.ToFileTimeUtc() } else { $null }
  }
  $o
}
function Get-InstallFailedPath { Join-Path $SeatRoot '.install-failed.json' }
function Test-InstallFailed { Test-Path -LiteralPath (Get-InstallFailedPath) }       # the FILE is what counts: an unparsable one is present too (fail closed)
function Read-InstallFailed {
  # The sentinel's fields as STRINGS, never throwing, whatever the file holds. ok = $false when it could not be parsed (the fields are then empty and state is 'unreadable').
  # The sentinel is the failed-install record of the live profile:
  #   state    'in-progress' (written BEFORE the first folder is moved aside: a kill or crash after that leaves it) or 'failed' (a detected failure)
  #   seat     the target of the latest attempt      gen   the latest attempt's generation
  #   leaving  the seat that was live at the FIRST attempt, recorded only when its re-capture succeeded     recaptureFailed  that seat when its re-capture FAILED (its stash may be stale)
  #   uncaptured  $true when, at the FIRST attempt, the live login matched no captured seat
  #   backup   the backup of the FIRST attempt     attempts  @(@{ gen; seat; backup; ... }) every attempt, oldest first
  #   backupUnknown / unreadableKept  an earlier record could not be read (and the exact name of the copy it was kept as, .install-failed.json.unreadable-<gen>; empty when it was not kept)
  # Login folders are RENAMED (Move-DirAtomic), so each one that was live is either still live or whole in one of the attempts' backups: nothing here describes a split folder.
  $o = @{ ok = $false; state = 'unreadable'; seat = ''; leaving = ''; gen = ''; backup = ''; backupUnknown = $false; unreadableKept = ''; recaptureFailed = ''; attempts = @(); uncaptured = $false }
  $j = Read-JsonFile (Get-InstallFailedPath)
  if ($j -isnot [System.Collections.IDictionary]) { Start-Sleep -Milliseconds 300; $j = Read-JsonFile (Get-InstallFailedPath) }          # once more: a writer may be replacing it right now
  if ($j -isnot [System.Collections.IDictionary]) { return $o }
  $o.ok = $true; $o.state = 'failed'
  foreach ($k in @('state', 'seat', 'leaving', 'gen', 'backup', 'recaptureFailed')) { try { if ($null -ne $j[$k]) { $o[$k] = [string]$j[$k] } } catch {} }
  try { if ($j['attempts']) { $o.attempts = @($j['attempts']) } } catch {}
  try { $o.uncaptured = [bool]$j['uncaptured'] } catch {}
  try { $o.backupUnknown = [bool]$j['backupUnknown'] } catch {}
  try { if ($j['unreadableKept'] -is [string]) { $o.unreadableKept = [string]$j['unreadableKept'] } elseif ($j['unreadableKept']) { $o.unreadableKept = (Get-InstallFailedPath) + '.unreadable' } } catch {}          # a record written before the per-gen names has a boolean: its copy had the fixed name
  $o
}
function Test-LeavingNeedsRedo($fj, [string[]]$keys = @('not_synced', 'dismissed'), [bool]$whenUnread = $true) {
  # Do the leaving seat's pin changes need to be REDONE? The stage that handled the leaving seat ran in the FIRST failed attempt, so every gen named in the sentinel's `attempts` (and the
  # latest gen) is read. Each gen's result.json is read, or its decision.json when the stage was cut short before result.json (same not_synced / dismissed lists). $true when any of those lists the leaving seat as `not_synced` (its departure was unreadable) or as `dismissed` (the stage's own list of FULL markers with `baseline: null`, a first departure without a
  # baseline: nothing to compare), or when NONE of them could be read (unknown: say redo). $false only when at least one was read and none lists the seat.
  # $keys = 'groups_redo' asks the same about group edits only; $whenUnread is the answer when no file could be read.
  $gens = @()
  foreach ($a in @($fj.attempts)) { try { if ($a -is [System.Collections.IDictionary] -and $a['gen']) { $gens += [string]$a['gen'] } } catch {} }
  if ($fj.gen) { $gens += [string]$fj.gen }
  $gens = @($gens | Select-Object -Unique)
  $read = 0
  foreach ($g in $gens) {
    $rj = Read-JsonFile (Join-Path (Join-Path $SidebarWork $g) 'result.json')
    if ($rj -isnot [System.Collections.IDictionary]) { $rj = Read-JsonFile (Join-Path (Join-Path $SidebarWork $g) 'decision.json') }          # a stage cut short before result.json left only this
    if ($rj -isnot [System.Collections.IDictionary]) { continue }
    $read++
    foreach ($k in $keys) {
      $l = @(try { $rj[$k] } catch { @() })
      if ($l -contains $fj.leaving) { return $true }
    }
  }
  ($read -eq 0) -and $whenUnread
}
$GroupRedoAdvice = 'switch to a seat that does not have them yet (if the app is on it now, or that switch reports a problem, switch to another seat and then to it again), leave the app open for five minutes, then make them there'          # the same text as GREDO in sidebar-sync.py (why: there)
# groups_redo also names a seat whose groups were only not as the last switch delivered them (the app may not have kept them), and does not say which: so every report.txt line built from it ends in this, with the seat named (`there` would read as the seat the advice sends you to). The same text as gredo_if in sidebar-sync.py
function Get-GroupRedoIf($seats) { $s = @($seats) -join ' or '; ". If you changed no groups on $s, leave the groups on $s as they are" }
function Get-LeavingGroupsLost($fj) {
  # The report sentence for group edits the failed switch's stage dropped ('' when there are none, always with group sync off). Only a file that names the seat counts: '' when none could be read.
  if (-not $fj.leaving -or -not (Test-LeavingNeedsRedo $fj @('groups_redo') $false)) { return '' }
  "; group edits made on $($fj.leaving) before the failed switch were not synced: $GroupRedoAdvice$(Get-GroupRedoIf $fj.leaving)"
}
function Get-CutShortLine($dec) {
  # The report text for the seats a cut-short stage's decision.json names ('' when there is none)
  $decNs = @(try { $dec['not_synced'] } catch { @() })
  $line = if ($decNs.Count) { "; edits on $($decNs -join ', ') were not synced (the stage was cut short; its state commit may not have happened)" } else { '' }
  $decGr = @(@(try { $dec['groups_redo'] } catch { @() }) | Where-Object { $_ })          # group sync on only
  $only = @($decGr | Where-Object { $decNs -notcontains $_ })
  if ($only.Count) { $line += "; group edits on $($only -join ', ') were not synced (the stage was cut short; its state commit may not have happened)" }
  if ($decGr.Count) { $line += "; group edits, unless the next switch syncs them: $GroupRedoAdvice$(Get-GroupRedoIf $decGr)" }
  $line
}
function Add-NotePrefix([string]$text, [string]$prefix) {
  # 'Sidebar: ' + $prefix + the rest of the note, by string concatenation (never -replace: a seat name with '$0' or '$&' in it would be read as a substitution)
  if ($text.StartsWith('Sidebar: ')) { 'Sidebar: ' + $prefix + $text.Substring(9) } else { $text }
}
function Get-ShortSeatName([string]$n, [int]$max = 16) {
  # a seat name as the dashboard's note may carry it: at most $max characters (the end replaced by ...), so the note's length does not depend on how long a seat is called
  if ($n.Length -le $max) { $n } else { $n.Substring(0, [Math]::Max(1, $max - 3)) + '...' }
}
function Get-CombinedPinNote([string]$label, [string]$leaving, [bool]$redo, [bool]$groups = $false) {
  # the repair path's note when the entered seat's pending departure was dismissed AND the pin note applies: both seats stay named, each cut to 10 characters (Get-ShortSeatName: a longer name keeps its start and ends in ...) so the line is at most 80
  $a = Get-ShortSeatName $label 10
  # $groups (group sync on only): <leaving> has dropped group edits; its pins are named as not synced only with $redo
  if ($leaving -and $groups) { "Sidebar: edits on $a, $(if (-not $redo) { 'groups on ' })$(Get-ShortSeatName $leaving 10) not synced; see report.txt" }
  elseif ($leaving) { $b = Get-ShortSeatName $leaving 10; "Sidebar: edits on $a not synced; $(if ($redo) { 'redo pins on' } else { 'pins from' }) $b; see report.txt" }
  else { "Sidebar: edits on $a not synced; see report.txt" }
}
function Get-PendingGroupsNote([string]$label, [string]$leaving, [bool]$redo = $false) {
  # the repair path's note (group sync on only) when only the group log lacks the entered seat's departure; <leaving> is given when the failed switch lost edits of it, so it stays named ($redo: its pins too). At most 80 characters.
  if ($leaving) { "Sidebar: groups on $(Get-ShortSeatName $label 7) pending; $(if ($redo) { 'edits' } else { 'groups' }) on $(Get-ShortSeatName $leaving 7) not synced; see report.txt" }
  else { "Sidebar: group edits on $(Get-ShortSeatName $label 10) pending; see report.txt" }
}
function Get-FailedInstallPinNote([string]$leaving, [bool]$redo, [bool]$groups = $false) {
  # $groups (group sync on only): the failed switch dropped group edits of <leaving>; with $redo its pin changes were lost too, so the note says edits
  if ($groups) { return "Sidebar: $(if (-not $redo) { 'group ' })edits on $(Get-ShortSeatName $leaving 13) not synced; install failed: see report.txt" }
  $leaving = Get-ShortSeatName $leaving 16
  # The sidebar note a retry shows when seat <leaving> was left by a failed switch. It is what the dashboard shows (80 characters, a longer one is cut at its END, which would drop
  # the part that matters), so it states no promise and fits with a 16-character seat name (the long wording is in report.txt). $redo = the changes must be made again.
  if ($redo) { "Sidebar: skipped (install failed; redo pins made on $leaving)" } else { "Sidebar: skipped (install failed; pins from ${leaving}: see report.txt)" }
}
function Set-InstallSentinel([string]$state, [string]$seat, [string]$leaving, [string]$gen, [string]$bk, [string]$recapFailed = '') {
  # Writes the sentinel (atomically) in `state`. An existing readable one keeps its ORIGINAL `leaving`, `backup` and `uncaptured` (a second attempt backs up the already broken
  # profile) and gets this attempt added to `attempts` (the same gen is updated, not repeated). `leaving` is only ever a seat whose re-capture SUCCEEDED; a seat whose
  # re-capture failed is `recaptureFailed` instead (its stash is then not the good copy). An existing UNPARSABLE sentinel is first copied to
  # .install-failed.json.unreadable-<gen> (a name that is never reused), and the new one records the original backup as UNKNOWN (`backupUnknown`): this attempt's backup holds the already broken profile, so it is
  # never named as the old login. -> $true when written, $false (said) when not.
  try {
    $old = $null; $unreadable = $false; $kept = ''
    if (Test-InstallFailed) {
      $old = Read-InstallFailed
      if (-not $old.ok) {
        $unreadable = $true; $old = $null
        # the unreadable original is KEPT before anything overwrites it; if it cannot be kept nothing is written (the write-ahead then refuses: "Nothing was switched")
        # each unreadable record is kept under its OWN name (.unreadable-<gen>, a counter after it when that name exists): an earlier copy is never overwritten
        $kn = (Get-InstallFailedPath) + ".unreadable-$gen"; $kc = 1
        while (Test-Path -LiteralPath $kn) { $kc++; $kn = (Get-InstallFailedPath) + ".unreadable-$gen-$kc" }
        try { Copy-Item -LiteralPath (Get-InstallFailedPath) -Destination $kn -ErrorAction Stop; $kept = $kn }
        catch { Write-Host "  (could not keep the unreadable $(Get-InstallFailedPath) as $kn : $($_.Exception.Message))" -ForegroundColor DarkYellow; return $false }
      }
    }
    $att = @(); $lv = $leaving; $ob = $bk; $rf = $recapFailed; $unk = $unreadable; $ukept = $kept; $unc = [bool]$script:Uncaptured
    if ($old) {
      $att = @($old.attempts | Where-Object { $_ -is [System.Collections.IDictionary] -and [string]$_['gen'] -ne $gen })
      $unc = [bool]$old.uncaptured          # like `leaving`: what the FIRST attempt saw stays
      if ($old.leaving) { $lv = $old.leaving }
      if ($old.recaptureFailed -and -not $lv) { $rf = $old.recaptureFailed }
      if ($old.backupUnknown) { $unk = $true; $ukept = $old.unreadableKept }
      elseif ($old.backup) { $ob = $old.backup }
    }
    if ($unk) { $ob = '' }
    $now = [DateTime]::UtcNow.ToFileTimeUtc()
    $att = @($att) + @(@{ gen = $gen; seat = $seat; backup = $bk; state = $state; at = $now })
    Write-JsonAtomic (Get-InstallFailedPath) @{ state = $state; seat = $seat; leaving = $lv; recaptureFailed = $rf; gen = $gen; backup = $ob; backupUnknown = $unk; unreadableKept = $ukept; at = $now; attempts = $att; uncaptured = $unc }
    $true
  } catch { Write-Host "  (could not write $(Get-InstallFailedPath): $($_.Exception.Message))" -ForegroundColor DarkYellow; $false }
}
function Remove-EmptySwapBackup([string]$bk, [string]$gen = '') {
  # A switch REFUSED before it changed anything must not leave its backup folder behind: every leftover counts against $SwapKeep (10) in the pruning, so ten refusals would push every
  # real backup out. Login folders are renamed whole, so a backup that holds no SUB-folder holds only login-file copies (their originals are still live): it is removed. Kept, so the repair
  # advice never points at a deleted folder: a backup that holds a sub-folder, when the failed-install sentinel that was there before could not be read (its record stays as it is), and
  # when a sentinel that names THIS generation is still on disk. A removal that fails is reported, never fatal.
  try {
    if (-not $bk -or -not (Test-Path -LiteralPath $bk)) { return }
    if ($script:SentinelPrev -is [bool]) { return }
    if (Test-InstallFailed) {
      $raw = try { [IO.File]::ReadAllText((Get-InstallFailedPath)) } catch { $null }
      if ($null -eq $raw -or ($gen -and $raw.Contains($gen))) { return }
    }
    if (@(Get-ChildItem -LiteralPath $bk -Directory -Force -ErrorAction Stop).Count) { return }
    Remove-Item -LiteralPath $bk -Recurse -Force -ErrorAction Stop
  } catch { Write-Host "  (could not remove the unused swap backup folder $bk : $($_.Exception.Message))" -ForegroundColor DarkYellow }
}
function Restore-InstallSentinel {
  # the refusal after which the profile is whole again (everything put back): the sentinel is what it was before this switch wrote ahead (none = removed)
  if ($script:SentinelPrev -is [bool]) { return }          # the record that was there could not be read: it is not "restored" as empty, the current one stays
  if ($null -eq $script:SentinelPrev) { Clear-InstallFailed }
  else { try { [IO.File]::WriteAllText((Get-InstallFailedPath), [string]$script:SentinelPrev) } catch { Write-Host "  (could not restore $(Get-InstallFailedPath): $($_.Exception.Message))" -ForegroundColor DarkYellow } }
}
function Clear-InstallFailed {
  # removes the sentinel, once more after a short pause when it is still there (a scanner or the dashboard may hold it for a moment); said when it stays
  for ($i = 0; $i -lt 2; $i++) {
    try { Remove-Item -LiteralPath (Get-InstallFailedPath) -Force -ErrorAction Stop } catch { if (Test-Path -LiteralPath (Get-InstallFailedPath)) { if ($i -eq 0) { Start-Sleep -Milliseconds 300; continue } Write-Host "  (could not remove $(Get-InstallFailedPath): $($_.Exception.Message))" -ForegroundColor DarkYellow } }
    break
  }
}
function Get-AttemptBackups($f) {
  # every backup folder the failed install attempts named, oldest attempt first (then the original backup when no attempt names it)
  $l = @()
  foreach ($a in @($f.attempts)) { try { if ($a -is [System.Collections.IDictionary] -and $a['backup']) { $l += [string]$a['backup'] } } catch {} }
  if ($f.backup) { $l += [string]$f.backup }
  @($l | Select-Object -Unique)
}
function Get-RecordedBackups([string]$json) {
  # every backup folder a failed-install record (its JSON text) names: the attempts' backups and the first backup, oldest first, each once. A text that cannot be parsed names none.
  $l = @()
  try {
    $j = $json | ConvertFrom-Json -AsHashtable
    if ($j -is [System.Collections.IDictionary]) {
      foreach ($a in @($j['attempts'])) { try { if ($a -is [System.Collections.IDictionary] -and $a['backup']) { $l += [string]$a['backup'] } } catch {} }
      if ($j['backup']) { $l += [string]$j['backup'] }
    }
  } catch {}
  @($l | Select-Object -Unique)
}
function Get-RepairNote([string]$why, $f = $null, [int]$max = 167) {
  # the last line's repair advice after a failed install: a SHORT constant sentence and the seat name (at most $max = 167 characters: the caller's 33-character "Switch failed, app NOT reopened. "
  # prefix and this fit the dashboard's 200 with a 16-character seat name). Everything else is in --status. $why is kept for the callers; the dashboard line does not repeat it.
  if (-not $f) { $f = Read-InstallFailed }
  $n = if ($f.leaving) { "Run --switch $($f.leaving) to repair; details: --status." } else { 'Run a seat switch to repair; details: --status.' }
  if ($n.Length -le $max) { $n } else { 'Run a seat switch to repair; details: --status.' }
}
function Get-BackupLine([string]$bk) {
  # "Backup of what was live in this switch: <this switch's backup>", plus the backups of the failed-install record this switch cleared, read from $script:SentinelPrev (the record's text as it was BEFORE
  # this switch's own write-ahead): "(the failed install this switch repaired recorded these backups: <backups>)". Neutral facts only. The pruning of the same run keeps those backups (see $keepNamed).
  $t = "Backup of what was live in this switch: $bk"
  $rb = @(); if ($script:SentinelPrev -is [string]) { $rb = @(Get-RecordedBackups $script:SentinelPrev) }
  $other = @($rb | Where-Object { $_ -and $_ -ne $bk })
  if ($other.Count) { $t += " (the failed install this switch repaired recorded these backups: $($other -join ', '))" }
  $t
}
function Get-FailedFacts($f) {
  # FACTS only: fixed wording plus recorded values. The backups of the failed attempts (oldest first), and exactly one line about the re-capture / the live login / an unreadable earlier record.
  # The "either still live or whole in one of them" claim is made only for a record that was read; with an unreadable earlier record the backups it named are unknown, and a record that cannot be
  # read at all says only that.
  if (-not $f.ok) { return 'The record could not be read; its backups are not known.' }
  $bks = @(Get-AttemptBackups $f)
  $tail = if ($f.backupUnknown) { ' or in a backup the unreadable record named' } else { '' }
  $o = "Failed attempts' backups, oldest first: $(if ($bks.Count) { $bks -join ', ' } else { '(none recorded)' }). Each login folder that was live is either still live or whole in one of them$tail."
  if ($f.backupUnknown) { $o += " An earlier record was unreadable ($(if ($f.unreadableKept) { "kept as $($f.unreadableKept)" } else { 'not kept' })); its backups are not listed." }
  elseif ($f.recaptureFailed) { $o += " The re-capture of seat $($f.recaptureFailed) failed; its stash may be stale." }
  elseif ($f.leaving) { $o += " Seat $($f.leaving) was re-captured before the first attempt." }
  elseif ($f.uncaptured) { $o += ' The live login matched no captured seat.' }
  $o
}
function Get-RepairAdvice($f = $null, [switch]$Status) {
  # the console form of the advice: the facts (Get-FailedFacts), the repair, and how to clear the record for someone who restored by hand. `--status` itself leaves out "details: --status".
  if (-not $f) { $f = Read-InstallFailed }
  $det = if ($Status) { '' } else { ' details: --status.' }
  $run = if ($f.leaving) { "Run --switch $($f.leaving) to repair;$det" } else { "Run --switch <seat> to repair;$det" }
  if ($Status) { $run = $run.TrimEnd(';') + '.' }
  "$(Get-FailedFacts $f) $run If you restored the login by hand instead, run --clear-install-failed --yes."
}
function Invoke-ClearInstallFailed([switch]$Yes) {
  # --clear-install-failed [--yes]: for someone who restored the live profile by hand. WITHOUT --yes nothing is cleared (exit 1): it prints the facts and why (once the record is gone the next switch
  # saves the live profile over the seat it is logged in as (the next switch to a different seat, if that login matches a captured seat), so a broken profile would overwrite that seat's stash). WITH --yes the record is removed. No record: nothing to clear (with or without --yes).
  if (-not (Test-InstallFailed)) { Write-Host "No failed-install record ($(Get-InstallFailedPath)): nothing to clear." -ForegroundColor DarkGray; return }
  $lk = Try-EnterSeatLock
  if (-not $lk) { Write-Host "BLOCKED: $(Join-Path $SeatRoot '.seat-write.lock') is held (another switch or the seat keep-alive). Re-run in a minute." -ForegroundColor Red; exit 1 }
  try {
    $f = Read-InstallFailed
    if (-not $Yes) {
      Write-Host "Failed-install record $(Get-InstallFailedPath): state $($f.state), seat '$($f.seat)', gen $($f.gen), leaving '$($f.leaving)', backup $($f.backup)." -ForegroundColor Yellow
      Write-Host (Get-FailedFacts $f) -ForegroundColor Yellow
      Write-Host "Not cleared. Clear this only after restoring the live profile by hand: once it is gone, the next switch to a different seat saves the live profile over the seat it is logged in as (if that login matches a captured seat). If you have not restored it, run --switch <seat> instead: it does not save a profile while this record exists. To clear: --clear-install-failed --yes" -ForegroundColor Red
      exit 1
    }
    Write-Host "Removing $(Get-InstallFailedPath): state $($f.state), seat '$($f.seat)', gen $($f.gen), leaving '$($f.leaving)', backup $($f.backup)." -ForegroundColor Yellow
    Write-Host (Get-FailedFacts $f) -ForegroundColor Yellow
    Clear-InstallFailed
    if (Test-InstallFailed) { exit 1 }
    Write-Host "Cleared. The next switch to a different seat saves the live profile over the seat it is logged in as (if that login matches a captured seat)." -ForegroundColor Green
  } finally { $lk.Dispose() }
}
function Write-DepartureMarker([string]$seat, $marker, [string]$directory = '') {
  # The STARTED marker is part of the candidate, published only after a complete re-capture.
  # If the switch stops before the FULL marker, the stage cannot read it as a completed departure.
  if (-not $directory) { $directory = Join-Path $SeatRoot $seat }
  Write-JsonAtomic (Join-Path $directory 'sidebar-departure.json') $marker
}
$script:RotatorLocalJson = Join-Path $PSScriptRoot 'rotator.local.json'
$script:SwitchGroupsOn = $null          # the setting as read ONCE at the start of a switch (Invoke-Switch); $null before the first one: Get-SidebarGroupsOn then reads the file; each switch reads it afresh
function Get-SidebarGroupsOn {
  # One switch uses ONE answer: the stage, the verify, the baseline, the marker acknowledgment and the repair-path wording all see the value read at the start of Invoke-Switch
  # (a file edited or briefly unreadable mid-switch must not change it half-way; an unreadable file reads as off).
  if ($null -ne $script:SwitchGroupsOn) { return [bool]$script:SwitchGroupsOn }
  # Machine-local switch (agent-dashboard #10 PR 2): rotator.local.json "sidebarGroups": true makes the stage, the verify and the dry run also sync the sidebar GROUPS (--groups).
  # Default false and any unreadable file = off = exactly the pin sync: no group state is read or written. It is true on ONE machine only (two edit logs would duplicate groups).
  try { $j = Get-Content -LiteralPath $script:RotatorLocalJson -Raw -ErrorAction Stop | ConvertFrom-Json -AsHashtable; return [bool]($j -is [System.Collections.IDictionary] -and $j['sidebarGroups'] -is [bool] -and $j['sidebarGroups']) }
  catch { return $false }
}
function Test-DepAcknowledged([string]$seat, [string]$dep) {
  # Has the sync recorded this departure marker as merged? The pin state always; with groups on the group state too (a marker is replaced or dismissed only when BOTH acknowledge it).
  if (-not $dep) { return $false }
  $st = Read-JsonFile (Join-Path $SeatRoot '.sidebar-sync-state.json')
  $pin = try { $st['seats'][$seat]['dep'] -eq $dep } catch { $false }
  if (-not $pin) { return $false }
  if (-not (Get-SidebarGroupsOn)) { return $true }
  $gst = Read-JsonFile (Join-Path $SeatRoot '.sidebar-groups-state.json')
  $g = try { $gst['gdeps'][$seat] -eq $dep } catch { $false }
  return [bool]$g
}
function Get-SidebarSyncCommand {
  # @{ file; args } for sidebar-sync.py (the real python.exe, not the py launcher, so stopping the PID stops the work), or $null.
  $script = Join-Path $PSScriptRoot 'sidebar-sync.py'
  if (-not (Test-Path -LiteralPath $script)) { return $null }
  $py = $null
  try { $py = @(& py -3 -c 'import sys; print(sys.executable)' 2>$null)[0] } catch {}
  if (-not $py -or -not (Test-Path -LiteralPath $py)) { return $null }
  @{ file = $py; args = @('-I', $script) }
}
function Get-NeutralDir {
  # the working directory of a long-lived detached child: not the caller's folder (it would be held open) and not the seat root (it must stay movable): the system folder, else the temp folder, else none
  foreach ($d in @($env:SystemRoot, $env:TEMP)) { if ($d -and (Test-Path -LiteralPath $d)) { return $d } }
  $null
}
function Start-IdleProcess([hashtable]$Splat, [string]$Class = 'Idle') {
  # Owner rule 10e: these children run at IDLE whatever launched this script (a manual `claude-account --switch` from an ordinary terminal included). One exception, the owner's
  # (2026-12-17, "Raise it one level"): the stage runs at BelowNormal. The app is closed while it runs, and at Idle other idle work (test runs) pushed it past its 60 s, so the sync was skipped.
  # A child starts at its parent's class, so this shell goes to $Class for the launch and back after (the app launch is the reverse, in Start-ClaudeApp, and stays as it is).
  $me = Get-Process -Id $PID; $was = $me.PriorityClass
  try {
    try { $me.PriorityClass = $Class } catch {}
    # the detached child must not hold the caller's folder (it would block deleting or moving it) nor the seat root: it starts in a neutral folder
    $nd = Get-NeutralDir
    if (-not $Splat.ContainsKey('WorkingDirectory') -and $nd) { $Splat['WorkingDirectory'] = $nd }
    Start-Process @Splat
  } finally { try { $me.PriorityClass = $was } catch {} }
}
function Join-Args([string[]]$a) { ($a | ForEach-Object { '"' + ($_ -replace '"', '\"') + '"' }) -join ' ' }
function Invoke-SidebarStage([string]$prev, [string]$label, [string]$gen) {
  # --stage in a child, 60 s in all, else that PID is stopped. -> @{ ran; reason; gdir }. ran = exit 0 in time (its files are then trustworthy).
  $gdir = Join-Path $SidebarWork $gen
  New-Item -ItemType Directory -Path $gdir -Force | Out-Null
  $cmd = Get-SidebarSyncCommand
  if (-not $cmd) { return @{ ran = $false; reason = 'python or sidebar-sync.py was not found'; gdir = $gdir } }
  $argv = @($cmd.args) + @('--stage', '--leaving', $prev, '--target', $label, '--gen', $gen, '--seats', $SeatRoot, '--app', $AppDir)
  if (Get-SidebarGroupsOn) { $argv += '--groups' }
  try {
    $p = Start-IdleProcess @{ FilePath = $cmd.file; ArgumentList = (Join-Args $argv); PassThru = $true; WindowStyle = 'Hidden'; RedirectStandardOutput = (Join-Path $gdir 'stage.out'); RedirectStandardError = (Join-Path $gdir 'stage.err') } -Class BelowNormal
    if (-not $p.WaitForExit($script:StageTimeoutSec * 1000)) {
      try { Stop-Process -Id $p.Id -Force } catch {}
      return @{ ran = $false; reason = "the stage did not finish in $($script:StageTimeoutSec) s"; gdir = $gdir }
    }
    if ($p.ExitCode -ne 0) { return @{ ran = $false; reason = "the stage failed (exit $($p.ExitCode))"; gdir = $gdir } }
  } catch { return @{ ran = $false; reason = "the stage could not run: $($_.Exception.Message)"; gdir = $gdir } }
  @{ ran = $true; reason = ''; gdir = $gdir }
}
function Read-StageFile([string]$gdir, [string]$name, [string]$label, [string]$gen) {
  # a stage file counts only when it names THIS switch's target and generation
  $j = Read-JsonFile (Join-Path $gdir $name)
  if ($j -and $j['target'] -eq $label -and $j['gen'] -eq $gen) { $j } else { $null }
}
function Register-NotSyncedSeats([string]$note, $res) {
  # SIDE EFFECT: adds the seats the stage lists in result.json `not_synced` to $script:LostDepartures (a unique set), which Set-SidebarNote turns into the ONE "edits on ... not synced" prefix of the
  # line the dashboard shows (a departure that could not be read is part of that line, first, not only of report.txt). Returns $note, with the group-only losses in front of it when there are any.
  $ns = if ($res -and $res['not_synced']) { @($res['not_synced']) } else { @() }
  # ONE list: the stage's seats join the rotator's own (LostDepartures) as a unique set, and Set-SidebarNote adds the single "edits on ... not synced" prefix
  foreach ($x in $ns) { if ($script:LostDepartures -notcontains [string]$x) { $script:LostDepartures += [string]$x } }
  # `groups_redo` (group sync on only): the seat's pins were merged, or it is in `dismissed` (nothing to compare; report.txt says so) (when the stage was cut short, only if its commit happened: that line says `skipped`) and only group edits were dropped, so it is worded apart; a seat in both lists is named once, by the first, as `edits` (pins too)
  $gr = @(if ($res -and $res['groups_redo']) { @($res['groups_redo']) | Where-Object { $ns -notcontains $_ } })
  if ($gr.Count) { $note = Add-NotePrefix $note "group edits on $($gr -join ', ') not synced; " }
  $note
}
function Read-StageDecision([string]$gdir, [string]$target, [string]$gen) {
  # <gen>\decision.json: what the stage decided, written just BEFORE it commits the state ({target, gen, not_synced, dismissed}, and groups_redo when group edits were dropped). Kept only when it names THIS switch's target and generation;
  # missing, malformed or another switch's -> $null (nothing is assumed). Lets a stage that was killed or crashed after the decision (its state commit may or may not have happened) still carry its "not synced" seats.
  $j = Read-JsonFile (Join-Path $gdir 'decision.json')
  if ($j -is [System.Collections.IDictionary] -and $j['target'] -eq $target -and $j['gen'] -eq $gen) { $j } else { $null }
}
function Commit-SidebarConfig([string]$cf, [string]$pair, [string]$gen) {
  # The shared claude_desktop_config.json carries a third copy of the pin list. Called only after the target's baseline was SAVED, and only when
  # the stage prepared a config (<gen>\config.json exists; no file = the config already matched). Replaced only when it was prepared for the pair
  # actually installed, the app is still closed and the live file is the very one Python read (SHA-256): saved first, then replaced (temp sibling,
  # then Move with overwrite, so a failure leaves the live file in place).
  # -> @{ state = 'committed' | 'failed' | 'otherpair'; why }. 'failed' = it was needed for the installed pair and could not be updated.
  try {
    $c = Get-Content -LiteralPath $cf -Raw | ConvertFrom-Json
    if ($c.pair -ne $pair) { return @{ state = 'otherpair'; why = "config not changed: it was prepared for the $($c.pair) pair, the $pair pair is installed" } }
    if (@(Get-AppProcs).Count -gt 0) { return @{ state = 'failed'; why = 'config not changed: the app is running' } }
    $live = Join-Path $AppDir 'claude_desktop_config.json'
    if ((Get-FileHash -LiteralPath $live -Algorithm SHA256).Hash -ine $c.sha256) { return @{ state = 'failed'; why = 'config not changed: it differs from the one that was read' } }
    $bkd = Join-Path $SidebarBackups $gen
    New-Item -ItemType Directory -Path $bkd -Force | Out-Null
    Copy-Item -LiteralPath $live -Destination (Join-Path $bkd 'claude_desktop_config.json') -Force -ErrorAction Stop     # a failed backup must reach the catch: the live config is never replaced without its preimage
    $tmp = "$live.sidebar-sync.tmp"
    [IO.File]::WriteAllBytes($tmp, [Convert]::FromBase64String($c.b64))
    [IO.File]::Move($tmp, $live, $true)
    return @{ state = 'committed'; why = '' }
  } catch { return @{ state = 'failed'; why = "config not changed: $($_.Exception.Message)" } }
}
function Start-SidebarVerify([string]$label, [string]$gen) {
  # --verify detached: it outlives this script (up to 30 min of waiting for the app). It goes through cmd.exe via ShellExecute (no handle
  # inheritance) with both streams redirected to files: a child started with Start-Process -Redirect* still inherits the dashboard's stdout pipe,
  # and the dashboard's wait for this script's output then lasts as long as the child does (measured 2026-11-25).
  try {
    $cmd = Get-SidebarSyncCommand
    if (-not $cmd) { return }
    $gdir = Join-Path $SidebarWork $gen
    New-Item -ItemType Directory -Path $gdir -Force | Out-Null      # the redirects below need it
    $argv = @($cmd.args) + @('--verify', '--gen', $gen, '--target', $label, '--seats', $SeatRoot, '--app', $AppDir)
    if (Get-SidebarGroupsOn) { $argv += '--groups' }
    $line = '/d /c "{0} {1} > "{2}" 2> "{3}""' -f (Join-Args @($cmd.file)), (Join-Args $argv), (Join-Path $gdir 'verify.out'), (Join-Path $gdir 'verify.err')
    Start-IdleProcess @{ FilePath = 'cmd.exe'; ArgumentList = $line; WindowStyle = 'Hidden' } | Out-Null
  } catch { Write-Host "  (sidebar verify not started: $($_.Exception.Message))" -ForegroundColor DarkYellow }
}
function Get-GenDirs([string]$dir) {
  # generation directories, newest first by CREATION time (the names come from the local clock and break at the DST fall-back), the name as the tie-break
  @(Get-ChildItem -LiteralPath $dir -Directory -ErrorAction SilentlyContinue | Where-Object { $_.Name -match $GenPattern } | Sort-Object @{ Expression = { $_.CreationTimeUtc }; Descending = $true }, @{ Expression = { $_.Name }; Descending = $true })
}
function Get-LastVerifyNote([string]$exceptGen) {
  # The check of the newest earlier switch that STARTED one (its generation has install.json), and only that one: older generations are never consulted.
  # No verify.txt there yet, or one with no `differences=` line, = the check is still pending: nothing is said. A clean check, a superseded one, one whose app did not start and one already
  # reported (a `reported` file in its generation, written by Set-VerifyNoteReported when Format-LastLine prints the note) say nothing either.
  # ' last check: N differences' when it found any; ' last check failed' when it could not check or did not read every pin store (the detail stays in
  # verify.txt and report.txt). The report path of a reported note goes on an indented line of its own. Sets $script:VerifyNoteGen to the generation it speaks of.
  $script:VerifyNoteGen = $null
  foreach ($g in @(Get-GenDirs $SidebarWork | Where-Object { $_.Name -ne $exceptGen })) {
    if (-not (Test-Path -LiteralPath (Join-Path $g.FullName 'install.json'))) { continue }
    $v = Join-Path $g.FullName 'verify.txt'
    if (-not (Test-Path -LiteralPath $v)) { return '' }
    if (Test-Path -LiteralPath (Join-Path $g.FullName 'reported')) { return '' }
    $lines = @(Get-Content -LiteralPath $v -ErrorAction SilentlyContinue)
    $i = 0; while ($i -lt $lines.Count -and $lines[$i] -notmatch '^differences=') { $i++ }
    if ($i -ge $lines.Count) { return '' }       # no `differences=` line (not written yet, or a partial file): the check is still pending
    $m = [regex]::Match($lines[$i], '^differences=(\d+)$')
    if ($m.Success -and [int]$m.Groups[1].Value -eq 0) { return '' }
    if ($m.Success) { $script:VerifyNoteGen = $g.FullName; Write-Host "  last check report: $(Join-Path $g.FullName 'report.txt')" -ForegroundColor DarkGray; return " last check: $($m.Groups[1].Value) differences" }
    $why = if ($i + 1 -lt $lines.Count) { ([string]$lines[$i + 1]).Trim() } else { '' }
    if ($why -match '^(superseded|the app did not start)') { return '' }
    $script:VerifyNoteGen = $g.FullName
    Write-Host "  last check report: $(Join-Path $g.FullName 'report.txt')" -ForegroundColor DarkGray
    return ' last check failed'
  }
  return ''
}
function Add-VerifyNote([string]$gen) {
  # the last check's note joins the sidebar note INSIDE its 80-character cap (the dashboard shows 200 characters of the last line): the note is cut, the tail stays.
  # A note that was shown is marked (`reported` in its generation, by Set-VerifyNoteReported from Format-LastLine), so a later switch does not repeat it.
  $vn = Get-LastVerifyNote $gen
  if (-not $vn) { return }
  $n = $script:SidebarNote
  if (($n + $vn).Length -gt 80) { $n = $n.Substring(0, [Math]::Max(0, 80 - $vn.Length - 3)) + '...' }
  $script:SidebarNote = $n + $vn
  $script:VerifyFragment = $vn          # what Format-LastLine must still find in the final note before it counts as shown
}
function Set-VerifyNoteReported {
  # called where the last line is built (Format-LastLine), and only when the final note still carries the verify fragment: only a note that is about to be PRINTED counts as shown
  if ($script:VerifyNoteGen) { try { Set-Content -LiteralPath (Join-Path $script:VerifyNoteGen 'reported') -Value 'reported' -Encoding UTF8 } catch {}; $script:VerifyNoteGen = $null }
}
function Remove-OldGens([string]$dir) {
  foreach ($old in @(Get-GenDirs $dir | Select-Object -Skip $SidebarKeep)) {
    try { Remove-Item -LiteralPath $old.FullName -Recurse -Force -ErrorAction Stop } catch { Write-Host "Could not prune $($old.FullName): $($_.Exception.Message)" -ForegroundColor DarkYellow }
  }
}
function Set-SidebarNote([string]$text, [string]$gdir, [string]$reportLine) {
  $pre = @()
  if ($script:LostDepartures.Count) { $pre += "edits on $(@($script:LostDepartures | Select-Object -Unique) -join ', ') not synced" }
  if ($script:TwoVisits.Count) { $pre += "edits on $($script:TwoVisits -join ', ') from two visits merged; check its pins" }
  if ($pre.Count) { $text = Add-NotePrefix $text (($pre -join '; ') + '; ') }
  # one line the dashboard shows, without paths; a reason that has no Python report gets a one-line report of its own, and a note that needs attention
  # has its report path on an indented line of its own BEFORE the last line
  $rlines = @(); if ($reportLine) { $rlines += $reportLine }; foreach ($w in @($script:LostWhy)) { $rlines += $w }
  if ($rlines.Count -and $gdir) {
    try {
      New-Item -ItemType Directory -Path $gdir -Force | Out-Null
      $r = Join-Path $gdir 'report.txt'
      # report.txt may already hold other lines (the config outcome is appended before this runs): a line is added unless it is there already
      foreach ($rl in $rlines) {
        if (-not (Test-Path -LiteralPath $r)) { Set-Content -LiteralPath $r -Value $rl -Encoding UTF8 }
        elseif (-not ((Get-Content -LiteralPath $r -Raw) -match [regex]::Escape($rl))) { Add-Content -LiteralPath $r -Value $rl -Encoding UTF8 }
      }
    } catch {}
  }
  $script:SidebarWarn = ($text -notmatch '^Sidebar: (synced \d+ pins(, \d+ group edits)?\.|nothing to sync\.)$')
  if ($text.Length -gt 80) { $text = $text.Substring(0, 77) + '...' }          # the full reason is in report.txt; the last line must leave room for what to do next
  $script:SidebarNote = $text
  if ($script:SidebarWarn -and $gdir) { Write-Host "  sidebar report: $(Join-Path $gdir 'report.txt')" -ForegroundColor DarkGray }
}
function Format-LastLine([string]$msg) {
  # the line a caller shows: a note that needs attention comes FIRST (a cut at 200 characters must keep it), a plain result follows the message
  # the dashboard shows 200 characters: the ACTION text (the message, and LastWarn when set) is never cut; the sidebar note is the one that is shortened (or dropped) to fit
  if ($script:LastWarn) { $msg = "$($script:LastWarn) $msg" }
  if (-not $script:SidebarNote) { return $msg }
  $note = $script:SidebarNote
  if ($msg.Length + 1 + $note.Length -gt 200) {
    $room = 200 - $msg.Length - 1
    $note = if ($room -ge 24) { $note.Substring(0, $room - 3) + '...' } else { '' }
  }
  if ($note -and $script:VerifyFragment -and $note.Contains($script:VerifyFragment)) { Set-VerifyNoteReported }          # a note that was rewritten, cut or dropped did not show the check
  if (-not $note) { return $msg }
  if ($script:SidebarWarn) { return "$note $msg" }
  "$msg $note"
}

function Open-ClaudeAppLocked {
  # The ONE way the app is reopened after --relaunch, whether the switch stood or was refused: the history sync's own lock (waited for up to
  # $script:HistoryLockWaitSec) is held while the app is launched and until it is detected, so a history sync is never mid-write of archive/pin flags as the
  # app loads them. -> 'up' | 'deferred' (a sync still holds its lock) | 'failed' (no launcher, or the app did not appear within the bounded wait).
  $hl = Enter-HistoryLock $script:HistoryLockWaitSec
  try {
    if ($null -eq $hl) { return 'deferred' }
    if (-not (Start-ClaudeApp)) { return 'failed' }
    $deadline = (Get-Date).AddSeconds($script:StartWaitSec)
    while ((Get-Date) -lt $deadline) {
      if (@(Get-AppProcs).Count -gt 0) { return 'up' }
      Start-Sleep -Milliseconds 500
    }
    return 'failed'
  } finally { if ($hl -is [IO.FileStream]) { $hl.Dispose() } }
}

function Invoke-SwitchRelaunch([string]$label) {
  # --switch <label> --relaunch. ONE seat lock is held from before the app is closed, through the switch, to the end of the bounded startup wait
  # (Invoke-Switch uses it and does not release it), so no other switch can run, or read a profile a reopened app is writing, in between.
  # Closing first, then the ordinary switch with every one of its gates; the app is reopened afterwards, on the new login, or on the old one when
  # the switch refused (Invoke-Switch exits, so this runs in finally). The live account is recorded before closing and checked again before anything
  # is reopened (S68, S75, S76): a switched seat reopens only on the target's own login (a legacy capture without owner-uuid.txt, or an empty seat
  # chosen to reach the sign-in prompt, keeps today's behaviour); a refused one only when the old profile is verified back in place, still the
  # live login, and no failed-install sentinel (.install-failed.json) exists. The wait for the app is bounded; the lock is released in finally. Exit 3: switched, but the app did not come up.
  # Exit 1 after a late error (the install was complete, a later step failed): the switch stands, the app IS reopened on the target and the heartbeat started, and the script exits 1 at the very end.
  # the switch's own refusals that need no closed app come first: a mistyped or poisoned seat must never close the app
  if (-not (Test-Path -LiteralPath (Get-RecaptureWork)) -and -not (Test-SwitchTarget $label)) { exit 1 }
  $lk = Try-EnterSeatLock
  if (-not $lk) { Write-Host "BLOCKED: $(Join-Path $SeatRoot '.seat-write.lock') is held (another switch or the seat keep-alive). Re-run in a minute." -ForegroundColor Red; exit 1 }
  $script:SeatLockHeld = $lk; $script:LockOwnedByRelaunch = $true
  $publishAfter = $false
  try {
    Assert-RecaptureRecovered
    if (-not (Test-SwitchTarget $label)) { exit 1 }
    $wasRunning = @(Get-AppProcs).Count -gt 0
    $recorded = Get-AppAccountUuid
    if (-not (Close-AppGracefully)) {
      # nothing was switched, so the app goes back on its old login when only a windowless helper of it outlived the wait (through the same
      # history-locked path as every other reopening)
      if ($script:CloseAppGone -and (Test-InstallFailed)) {
        # nothing was switched, but an earlier install failed: the live profile is incomplete and is NOT reopened (the abort line says why)
        $script:CloseWhy = $script:CloseGoneWhy
        $room = 200 - (Format-AbortLine $script:CloseWhy 'Not reopened: ' '').Length
        $script:CloseSteps = 'Not reopened: ' + (Get-RepairNote 'an earlier install failed' $null ([Math]::Max($room, 60)))
      }
      elseif ($script:CloseAppGone) {
        $script:CloseWhy = $script:CloseGoneWhy
        $script:CloseSteps = if ((Open-ClaudeAppLocked) -eq 'up') { $script:CloseGoneSteps } else { 'Could not reopen it; it is on the old login: open it from the Start menu.' }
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
        $owner = Get-SeatOwnerUuid (Resolve-Label $label)
        $ok = (-not $owner) -or ((Get-AppAccountUuid) -eq $owner)
        $r = if ($ok) { Open-ClaudeAppLocked } else { 'failed' }
        if ($r -eq 'deferred') {
          Write-Host (Format-LastLine "Switched to seat $(Resolve-Label $label); reopening deferred: history sync busy, open the app yourself.") -ForegroundColor Red
          exit 3
        }
        if ($r -eq 'up') { $publishAfter = $true; Write-Host (Format-LastLine "Relaunched the Claude app on seat $(Resolve-Label $label).") -ForegroundColor Green }
        else {      # the switch stands; only the reopening failed. Exit 3 so a caller (the dashboard) does not report a plain success
          Write-Host (Format-LastLine "Switched to seat $(Resolve-Label $label), but the Claude app could not be reopened; open it from the Start menu.") -ForegroundColor Red
          exit 3
        }
      } elseif ($wasRunning) {
        # a refused switch reopens the old login through the SAME history-locked path as a successful one
        # after a failed install the live profile is not the old login any more: never reopened until an install has completed (the sentinel is removed by it)
        $ok = $script:ProfileIntact -and ((Get-AppAccountUuid) -eq $recorded) -and -not (Test-InstallFailed)
        $r = if ($ok) { Open-ClaudeAppLocked } else { 'blocked' }
        if ($r -eq 'up') {
          $why = if ($script:RecaptureRefused) { " (could not save seat $(Get-ShortSeatName $script:RecaptureRefused))" } else { '' }
          Write-Host "Switch failed$why; relaunched the Claude app on its old login." -ForegroundColor Red
        }
        elseif ($r -eq 'blocked') {
          # the dashboard shows only this line: after a failed INSTALL it carries the reason and where the old login is to be restored from (the backup is kept)
          if (-not $script:RestoreNote -and (Test-InstallFailed)) { $script:RestoreNote = Get-RepairNote 'an earlier install failed' }
          if ($script:RestoreNote) { Write-Host "Switch failed, app NOT reopened. $($script:RestoreNote)" -ForegroundColor Red }
          else { Write-Host "Switch failed (the reason is above); the Claude app was NOT reopened because the old login could not be confirmed in place; open it from the Start menu once you have checked." -ForegroundColor Red }
        }
        elseif ($r -eq 'deferred') { Write-Host "Switch failed (the reason is above); the Claude app was NOT reopened because a history sync is still running; open it from the Start menu once it has finished." -ForegroundColor Red }
        else { Write-Host "Switch failed (the reason is above), and the Claude app could not be reopened; open it from the Start menu." -ForegroundColor Red }    # last line: a caller shows it, so it must say the switch failed
      }
    }
  } finally { $script:LockOwnedByRelaunch = $false; Release-SeatLock }
  if ($publishAfter) { Start-AppSeatHeartbeat }       # the app is up and the lock is free: started off the critical path, never run inside it
  if ($script:SwitchFailedLate) { exit 1 }            # a late error in the switch (after the install completed): the app was reopened on the target and the heartbeat started, the exit code still says it failed
}
function Copy-Dir($src,$dst){ robocopy $src $dst /E /R:0 /W:0 /NFL /NDL /NJH /NJS /NC /NS /NP | Out-Null; $script:RobocopyRc = $LASTEXITCODE }
function Mirror-Dir($src,$dst){ robocopy $src $dst /MIR /R:0 /W:0 /NFL /NDL /NJH /NJS /NC /NS /NP | Out-Null; $script:RobocopyRc = $LASTEXITCODE }
function Get-FileSet([string]$dir, [switch]$Strict) {
  # relative path + length of every file under $dir, sorted: the identity of a copy
  $root = (Get-Item -LiteralPath $dir).FullName.TrimEnd('\')
  $ea = if ($Strict) { 'Stop' } else { 'SilentlyContinue' }
  @(Get-ChildItem -LiteralPath $dir -Recurse -File -Force -ErrorAction $ea | ForEach-Object { '{0}|{1}' -f $_.FullName.Substring($root.Length + 1), $_.Length } | Sort-Object -CaseSensitive)
}
function Remove-DirStrict([string]$path) {
  # removes a directory this switch created; $false when it is still there afterwards (a removal error is never swallowed into "fine")
  if (Test-Path -LiteralPath $path) { try { Remove-Item -LiteralPath $path -Recurse -Force -ErrorAction Stop } catch {} }
  -not (Test-Path -LiteralPath $path)
}
function Move-DirAtomic([string]$src, [string]$dst) {
  # A plain directory RENAME: the whole folder moves or nothing does (a locked file inside, an existing $dst, or a $dst on another volume makes it throw: a rename does not copy across volumes).
  # Never Move-Item: PowerShell 7 falls back to copy-and-delete file by file when a folder rename fails, and stops at the first locked file.
  # Every move of a login folder (move-aside, put-back) and every final rename of a sidebar database goes through here.
  [System.IO.Directory]::Move($src, $dst)
}
function Assert-LoginCopy([string]$from, [string]$to) {
  $d = Split-Path -Leaf $from
  if ($script:RobocopyRc -ge 8 -or -not (Test-Path -LiteralPath $to -PathType Container) -or
      (@(Get-FileSet $from -Strict) -join [char]10) -cne (@(Get-FileSet $to -Strict) -join [char]10)) {
    throw "'$d' did not copy in full (robocopy exit $script:RobocopyRc)"
  }
}
function Get-RecaptureWork { Join-Path $SeatRoot '.recapture-work' }
function Get-RecaptureDirectoryId([string]$path) {
  # Creation time can be reused by Windows. A volume + filesystem directory ID
  # survives our same-volume renames without changing or hashing the saved data.
  $item = Get-Item -LiteralPath $path -Force -ErrorAction Stop
  if (-not $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw "Not a regular re-capture directory: '$path'." }
  if (-not $IsWindows) {
    # PowerShell's inode/device properties support the disposable Linux tests.
    $stat = $item.UnixStat
    if (-not $stat -or -not $stat.Inode) { throw "No stable directory ID for '$path'." }
    return ('unix:{0:x16}:{1:x16}' -f ([uint64]$stat.DeviceId), ([uint64]$stat.Inode))
  }
  if (-not ('ClaudeRecaptureDirectoryId' -as [type])) {
    Add-Type -ErrorAction Stop -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;

public static class ClaudeRecaptureDirectoryId {
  [StructLayout(LayoutKind.Sequential)]
  private struct FileIdInfo { public ulong VolumeSerial, Low, High; }
  [StructLayout(LayoutKind.Sequential)]
  private struct FileAttributeTagInfo { public uint Attributes, Tag; }

  [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
  private static extern SafeFileHandle CreateFileW(string path, uint access, uint share, IntPtr security, uint disposition, uint flags, IntPtr template);
  [DllImport("kernel32.dll", SetLastError = true, EntryPoint = "GetFileInformationByHandleEx")]
  [return: MarshalAs(UnmanagedType.Bool)]
  private static extern bool ReadId(SafeFileHandle handle, int infoClass, out FileIdInfo result, uint size);
  [DllImport("kernel32.dll", SetLastError = true, EntryPoint = "GetFileInformationByHandleEx")]
  [return: MarshalAs(UnmanagedType.Bool)]
  private static extern bool ReadAttributes(SafeFileHandle handle, int infoClass, out FileAttributeTagInfo result, uint size);

  public static string Read(string path) {
    // Query metadata only. Share read/write/delete, open existing, and never follow
    // a reparse point. The handle is closed before any directory rename.
    using (var h = CreateFileW(path, 0x80, 7, IntPtr.Zero, 3, 0x02200000, IntPtr.Zero)) {
      if (h.IsInvalid) throw new Win32Exception(Marshal.GetLastWin32Error());
      FileAttributeTagInfo attr;
      if (!ReadAttributes(h, 9, out attr, (uint)Marshal.SizeOf<FileAttributeTagInfo>()))
        throw new Win32Exception(Marshal.GetLastWin32Error());
      if ((attr.Attributes & 0x410) != 0x10) throw new InvalidOperationException("Not a regular re-capture directory.");
      FileIdInfo id;
      if (!ReadId(h, 18, out id, (uint)Marshal.SizeOf<FileIdInfo>()))
        throw new Win32Exception(Marshal.GetLastWin32Error());
      if (id.Low == 0 && id.High == 0) throw new InvalidOperationException("No stable directory ID.");
      return $"win:{id.VolumeSerial:x16}:{id.High:x16}{id.Low:x16}";
    }
  }
}
'@
  }
  [ClaudeRecaptureDirectoryId]::Read($item.FullName)
}
function Get-RecaptureFileSetHash([string]$path) {
  # Check that the directory we will keep still has its verified file set. This
  # reads names and lengths, not file contents; a matching ID alone cannot
  # detect files manually removed from an otherwise unchanged directory.
  [string[]]$files = @(Get-FileSet $path -Strict)
  [Array]::Sort($files, [StringComparer]::Ordinal)
  [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData([Text.Encoding]::UTF8.GetBytes(($files -join "`n")))).ToLowerInvariant()
}
function Complete-Recapture {
  # Under the seat lock. The record precedes both same-volume renames. Before publication
  # the visible seat is either the old copy or absent; it can never hold a partial copy.
  $work = Get-RecaptureWork
  if (-not (Test-Path -LiteralPath $work)) { return }
  $item = Get-Item -LiteralPath $work -Force -ErrorAction Stop
  if (-not $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw "Unexpected re-capture folder '$work'. Keep it unchanged." }
  # Only these top-level objects belong to this transaction. If this path already
  # contained other data, or someone saved a copy here while repairing, leave
  # everything untouched instead of recursively deleting it during cleanup.
  foreach ($child in @(Get-ChildItem -LiteralPath $work -Force -ErrorAction Stop)) {
    $knownDir = $child.Name -cin @('next', 'prior', 'sidebar')
    $knownFile = $child.Name -cin @('transaction.json', 'transaction.json.tmp')
    if (($child.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
        (-not ($knownDir -and $child.PSIsContainer) -and -not ($knownFile -and -not $child.PSIsContainer))) {
      throw "Unexpected entry in the re-capture folder. Keep all copies in '$work'."
    }
  }
  $record = Join-Path $work 'transaction.json'
  $next = Join-Path $work 'next'
  $prior = Join-Path $work 'prior'
  $pair = Join-Path $work 'sidebar'
  $r = $null
  if (-not (Test-Path -LiteralPath $record)) {
    if ((Test-Path -LiteralPath $prior) -or (Test-Path -LiteralPath $pair)) { throw "A saved seat has no re-capture record. Keep all copies in '$work'." }
  } else {
    $r = Read-JsonFile $record
    if (-not ($r -is [System.Collections.IDictionary]) -or $r['seat'] -isnot [string] -or -not (Test-SeatName $r['seat']) -or
        $r['gen'] -isnot [string] -or $r['gen'] -notmatch $GenPattern -or $r['gen'] -ne $r['gen'].Trim() -or $r['archive'] -isnot [bool]) {
      throw "Unreadable re-capture record. Keep all copies in '$work'."
    }
    $identityShape = '\A(?:win:[0-9a-f]{16}:[0-9a-f]{32}|unix:[0-9a-f]{16}:[0-9a-f]{16})\z'
    if ($r['priorId'] -isnot [string] -or $r['priorId'] -cnotmatch $identityShape -or
        $r['nextId'] -isnot [string] -or $r['nextId'] -cnotmatch $identityShape -or $r['priorId'] -ceq $r['nextId']) {
      throw "The re-capture record has no reliable directory identities. Keep all copies in '$work'."
    }
    foreach ($key in 'priorFiles', 'nextFiles') {
      if ($r[$key] -isnot [string] -or $r[$key] -cnotmatch '\A[0-9a-f]{64}\z') {
        throw "The re-capture record has no reliable file sets. Keep all copies in '$work'."
      }
    }
    $seat = Join-Path $SeatRoot $r['seat']
    $hasSeat = Test-Path -LiteralPath $seat
    $hasNext = Test-Path -LiteralPath $next
    $hasPrior = Test-Path -LiteralPath $prior
    $hasPair = Test-Path -LiteralPath $pair
    $unknown = "Cannot establish which re-capture copy is current. Keep the saved seat and all copies in '$work'."
    $changed = "The saved re-capture copy no longer matches the recorded file set. Keep the saved seat and all copies in '$work'."
    if (($hasPrior -and (Get-RecaptureDirectoryId $prior) -cne $r['priorId']) -or
        ($hasNext -and (Get-RecaptureDirectoryId $next) -cne $r['nextId'])) { throw $unknown }
    $seatId = if ($hasSeat) { Get-RecaptureDirectoryId $seat } else { '' }
    $published = $seatId -ceq $r['nextId']
    if (-not $hasSeat) {
      if (-not ($hasPrior -and $hasNext) -or $hasPair) { throw $unknown }
      if ((Get-RecaptureFileSetHash $prior) -cne $r['priorFiles']) { throw $changed }
      # Restore the verified old stash, not the live profile. The candidate was not committed.
      Move-DirAtomic $prior $seat
      if ((Get-RecaptureDirectoryId $seat) -cne $r['priorId']) { throw $unknown }
      Write-Host "Restored the saved copy of '$($r['seat'])' after an interrupted re-capture." -ForegroundColor Yellow
    } elseif ($published) {
      if ($hasNext -or ($hasPair -and (-not $hasPrior -or -not $r['archive']))) { throw $unknown }
      if ($hasPrior -and (Get-RecaptureFileSetHash $seat) -cne $r['nextFiles']) { throw $changed }
      if ($hasPrior -and $r['archive']) {
        # Archive just the old pair by rename, without copying DBs again or retaining
        # another set of login files. An interruption between moves resumes here.
        $bkd = Join-Path $SidebarBackups $r['gen']
        $archive = Join-Path $bkd 'before-recreation'
        $archiveError = "Could not verify the re-capture archive. Keep all copies in '$work' and '$archive'."
        if (-not (Test-Path -LiteralPath $archive)) {
          if ($hasPair -and @(Get-ChildItem -LiteralPath $pair -Force -ErrorAction Stop | Where-Object {
            $_.Name -cnotin $SidebarDirs -or -not $_.PSIsContainer -or ($_.Attributes -band [IO.FileAttributes]::ReparsePoint)
          }).Count) { throw $archiveError }
          foreach ($d in $SidebarDirs) {
            $from = Join-Path $prior $d; $to = Join-Path $pair $d
            # Exactly one copy of each old folder belongs in this archive, even on retry.
            $inPrior = Test-Path -LiteralPath $from
            if ($inPrior -eq (Test-Path -LiteralPath $to)) { throw $archiveError }
            $folder = Get-Item -LiteralPath $(if ($inPrior) { $from } else { $to }) -Force -ErrorAction Stop
            if (-not $folder.PSIsContainer -or ($folder.Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw $archiveError }
          }
          $null = New-Item -ItemType Directory -Path $pair, $bkd -Force -ErrorAction Stop
          foreach ($d in $SidebarDirs) {
            $from = Join-Path $prior $d; $to = Join-Path $pair $d
            if (-not (Test-Path -LiteralPath $to -PathType Container)) { Move-DirAtomic $from $to }
          }
          Move-DirAtomic $pair $archive
          Write-Host "Sidebar databases changed identity: previous saved pair kept in '$archive'." -ForegroundColor Yellow
        } elseif ($hasPair -or @($SidebarDirs | Where-Object {
          (Test-Path -LiteralPath (Join-Path $prior $_)) -or -not (Test-Path -LiteralPath (Join-Path $archive $_) -PathType Container)
        }).Count) { throw $archiveError }
      }
    } elseif ($seatId -cne $r['priorId'] -or $hasPrior -or $hasPair) { throw $unknown }
    elseif ($hasNext -and (Get-RecaptureFileSetHash $seat) -cne $r['priorFiles']) { throw $changed }
  }
  # The record goes LAST so an interrupted cleanup cannot hide the position of the old copy.
  foreach ($d in @($next, $prior, $pair)) {
    if (-not (Remove-DirStrict $d)) { throw "Re-capture cleanup could not remove '$d'." }
  }
  if (Test-Path -LiteralPath "$record.tmp") { [IO.File]::Delete("$record.tmp") }
  if (Test-Path -LiteralPath $record) { [IO.File]::Delete($record) }
  # An unexpected file arriving after the inventory above must survive too.
  [IO.Directory]::Delete($work, $false)
  if ($r -and $r['archive'] -and $published -and $hasPrior) { Remove-OldGens $SidebarBackups }
}
function Assert-RecaptureRecovered {
  try { Complete-Recapture }
  catch { Write-Host "REFUSED: could not finish the saved-seat recovery ($($_.Exception.Message)). No live profile was changed; retry the switch." -ForegroundColor Red; exit 1 }
}
function Test-ArchiveRecreatedSidebar([string]$seat, $created) {
  $b = Read-JsonFile (Join-Path $seat 'sidebar-baseline.json')
  if (-not ($b -is [System.Collections.IDictionary] -and $b['created'] -is [System.Collections.IDictionary] -and $b['created']['ls'] -and $b['created']['idb'])) { return $false }
  foreach ($d in $SidebarDirs) { if (-not (Test-Path -LiteralPath (Join-Path $seat $d) -PathType Container)) { return $false } }
  $created.ls -ne $b['created']['ls'] -or $created.idb -ne $b['created']['idb']
}
function Save-DepartureSeat([string]$seat, [string]$gen, [string]$uuid, [bool]$legacy, $created) {
  $work = Get-RecaptureWork
  if (-not (Test-SeatName $seat)) { throw 'The leaving seat needs a valid seat name before it can be saved.' }
  $saved = Join-Path $SeatRoot $seat
  $item = Get-Item -LiteralPath $saved -Force -ErrorAction Stop
  if (-not $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw 'The leaving seat is not a regular directory.' }
  $next = Join-Path $work 'next'
  if (Test-Path -LiteralPath $work) { throw "Re-capture work folder '$work' is still present." }
  $null = New-Item -ItemType Directory -Path $next -ErrorAction Stop
  try {
    if (-not $legacy) {
      try { Write-DepartureMarker $seat @{ dep = $gen } $next }
      catch { throw "Departure marker failed for '$seat': $($_.Exception.Message)" }
    }
    # Carry unchanged seat metadata and folders absent from the live profile. Read the
    # replacement login data from the live profile once, into the candidate only.
    foreach ($f in @(Get-ChildItem -LiteralPath $saved -Force -ErrorAction Stop)) {
      if ($f.Name -eq 'meta.txt' -or (-not $legacy -and $f.Name -in @('sidebar-departure.json', 'sidebar-departure.json.tmp'))) { continue }
      if (($LoginFiles -contains $f.Name -or $LoginDirs -contains $f.Name) -and (Test-Path -LiteralPath (Join-Path $AppDir $f.Name))) { continue }
      if ($f.PSIsContainer) {
        Mirror-Dir $f.FullName (Join-Path $next $f.Name)
        Assert-LoginCopy $f.FullName (Join-Path $next $f.Name)
      } else { Copy-Item -LiteralPath $f.FullName -Destination $next -Force -ErrorAction Stop }
    }
    foreach ($f in $LoginFiles) {
      if (Test-Path -LiteralPath (Join-Path $AppDir $f)) {
        Copy-Item -LiteralPath (Join-Path $AppDir $f) -Destination (Join-Path $next $f) -Force -ErrorAction Stop
      }
    }
    foreach ($d in $LoginDirs) {
      $from = Join-Path $AppDir $d; $to = Join-Path $next $d
      if (-not (Test-Path -LiteralPath $from)) { continue }
      Mirror-Dir $from $to
      Assert-LoginCopy $from $to
    }
    "captured=$stamp account=$(Get-ProfileEmail $seat) uuid=$uuid label=$seat" | Set-Content -LiteralPath (Join-Path $next 'meta.txt') -Encoding UTF8 -ErrorAction Stop
    Assert-Closed
    if ((Get-AppAccountUuid) -ne $uuid) { throw 'The live account changed during the re-capture.' }
    $priorId = Get-RecaptureDirectoryId $saved
    $nextId = Get-RecaptureDirectoryId $next
    if ($priorId -ceq $nextId) { throw 'The saved directory and the new copy are not distinct.' }
    Write-JsonAtomic (Join-Path $work 'transaction.json') @{
      seat = $seat; gen = $gen; archive = (Test-ArchiveRecreatedSidebar $saved $created); priorId = $priorId; nextId = $nextId
      priorFiles = (Get-RecaptureFileSetHash $saved); nextFiles = (Get-RecaptureFileSetHash $next)
    }
    Move-DirAtomic $saved (Join-Path $work 'prior')
    Move-DirAtomic $next $saved
  } finally {
    Complete-Recapture
  }
}
function Install-SidebarPair([string]$from) {
  # The two sidebar dirs of $from (a seat stash or a staging gen) are installed WHOLE or not at all: each is mirrored (not /E) into an EMPTY sibling
  # "<dir>.new", its file set is checked against the source exactly, and only then is it renamed into place (the live path is empty: the old login was
  # moved aside). Nothing is ever copied into a path that may hold leftovers, so a staged file cannot survive a fallback to the stash.
  # -> $true, or $false: the cleanup of what a failed attempt left is attempted (and said, in DarkYellow, when a folder cannot be removed); anything left in place makes the next Install-SidebarPair
  # refuse (its final path must not exist), so the stash fallback fails visibly instead of mixing two copies.
  $made = New-Object System.Collections.Generic.List[string]
  $ok = $true
  foreach ($d in $SidebarDirs) {
    if (-not (Test-Path -LiteralPath "$from\$d")) { continue }
    $tmp = "$AppDir\$d.new"
    if (-not (Remove-DirStrict $tmp)) { $ok = $false; break }
    Mirror-Dir "$from\$d" $tmp
    $made.Add($tmp); $script:SidebarCreated.Add($tmp)
    if ($script:RobocopyRc -ge 8) { $ok = $false; break }
    if ((@(Get-FileSet "$from\$d") -join "`n") -ne (@(Get-FileSet $tmp) -join "`n")) { $ok = $false; break }
  }
  if ($ok) {
    $placed = New-Object System.Collections.Generic.List[string]
    foreach ($tmp in $made) {
      $final = $tmp.Substring(0, $tmp.Length - 4)
      if (Test-Path -LiteralPath $final) { $ok = $false; break }
      try { Move-DirAtomic $tmp $final; $placed.Add($final); $script:SidebarCreated.Add($final) }
      catch { $ok = $false; break }          # a rename that throws moved nothing and left nothing at $final: there is no partial copy to remove, and whatever is at $final now is not this switch's to delete
    }
    if (-not $ok) { foreach ($f in $placed) { if (Remove-DirStrict $f) { [void]$script:SidebarCreated.Remove($f) } else { Write-Host "  (could not remove $f)" -ForegroundColor DarkYellow } } }
  }
  foreach ($tmp in $made) { if (Remove-DirStrict $tmp) { [void]$script:SidebarCreated.Remove($tmp) } else { Write-Host "  (could not remove $tmp)" -ForegroundColor DarkYellow } }
  $ok
}
function Remove-StagedSidebarCopies([string]$gdir) {
  # The staged sidebar copies of a switch ($gdir\Local Storage and $gdir\IndexedDB, built by the stage; IndexedDB can be huge) are dead weight once the switch is over, whatever way it ended:
  # ONLY those two folders go, and only when $gdir is a generation folder directly under $SidebarWork (never an empty or foreign path). result.json, decision.json, report.txt, the baseline,
  # config and install files stay (the repair path and the verifier read them). A copy that cannot be removed is only said, never fatal.
  if (-not $gdir -or ((Split-Path -Path $gdir -Parent) -ne $SidebarWork)) { return }
  foreach ($d in $SidebarDirs) { if (-not (Remove-DirStrict (Join-Path $gdir $d))) { Write-Host "  (sidebar: could not remove the staged $d copy in $gdir)" -ForegroundColor DarkYellow } }
}
function Remove-SidebarDirs {
  # last resort after both sidebar installs failed: removes ONLY the folders Install-SidebarPair itself created in this switch (its .new copies and any final folder it placed; tracked in
  # $script:SidebarCreated). A folder at a final path that this switch did not create (something else put it there after the move-aside) is left alone: it is not ours to delete.
  foreach ($p in @($script:SidebarCreated | Select-Object -Unique)) { if (Remove-DirStrict $p) { [void]$script:SidebarCreated.Remove($p) } }
}
function Invoke-AppHistorySync([switch]$Quiet) {
  # -Quiet is used while --relaunch holds the seat lock: the sync then skips AT ONCE if another run holds its own lock (an interactive run would
  # wait up to 3 min), and the scheduled history task covers it.
  $sync = "$env:USERPROFILE\.grok\bin\sync-app-history.ps1"   # stays in .grok\bin (scheduled task points there)
  if (Test-Path $sync) {
    Write-Host "Syncing session history into the app index..." -ForegroundColor DarkGray
    try {
      $opts = @{}
      if ($Quiet) { $opts.Quiet = $true }
      if ((Get-Command $sync).Parameters.ContainsKey('Foreground')) { $opts.Foreground = $true }
      & $sync @opts
    } catch { Write-Host "  (history sync skipped: $($_.Exception.Message))" -ForegroundColor DarkYellow }
  }
}
function Invoke-AppSeatPublish {
  $pub = Join-Path $PSScriptRoot 'app-seat-publish.ps1'
  if (Test-Path $pub) {
    try { & $pub | Out-Null } catch { Write-Host "  (app-seat publish skipped: $($_.Exception.Message))" -ForegroundColor DarkYellow }
  }
}

function Test-SeatName([string]$l) {
  # a seat name is one plain folder name: no leading dot (.active and .swap-backups are the rotator's own) and no leading '-' (a flag such as --yes must never become a seat: `--capture --yes` and `--switch --yes` are refused), no path separator,
  # no wildcard (the copy steps read seat paths as PowerShell wildcards), and no trailing dot or space (Windows drops it: 'B.' is B).
  # No backtick either (PowerShell reads `` in a path as an escape), no control character, and no Windows device name (NUL, CON.txt, 'nul .txt', COM1, COM¹, CONIN$...). Checked before --capture writes, before a switch, and for --rotate's candidates.
  [bool]($l -and $l -notmatch '^[.-]' -and $l -notmatch '[\\/:*?"<>|\[\]`]' -and $l -notmatch '[. ]$' -and $l -notmatch '[\x00-\x1f]' -and $l -notmatch '^(con|prn|aux|nul|conin\$|conout\$|(com|lpt)[1-9\u00b9\u00b2\u00b3]) *(\.|$)')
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
function Get-RotationSeats {
  # the seats --rotate cycles through, sorted; each skipped one is said in one line
  $names = @(Get-ChildItem $SeatRoot -Directory -ErrorAction SilentlyContinue | Where-Object { (Test-SeatName $_.Name) -and (Test-Path (Join-Path $_.FullName 'config.json')) } | Select-Object -ExpandProperty Name | Sort-Object)
  # a seat whose owner-uuid.txt EXISTS but is empty cannot be switched to (Test-SwitchTarget refuses it): left in the cycle, --rotate would stop on it every time
  $names = @($names | Where-Object { $of = Join-Path (Join-Path $SeatRoot $_) 'owner-uuid.txt'; if ((Test-Path -LiteralPath $of) -and -not (Get-SeatOwnerUuid $_)) { Write-Host "Skipping seat '$_': its owner-uuid.txt is empty (re-capture it: --capture $_ )." -ForegroundColor DarkYellow; $false } else { $true } })
  $names
}
function Test-SwitchTarget([string]$label) {
  # $true when <label> names a captured seat whose snapshot passes the integrity gate; otherwise prints why and returns $false.
  # Needs no closed app, so --relaunch runs it before asking the app to quit.
  if (-not $label) { Write-Host "Usage: --switch <label>" -ForegroundColor Red; return $false }
  if (-not (Test-SeatName $label)) {
    $rn = if ($label -and @(Get-ChildItem -LiteralPath $SeatRoot -Directory -Force -ErrorAction SilentlyContinue | Where-Object { [string]::Equals($_.Name, $label, [StringComparison]::Ordinal) }).Count) { " A folder with that name exists in the seat root: rename the folder." } else { '' }
    Write-Host "'$label' is not a seat name: a seat is one plain folder name, with no leading dot or '-', path separator or wildcard.$rn" -ForegroundColor Red; return $false
  }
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
  if (-not $owner -and (Test-Path -LiteralPath (Join-Path $src 'owner-uuid.txt'))) {
    # the file EXISTS but holds nothing (an interrupted write): that is not a legacy seat without an owner, and no login can be checked against it
    Write-Host "REFUSED: seat '$label' has an owner-uuid.txt that is empty, so its account cannot be checked." -ForegroundColor Red
    Write-Host "owner-uuid.txt is empty: log into the right account in the app, quit, then re-run --capture $label." -ForegroundColor Yellow
    return $false
  }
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
function Get-TargetSnapshot([string]$label, [string]$src) {
  # Test-SwitchTarget again (its integrity gate refuses a poisoned snapshot LOUDLY: exit 1), then what the install checks need. -> @{ owner; snapUuid }
  if (-not (Test-SwitchTarget $label)) { exit 1 }
  $owner = Get-SeatOwnerUuid $label
  $snapUuid = ''
  if ($owner) { $snapUuid = try { (Get-Content (Join-Path $src 'config.json') -Raw | ConvertFrom-Json -AsHashtable)['lastKnownAccountUuid'] } catch { '' } }
  @{ owner = $owner; snapUuid = $snapUuid }
}
function Invoke-Switch([string]$label) {
  $script:SwitchGroupsOn = $null; $script:SwitchGroupsOn = Get-SidebarGroupsOn          # read the setting once for this whole switch
  if (-not (Test-Path -LiteralPath (Get-RecaptureWork)) -and -not (Test-SwitchTarget $label)) { exit 1 } # skip the cheap check only if the saved seat may be temporarily moved aside
  Assert-Closed
  # --relaunch already holds the lock (taken before the app was closed); otherwise take it here.
  if (-not ($script:LockOwnedByRelaunch -and $script:SeatLockHeld)) { $script:SeatLockHeld = Enter-SeatLock }
  $script:RecaptureRefused = ''; $script:Uncaptured = $false; $script:SidebarCreated = New-Object System.Collections.Generic.List[string]; $script:ProfileIntact = $true; $script:RestoreNote = ''; $script:VerifyNoteGen = $null; $script:VerifyFragment = $null; $script:PinNoteLeaving = ''; $script:PinNoteRedo = $false; $script:PinNoteGroups = $false; $script:SidebarNote = ''; $script:SidebarWarn = $false; $script:LostDepartures = @(); $script:LostWhy = @(); $script:TwoVisits = @(); $script:SentinelPrev = $null; $script:SwitchError = ''; $script:LastWarn = ''; $script:SwitchFailedLate = $false
  $bk = $null; $baselineOk = $false; $completed = $false; $installed = $false; $step = 'a step before the install'; $leavingGood = ''; $leavingBad = ''; $gdir = $null
  try {
    # Both checks again UNDER the lock, before anything is re-captured, staged or published: a switch that waited for the lock may now find the app
    # reopened by the switch ahead of it, or the target's snapshot changed.
    Assert-Closed
    Assert-RecaptureRecovered
    $label = Resolve-Label $label
    $src = if ($label) { Join-Path $SeatRoot $label } else { $SeatRoot }
    $tsnap = Get-TargetSnapshot $label $src
    $owner = $tsnap.owner; $snapUuid = $tsnap.snapUuid
    # Re-capture the login we're LEAVING into its own profile FIRST, so returning to it later
    # doesn't force a re-sign-in. The seat to re-capture into is identified by the LIVE
    # login's account uuid, never by .active: a manual in-app log-in/out desyncs .active,
    # and a blind re-capture then writes the wrong account into a seat (that's exactly how
    # seat A once ended up holding the Noshim login).
    $liveUuid = Get-AppAccountUuid
    $prev = Find-SeatByUuid $liveUuid
    # an install that FAILED earlier left the live profile incomplete or foreign (the sentinel): it is saved over NO seat (every stash is the good copy), and "already
    # the live login" does not apply: this switch installs the target's seat copy in full (what a retry did before the short-circuit existed)
    $brokenLive = Test-InstallFailed
    $fj = $null
    if ($brokenLive) {
      $fj = Read-InstallFailed
      # the record is written BEFORE any folder moves, so its presence is a possibility, not proof: "in-progress" can only mean the switch was cut short
      if ($fj.ok) { Write-Host "An earlier install (gen $($fj.gen) into seat '$($fj.seat)', $($fj.state)) $(if ($fj.state -eq 'in-progress') { 'was cut short' } else { 'FAILED or was cut short' }) and may have left the live profile incomplete: it is not saved over any seat, and this switch installs the seat copy in full." -ForegroundColor DarkYellow }
      else { Write-Host "$(Get-InstallFailedPath) exists but cannot be read: treated as a failed install. The live profile is not saved over any seat, and this switch installs the seat copy in full." -ForegroundColor DarkYellow }
      $prev = ''
    }
    $script:Uncaptured = [bool](-not $prev -and -not $brokenLive)          # the live login matched no captured seat: no stash holds it (recorded in the sentinel at the first attempt)
    $same = [bool]($prev -and (Test-SameSeat $prev $label))
    # a known-owner target that will be INSTALLED must show a readable config.json with the owner's account uuid, before anything is moved: the check after the
    # install can only report, with the live profile already moved aside. (A seat with no owner-uuid.txt is the legacy case and is not held to this.)
    if (-not $same -and $owner -and $snapUuid -ne $owner) {
      Write-Host "REFUSED: seat '$label' has no readable config.json with the account uuid of its owner ($owner); installing it could not be verified. Nothing was switched." -ForegroundColor Red
      exit 1
    }
    $gen = $null; $gdir = $null
    $stage = $null; $pair = $null
    if ($same) {
      # Reloading the older stash over the live profile (what this used to do) loses everything done since it was captured. Nothing is swapped;
      # the history sync, the publish and .active below run as normal, so --rotate still advances.
      Write-Host "Seat '$label' is already the live login: nothing to swap." -ForegroundColor DarkGray
      $script:SidebarNote = 'Sidebar: nothing to sync.'
      $label | Set-Content "$SeatRoot\.active" -Encoding UTF8
    } else {
      $gen = New-SwitchGen
      $gdir = Join-Path $SidebarWork $gen
      Write-Host "  sidebar gen: $gen" -ForegroundColor DarkGray
      if ($prev) {
        $created = Get-LiveCreation      # before the re-capture
        $pdst = Join-Path $SeatRoot $prev
        $oldM = Read-JsonFile (Join-Path $pdst 'sidebar-departure.json')
        $legacyPrev = -not (Get-SeatOwnerUuid $prev)
        $ownerWhat = if (Test-Path -LiteralPath (Join-Path $pdst 'owner-uuid.txt')) { 'an empty owner-uuid.txt' } else { 'no owner-uuid.txt' }
        $twoVisitCand = $false; $fullWritten = $false
        if ($oldM -and $oldM['baseline']) {
          if (-not (Test-DepAcknowledged $prev $oldM['dep'])) { $twoVisitCand = $true }
        }
        try { Save-DepartureSeat $prev $gen $liveUuid $legacyPrev $created }
        catch {
          $script:RecaptureRefused = $prev
          Write-Host "REFUSED: could not re-capture '$prev' ($($_.Exception.Message)). The live profile was not changed. Close the app and retry." -ForegroundColor Red
          exit 1
        }
        $leavingGood = $prev
        Write-Host "Re-captured '$prev' (kept its login fresh -- no re-sign-in when you switch back)." -ForegroundColor DarkGray
        if ($legacyPrev) { $script:LostDepartures += $prev; $script:LostWhy += "edits on $prev not synced: the seat has $ownerWhat"; Write-Host "  (sidebar: seat '$prev' has ${ownerWhat}: no departure recorded, its pin edits are not synced)" -ForegroundColor DarkYellow }
        if ($created.ls -and $created.idb -and -not $legacyPrev) {
          # the FULL marker, only after a good mirror: the baseline file of $prev verbatim (it is checked against `created` at the next stage)
          try { Write-DepartureMarker $prev @{ dep = $gen; at = [DateTime]::UtcNow.ToFileTimeUtc(); baseline = (Read-JsonFile (Join-Path $pdst 'sidebar-baseline.json')); created = $created }; $fullWritten = $true }
          catch {
            Write-Host "  (sidebar: departure of '$prev' not recorded: $($_.Exception.Message))" -ForegroundColor DarkYellow
            $script:LostDepartures += $prev; $script:LostWhy += "edits on $prev not synced: its departure record could not be completed"
          }
        }
        elseif (-not $legacyPrev) {
          # no creation times (no live sidebar databases at the departure). A seat WITHOUT a baseline has nothing to sync: that is DISMISSED on purpose ({dep, dismissed:true}), and the
          # next stage stays silent. A seat that HAS a baseline (its file, or a record in the state) did have pins to compare: the marker stays STARTED ({dep}, written above) and the seat
          # is reported in THIS switch's note and report.txt; the next switch's stage then reads the STARTED marker once and lists the seat in its own not_synced (one more report, after
          # which the state records the dep). A state file that exists but cannot be read counts as "has a record" (fail toward reporting). Note that a past dismissal also creates a
          # state record ({dep}) for the seat, so a LATER departure of that seat with no live databases is reported, not dismissed: said on purpose, never a silent loss.
          $stPath = Join-Path $SeatRoot '.sidebar-sync-state.json'
          $stS = Read-JsonFile $stPath
          $inState = if ($stS -is [System.Collections.IDictionary]) { try { [bool]$stS['seats'][$prev] } catch { $false } } else { Test-Path -LiteralPath $stPath }
          if ((Test-Path -LiteralPath (Join-Path $pdst 'sidebar-baseline.json')) -or $inState) {
            $script:LostDepartures += $prev; $script:LostWhy += "edits on $prev not synced: its departure was started but not completed (no live sidebar databases to compare)"
          }
          else {
            try { Write-DepartureMarker $prev @{ dep = $gen; dismissed = $true } }
            catch {
              # the dismissed form could not be written: the STARTED marker is removed instead (no baseline = nothing to merge, so no marker is the same as dismissed)
              try { Remove-Item -LiteralPath (Join-Path $pdst 'sidebar-departure.json') -Force -ErrorAction Stop }
              catch { Write-Host "  (sidebar: could not record or remove the departure marker of '$prev': $($_.Exception.Message))" -ForegroundColor DarkYellow }
            }
          }
        }
        if ($twoVisitCand) {
          if ($fullWritten) { $script:TwoVisits += $prev }
          elseif ($script:LostDepartures -notcontains $prev) { $script:LostDepartures += $prev; $script:LostWhy += "edits on $prev not synced: its earlier departure was replaced by a record that was not completed" }
        }
      } else {
        if (-not $brokenLive) {
          Write-Host "Live login (uuid $liveUuid) doesn't match any captured seat -- NOT re-capturing." -ForegroundColor DarkYellow
          Write-Host "If you logged in manually and want this login saved, quit and run --capture <label> first." -ForegroundColor DarkYellow
        }
      }
      if (-not $prev -and $brokenLive) {
        # A's departure was merged by the failed switch's stage (the state is committed BEFORE the install), or A's marker is still pending and the next stage merges it: those
        # pin changes are applied to THIS seat at its next switch in. "Redo" is said when ANY failed attempt's result.json (or its decision.json, when the stage was cut short before writing result.json) lists the leaving seat as not synced or dismissed, or when none
        # could be read (Test-LeavingNeedsRedo); otherwise the note promises nothing (the later sync can still report them). No word about its pins when the
        # seat entered IS the one that was left (its stash holds them), except beside dropped group edits. Dropped GROUP edits are named in every case: that stage acknowledged the departure, so no later sync sends them.
        $gl = if ($fj) { Get-LeavingGroupsLost $fj } else { '' }
        $script:PinNoteGroups = [bool]$gl
        if ($fj -and $fj.leaving -and $fj.leaving -ne $label) {
          if (Test-LeavingNeedsRedo $fj) {
            $rl = "skipped: an earlier install failed (gen $($fj.gen)), so the live profile was not saved over any seat and this visit starts without a baseline; pin changes made on $($fj.leaving) before the failed switch were not synced: redo them$gl"
            Set-SidebarNote (Get-FailedInstallPinNote $fj.leaving $true ([bool]$gl)) $gdir $rl
            $script:PinNoteLeaving = $fj.leaving; $script:PinNoteRedo = $true
          } else {
            $rl = "skipped: an earlier install failed (gen $($fj.gen)), so the live profile was not saved over any seat and this visit starts without a baseline; pin changes made on $($fj.leaving) were handed to the sync by the failed switch; $label gets them at its next switch in unless that sync reports them as not synced"
            $rl += $gl
            Set-SidebarNote (Get-FailedInstallPinNote $fj.leaving $false ([bool]$gl)) $gdir $rl
            $script:PinNoteLeaving = $fj.leaving; $script:PinNoteRedo = $false
          }
        } else {
          $gp = $gl -and (Test-LeavingNeedsRedo $fj)          # with dropped group edits the note also says whether the seat's pins were lost
          if ($gp) { $gl = "; pin and group edits made on $($fj.leaving) before the failed switch were not synced: $GroupRedoAdvice$(Get-GroupRedoIf $fj.leaving)" }          # the advice holds for pins too: this seat has them already
          Set-SidebarNote $(if ($gl) { Get-FailedInstallPinNote $fj.leaving $gp $true } else { "Sidebar: skipped (an earlier install failed; no baseline for this visit)" }) $gdir "skipped: an earlier install failed (gen $(if ($fj) { $fj.gen })), so the live profile was not saved over any seat and this visit starts without a baseline$gl"
        }
      }
      elseif (-not $prev) { Set-SidebarNote "Sidebar: skipped (the live login is no captured seat)" $gdir "skipped: the live login is no captured seat; edits made on seat $label during this visit will not sync (no baseline is written for it)" }
      # only a target WITHOUT an owner-uuid.txt reaches this point: an empty owner file is refused by Test-SwitchTarget, and an owned seat whose stash login is missing or another account's is refused before anything is moved
      # (Test-SwitchTarget, and the check that follows the $same test above), so there is no "stash login does not match" case left here
      elseif (-not $owner) { Set-SidebarNote "Sidebar: skipped (seat $label has no owner-uuid.txt; re-capture it)" $gdir "skipped: seat $label has no owner-uuid.txt (captured before owner files; re-capture it to sync its pins)" }
      else {
        $stage = Invoke-SidebarStage $prev $label $gen
        # The stash pair's own baseline + config outcome are written FIRST by the stage (stash-result.json): usable for a stash-pair install even when the
        # stage was skipped, timed out or killed afterwards.
        $stage.stashRes = Read-StageFile $gdir 'stash-result.json' $label $gen
        $stage.result = $null
        if ($stage.ran) {
          # the result must name THIS switch's target and generation; anything else is not ours: its staged pair is not installed.
          # It is validated ONCE here and kept in memory: nothing below re-reads it.
          $res0 = Read-StageFile $gdir 'result.json' $label $gen
          if (-not $res0) { $stage.ran = $false; $stage.reason = 'the stage result does not belong to this switch' }
          else { $stage.result = $res0; $stage.pair = $res0['pair'] }          # the stage already COMMITTED the state itself: nothing to publish, nothing to delete
        }
      }
      # 1) back up current login (files copied, dirs MOVED aside = reversible, nothing deleted). Every dir that existed must end up gone from the
      # live path and present in the backup; otherwise what was moved goes back, and the switch stops (S62, S75).
      Assert-Closed          # before the backup folder exists: a refusal here leaves nothing behind
      $bk = Join-Path $SeatRoot ".swap-backups\$gen"
      New-Item -ItemType Directory -Path $bk -Force | Out-Null
      foreach ($f in $LoginFiles) {
        if (Test-Path "$AppDir\$f") {
          try { Copy-Item "$AppDir\$f" "$bk\$f" -Force -ErrorAction Stop }
          catch { Write-Host "REFUSED: could not back up the current login's $f ($($_.Exception.Message)). Nothing was switched." -ForegroundColor Red; Remove-EmptySwapBackup $bk $gen; exit 1 }
        }
      }
      # WRITE AHEAD, after the login-file backups and before the first folder is moved: from here on a kill or a crash leaves the live profile incomplete, and the sentinel
      # must already say so. If it cannot be written nothing has been moved yet.
      $script:SentinelPrev = if (Test-InstallFailed) { try { [IO.File]::ReadAllText((Get-InstallFailedPath)) } catch { $false } } else { $null }      # $false: it exists but cannot be read (never "restored" as empty)
      if (-not (Set-InstallSentinel 'in-progress' $label $leavingGood $gen $bk $leavingBad)) {
        Write-Host "REFUSED: could not record this switch as in progress ($(Get-InstallFailedPath)). Nothing was switched." -ForegroundColor Red
        Remove-EmptySwapBackup $bk $gen
        exit 1
      }
      $moved = New-Object System.Collections.Generic.List[string]; $failed = $null
      foreach ($d in @($LoginDirs | Where-Object { Test-Path -LiteralPath "$AppDir\$_" })) {
        try { Move-DirAtomic "$AppDir\$d" "$bk\$d" } catch { $failed = $d; break }
        if ((Test-Path -LiteralPath "$AppDir\$d") -or -not (Test-Path -LiteralPath "$bk\$d")) {
          # the rename went through but the live path is occupied again (recreated at once) or the folder is not in the backup: it is counted as MOVED when it is in the backup, so the put-back below
          # finds the live path taken, counts it as NOT put back, and the FAILED / record path runs (never "everything was put back")
          if (Test-Path -LiteralPath "$bk\$d") { $moved.Add($d) }
          $failed = $d; break
        }
        $moved.Add($d)
      }
      if ($failed) {
        # Login folders are RENAMED (Move-DirAtomic): the one that failed is still whole in the live profile (a rename that throws moves nothing). Each folder already moved is renamed back, only into a path
        # that is still FREE (something may have recreated it meanwhile: it is not touched and counts as NOT put back). A folder is restored only when it is live again and gone from the backup.
        $notBack = New-Object System.Collections.Generic.List[string]
        foreach ($d in $moved) {
          if (Test-Path -LiteralPath "$AppDir\$d") { $notBack.Add($d); continue }
          try { Move-DirAtomic "$bk\$d" "$AppDir\$d" } catch {}
        }
        $bad = @($LoginDirs | Where-Object {
          ($moved -contains $_ -or $_ -eq $failed) -and (
            -not (Test-Path -LiteralPath "$AppDir\$_") -or
            ($moved -contains $_ -and (($notBack -contains $_) -or (Test-Path -LiteralPath "$bk\$_")))) })
        if ($bad.Count -eq 0) {
          $script:ProfileIntact = $true
          Restore-InstallSentinel          # everything is back: the profile is whole again, the sentinel is what it was before this switch
          Write-Host "REFUSED: could not move the current login ('$failed') aside; everything moved so far was put back. Nothing was switched." -ForegroundColor Red
          Remove-EmptySwapBackup $bk $gen          # nothing is left in it but copies of login files
        } else {
          $script:ProfileIntact = $false
          $wrote = Set-InstallSentinel 'failed' $label $leavingGood $gen $bk $leavingBad
          $script:RestoreNote = Get-RepairNote 'login folders not put back'
          $rec = if ($wrote) { '' } else { " (the failed-install record could not be updated; the folders not put back are whole in $bk)" }
          Write-Host "FAILED: could not move the current login aside and could not put back: $($bad -join ', '). $(Get-RepairAdvice)$rec The app was not reopened." -ForegroundColor Red
        }
        exit 1
      }
      # 2) apply the chosen profile. The two sidebar dirs come from the staging gen when it built them, else from the stash; if either staged copy
      # fails both are removed (this copy created them in now-empty paths) and the stash pair goes in (S51, S63); if that fails too, stop (no relaunch).
      foreach ($f in $LoginFiles) {
        if (Test-Path "$src\$f") {
          try { Copy-Item "$src\$f" "$AppDir\$f" -Force -ErrorAction Stop }
          catch {
            $script:ProfileIntact = $false
            [void](Set-InstallSentinel 'failed' $label $leavingGood $gen $bk $leavingBad)
            $script:RestoreNote = Get-RepairNote "$f not copied in"
            Write-Host "FAILED: could not copy the login file $f of seat '$label' in ($($_.Exception.Message)). $(Get-RepairAdvice) The app was not reopened." -ForegroundColor Red
            exit 1
          }
        }
      }
      foreach ($d in @($LoginDirs | Where-Object { $SidebarDirs -notcontains $_ })) {
        $from = Join-Path $src $d; $to = Join-Path $AppDir $d
        if (-not (Test-Path -LiteralPath $from)) { continue }
        try {
          # A path recreated after the move-aside is not an empty install destination.
          if (Test-Path -LiteralPath $to) { throw 'destination is already occupied' }
          Copy-Dir $from $to
          Assert-LoginCopy $from $to
        } catch {
          $script:ProfileIntact = $false
          [void](Set-InstallSentinel 'failed' $label $leavingGood $gen $bk $leavingBad)
          $script:RestoreNote = Get-RepairNote "$d not copied in"
          Write-Host "FAILED: could not copy the login folder '$d' of seat '$label' in ($($_.Exception.Message)). $(Get-RepairAdvice) The app was not reopened." -ForegroundColor Red
          exit 1
        }
      }
      $stagedAvail = [bool]($stage -and $stage.ran -and $stage.pair -eq 'staged' -and (Test-Path -LiteralPath "$gdir\Local Storage") -and (Test-Path -LiteralPath "$gdir\IndexedDB") -and (Test-Path -LiteralPath "$gdir\baseline.json"))
      $installVerified = $false
      if ($stagedAvail -and (Install-SidebarPair $gdir)) { $pair = 'staged'; $installVerified = $true }
      else {
        # a failed staged install leaves nothing at the final paths (a rename that fails moves nothing; its .new copies and any folder it placed are removed, and it says so when one cannot be; the stash install refuses when a final path is occupied); the stash pair goes into the same empty paths by the same method
        if (Install-SidebarPair $src) { $pair = 'stash'; $installVerified = $true }
        else {
          Remove-SidebarDirs
          $script:ProfileIntact = $false
          [void](Set-InstallSentinel 'failed' $label $leavingGood $gen $bk $leavingBad)
          $script:RestoreNote = Get-RepairNote 'sidebar databases not copied in'
          Write-Host "FAILED: could not copy the sidebar databases of seat '$label' in. $(Get-RepairAdvice) The app was not reopened." -ForegroundColor Red
          exit 1
        }
      }
      # a seat that has an owner must now be THAT account's login; anything else is a failed install, like a failed sidebar install
      if ($owner -and (Get-AppAccountUuid) -ne $owner) {
        $script:ProfileIntact = $false
        [void](Set-InstallSentinel 'failed' $label $leavingGood $gen $bk $leavingBad)
        $script:RestoreNote = Get-RepairNote "login is not seat $label's account"
        Write-Host "FAILED: after the install the app's login is not the account of seat '$label' (expected $owner, found $(Get-AppAccountUuid)). $(Get-RepairAdvice) The app was not reopened." -ForegroundColor Red
        exit 1
      }
      # the backups of the failed-install record this install repairs are named by Get-BackupLine (from $script:SentinelPrev, read before this switch wrote ahead)
      Clear-InstallFailed          # a complete install: the live profile is whole again
      $installed = $true; $step = 'recording the active seat'
      if (Test-InstallFailed) { $script:LastWarn = $script:ClearRecordWarn; Write-Host "The install is complete but $(Get-InstallFailedPath) could not be removed: run --clear-install-failed --yes before the next switch. Until it is gone, the next switch does not save the live profile over its seat, --capture is refused, and a refused --relaunch does not reopen the app." -ForegroundColor Red }
      # .active moves RIGHT after the install is complete: whatever fails below, the record of which seat the app is on is already true
      $label | Set-Content "$SeatRoot\.active" -Encoding UTF8
      Write-Host "Switched the Claude app login to profile '$label' ($(Get-ProfileEmail $label))." -ForegroundColor Green
      $step = 'the repair-path dismissal'
      if ($brokenLive) {
        # The seat ENTERED on this repair path gets no baseline. Its pending FULL departure marker, if the state has not merged it, would be replaced at its next departure and
        # then reported as "merged": it is DISMISSED instead ({dep, dismissed:true}; only after the install is COMPLETE: a refusal or failure before that leaves it as it was, and its report line reaches the last line), and said (the safer of the two honest options: nothing is later claimed merged that was not).
        $tm0 = Read-JsonFile (Join-Path (Join-Path $SeatRoot $label) 'sidebar-departure.json')
        if ($tm0 -and $tm0['baseline']) {
          if (-not (Test-DepAcknowledged $label $tm0['dep'])) {
            # which half lags: with groups on, Test-DepAcknowledged is false when only the group state has not acknowledged it although the pins were merged. The wording says so (the dismissal itself is the same;
            # the group reads the sync saved for that departure are applied at the next stage).
            $stP = Read-JsonFile (Join-Path $SeatRoot '.sidebar-sync-state.json')
            $pinAck = try { [bool]($stP['seats'][$label]['dep'] -eq $tm0['dep']) } catch { $false }
            $dl = if ($pinAck) { "group edits on $label from before its last departure may still be pending: its pins were merged, but the group log had not acknowledged that departure; an earlier install failed, so its pending departure was dismissed (any group edit the sync had saved is applied at the next switch)" }
                  else { "edits on $label from before its last departure were not synced: an earlier install failed, so its pending departure was dismissed$(if (Get-SidebarGroupsOn) { "; group edits the sync had saved are applied at the next switch, for any others $GroupRedoAdvice" })" }
            try {
              Write-DepartureMarker $label @{ dep = $gen; dismissed = $true }
              $script:LostDepartures += $label; $script:LostWhy += $dl
              # the sidebar note and report.txt were written earlier in this switch: this adds the dismissal to both
              try { Add-Content -LiteralPath (Join-Path $gdir 'report.txt') -Value $dl -Encoding UTF8 } catch {}
              $nn = Add-NotePrefix $script:SidebarNote $(if ($pinAck) { "group edits on $label pending; " } else { "edits on $label not synced; " })
              if ($nn.Length -gt 80) { $nn = if ($pinAck) { Get-PendingGroupsNote $label $(if ($script:PinNoteGroups -or $script:PinNoteRedo) { $script:PinNoteLeaving }) $script:PinNoteRedo } else { Get-CombinedPinNote $label $script:PinNoteLeaving $script:PinNoteRedo $script:PinNoteGroups } }          # the detail is in report.txt: a cut at 80 would drop the end of the note, not the part that matters
              $script:SidebarNote = $nn; $script:SidebarWarn = $true
            }
            catch { Write-Host "  (sidebar: could not dismiss the pending departure of '$label': $($_.Exception.Message))" -ForegroundColor DarkYellow }
          }
        }
      }
      # The installed pair is live now, so the full staged copies are dead weight (ten generations are kept): they go (here, and in the finally of every other exit: Remove-StagedSidebarCopies); the small files (baseline.json, config
      # files, install.json, report.txt, verify.txt) stay. Nothing after this reads them: the baseline, the config and the verifier use only those small files and
      # the live app. A copy that cannot be removed is only said, never fatal.
      $step = 'removing the staged sidebar copies'
      Remove-StagedSidebarCopies $gdir
      # 3) the target's baseline and the shared config. The config outcome for the INSTALLED pair (an explicit one from the stage's own validated files, never a
      # default) is settled first (match, prepared -> commit, or refused); the baseline is then written ONCE, atomically, only when that outcome is match or
      # committed. A refused or failed config leaves the stores disagreeing: the old baseline stays, its `created` no longer matches the new databases, so
      # whatever the app reconciles at launch is never read as a user edit at the next departure, and the note says partial. The stash pair has its own
      # files and outcome (stash-result.json, baseline-stash.json, config-stash.json).
      $step = 'the sidebar baseline and config'
      if ($pair -eq 'staged') { $sres = $stage.result; $bsrc = "$gdir\baseline.json"; $cfgFile = "$gdir\config.json" }
      else { $sres = $stage.stashRes; $bsrc = "$gdir\baseline-stash.json"; $cfgFile = "$gdir\config-stash.json" }
      $candidate = $null; $installPins = $null
      try {
        $created2 = Get-LiveCreation
        $b0 = $null
        # the pins the INSTALLED pair holds, whatever lineage the baseline continues: the verifier's expectation
        if ($sres -and (Test-Path -LiteralPath $bsrc)) { $bi = Read-JsonFile $bsrc; if ($bi -and $bi.ContainsKey('pins')) { $installPins = @($bi['pins']) } }
        if ($sres) {
          if ($pair -eq 'staged') { if (Test-Path -LiteralPath $bsrc) { $b0 = Read-JsonFile $bsrc } }
          else {
            # the stash pair: when the target's pending marker belongs to the baseline now on disk AND the stage accepted that marker against the installed
            # stash (stash-result.json marker_ok: its manifests are not newer than the stash's, its databases were not recreated), the lineage continues
            # (every field of that baseline is kept except `dropped` / `dropped_created`, which follow the state file, see below; the next delta then covers both activations); otherwise the stage's own
            # baseline-stash.json; otherwise no baseline is written at all
            $tm = Read-JsonFile (Join-Path $src 'sidebar-departure.json'); $cur = Read-JsonFile (Join-Path $src 'sidebar-baseline.json')
            $tmb = if ($tm) { $tm['baseline'] } else { $null }
            if ($sres['marker_ok'] -eq $true -and $tmb -and $cur -and $tmb['gen'] -eq $cur['gen'] -and $tmb['created'] -and $tm['created'] -and $tm['created']['ls'] -eq $tmb['created']['ls'] -and $tm['created']['idb'] -eq $tmb['created']['idb']) {
              $b0 = @{}; foreach ($k in $cur.Keys) { $b0[$k] = $cur[$k] }
              # the group fields of a continued lineage (agent-dashboard #10, fix round 1): ONLY when the group state already acknowledged this departure (gdeps[seat] == dep, as
              # Test-DepAcknowledged checks) the six group fields come from the stash baseline (the stash as it is installed: it holds the departure's edits, the next delta is measured
              # from them). When it did NOT (a skipped or interrupted group stage) the PREVIOUS baseline's group fields stay, so that departure's edits are still found as a delta at the
              # next departure (the stage saved its own group read in gpending); the stash snapshot then only confirms the new visit. Pins, manifest, dropped and gen are not touched here.
              if (Get-SidebarGroupsOn) {
                $gst = Read-JsonFile (Join-Path $SeatRoot '.sidebar-groups-state.json')
                $gack = $false
                try { $gack = [bool]($tm['dep'] -and $gst['gdeps'][$label] -eq $tm['dep']) } catch { }
                if ($gack) {
                  $bs0 = if (Test-Path -LiteralPath $bsrc) { Read-JsonFile $bsrc } else { $null }
                  foreach ($gk in @('g', 'gscope', 'gconf', 'gconfirmed', 'gtouched', 'gdisp')) {
                    if ($bs0 -is [System.Collections.IDictionary] -and $bs0.ContainsKey($gk)) { $b0[$gk] = $bs0[$gk] } else { $b0.Remove($gk) }      # no group part in the stash baseline: none here; at its next departure the sync reads the seat's groups additively (a group or a session the log has no op for yet; a session the log already holds an op for keeps that op)
                  }
                }
                # A stash install is unconfirmed until the group verify sees the app load. Pin-only visits must not clear flags they never confirm.
                if ($b0['gconf'] -is [System.Collections.IDictionary]) { $gk0 = @($b0['gconf'].Keys); $b0['gconfirmed'] = $false; $b0['gconf'] = @{}; foreach ($gk in $gk0) { $b0['gconf'][$gk] = $false } }
              }
              # `dropped` (pins the app dropped at an earlier launch) applies until a MERGED departure has consumed it. The state file is the truth, whatever
              # happened to the stage afterwards: was the departure marker that carries this baseline (same dep and baseline gen) merged into it? Merged: the
              # drop is consumed (the merged `observed` already lacks the pin), so both fields go. Not merged, or unknown (state missing, unreadable, stage
              # skipped or killed before it wrote it): the drop stays, now tied to THIS activation's creation times, so its departure still subtracts it.
              $sst = Read-JsonFile (Join-Path $SeatRoot '.sidebar-sync-state.json')
              $ms = try { $sst['seats'][$label] } catch { $null }
              $merged = [bool]($ms -and $tm['dep'] -and $ms['dep'] -eq $tm['dep'] -and $ms['base'] -eq $tmb['gen'])
              if ($merged) { $b0.Remove('dropped'); $b0.Remove('dropped_created') }
              else {
                # drops a verify recorded in <gen>\dropped-pending.json (the seat lock was busy, or in any case before it waited): the same target, the same baseline gen and the creation
                # times of the activation the marker belongs to. They are carried exactly like `dropped`: into the list, out of `pins`, tied below to THIS activation.
                # (-eq on target / baseline_gen is case-insensitive here and created is matched on ls and idb: the same as the Python keys for every file the verify writes, whose values are exact.)
                foreach ($pf in @(Get-ChildItem -LiteralPath $SidebarWork -Directory -ErrorAction SilentlyContinue)) {
                  $pj = Read-JsonFile (Join-Path $pf.FullName 'dropped-pending.json')
                  if ($pj -is [System.Collections.IDictionary] -and $pj['target'] -eq $label -and $pj['baseline_gen'] -eq $cur['gen'] -and $pj['created'] -and $pj['created']['ls'] -eq $tm['created']['ls'] -and $pj['created']['idb'] -eq $tm['created']['idb']) {
                    $pids = @($pj['dropped'] | ForEach-Object { [string]$_ } | Where-Object { $_ })
                    $b0['dropped'] = @(@($b0['dropped']) + $pids | Where-Object { $_ } | Select-Object -Unique)
                    $b0['pins'] = @($b0['pins'] | Where-Object { $pids -cnotcontains $_ })
                  }
                }
              }
              if (-not $merged -and $b0.ContainsKey('dropped')) {
                # a pin the installed stash already holds is no longer "dropped" (the user re-pinned it, and that departure was never merged): a later real unpin of it must propagate
                # (narrow_baseline took them out of `pins` as well, and compute() compares against `pins` when no merged `observed` exists: they go back in, as a set)
                if ($null -ne $installPins) {
                  $back = @($b0['dropped'] | Where-Object { $installPins -ccontains $_ })
                  $b0['dropped'] = @($b0['dropped'] | Where-Object { $installPins -cnotcontains $_ })
                  foreach ($id in $back) { if (@($b0['pins']) -cnotcontains $id) { $b0['pins'] = @($b0['pins']) + $id } }
                }
                if (@($b0['dropped']).Count -gt 0) { $b0['dropped_created'] = $created2 } else { $b0.Remove('dropped'); $b0.Remove('dropped_created') }
              }
            }
            elseif (Test-Path -LiteralPath $bsrc) { $b0 = Read-JsonFile $bsrc }
          }
        }
        if ($b0 -and $b0.ContainsKey('pins') -and $created2.ls -and $created2.idb) { $b0.Remove('valid'); $b0['created'] = $created2; $candidate = $b0 }
      } catch { Write-Host "  (sidebar: baseline not prepared: $($_.Exception.Message))" -ForegroundColor DarkYellow; $candidate = $null }
      $cfg = @{ state = 'none'; why = '' }; $partial = $null
      if ($sres -and $candidate) {
        $co = [string]$sres['config']; $cpair = [string]$sres['config_pair']
        if (-not $co -or -not $cpair) { $cfg = @{ state = 'failed'; why = 'config not changed: the stage reported no config outcome' } }
        elseif ($cpair -ne $pair) { $cfg = @{ state = 'failed'; why = "config not changed: its outcome is for the $cpair pair, the $pair pair is installed" } }
        elseif ($co -eq 'match') { $cfg = @{ state = 'match'; why = '' } }
        elseif ($co -eq 'prepared') { $cfg = Commit-SidebarConfig $cfgFile $pair $gen; if ($cfg.state -ne 'committed') { $cfg.state = 'failed' } }
        else { $cfg = @{ state = 'failed'; why = $(if ($co) { "config not changed ($co)" } else { 'config not changed: the stage reported no config outcome' }) } }
      } elseif ($sres -and $sres['config'] -eq 'prepared') {
        $cfg = @{ state = 'failed'; why = 'config not changed: there was no baseline to write' }
      }
      if ($cfg.why) { try { Add-Content -LiteralPath (Join-Path $gdir 'report.txt') -Value $cfg.why } catch {} }
      if ($cfg.state -eq 'failed') { $partial = $cfg.why }
      $baselineFailed = $false
      if ($candidate -and $cfg.state -in @('match', 'committed')) {
        try { Write-JsonAtomic (Join-Path $src 'sidebar-baseline.json') $candidate; $baselineOk = $true }
        catch {
          $baselineFailed = $true
          Write-Host "  (sidebar: baseline not written: $($_.Exception.Message))" -ForegroundColor DarkYellow
          try { Add-Content -LiteralPath (Join-Path $gdir 'report.txt') -Value "the baseline could not be saved: $($_.Exception.Message)" } catch {}
        }
      }
      # either pair: a baseline that was prepared and could not be written is partial (the next departure of this seat has nothing to compare); a staged pair
      # that has no baseline for any other reason is too
      if (-not $partial -and ($baselineFailed -or ($stage -and $stage.ran -and $pair -eq 'staged' -and -not $baselineOk))) { $partial = 'the baseline could not be saved' }
      # the line the dashboard shows
      $step = 'the sidebar note'
      if (-not $script:SidebarNote) {
        $res = if ($stage -and $stage.ran) { $stage.result } else { $null }
        $rp = Join-Path $gdir 'report.txt'
        if (-not $stage.ran) {
          $nb = if ($baselineFailed) { '; the baseline could not be saved' } else { '' }
          # the stage did not finish (its state commit may not have happened): its decision.json still names the seats whose departure could not be read
          $dec = Read-StageDecision $gdir $label $gen
          $decLine = Get-CutShortLine $dec
          Set-SidebarNote (Register-NotSyncedSeats "Sidebar: skipped ($($stage.reason)$nb)" $dec) $gdir "skipped: $($stage.reason)$nb$decLine"
        }
        elseif ($partial) { Set-SidebarNote (Register-NotSyncedSeats "Sidebar: partial ($partial)" $res) $gdir '' }
        elseif ($res['status'] -eq 'skipped') { Set-SidebarNote (Register-NotSyncedSeats "Sidebar: skipped ($($res['reason']))" $res) $gdir '' }
        elseif ($res['status'] -eq 'synced' -and $pair -ne 'staged') { Set-SidebarNote (Register-NotSyncedSeats "Sidebar: skipped (the staged copy could not be installed; seat $label's own pins were used)" $res) $gdir '' }
        elseif ($res['status'] -eq 'synced') {
          $gn = if ($res['gn']) { [int]$res['gn'] } else { 0 }
          $gw = if ($res['gerror']) { '; groups skipped (see report)' } else { '' }          # a group error the stage survived: the note is a warning, report.txt names it
          Set-SidebarNote (Register-NotSyncedSeats "Sidebar: synced $([int]$res['n'] - $gn) pins$(if ($gn) { ", $gn group edits" })$gw." $res) $gdir ''
        }
        else {
          $gw = if ($res['gerror']) { '; groups skipped (see report)' } else { '' }
          Set-SidebarNote (Register-NotSyncedSeats "Sidebar: nothing to sync$gw." $res) $gdir ''
        }
        Add-VerifyNote $gen
      }
    }
    Release-SwitchLock
    if ($bk) { Write-Host (Get-BackupLine $bk) -ForegroundColor DarkGray }
    $completed = $true            # the LAST statement of the try: anything that ended the try early (a terminating error falls through to here) did not complete
  } catch {
    # EVERY error that ends the try (a statement-terminating one, or a throw) is caught here, so the code after the finally always runs and exits 1, with or without
    # --relaunch (an uncaught one unwinds through Invoke-SwitchRelaunch's own try/finally and the script ended with exit code 0)
    $script:SwitchError = (([string]$_.Exception.Message) -replace '\s+', ' ').Trim()
    if ($script:SwitchError.Length -gt 60) { $script:SwitchError = $script:SwitchError.Substring(0, 57) + '...' }
  } finally {
    Release-SwitchLock
    # every exit (a refusal, a FAILED install, an error, the success path again): the staged sidebar copies are of no use any more (the stash fallback and the install are over); never runs before $gdir is set
    try { Remove-StagedSidebarCopies $gdir } catch { Write-Host "  (sidebar: could not remove the staged copies: $($_.Exception.Message))" -ForegroundColor DarkYellow }
  }
  if (-not $completed) {
    $why = if ($script:SwitchError) { $script:SwitchError } else { '?' }
    if ($installed) {
      # the install was complete (the login and the sidebar databases are in, the sentinel is gone): only a later step failed. The switch STANDS: the post-install tail below
      # (verify, retention, history sync, publish) still runs, each step on its own, the app may be reopened on the target, and the exit code is 1 at the very end
      Write-Host "Switched to seat $label; $step failed: $why." -ForegroundColor Red
      if ($bk) { Write-Host (Get-BackupLine $bk) -ForegroundColor DarkGray }          # the normal path prints it at the end of the try, which this error cut short
      $script:SidebarNote = "Sidebar: $step failed: $why"; if ($script:SidebarNote.Length -gt 80) { $script:SidebarNote = $script:SidebarNote.Substring(0, 77) + '...' }
      $script:SidebarWarn = $true
      $script:SwitchFailedLate = $true
    } else {
    # Before the install completed. If the move-aside had started, the in-progress sentinel written ahead is still in place (nothing here removes it), so a retry repairs
    # and the app is not reopened; before that the live profile was not touched (a --relaunch then reopens the old login).
    $sf = Test-InstallFailed
    if ($sf) { $script:RestoreNote = Get-RepairNote "stopped on an error" }
    Write-Host "FAILED: the switch stopped on an unexpected error ($why) before it completed. $(if ($sf) { (Get-RepairAdvice) + ' The app is not reopened.' } else { 'The live profile was not changed.' })" -ForegroundColor Red
    exit 1
    }
  }
  if ($baselineOk -and $null -ne $installPins) {
    # the verifier gets this install's own record (gen, expected pins, creation times), separate from the baseline used for departure deltas
    try { Write-JsonAtomic (Join-Path $gdir 'install.json') @{ gen = $gen; target = $label; pair = $pair; pins = $installPins; created = $candidate['created'] }; Start-SidebarVerify $label $gen }
    catch { Write-Host "  (sidebar verify not started: $($_.Exception.Message))" -ForegroundColor DarkYellow }
  }
  # Retention (owner-approved 2026-10-20): keep the newest 10 swap backups. With no limit this folder
  # reached 181 copies / 63 GB and filled C:. Only stamp-named dirs are touched, newest first by CREATION time (the names come from the
  # local clock and break at the DST fall-back; Get-GenDirs), so the backup just written above is always kept; a failed delete is
  # reported, never fatal to the switch. (Each step of this tail is on its own: one failing never stops the next, and the tail also runs after a late error.)
  $SwapKeep = 10
  try {
    $swaps = Get-GenDirs (Join-Path $SeatRoot '.swap-backups')
    # the backups the record cleared by THIS switch named (every failed attempt's) are never pruned in this run: the line above told the user where they are
    $keepNamed = @(); if ($script:SentinelPrev -is [string]) { $keepNamed = @(Get-RecordedBackups $script:SentinelPrev) }
    foreach ($old in ($swaps | Select-Object -Skip $SwapKeep)) {
      if ($keepNamed -contains $old.FullName) { continue }
      try { Remove-Item -LiteralPath $old.FullName -Recurse -Force -ErrorAction Stop }
      catch { Write-Host "Could not prune old swap backup $($old.Name): $($_.Exception.Message)" -ForegroundColor DarkYellow }
    }
  } catch { Write-Host "  (swap-backup pruning failed: $($_.Exception.Message))" -ForegroundColor DarkYellow }
  try { Remove-OldGens $SidebarWork } catch { Write-Host "  (pruning $SidebarWork failed: $($_.Exception.Message))" -ForegroundColor DarkYellow }
  try { Remove-OldGens $SidebarBackups } catch { Write-Host "  (pruning $SidebarBackups failed: $($_.Exception.Message))" -ForegroundColor DarkYellow }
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
  # 3b) make this account's app history show the app sessions recorded on the other seats (never terminal-only ones)
  try { Invoke-AppHistorySync -Quiet:($syncBusy -or $script:LockOwnedByRelaunch) } catch { Write-Host "  (app history sync failed: $($_.Exception.Message))" -ForegroundColor DarkYellow }
  # 4) tell the box which seat the app is on now (heartbeat issue); never fatal to the switch. Under --relaunch the lock is still held and the app
  # is not up yet: the publish (synchronous GitHub calls) runs after the app has started and the lock is released, in Invoke-SwitchRelaunch.
  if (-not $script:LockOwnedByRelaunch) { try { Invoke-AppSeatPublish } catch { Write-Host "  (app-seat publish failed: $($_.Exception.Message))" -ForegroundColor DarkYellow } }
  Write-Host "To undo: --switch <previous-label>, or restore that backup folder into $AppDir." -ForegroundColor DarkGray
  $script:SwitchDone = $true
  if (-not $Relaunch) { Write-Host (Format-LastLine $(if ($script:SwitchFailedLate) { "Switched to seat $label, but $step failed. Now reopen the Claude desktop app." } else { 'Now reopen the Claude desktop app.' })) -ForegroundColor Cyan }
  if ($script:SwitchFailedLate -and -not $script:LockOwnedByRelaunch) { exit 1 }          # under --relaunch Invoke-SwitchRelaunch exits after the reopening and the heartbeat start
}

function Invoke-Capture([string]$label) {
  # --capture <label>: the app-closed check, the live account read and the duplicate-owner gate all run INSIDE the seat lock. A capture queued behind
  # a --relaunch would otherwise pass them while the app was closed and the old seat still installed, then copy the newly started seat's profile over
  # another seat and write its uuid as that seat's owner.
  if (-not $label) { Write-Host "Usage: --capture <label>" -ForegroundColor Red; exit 1 }
  if (-not (Test-SeatName $label)) { Write-Host "'$label' is not a seat name: use one plain folder name, with no leading dot or '-', path separator or wildcard." -ForegroundColor Red; exit 1 }
  if (-not (Test-SeatRoot)) { exit 1 }
  if (Test-SeatAlias $label) { Write-Host "'$label' is another name (a short name) for an existing seat folder: capture under the seat's own name (--list)." -ForegroundColor Red; exit 1 }
  $seatLock = Enter-SeatLock
  try {
    Assert-Closed
    Assert-RecaptureRecovered
    # a failed install left the live profile incomplete or foreign: a capture would save it as this seat's login
    if (Test-InstallFailed) {
      $f = Read-InstallFailed
      $what = if (-not $f.ok) { 'an earlier install may have failed' } elseif ($f.state -eq 'in-progress') { 'an earlier switch was cut short' } else { 'an earlier install failed' }
      Write-Host "REFUSED: $what; capturing the live login could save a broken one. $(Get-RepairNote 'capture' $f)" -ForegroundColor Red
      exit 1
    }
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
    $dst = Join-Path $SeatRoot $label
    New-Item -ItemType Directory -Path $dst -Force | Out-Null
    foreach ($f in $LoginFiles) { if (Test-Path "$AppDir\$f") { Copy-Item "$AppDir\$f" "$dst\$f" -Force } }
    foreach ($d in $LoginDirs)  { if (Test-Path "$AppDir\$d") { Copy-Dir "$AppDir\$d" "$dst\$d" } }
    "captured=$stamp account=$(Get-ProfileEmail $label) uuid=$(Get-AppAccountUuid) label=$label" | Set-Content "$dst\meta.txt" -Encoding UTF8
    (Get-AppAccountUuid) | Set-Content "$dst\owner-uuid.txt" -Encoding UTF8   # pins this seat to this account
    Write-Host "Captured current login as profile '$label' (uuid $(Get-AppAccountUuid)) -> $dst" -ForegroundColor Green
  } finally { $seatLock.Dispose() }
}

# ---- flag parse ----
$mode = $null; $label = $null; $Relaunch = $false; $ConfirmYes = $false
$a = @($Args | Where-Object { $_ })
for ($i=0; $i -lt $a.Count; $i++) {
  switch -regex ($a[$i]) {
    '^--?(status|st)$'        { $mode='status' }
    '^--?(usage|u)$'          { $mode='usage' }
    '^--?refresh$'            { $usageRefresh = $true }
    '^--?relaunch$'           { $Relaunch = $true }
    '^--?clear-install-failed$' { $mode='clear-install-failed' }
    '^--?yes$'                { $ConfirmYes = $true }
    '^--?(list|ls)$'          { $mode='list' }
    '^--?(help|h|\?)$'        { $mode='help' }
    '^--?(capture|save|add)$' { $mode='capture'; if ($i+1 -lt $a.Count){ $label=$a[$i+1]; $i++ } }
    '^--?(switch|use|to)$'    { $mode='switch';  if ($i+1 -lt $a.Count){ $label=$a[$i+1]; $i++ } }
    '^--?(rotate|toggle|swap|next)$' { $mode='rotate'; if (($i+1 -lt $a.Count) -and ($a[$i+1] -notmatch '^-')){ $label=$a[$i+1]; $i++ } }
    default {
      Write-Host "Unknown command: $($a[$i])" -ForegroundColor Red
      Write-Host "Valid: --status | --list | --switch <label> | --rotate [label] | --capture <label> | --clear-install-failed [--yes] | --help" -ForegroundColor Yellow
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
  'help' { $hl = @(Get-Content $PSCommandPath); $he = [array]::IndexOf($hl, '#>'); if ($he -lt 1) { $he = 50 }; $hl[1..$he]; break }

  'status' {
    $procs = @(Get-AppProcs)
    Write-Host "Claude desktop app: " -NoNewline
    if ($procs.Count) { Write-Host "RUNNING (PIDs $($procs.Id -join ', '))" -ForegroundColor Yellow } else { Write-Host "not running" -ForegroundColor Green }
    $liveUuid = Get-AppAccountUuid
    $liveSeat = Find-SeatByUuid $liveUuid
    Write-Host "App account UUID (config.json)     : $liveUuid"
    if ($liveSeat) { Write-Host "Live login = seat                  : $liveSeat ($(Get-ProfileEmail $liveSeat))" }
    else { Write-Host "Live login = seat                  : (matches no captured seat)" -ForegroundColor DarkYellow }
    $active = if (Test-Path "$SeatRoot\.active") { Resolve-Label "$(Get-Content "$SeatRoot\.active" -Raw)".Trim() } else { '(never switched via this tool)' }
    Write-Host "Last switched-to profile: $active"
    if ($liveSeat -and $active -and $liveSeat -ne $active) {
      Write-Host "NOTE: live login ($liveSeat) != last switch ($active) -- someone logged in/out manually in the app." -ForegroundColor Yellow
    }
    if (Test-InstallFailed) { $f = Read-InstallFailed; Write-Host "FAILED INSTALL on record      : state $($f.state), seat '$($f.seat)', gen $($f.gen), leaving '$($f.leaving)' ($(Get-InstallFailedPath)); $(Get-RepairAdvice $f -Status)" -ForegroundColor Red }
    if (Test-Path -LiteralPath (Get-RecaptureWork)) { Write-Host "Saved-seat re-capture work is present; the next switch checks it before changing a login." -ForegroundColor Yellow }
    Write-Host "Captured profiles:"
    $profs = Get-ChildItem $SeatRoot -Directory -ErrorAction SilentlyContinue | Where-Object { $_.Name -notmatch '^\.' }
    if ($profs) {
      $profs | ForEach-Object {
        $ts = if (Test-Path "$($_.FullName)\meta.txt") { ("$(Get-Content "$($_.FullName)\meta.txt" -Raw)" -replace '.*captured=([0-9\-]+).*', '$1').Trim() } else { '?' }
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
    Get-ChildItem $SeatRoot -Directory -ErrorAction SilentlyContinue | Where-Object { Test-SeatName $_.Name } | ForEach-Object {
      $staged = -not (Test-Path (Join-Path $_.FullName 'config.json'))
      "{0,-20} {1}{2}" -f $_.Name, (Get-ProfileEmail $_.Name), $(if ($staged) { '   (NOT CAPTURED -- run: --switch ' + $_.Name + '  to log in)' } else { '' })
    }
    break
  }

  'capture' { Invoke-Capture $label; break }

  'clear-install-failed' { Invoke-ClearInstallFailed -Yes:$ConfirmYes; break }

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
    if (Test-Path -LiteralPath (Get-RecaptureWork)) {
      $recoveryLock = Enter-SeatLock
      try { Assert-RecaptureRecovered } finally { $recoveryLock.Dispose() }
    }
    $names = @(Get-RotationSeats)
    if ($names.Count -lt 2) { Write-Host "Need at least 2 CAPTURED profiles to rotate (have $($names.Count)). Seats with no config.json are staged but not captured -- use --switch <label> to log into one." -ForegroundColor Red; exit 1 }
    $cur = if (Test-Path "$SeatRoot\.active") { Resolve-Label "$(Get-Content "$SeatRoot\.active" -Raw)".Trim() } else { '' }
    $idx = [array]::IndexOf($names, $cur)
    $next = if ($idx -lt 0) { $names[0] } else { $names[($idx + 1) % $names.Count] }
    Write-Host "Rotating app login: $cur -> $next" -ForegroundColor Cyan
    Invoke-Switch $next
    break
  }
}
