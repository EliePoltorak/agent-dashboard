<#
AppEndSession.ps1 — dot-source to load Send-AppEndSession, the quit request claude-app-rotator.ps1 and
CodexDesktopProcs.ps1 share. The caller defines Test-AppProc($p): $true only for a process of the app it wants closed.
#>
function Send-AppEndSession([int[]]$Ids) {
  # Asks the app to quit with the end-session messages Windows sends at log-off, flagged ENDSESSION_CLOSEAPP as the Restart Manager
  # sends them to close an app for an installer (not ENDSESSION_LOGOFF): WM_QUERYENDSESSION, then WM_ENDSESSION, to the top-level
  # windows of those PIDs, hidden ones included. After a refusal only the windows already asked get the cancel (WM_ENDSESSION, wParam 0),
  # posted so it waits behind a query the window is still handling. A plain window close only hides
  # the app to the tray, and a tray-hidden app has no MainWindowHandle at all (verified on a second app instance, 2026-11-27).
  # The Claude app runs its own quit, the same code as its tray Exit; nothing is force-killed (the Codex app does NOT: see
  # Close-CodexDesktopApp). NO quit of the Claude app flushes cookies set in the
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
