#Requires -Version 7.5
# (ConvertFrom-Json -DateKind needs 7.5; on an older pwsh every record would look unreadable)
<#
  sync-app-history.ps1  --  make SUBSTANTIVE or UNFINISHED desktop-app Claude Code sessions show up
  in the DESKTOP APP's session history on every seat, and archive old ones.

  WHY THIS EXISTS
  ---------------
  The CLI writes every session transcript to  ~/.claude/projects/<encoded-cwd>/<id>.jsonl.
  The desktop APP lists only sessions it has a pointer record for, in its own private index:
      %APPDATA%\Claude\claude-code-sessions\<account-uuid>\<workspace-guid>\local_<guid>.json
  This script copies a session's pointer record to every account bucket that lacks it (an account
  that never tracked the workspace is seeded with the shared workspace guid -- it is identical across
  accounts). Only a session the app already has a record of on SOME seat is copied: a session that exists
  only as a CLI transcript (run in the terminal) is never added to the app, nor is one whose only records are
  ones this script fabricated on earlier runs (the app rewrites a record once a turn is run there; a session pinned as a run with flags synced
  resolved it, a
  record that differs from what Write-Record writes in a field it fixes (permissionMode, effort, titleSource, completedTurns,
  chromePermissionMode, classifierSummaryEnabled, spawnSeed, the four lists), has any other key (pin and archive flags aside), or lacks one -- and a
  session a real record names as its parent or chain root, count as the app's). It never removes a record, so records earlier runs fabricated stay until deleted in the app.
  An unreadable record counts as present only if the flag baseline recorded that exact seat/folder/file's
  session ID; its linked copies wait, and an unknown file is not guessed from its name.

  AUTO-ARCHIVE
  ------------
  A -Cwd session whose transcript is on this machine and was last written more than -MaxAgeDays ago
  (default 7, UTC; 0 or less = off) is ARCHIVED on every seat. It is remembered in .flag-state.json (autoArchived:
  session id -> value), so this sync does not archive it again for age while the entry stays. The value is one of four kinds:
    <iso date>   archived for age by this sync. If its transcript is written again after that date and is recent (a resume, or a CLI
                 process exiting after a long idle: it appends a few lines) it is
                 un-archived once and archived again when stale (unless its records were all
                 removed and recreated meanwhile: then it simply stays un-archived).
    kept <iso>   you un-archived it (a change the sync sees, at any age and in any run, when the entry is absent or a date), or a record carries autoArchiveExempt
                 (the app appears to set it: inferred, issue #16). Never archived for age again.
    seen <iso>   it was already archived on some seat when it became due: left alone, never revived.
    revive <iso> an un-archive the sync started and is finishing (a record write failed part way); the next run that is not held
                 resolves it: un-archived -> entry removed (so it is archived for age again when stale); archived -> seen.
  If the state save fails, the sync errs toward leaving the session as it is (after an archive or revive it may then
  be recorded as seen or kept; both keep it as it is). A failed record write is finished on the next run (below).
  Limit: an un-archive the sync never saw as a change (made before this version first ran, or with the state
  file deleted) is not known.
  Not archived: a session whose only transcript is in a worktree folder, a session pinned (isStarred, as this run resolves it), written in the last 10 minutes, one with a
  record known from the last run that can't be read, or one whose pin write failed this run. If an archive write fails on
  one record, the other records are still archived and the failed one is archived next run. With a state file from before the record map (no 'cli'
  map), any unreadable known record holds every session and nothing is saved. It runs in the flag step, so only
  while the app is closed; otherwise it waits for the next run. Records are never moved or deleted.

  WHAT IS COPIED to the seats that lack it
  ----------------------------------------
  A session must have an app record on some seat (terminal-only sessions are never added), be
  RECENT (last activity within -MaxAgeDays, default 7; 0 = no limit)
  AND match a keep category below. A pinned session of -Cwd whose transcript is on this machine
  is copied too, whatever its age (a pin counts as the app's, once a run with flags synced has resolved it).

  1. SUBSTANTIVE work (the only category kept by default): first instruction is NOT an
     automated-dispatch signature (merge-pr / address-pr, review agents, ping tests, bare
     slash commands) AND the session has >= -MinAssistant assistant turns (default 6).
  2. INTERRUPTED sessions (NON-automated only, >= 2 assistant turns): the transcript
     does not end with a completed assistant turn -- it died mid-tool-call / mid-turn
     (or was Esc-interrupted) and may need resuming. Automated dispatches are excluded:
     their transcripts routinely end at a tool_result even when they finished normally.
  3. UNFINISHED merge-pr / address-pr runs (>= 2 turns): no merge-success
     marker in the transcript, so the PR never merged and the session must stay findable.
     (Marker-based: a transcript that merely QUOTES "merged pull request" text can be
     misclassified as finished. ponytail: acceptable ceiling; tighten to tail-only match
     if it ever misfires.)
  Categories 2 and 3 are OFF by default -- pass -KeepResumable to enable them (they're
  still CLI-resumable either way). They only count files untouched for >10 minutes.

  A kept (or pinned) session also brings its FAMILY: every session connected to it through records' spawnedFrom.sessionId
  (side sessions, what it was spawned from, their siblings and so on), whatever their length or age, if their transcripts
  are here and some seat has an app record of them (a session the app started a side session from counts as having one). Sessions whose transcript is only in an app worktree folder of -Cwd are classified and kept like any other, with
  or without a parent, but are not archived for age; they (transcripts only in projects folders named after <-Cwd>\.claude\worktrees\<name>, records with cwd
  = the worktree and originCwd = -Cwd) are carried the same way, only from such a worktree-cwd record (so they keep their worktree
  folder, its repo part in the destination seat's spelling), and are never fabricated: with no well-titled worktree record on any seat to clone they are skipped (counted when some seat has an app record of them). A session whose transcript is in the repo folder
  is copied as before, from a cwd = -Cwd record only (a blank-titled one as a last resort, rather than fabricating).
  Pass 1.5 can catch up worktree records while the app is closed, only to a confirmed descendant
  turn from the transcript for their own worktree cwd. It preserves their ids, links and worktree
  metadata. Every copy gets a new session id, as before: the same id on two
  seats would share state the app keys by session id for the whole machine (git-worktrees.json leases a worktree to one,
  side-session-notes\<id>, claude_desktop_config.json). A carried child's spawnedFrom names the parent id, and its startChain the
  chain's first session id, that its own seat holds, when that seat holds it or gets it this run; otherwise copied as is,
  unless this run skipped that session's own copy (its source unreadable, or changed since the scan chose it): then the child
  waits for the next run too, as the skipped one does (when the skipped one comes first in the clone order, which follows
  spawnedFrom only: a chain root that comes later is not waited on, #59).
  A clone source with no link, or whose link names a parent id no seat holds, first takes the link another record of the
  session in this repo carries whose parent some seat holds; a source with no link takes any link when none resolves, and
  one whose own link is dead keeps it. startChain comes from the same record; when that record has none, the source's own
  startChain is kept only if the seat being written holds its first session (a grandparent, held or written this run).
  A family member deleted on one seat comes back on the next run while its family is kept and another seat has an app
  record of it, as a kept session always has.

  TITLES
  ------
  Records get real titles, tried in order:
    a) if another account's bucket already has a well-titled record for the session
       (e.g. the app's own native record with its AI title), that record is CLONED;
    b) transcript customTitle/aiTitle (written by /rename or the app);
    c) the user's first typed prompt for that session from ~/.claude/history.jsonl;
    d) a summary record in the transcript;
    e) the first user instruction in the transcript (first 200 lines);
    f) 'Session <datestamp>' as last resort.
  Existing records still titled 'Session <datestamp>' are retitled in place when a
  better title can be derived.

  USAGE
    pwsh -File sync-app-history.ps1                 # sync the workspace in ~/.claude/history-sync-workspace.txt
    pwsh -File sync-app-history.ps1 -DryRun         # report what WOULD change (incl., with the app closed, how many sessions it would archive); it still writes the classify cache, the run lock file and the timing line
    pwsh -File sync-app-history.ps1 -MaxAgeDays 14  # widen/narrow the window (0 = copy all ages, never auto-archive); it is also the archive age:
                                                    # a smaller value archives the sessions older than it on every seat; later runs with the default do not un-archive them (unless its transcript is written again: then it is revived)
    pwsh -File sync-app-history.ps1 -KeepResumable  # also keep interrupted / died-pre-merge runs
    pwsh -File sync-app-history.ps1 -MinAssistant 10
    pwsh -File sync-app-history.ps1 -Cwd 'C:\path\to\project'
    -NoPrune is still accepted and does nothing (records are never removed now)
    pwsh -File sync-app-history.ps1 -Quiet          # for the launcher hook / scheduled task
    pwsh -File sync-app-history.ps1 -NoWait         # do not wait for a running sync's lock (a seat switch that already waited for it)
    pwsh -File sync-app-history.ps1 -AssumeAppRunning   # testing: act as if the app were open (flags not synced)
    pwsh -File sync-app-history.ps1 -AssumeAppClosed    # testing only: skip the app-running check (a sandbox index)
    pwsh -File sync-app-history.ps1 -Foreground     # run at Normal priority, not Idle (the rotator's seat switch, which waits on it)

  TIMING: each run appends one line to ~/.claude-app-seats\.sync-timing.log (elapsed wall/CPU seconds when each stage started, how many record
  reads the slim reader handed to the whole parse -- a few per run is normal: unreadable records, a lone surrogate --, the
  process's peak memory, and how many records came from the record cache and how many were read from disk). Past 2000 lines
  it is cut back to the newest 1000.

  RECORD CACHE: ~/.claude-app-seats\.sync-record-cache.bin keeps each record's slim copy keyed on its size and write time, so
  a run opens only the records that changed (a cold open costs ~18 ms; there are ~15,000). Delete it freely: the next run
  reads every record and writes it again.

  SCHEDULED: Windows task 'Claude app-history sync' runs this every 30 min when enabled (hidden, via
  sync-app-history-hidden.vbs), so the app history stays fresh without a seat switch.
  Manage:  Disable-ScheduledTask / Enable-ScheduledTask -TaskName 'Claude app-history sync'

  SAFETY
  - No record is moved or deleted (pruning was removed 2026-11-16; older runs moved records to
    ~/.claude-app-seats\.pruned-history-backups\). Transcripts are never touched. Rolling back to an older copy
    prunes (moves out) the records of old sessions again, kept ones included, and forgets autoArchived; redeploying
    this version does not bring them back: restore them from .pruned-history-backups.
  - Only sessions whose transcript we can actually read are auto-archived; records with no local
    transcript are left alone.
  - Archive/pin flags (isArchived, isStarred) are copied across seats only while the app is closed;
    changed records are backed up to ~/.claude-app-seats\.flag-sync-backups\<ts>\ (newest 10 kept).
    Sidebar groups are not synced by this script; the sidebar pin LIST (and, with sidebarGroups on, the groups) is synced at the seat switch by sidebar-sync.py (agent-dashboard issue #10).
  - One run at a time (~/.claude-app-seats\.sync-history.lock): an interactive run waits up to 3 min for it;
    -Quiet (the scheduled task) skips at once; so does -NoWait, which keeps every output line (a seat switch that already gave up
    waiting for the lock, 3 min in its session carry, runs the sync with it). The flag step runs only when -Cwd has transcripts.
  - Classification is cached in ~/.claude-app-seats\.sync-classify-cache.json keyed by file
    size+mtime, so repeated runs don't re-read every transcript. Classification and title lookups
    stream JSONL one line at a time; memory depends on the largest line, not the number of turns.
    Without -KeepResumable, classification stops once the first instruction (or 40 lines) and
    -MinAssistant turns are read, so its time does not grow with the length of a conversation.
#>
[CmdletBinding()]
param(
  [string]$Cwd,
  [int]$MinAssistant = 6,
  [int]$MaxAgeDays = 7,       # copy only sessions newer than this; archive older ones (0 = no age limit, no auto-archive). A smaller value archives the sessions older than it; later runs with the default do not un-archive them (unless its transcript is written again: then it is revived)
  [switch]$KeepResumable,     # also keep interrupted / died-pre-merge runs (off by default: recent+substantive only)
  [switch]$DryRun,
  [switch]$NoPrune,           # no-op, kept so old invocations still work (records are never removed)
  [switch]$Quiet,
  [switch]$NoWait,            # do not wait for another run's lock (as -Quiet), but keep all output
  [switch]$AssumeAppRunning,  # for the test: behave as if the desktop app were running
  [switch]$AssumeAppClosed,   # for the test: skip the app-running check (the test's sandbox index); -AssumeAppRunning wins if both are given
  [switch]$Foreground         # a seat switch waits on this run with the app closed: run at Normal, not Idle (at Idle a busy machine stretched 80 CPU-s to 20 min)
)
$ErrorActionPreference = 'Stop'
# Keep configuration and lock setup at Idle too (Normal under -Foreground), even when invoked in the caller's shell.
$selfProc = Get-Process -Id $PID
$prevPriority = $selfProc.PriorityClass
$runLock = $null
try { $selfProc.PriorityClass = $(if ($Foreground) { 'Normal' } else { 'Idle' }) } catch { }
# One line per run in ~/.claude-app-seats\.sync-timing.log: when each stage started (elapsed wall s/CPU s since the run began: a stage
# took the next stage's figure minus its own), the slim reader's fallbacks and the process's peak memory, so a slow
# seat switch can be traced to its stage (judge by CPU: at Idle on a busy machine wall time says little).
$runWatch = [Diagnostics.Stopwatch]::StartNew(); $cpu0 = $selfProc.TotalProcessorTime.TotalSeconds
$stageLog = New-Object System.Collections.Generic.List[string]
$slimFallbacks = 0   # record reads the slim reader handed to the whole parse: in the timing line, so a reader that stops working shows (a few per run is normal)
function Add-Stage([string]$name) { $selfProc.Refresh(); $stageLog.Add([string]::Format([Globalization.CultureInfo]::InvariantCulture, '{0} {1:0}/{2:0}', $name, $runWatch.Elapsed.TotalSeconds, ($selfProc.TotalProcessorTime.TotalSeconds - $cpu0))) }
try {

if (-not $PSBoundParameters.ContainsKey('Cwd')) {
  $workspaceFile = Join-Path $env:USERPROFILE '.claude\history-sync-workspace.txt'
  if (Test-Path -LiteralPath $workspaceFile -PathType Leaf) {
    try {
      $utf8 = [Text.UTF8Encoding]::new($false, $true)
      $Cwd = $utf8.GetString([IO.File]::ReadAllBytes($workspaceFile)).TrimStart([char]0xFEFF).TrimEnd([char[]](13, 10))
    } catch [Text.DecoderFallbackException] {
      throw 'Save ~/.claude/history-sync-workspace.txt as UTF-8.'
    }
  } else {
    throw 'No history sync workspace is configured. Save its absolute path in ~/.claude/history-sync-workspace.txt (README-claude-rotator.md, "Desktop app session history") or pass -Cwd.'
  }
}
# Check syntax without touching the workspace. An offline share can still have local transcripts.
$inputPath = [string]$Cwd
$verbatim = $inputPath.StartsWith('\\?\', [StringComparison]::Ordinal)
$path = if ($verbatim) { $inputPath } else { $inputPath.Replace('/', '\') }
$device = $path -match '^\\\\[?.]\\'
$extendedUnc = $path -match '^\\\\[?.]\\UNC(?:\\|$)'
$unc = $extendedUnc -or (-not $device -and $path.StartsWith('\\', [StringComparison]::Ordinal))
$pathNames = if ($extendedUnc) {
  $path -replace '^\\\\[?.]\\UNC(?:\\|$)', '\\'
} else {
  $path -replace '^\\\\[?.]\\', '' -replace '^[A-Z]:(?=\\)', ''
}
$uncRoot = if ($unc) { [regex]::Match($pathNames, '^\\\\[^\\]*[^\\ ]\\(?!\.{1,2}(?:\\|$))[^\\]+').Value }
$directoryNames = if ($unc) { $pathNames -replace '^\\\\[^\\]+\\', '' } else { $pathNames }
if ([string]::IsNullOrWhiteSpace($Cwd) -or -not [IO.Path]::IsPathFullyQualified($path) -or
    ($unc -and -not $uncRoot) -or
    # \\server\pipe\..., \\server\mailslot\... and \\server\IPC$\... are never a file share
    # (Windows drops trailing dots and spaces).
    ($unc -and $uncRoot -match '^\\\\[^\\]+\\(?:pipe|mailslot|IPC\$)[. ]*$') -or
    # A device path must name a drive or a UNC share (not \\.\pipe\..., a volume GUID or another device).
    ($device -and -not $extendedUnc -and $path -notmatch '^\\\\[?.]\\[A-Z]:\\') -or
    (-not $verbatim -and $directoryNames -match '(^|\\)(?!\.{1,2}(?:\\|$))[^\\]*[. ](?:\\|$)') -or
    ($path.StartsWith('\\?\', [StringComparison]::Ordinal) -and $inputPath.Contains('/')) -or
    ($verbatim -and ($inputPath.Substring(3).Contains('\\') -or $directoryNames -match '(^|\\)\.{1,2}(?:\\|$)')) -or
    (-not $verbatim -and -not $unc -and $directoryNames -match '(^|\\)NUL(?:\\|$)') -or
    -not $pathNames -or $pathNames -match '[\x00-\x1F"<>|:*?]') {
  throw 'Use a valid absolute Windows workspace path with -Cwd or in ~/.claude/history-sync-workspace.txt. Check for quotes, trailing spaces or unsupported characters.'
}
$root = if ($unc) {
  # Keep the original prefix spelling and use the same share boundary as validation.
  $path.Substring(0, $path.Length - $pathNames.Length + $uncRoot.Length)
} else {
  [IO.Path]::GetPathRoot($path)
}
$components = [Collections.Generic.List[string]]::new()
foreach ($component in ($path.Substring($root.Length) -split '\\')) {
  if ([string]::Equals($component, '..', [StringComparison]::Ordinal)) {
    if ($components.Count) { $components.RemoveAt($components.Count - 1) }
  } elseif ($component -and -not [string]::Equals($component, '.', [StringComparison]::Ordinal)) {
    $components.Add($component)
  }
}
$Cwd = [IO.Path]::Combine($root, ($components -join '\'))
# Share roots with a final separator already have a distinct transcript key.
if ($unc -and -not $components.Count -and $path.EndsWith('\', [StringComparison]::Ordinal)) {
  $Cwd = $Cwd.TrimEnd('\') + '\'
}

$ccs = Join-Path $env:APPDATA 'Claude\claude-code-sessions'
if (-not (Test-Path -LiteralPath $ccs)) { throw "App session index not found: $ccs (is the desktop app installed?)" }


$cwdJson = $Cwd -replace '\\', '\\'
# A record belongs to this workspace when its cwd is a string equal to -Cwd ignoring case only. Not -eq: that
# compares by culture, so 'é' and 'e' + combining accent match although they are two NTFS directories.
function Test-IsWorkspace($recCwd) { $recCwd -is [string] -and [string]::Equals($recCwd, $Cwd, [StringComparison]::OrdinalIgnoreCase) }
# One run at a time: two runs share temp-file names and the flag baseline. Held until the script ends.
$lockDir = Join-Path $env:USERPROFILE '.claude-app-seats'
$null = New-Item -ItemType Directory -Path $lockDir -Force
# Interactive runs (a seat switch, claude-sync-history) wait up to 3 min for a run already in progress, so the
# user isn't told to reopen the app while it is still writing; -Quiet (the scheduled task) skips at once, and so does -NoWait
# (output kept), which a seat switch that already gave up waiting for the lock (3 min, in its session carry) runs this with.
$lockUntil = [DateTime]::UtcNow.AddMinutes($(if ($Quiet -or $NoWait) { 0 } else { 3 })); $lockSaid = $false
while (-not $runLock) {
  try { $runLock = [IO.File]::Open((Join-Path $lockDir '.sync-history.lock'), 'OpenOrCreate', 'ReadWrite', 'None') }
  catch [IO.IOException] {
    if (($_.Exception.HResult -band 0xFFFF) -notin 32, 33) { throw }   # only a sharing violation means another run holds it
    if ([DateTime]::UtcNow -ge $lockUntil) { Write-Warning 'another history sync is still running; this one is skipped. That run may still be writing session records: opening the app before it finishes can undo an archive or pin change (an auto-archive undone that way is then read as your un-archive and kept).'; return }
    if (-not $lockSaid) { 'another history sync is running; waiting for it (up to 3 min)...'; $lockSaid = $true }
    Start-Sleep -Seconds 2
  }
}
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'   # after the lock; local time, so the repeated hour at a DST fall-back can reuse a name
# transcripts are listed after the lock, so a run that waited sees what was written meanwhile
# The CLI's project-folder name: every character other than A-Z, a-z, 0-9 becomes '-' (case-sensitive match, as
# the CLI's regex is); a name over 200 characters is cut to 200 plus '-' and a hash, so look that one up by prefix.
$enc = $Cwd -creplace '[^A-Za-z0-9]', '-'
$projRoot = Join-Path $env:USERPROFILE '.claude\projects'
$projDir = Join-Path $projRoot $enc
if ($enc.Length -gt 200) {
  # The hash can't be recomputed here, so a single folder with that prefix is taken as this one; with
  # more than one the run cannot tell them apart and stops. Case-insensitive, as the filesystem is.
  $cand = @(Get-ChildItem -LiteralPath $projRoot -Directory -ErrorAction SilentlyContinue | Where-Object { $_.Name.StartsWith($enc.Substring(0, 200) + '-', [StringComparison]::OrdinalIgnoreCase) })
  if ($cand.Count -eq 1) { $projDir = $cand[0].FullName }
  elseif ($cand.Count -gt 1) { if (-not $Quiet) { "no transcripts for $($Cwd): $($cand.Count) project folders share its 200-character prefix; can't tell which is this one" }; return }
}
$byName = [ordered]@{}   # basename -> its transcript: one per session id, so every lookup keyed by id sees one file
if (Test-Path -LiteralPath $projDir) { foreach ($f in @(Get-ChildItem -LiteralPath $projDir -File -Filter '*.jsonl')) { $byName[$f.BaseName] = $f } }
# Side sessions started in an app worktree of -Cwd keep their transcripts in sibling folders named after <-Cwd>\.claude\worktrees\<name>.
# shortcut: the CLI cuts a folder name at 200 characters and adds a hash, so a worktree folder whose name is cut before the
# "--claude-worktrees-" prefix (a -Cwd over about 177 encoded characters) can't be matched here; its sessions are not carried.
# A session resumed in both the repo and a worktree has a transcript in each folder: the repo copy is the one read, as
# before worktrees were listed (classify, age, pass 1.5 all see what they always saw). A worktree copy is read only for a
# session with no repo copy (the newest such copy), and only that makes it a worktree session (never fabricated, new id).
$wtCli = New-Object 'System.Collections.Generic.HashSet[string]'   # basenames of the worktree-only transcripts
$wtFiles = [Collections.Hashtable]::new([StringComparer]::OrdinalIgnoreCase)   # exact project folder -> its transcripts (for pass 1.5, not clone selection)
# encoded from the joined path, so a drive or share root (whose -Cwd keeps its trailing separator) gets no extra '-'
$wtRoot = $Cwd.TrimEnd('\') + '\.claude\worktrees\'
$wtPrefix = $wtRoot -creplace '[^A-Za-z0-9]', '-'
if ($enc.Length -le 200) {
  foreach ($wd in @(Get-ChildItem -LiteralPath $projRoot -Directory -ErrorAction SilentlyContinue | Where-Object { $_.Name.StartsWith($wtPrefix, [StringComparison]::OrdinalIgnoreCase) })) {
    try { $wfs = @(Get-ChildItem -LiteralPath $wd.FullName -File -Filter '*.jsonl') }
    catch { Write-Warning "could not list $($wd.FullName) ($($_.Exception.Message)); its sessions are left alone this run"; continue }
    $folderFiles = [Collections.Hashtable]::new([StringComparer]::OrdinalIgnoreCase)
    $wtFiles[$wd.Name] = $folderFiles
    foreach ($wf in $wfs) {
      $folderFiles[$wf.BaseName] = $wf
      if ($byName.Contains($wf.BaseName) -and -not $wtCli.Contains($wf.BaseName)) { continue }   # the repo copy stands
      if (-not $byName.Contains($wf.BaseName) -or $wf.LastWriteTimeUtc -gt $byName[$wf.BaseName].LastWriteTimeUtc) { $byName[$wf.BaseName] = $wf }
      [void]$wtCli.Add($wf.BaseName)
    }
  }
}
$transcripts = @($byName.Values)
if ($transcripts.Count -eq 0) { if (-not $Quiet) { "no transcripts for $Cwd ($projDir)" }; return }
# a run killed between writing a .sync-tmp and moving it into place leaves it in the app's index; the suffix is
# only ours and the lock means no other run is mid-write, so any found now is a leftover
if (-not $DryRun -and (Test-Path -LiteralPath $ccs)) {
  Get-ChildItem -LiteralPath $ccs -Recurse -File -Filter '*.sync-tmp' -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue
  Get-ChildItem -LiteralPath $ccs -Recurse -File -Filter '*.mirror-tmp' -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue   # app-seat-mirror.py's, same story
}
$cachePath  = Join-Path $env:USERPROFILE '.claude-app-seats\.sync-classify-cache.json'
$DateTitleRx = '^Session \d{4}-\d{2}-\d{2}'

# First instruction that matches ANY of these = an automated dispatch.
$AutoSignature = '(?i)^\s*/?(merge-pr|address-pr|orch-pass)\b' +
  '|^\s*you are the pr shepherd\b' +
  '|^\s*reply with exactly' + '|^\s*pong\b' +
  '|^\s*review this change for security' +
  '|^\s*scan\b.*\bhardcoded\b' +
  '|^\s*audit\b.*\bmigration' +
  '|^\s*review\b.*\bedge function' +
  '|^\s*/(compact|clear|resume|status|cost|help|context|export|init|review|security-review|code-review)\b'
$MergePrSignature = '(?i)^\s*/?(merge-pr|address-pr)\b'

# A null result means keep looking; a real instruction can trim down to the empty string.
function Get-Instruction([string]$line) {
  $lt = $line.Trim(); if (-not $lt) { return }
  try { $o = $lt | ConvertFrom-Json } catch { return }
  if ($o.type -eq 'user' -and $o.message.content) {
    $c = $o.message.content; $t = ''
    if ($c -is [string]) { $t = $c } elseif ($c[0].text) { $t = ($c | Where-Object { $_.type -eq 'text' } | Select-Object -First 1).text }
    if (-not $t) { return }
    if ($t[0] -eq '<') {
      # A slash-command session records the command as a wrapper (<command-name>/merge-pr
      # ... <command-args>554) followed by the expanded skill text as a SECOND user message.
      # Surface the command itself; skip other wrappers (caveats, reminders).
      if ($t -match '<command-name>\s*(/?[^<\r\n]+?)\s*</command-name>') {
        $cmd = $Matches[1]; if ($cmd[0] -ne '/') { $cmd = "/$cmd" }
        $cargs = if ($t -match '<command-args>([^<]*)</command-args>') { ' ' + $Matches[1].Trim() } else { '' }
        return ($cmd + $cargs).Trim()
      }
      return
    }
    return ($t -replace '\s+', ' ').Trim()
  }
}

# Did the transcript end with a COMPLETED assistant turn? $false = died mid-work
# (unanswered user msg / tool_result, dangling tool_use, max_tokens cutoff, Esc interrupt).
function Test-EndsClean([Collections.Generic.List[string]]$lines, [bool]$previous) {
  for ($i = $lines.Count - 1; $i -ge 0; $i--) {
    $l = $lines[$i]
    if ($l -match '"isMeta":\s*true') { continue }
    $o = $null
    try { $o = $l | ConvertFrom-Json } catch { continue }
    if ($o.type -eq 'user') {
      $c = $o.message.content
      $t = if ($c -is [string]) { $c } elseif ($c -and $c[0].text) { [string]$c[0].text } else { '' }
      if ($t -and $t[0] -eq '<') { continue }   # command wrappers / caveats, not a real message
      return $false
    }
    if ($o.type -eq 'assistant') {
      $sr = $o.message.stop_reason
      if ($sr -eq 'end_turn' -or $sr -eq 'stop_sequence') { return $true }
      if ($sr) { return $false }                # tool_use / max_tokens: mid-work
      $c = $o.message.content
      if ($c -isnot [string]) { foreach ($b in $c) { if ($b.type -eq 'tool_use') { return $false } } }
      return $true
    }
  }
  return $previous   # no real message in this batch: keep the result from the preceding batch
}

# Keep the CLI/app free to read, write, rename or delete the file while it is open.
function Open-Transcript([string]$path) {
  [IO.StreamReader]::new([IO.FileStream]::new($path, 'Open', 'Read', [IO.FileShare]'ReadWrite, Delete'))
}

# ---- classification cache (size+mtime keyed) --------------------------------
$cache = @{}
if (Test-Path -LiteralPath $cachePath) {
  try {
    foreach ($p in (Get-Content -LiteralPath $cachePath -Raw | ConvertFrom-Json).PSObject.Properties) { $cache[$p.Name] = $p.Value }
  } catch {}
}
$script:cacheDirty = $false

function Get-Class($file) {
  # 'v3' (orch-pass / PR-shepherd signature, 2026-11-02) and 'v2' bust entries classified before the 2026-07-07 command-wrapper/interrupted fixes.
  $id = '{0}|{1}' -f $file.Length, $file.LastWriteTimeUtc.Ticks
  $hit = $cache[$file.BaseName]
  if ($hit -and $hit.k -eq "v3|$id") { return $hit }
  # 'start': only the start of the file was read (below). It answers a default run, never -KeepResumable or a higher -MinAssistant.
  if ($hit -and $hit.k -eq "start|$id" -and -not $KeepResumable -and $hit.asst -ge $MinAssistant) { return $hit }
  $prefix = 'v3'
  $fi = $null; $n = 0; $asst = 0; $merged = $false; $clean = $true
  # Scan small batches backwards for the last actual turn. Parsing every message as JSON would be
  # slow; keeping only the last line would lose the answer behind malformed rows, wrappers or metadata.
  $tail = [Collections.Generic.List[string]]::new(); $chars = 0
  $sr = Open-Transcript $file.FullName
  try {
    while ($null -ne ($line = $sr.ReadLine())) {
      $n++
      if ($n -le 40 -and $null -eq $fi) { $fi = Get-Instruction $line }
      $asst += [regex]::Count($line, '"type":"assistant"')
      # Nothing further down changes a default run's answer (merged and clean serve -KeepResumable only). A seat switch waits on
      # this with the app closed: reading the changed ones to the end took 6 and 11 minutes (2026-12-29, 12-28).
      if (-not $KeepResumable -and $asst -ge $MinAssistant -and ($null -ne $fi -or $n -ge 40)) { $prefix = 'start'; break }
      if (-not $merged -and $line -match '(?i)merged pull request|"merged"\s*:\s*true') { $merged = $true }
      if ($line -match '"type":\s*"(user|assistant)"') {
        $tail.Add($line); $chars += $line.Length
        if ($chars -ge 256KB) {
          $clean = Test-EndsClean $tail $clean
          $tail.Clear(); $chars = 0
        }
      }
    }
  } finally { $sr.Dispose() }
  $entry = [pscustomobject]@{
    k      = "$prefix|$id"
    asst   = $asst
    sig    = [bool]($fi -match $AutoSignature)
    mpr    = [bool]($fi -match $MergePrSignature)
    merged = if ($prefix -eq 'v3') { $merged }   # $null: not read
    clean  = if ($prefix -eq 'v3') { Test-EndsClean $tail $clean }
  }
  $script:cache[$file.BaseName] = $entry
  $script:cacheDirty = $true
  return $entry
}

# ---- title sources -----------------------------------------------------------
# The user's first typed prompt per session (from the CLI's global prompt history).
$histTitle = @{}
$hp = Join-Path $env:USERPROFILE '.claude\history.jsonl'
if (Test-Path -LiteralPath $hp) {
  foreach ($line in Get-Content -LiteralPath $hp) {
    if (-not $line) { continue }
    try { $o = $line | ConvertFrom-Json } catch { continue }
    $sid = [string]$o.sessionId
    if ($sid -and $o.display -and -not $histTitle.ContainsKey($sid)) { $histTitle[$sid] = [string]$o.display }
  }
}

function Get-BestTitle([string]$path, [string]$cliId) {
  $title = $null; $summary = $null; $fi = $null; $n = 0
  $hasHistory = $histTitle.ContainsKey($cliId)
  $sr = Open-Transcript $path
  try {
    while ($null -ne ($line = $sr.ReadLine())) {
      $n++
      # The last explicit title wins, even when it follows an earlier rename on the same line.
      if ($line.Contains('"customTitle"') -or $line.Contains('"aiTitle"')) {
        foreach ($m in [regex]::Matches($line, '"(?:customTitle|aiTitle)"\s*:\s*"((?:[^"\\]|\\.)*)"')) {
          $title = $m.Groups[1].Value
        }
      }
      if ($hasHistory) { continue }
      if ($null -eq $summary -and $line -cmatch '\{"type":"summary","summary":"((?:[^"\\]|\\.)*)"') { $summary = $Matches[1] }
      if ($n -le 200 -and $null -eq $fi) { $fi = Get-Instruction $line }
    }
  } finally { $sr.Dispose() }
  if ($null -ne $title) { try { return (ConvertFrom-Json ('"' + $title + '"')) } catch {} }
  if ($hasHistory) { return $histTitle[$cliId] }
  if ($null -ne $summary) { try { return (ConvertFrom-Json ('"' + $summary + '"')) } catch {} }
  if ($null -eq $fi) { return '' }
  return $fi
}

$tFile = @{}; foreach ($m in $transcripts) { $tFile[$m.BaseName] = $m }
$titleCache = @{}
function Get-TitleFor([string]$cliId) {
  if ($titleCache.ContainsKey($cliId)) { return $titleCache[$cliId] }
  $t = ''
  $tf = $tFile[$cliId]
  if ($tf) {
    try { $t = Get-BestTitle $tf.FullName $cliId } catch { $t = '' }
  }
  if ($t) { $t = ($t -replace '\s+', ' ').Trim(); if ($t.Length -gt 60) { $t = $t.Substring(0, 60) } }
  $titleCache[$cliId] = $t
  return $t
}
function Get-ModelFor($file) {
  foreach ($line in Get-Content -LiteralPath $file.FullName -TotalCount 60) {
    if ($line -match '"model"\s*:\s*"(claude-[^"]+)"') { return $Matches[1] }
  }
  return 'claude-opus-4-8'
}

function Write-Record([string]$subDir, $file) {
  $created = ([DateTimeOffset]$file.CreationTime).ToUnixTimeMilliseconds()
  $act     = ([DateTimeOffset]$file.LastWriteTime).ToUnixTimeMilliseconds()
  $title = Get-TitleFor $file.BaseName
  if (-not $title) { $title = 'Session ' + $file.LastWriteTime.ToString('yyyy-MM-dd HH:mm') }
  $model = Get-ModelFor $file
  $sid = "local_$([guid]::NewGuid().ToString())"
  $tj = $title | ConvertTo-Json -Compress
  # carry the flags pass 1.4 resolved for this session (default: not archived, not starred)
  $fw = $flagWant[$file.BaseName]
  $arch = if ($fw -and $fw.isArchived) { 'true' } else { 'false' }
  $starPart = if ($fw -and $fw.isStarred) { ',"isStarred":true' } else { '' }
  # Test-Fabricated recognises exactly this shape ($FabKeys): keep the two in step
  $json = '{"sessionId":"' + $sid + '","cliSessionId":"' + $file.BaseName + '","cwd":"' + $cwdJson + '","originCwd":"' + $cwdJson + '","lastFocusedAt":' + $act + ',"createdAt":' + $created + ',"lastActivityAt":' + $act + ',"model":"' + $model + '","effort":"xhigh","isArchived":' + $arch + $starPart + ',"title":' + $tj + ',"titleSource":"auto","permissionMode":"default","remoteMcpServersConfig":[],"chromePermissionMode":"skip_all_permission_checks","completedTurns":1,"bridgeSessionIds":[],"alwaysAllowedReasons":[],"sessionPermissionUpdates":[],"classifierSummaryEnabled":true,"spawnSeed":{}}'
  try { $null = $json | ConvertFrom-Json } catch { return $false }
  $path = Join-Path $subDir "$sid.json"
  Write-RecordFile $path $json
  $script:madeRecs.Add(@{ cli = $file.BaseName; path = $path; isArchived = [bool]($fw -and $fw.isArchived); isStarred = [bool]($fw -and $fw.isStarred) })
  return $true
}
# Write-Record's own shape, exactly: its literal values, all of its keys and no other (isStarred and autoArchiveExempt aside), empty lists. The app rewrites a record once
# a turn runs there (turn count, last reply), so one still in this shape was written by an earlier run (for a terminal
# session, or as a fallback copy of an app session whose record could not be cloned): on its own it does not make that
# session the app's. A record with any field Write-Record never writes (turn
# state such as postTurnSummary, a parent link) or a permission granted in the app is the app's. A pin is app evidence too, but
# it is read in pass 2, not from this function: this script spreads pins onto fabricated records. Only a pin this run resolved
# ($pinResolved) counts there: with flags not synced this run (the app open, or the flag state file in use or unreadable) a
# record's pin may be a stale one this script spread, so a session whose only evidence is a pin waits for the next synced run.
$FabKeys = [System.Collections.Generic.HashSet[string]]::new([string[]]@('sessionId', 'cliSessionId', 'cwd', 'originCwd', 'lastFocusedAt',
  'createdAt', 'lastActivityAt', 'model', 'effort', 'isArchived', 'title', 'titleSource', 'permissionMode', 'remoteMcpServersConfig',
  'chromePermissionMode', 'completedTurns', 'bridgeSessionIds', 'alwaysAllowedReasons', 'sessionPermissionUpdates', 'classifierSummaryEnabled',
  'spawnSeed'))   # Write-Record's keys, kept in step with its $json; isStarred (written only when pinned) and autoArchiveExempt (the app's un-archive marker) are allowed besides
function Test-EmptyList($v) { $v -is [array] -and $v.Count -eq 0 }   # Write-Record writes [] (never null)
function Test-Fabricated($j) {
  # each fixed string must BE a string (an array or a boolean would otherwise be converted and could match), then equal the literal
  if (-not ($j.permissionMode -is [string] -and 'default' -ceq $j.permissionMode -and ($j.completedTurns -is [long] -or $j.completedTurns -is [int]) -and $j.completedTurns -eq 1 -and
    -not $j.lastAssistantUuid -and $j.effort -is [string] -and 'xhigh' -ceq $j.effort -and $j.titleSource -is [string] -and 'auto' -ceq $j.titleSource -and
    $j.chromePermissionMode -is [string] -and 'skip_all_permission_checks' -ceq $j.chromePermissionMode -and
    $j.cwd -is [string] -and $j.cwd -ceq $j.originCwd -and   # Write-Record writes one path to both; an app worktree record differs
    $j.classifierSummaryEnabled -is [bool] -and $j.classifierSummaryEnabled -and
    $j.spawnSeed -is [System.Management.Automation.PSCustomObject] -and @($j.spawnSeed.PSObject.Properties).Count -eq 0 -and -not $j.spawnedFrom.sessionId -and   # Write-Record never links a parent
    (Test-EmptyList $j.alwaysAllowedReasons) -and (Test-EmptyList $j.sessionPermissionUpdates) -and (Test-EmptyList $j.bridgeSessionIds) -and
    (Test-EmptyList $j.remoteMcpServersConfig))) { return $false }
  $n = 0   # exactly Write-Record's keys: all of them, no other (isStarred and autoArchiveExempt aside: archive/pin metadata, which
           # the app adds on an un-archive without a turn, and isArchived is not compared either)
  foreach ($p in $j.PSObject.Properties.Name) { if ($FabKeys.Contains($p)) { $n++ } elseif ($p -cne 'isStarred' -and $p -cne 'autoArchiveExempt') { return $false } }
  return $n -eq $FabKeys.Count
}

Add-Stage 'classify'
# ---- classify every transcript once ------------------------------------------
$nowUtc = [DateTime]::UtcNow   # age checks compare UTC, so a DST change can't skew them
$allT = New-Object System.Collections.Generic.HashSet[string]
$keep = New-Object System.Collections.Generic.HashSet[string]
$nInterrupted = 0; $nUnfinishedMpr = 0; $nStale = 0
foreach ($m in $transcripts) {
  # A transcript that can't be read (deleted since it was listed, access denied) is left out entirely: its
  # session is neither copied nor auto-archived this run, and is retried next run.
  try { $c = Get-Class $m }
  catch { Write-Warning "could not read transcript $($m.FullName) ($($_.Exception.Message)); its session is left alone this run"; continue }
  [void]$allT.Add($m.BaseName)
  $settled = ($nowUtc - $m.LastWriteTimeUtc).TotalMinutes -gt 10   # ignore still-running sessions
  # RECENCY: copy only sessions whose last activity is within the window. Older ones are archived
  # instead (pass 1.4, AUTO-ARCHIVE in the header). $MaxAgeDays <= 0 disables the age limit.
  $recent  = ($MaxAgeDays -le 0) -or (($nowUtc - $m.LastWriteTimeUtc).TotalDays -le $MaxAgeDays)
  $substantive   = (-not $c.sig) -and ($c.asst -ge $MinAssistant)
  # Interrupted excludes automated dispatches: a dispatched agent's transcript simply ENDS
  # at its last tool_result (the harness stops it there), so an unclean tail on an automated
  # session usually means "finished normally", not "needs resuming" — 132 completed
  # security-review agents synced as interrupted before this exclusion (2026-07-07).
  # Automated merge-pr runs are covered by the merge-marker rule below instead.
  $interrupted   = $KeepResumable -and $settled -and (-not $c.sig) -and (-not $c.clean) -and ($c.asst -ge 2)
  # DIED-pre-merge, not merely unmerged: many merge-pr runs finish by design without
  # merging (standalone PRs are parked for the owner), ending with a clean assistant
  # summary. "No merge marker" alone kept 165 of them; requiring an unclean tail keeps
  # only runs that actually crashed mid-review and still have no merge.
  $unfinishedMpr = $KeepResumable -and $settled -and $c.mpr -and (-not $c.merged) -and (-not $c.clean) -and ($c.asst -ge 2)
  $qualifies = $substantive -or $interrupted -or $unfinishedMpr
  if ($recent -and $qualifies) {
    [void]$keep.Add($m.BaseName)
    if (-not $substantive) { if ($interrupted) { $nInterrupted++ } else { $nUnfinishedMpr++ } }
  } elseif ($qualifies) {
    $nStale++   # would have been kept, but older than $MaxAgeDays
  }
}
if ($cacheDirty) {
  try { ($cache | ConvertTo-Json -Depth 5 -Compress) | Set-Content -LiteralPath $cachePath -Encoding UTF8 } catch {}
}
if (-not $Quiet) {
  $ageNote = if ($MaxAgeDays -le 0) { 'no age limit' } else { "$nStale over ${MaxAgeDays}d" }
  $resNote = if ($KeepResumable) { "$nInterrupted interrupted + $nUnfinishedMpr unfinished merge-pr" } else { 'resumability off' }
  "classified $($transcripts.Count) transcripts for ${Cwd}: $($keep.Count) eligible for every seat ($resNote; copied only where some seat has an app record of them), $($allT.Count - $keep.Count) not ($ageNote; MinAssistant=$MinAssistant)"
}

# Is the desktop app running? Checked BEFORE any record is read, so a record the app writes as it quits
# can't be read stale and written back by pass 1.4. Always checked; only the test passes -AssumeAppClosed.
function Test-AppUp {
  if ($AssumeAppRunning) { return $true }
  if ($AssumeAppClosed) { return $false }   # only ever passed by the test, for its sandbox; otherwise always check
  # Fail closed: every process named claude counts as the app UNLESS its path is a known Claude Code CLI location.
  # So a new install layout, or a path that can't be read (e.g. an elevated CLI), skips the flag step rather than
  # writing under a running app.
  # Also counted: any process, whatever its name, running from the app's install folders.
  $script:appBlockers = @(Get-Process -ErrorAction SilentlyContinue | ForEach-Object {
    $pp = $null; try { $pp = $_.Path } catch { }
    $isClaude = $_.ProcessName -eq 'claude'
    $isCli = $pp -and ($pp -like '*\.local\bin\claude.exe' -or $pp -like '*\Claude\claude-code\*\claude.exe')
    # the app's own executables, not the helpers under resources\ (chrome-native-host runs whenever Chrome is open)
    $inApp = $pp -and ($pp -like '*\AnthropicClaude\app-*\*.exe' -or $pp -like '*\WindowsApps\Claude_*\app\*.exe') -and $pp -notlike '*\resources\*'
    if ($inApp -or ($isClaude -and -not $isCli)) {
      "pid $($_.Id) $(if ($pp) { $pp } else { '(path unreadable)' })"
    }
  })
  return $script:appBlockers.Count -gt 0
}
$appUp = Test-AppUp

# Session records are ~150 KB, ~99% of it two fields this script never reads (remoteMcpServersConfig, promptAppendSnapshot);
# holding every record parsed whole took 13 GB and kept a seat switch at 19 min. The helper reads and parses the file itself
# (handing it the text from PowerShell costs as much as parsing it) and nulls those two fields' values when longer than 256
# characters of JSON, keeping every key (Test-Fabricated counts the keys and reads remoteMcpServersConfig = []). A record is written back
# only from the whole file, re-read at the write (Read-FullRecord), never from this copy.
# The type's name carries a hash of its source: a .NET type can't be unloaded, so a shell that ran an older copy of this script
# (the rotator runs it in-process) would otherwise keep that copy's reader after an update.
Add-Stage 'reader'
$slimCs = @'
using System; using System.IO; using System.Text; using System.Text.Json; using System.Text.Encodings.Web; using System.Collections.Generic;
public static class SYNC_SLIM_TYPE {
  // a value nulled here is never seen by ConvertFrom-Json, so refuse (throw -> whole parse) what it is known to reject: an
  // empty key, two keys of one object equal ignoring case, a key PowerShell reserves (psobject, psbase, psadapted,
  // psextended, pstypenames, any case), an integer literal of more than 380 digits. Exact duplicate keys (which pwsh 7.7
  // accepts, last wins) and any number over 300 characters are refused too: the safe direction, only slower
  static readonly HashSet<string> Reserved = new HashSet<string>(StringComparer.OrdinalIgnoreCase) { "psobject", "psbase", "psadapted", "psextended", "pstypenames" };
  static void Check(JsonElement e) {
    if (e.ValueKind == JsonValueKind.Object) {
      var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
      foreach (var p in e.EnumerateObject()) {
        if (p.Name.Length == 0 || Reserved.Contains(p.Name) || !seen.Add(p.Name)) throw new InvalidDataException("a key the whole parse rejects");
        Check(p.Value);
      }
    } else if (e.ValueKind == JsonValueKind.Array) { foreach (var x in e.EnumerateArray()) Check(x); }
    else if (e.ValueKind == JsonValueKind.Number && e.GetRawText().Length > 300) throw new InvalidDataException("a number the whole parse may reject");
  }
  // an empty list or object stays as it is, however much whitespace it holds (Test-Fabricated reads remoteMcpServersConfig = [])
  static bool Empty(JsonElement e) {
    if (e.ValueKind == JsonValueKind.Array) return e.GetArrayLength() == 0;
    if (e.ValueKind == JsonValueKind.Object) { foreach (var p in e.EnumerateObject()) return false; return true; }
    return false;
  }
  // The slim copy of each record by path, kept between runs in a cache file and keyed on the file's size and last-write time:
  // opening a record cold costs ~18 ms (14,800 records: ~4.5 min a run, even at Normal priority), a stat almost nothing, so a
  // run opens only the records that changed. The stat is taken BEFORE the read, so a write landing mid-read leaves a key the
  // next run no longer matches. The file is tagged with this type's name, which carries a hash of this source: a changed
  // reader never answers from an older reader's copies.
  static Dictionary<string, KeyValuePair<string, string>> cache = new Dictionary<string, KeyValuePair<string, string>>(StringComparer.OrdinalIgnoreCase);
  static Dictionary<string, KeyValuePair<string, string>> used = new Dictionary<string, KeyValuePair<string, string>>(StringComparer.OrdinalIgnoreCase);
  public static int Hits, Misses;
  static bool stored;
  // true when a save would change the file: an entry was added or replaced, or one the run never read (a deleted record) drops out
  public static bool Changed { get { return stored || used.Count != cache.Count; } }
  public static void LoadCache(string file) {
    cache.Clear(); used.Clear(); Hits = 0; Misses = 0; stored = false;
    try {
      using (var r = new BinaryReader(File.OpenRead(file), Encoding.UTF8)) {
        if (r.ReadString() != typeof(SYNC_SLIM_TYPE).Name) return;
        int n = r.ReadInt32();
        for (int i = 0; i < n; i++) { string p = r.ReadString(), k = r.ReadString(), v = r.ReadString(); cache[p] = new KeyValuePair<string, string>(k, v); }
      }
    } catch { cache.Clear(); }   // missing, damaged or another reader's: every record is read from disk, as without a cache
  }
  // only the records this run read, so a deleted record's entry goes with it; written whole to a temp file, then moved over
  public static void SaveCache(string file) {
    string tmp = file + ".tmp";
    using (var w = new BinaryWriter(File.Create(tmp), Encoding.UTF8)) {
      w.Write(typeof(SYNC_SLIM_TYPE).Name); w.Write(used.Count);
      foreach (var e in used) { w.Write(e.Key); w.Write(e.Value.Key); w.Write(e.Value.Value); }
    }
    File.Move(tmp, file, true);
  }
  public static string Read(string path) {
    var fi = new FileInfo(path);
    string key = fi.Length + "|" + fi.LastWriteTimeUtc.Ticks;
    KeyValuePair<string, string> e;
    if (cache.TryGetValue(path, out e) && e.Key == key) { Hits++; used[path] = e; return e.Value; }
    Misses++;
    string slim = ReadFile(path);   // a record it refuses (throws) is never cached: read, and refused, every run
    // not kept when written in the last 2 s: two same-size writes in one clock tick share a key (NTFS: 177 of 2,000 back-to-back
    // rewrites kept their ticks), so a copy read between them could outlive the second; such a record is read again next run
    if ((DateTime.UtcNow - fi.LastWriteTimeUtc).TotalSeconds < 2) { cache.Remove(path); return slim; }
    used[path] = cache[path] = new KeyValuePair<string, string>(key, slim); stored = true;
    return slim;
  }
  static string ReadFile(string path) {
    byte[] b;
    using (var fs = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite))
    using (var ms = new MemoryStream()) { fs.CopyTo(ms); b = ms.ToArray(); }
    int start = (b.Length >= 3 && b[0] == 0xEF && b[1] == 0xBB && b[2] == 0xBF) ? 3 : 0;
    using (var doc = JsonDocument.Parse(new ReadOnlyMemory<byte>(b, start, b.Length - start), new JsonDocumentOptions { MaxDepth = 1024 })) {
      if (doc.RootElement.ValueKind != JsonValueKind.Object) throw new InvalidDataException("not a JSON object");
      var o = new MemoryStream();
      using (var w = new Utf8JsonWriter(o, new JsonWriterOptions { Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping, MaxDepth = 1024 })) {
        w.WriteStartObject();
        foreach (var p in doc.RootElement.EnumerateObject()) {
          if ((p.NameEquals("remoteMcpServersConfig") || p.NameEquals("promptAppendSnapshot")) && p.Value.GetRawText().Length > 256 && !Empty(p.Value)) { Check(p.Value); w.WritePropertyName(p.Name); w.WriteNullValue(); }
          else p.WriteTo(w);
        }
        w.WriteEndObject();
      }
      return Encoding.UTF8.GetString(o.GetBuffer(), 0, (int)o.Length);
    }
  }
}
'@
$slimName = 'SyncSlimRecord_' + [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData([Text.Encoding]::UTF8.GetBytes($slimCs))).Substring(0, 12)
# a test's reference run defines SyncSlimRecordWholeParseOnly (its Read always throws): every record then takes the whole parse
$slimType = if ('SyncSlimRecordWholeParseOnly' -as [type]) { [type]'SyncSlimRecordWholeParseOnly' } else { $slimName -as [type] }
if (-not $slimType) {
  try { Add-Type -TypeDefinition $slimCs.Replace('SYNC_SLIM_TYPE', $slimName); $slimType = $slimName -as [type] }
  catch { Write-Warning "the slim record reader could not be compiled ($($_.Exception.Message)); every record is read whole (slower, more memory)" }
}
$slimCachePath = Join-Path $env:USERPROFILE '.claude-app-seats\.sync-record-cache.bin'
$slimCached = $false
if ($slimType -and $slimType.GetMethod('LoadCache')) { try { $slimType::LoadCache($slimCachePath); $slimCached = $true } catch { } }
# -> the record as the whole-file parse below gives it, those two fields nulled when large. A record the helper or the slim parse
# can't handle (bad JSON, not an object, a lone surrogate, a big value holding something the whole parse rejects: see Check) goes
# through that whole-file parse, so it reads, or fails, as before.
function Read-Record([string]$path) {
  $slim = $null; try { $slim = $slimType::Read($path) | ConvertFrom-Json -DateKind String } catch { }   # no $slimType: throws, whole parse
  if ($slim -is [System.Management.Automation.PSCustomObject]) { return $slim }
  $script:slimFallbacks++
  Get-Content -LiteralPath $path -Raw | ConvertFrom-Json -NoEnumerate -DateKind String
}
# the whole record, for a write, re-read now: called after Test-ChangedSinceRead, but the app can still write the file in between,
# so anything that is no longer a JSON object (emptied, truncated, "null") throws and the caller skips the write (retried next run)
function Read-FullRecord($r) {
  $o = Get-Content -LiteralPath $r.file.FullName -Raw | ConvertFrom-Json -NoEnumerate -DateKind String
  if ($o -isnot [System.Management.Automation.PSCustomObject]) { throw "$($r.file.FullName) is no longer a JSON object" }
  $o
}

Add-Stage 'pass1'
# ---- pass 1: scan all account buckets once ------------------------------------
$accts = @(Get-ChildItem -LiteralPath $ccs -Directory)
$subCounts = @{}   # acct -> (sub -> this-cwd record count)
$guidVotes = @{}   # sub  -> total count across accounts (workspace guid vote)
$recIndex  = @{}   # cliSessionId -> @{ path = the record file (pass 1, or the tip record pass 1.5 chose); good = has a real title (non-blank, not a date); rank = 2 real title, 1 blank, 0 date; sf = carries spawnedFrom.sessionId; fab = in Write-Record's shape (Test-Fabricated) }
$linkOf    = @{}   # cliSessionId -> list of @{ to = parent id; sf; sc } from every record of this repo that carries spawnedFrom (grafted onto a source that has no link, or whose link names a parent id no seat holds)
# A record of this repo: made in -Cwd itself, or in one of its app worktrees (their cwd differs, originCwd stays the repo).
# A clone source: a session whose transcript is in the repo folder clones only from cwd = -Cwd records, as before; a
# worktree-only session (transcript only in a worktree folder) clones only from a worktree-cwd record (a repo-cwd copy would
# look for its transcript in the repo folder). The workspace vote and auto-archive still count only cwd = -Cwd records
# (Test-IsWorkspace). Pass 1.5 uses the record's own project folder when catching up a worktree.
function Test-OfRepo($j) { (Test-IsWorkspace $j.cwd) -or (Test-IsWorkspace $j.originCwd) }
function Test-CloneSrc($j) { if ($wtCli.Contains([string]$j.cliSessionId)) { $j.cwd -is [string] -and -not (Test-IsWorkspace $j.cwd) -and (Test-IsWorkspace $j.originCwd) } else { Test-IsWorkspace $j.cwd } }
$hasRec = New-Object 'System.Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)   # cliSessionIds with a record of this repo on some seat that is not in Write-Record's shape (Test-Fabricated false), plus the parents any real record names, of this repo or another (added in the FAMILIES section; read only by the pass-2 copy gate); letter case aside, like $recIndex
$bucketRecs = @{}  # "acct|sub" -> list of @{ file; j; fab }
$unreadableRecs = 0   # records skipped below because they could not be read or parsed
$unreadableBySeat = @{}   # account -> actual unreadable files found in its index, never a path inferred from a session id
$cwdSpelling = @{}    # sub and "acct|sub" -> the app's own spelling of this workspace (the match below ignores case)
foreach ($acct in $accts) {
  $subCounts[$acct.Name] = @{}
  foreach ($sub in @(Get-ChildItem -LiteralPath $acct.FullName -Directory)) {
    $cnt = 0
    $list = New-Object System.Collections.Generic.List[object]
    foreach ($f in Get-ChildItem -LiteralPath $sub.FullName -File -Filter '*.json') {
      $j = $null
      try { $j = Read-Record $f.FullName } catch { $j = $null }
      if ($j -isnot [System.Management.Automation.PSCustomObject]) {
        $unreadableRecs++
        if (-not $unreadableBySeat.ContainsKey($acct.Name)) { $unreadableBySeat[$acct.Name] = [Collections.Generic.List[IO.FileInfo]]::new() }
        $unreadableBySeat[$acct.Name].Add($f)
        continue
      }
      $isFab = [bool](Test-Fabricated $j)   # once per record; reused below and by the parent loop (FAMILIES)
      $list.Add(@{ file = $f; j = $j; fab = $isFab })
      if ($j.cliSessionId -and (Test-OfRepo $j)) {
        if (-not $isFab) { [void]$hasRec.Add([string]$j.cliSessionId) }
        if ($j.spawnedFrom.sessionId) {   # a link does not depend on the record's cwd: any record of this repo may lend it
          $lkc = [string]$j.cliSessionId
          if (-not $linkOf.ContainsKey($lkc)) { $linkOf[$lkc] = New-Object System.Collections.Generic.List[object] }
          $linkOf[$lkc].Add(@{ to = [string]$j.spawnedFrom.sessionId; sf = ($j.spawnedFrom | ConvertTo-Json -Compress -Depth 20); sc = $(if ($j.startChain) { $j.startChain | ConvertTo-Json -Compress -Depth 20 } else { $null }) })
        }
      }
      if (Test-IsWorkspace $j.cwd) {
        $cnt++
        if (-not $cwdSpelling.ContainsKey($sub.Name)) { $cwdSpelling[$sub.Name] = $j.cwd }
        if (-not $cwdSpelling.ContainsKey("$($acct.Name)|$($sub.Name)")) { $cwdSpelling["$($acct.Name)|$($sub.Name)"] = $j.cwd }
      }
      if (Test-CloneSrc $j) {
        $cli = [string]$j.cliSessionId
        if ($cli) {
          $good = [bool](([string]$j.title).Trim() -and -not ([string]$j.title -match $DateTitleRx))   # a blank title is not a real one
          $rank = if ($good) { 2 } elseif (-not ([string]$j.title -match $DateTitleRx)) { 1 } else { 0 }   # blank: a last resort, above a date title
          $sf = [bool]$j.spawnedFrom.sessionId   # prefer a record that carries its family link (a fabricated one never does)
          $fab = $isFab                          # at equal rank, prefer the app's own record over one an earlier run fabricated (issue #53)
          $cur = $recIndex[$cli]
          if (-not $cur -or $rank -gt $cur.rank -or ($rank -eq $cur.rank -and (($sf -and -not $cur.sf) -or ($cur.fab -and -not $fab)))) { $recIndex[$cli] = @{ path = $f.FullName; good = $good; rank = $rank; sf = $sf; fab = $fab } }
        }
      }
    }
    $bucketRecs["$($acct.Name)|$($sub.Name)"] = $list
    $subCounts[$acct.Name][$sub.Name] = $cnt
    if ($cnt -gt 0) { $guidVotes[$sub.Name] = [int]$guidVotes[$sub.Name] + $cnt }
  }
}
$wsGuid = ($guidVotes.GetEnumerator() | Sort-Object -Property Value -Descending | Select-Object -First 1).Key
# New records carry the app's spelling of the workspace, not the setting's (which may differ in case): the
# destination folder's own spelling when it has one (pass 2), else this shared one.
if ($wsGuid) { $cwdJson = $cwdSpelling[$wsGuid] -replace '\\', '\\' }
$sharedCwdJson = $cwdJson
# Without an app record for this exact workspace there is no workspace ID to file new records under,
# so pass 2 adds no record on any seat (flag sync below still runs). Say so, rather than reporting a plain zero.
if (-not $wsGuid -and -not $Quiet) {
  if ($unreadableRecs) {
    # A locked or half-written record may be the one that matches, so don't blame the path alone.
    "no readable app record on any seat has workspace $($Cwd) ($unreadableRecs record(s) could not be read): retry after the desktop app closes; if it still says this, save one session for it in the desktop app, or check the path matches the app's spelling"
  } else {
    "no app record on any seat has workspace $($Cwd): save one session for it in the desktop app, or check the path matches the app's spelling"
  }
}

Add-Stage 'pass1.4'
# ---- pass 1.4: archive and pin flags follow you across seats -------------------
# isArchived and isStarred (the record's pin flag) live in each seat's own record, with no time of change.
# So we remember every record's flags from the last run (.flag-state.json): a record whose flag
# differs from that is the one you changed, and its value goes to every seat's record of the
# session (true wins if two seats changed opposite ways). A record not seen last run counts as changed
# only if it is on. A session with a record that can't be written or read keeps its last baseline
# (below; with a state file that predates its record->session map, an unreadable record holds every session and nothing is saved). First run, or a session no record was
# seen for before: set on any seat -> set on all. Records are matched across seats by
# cliSessionId, whatever their cwd. Each folder's archived-sessions.idx is kept in step with its records
# (after pass 2). The sidebar pin LIST is NOT synced here: the app keeps it in three stores (IndexedDB, Local Storage and the shared
# claude_desktop_config.json), and claude-app-rotator.ps1 syncs it at the seat switch through sidebar-sync.py (agent-dashboard issue #10).
# Sidebar groups are not synced by this script (sidebar-sync.py does it at the seat switch, when sidebarGroups is on).
# Old sessions are archived here too (AUTO-ARCHIVE in the header), so they get the same writes and baseline.
# Runs only while the app is closed: the live app holds its records in memory and rewrites them,
# so a flag we set under it would be lost and then read back as the user's own change ($appUp, above pass 1).
$flagStatePath = Join-Path $env:USERPROFILE '.claude-app-seats\.flag-state.json'
$flagBackupRoot = Join-Path $env:USERPROFILE '.claude-app-seats\.flag-sync-backups'
$flagSkip = $false      # pass 1.4 did not run: leave records AND the state file alone
$flagPrevAll = $null    # $null = first run (no state file yet)
if (-not $appUp) { $appUp = Test-AppUp }   # again, just before the first write (pass 1 took a while)
if ($appUp) {
  $flagSkip = $true
  if (-not $Quiet) {
    $why = if ($AssumeAppRunning) { '-AssumeAppRunning' } else { "$(@($script:appBlockers)[0])$(if (@($script:appBlockers).Count -gt 1) { " and $(@($script:appBlockers).Count - 1) more" })" }
    "archive/pin flags not synced: the desktop app (or a claude process not at a known CLI path) is running ($why; they sync$(if ($MaxAgeDays -gt 0) { ', and old sessions are auto-archived,' }) at the next seat switch)"
  }
}
# Pass 2 also needs the exact record identities when the desktop app is open. Read only
# if flags will sync or a skipped record could use the map; never write flags with the app open.
if ((-not $appUp -or $unreadableRecs) -and (Test-Path -LiteralPath $flagStatePath)) {
  # A present-but-unreadable state file is NOT a first run: a first run unions every flag, which
  # would resurrect everything the user un-archived/unpinned since. Skip and say so.
  try {
    $flagPrevAll = Get-Content -LiteralPath $flagStatePath -Raw | ConvertFrom-Json -AsHashtable
    if ($flagPrevAll -isnot [hashtable]) { throw 'not a JSON object' }
    foreach ($fk in 'isArchived', 'isStarred') { if ($flagPrevAll[$fk] -isnot [hashtable]) { throw "'$fk' is not an object" } }
    foreach ($fk in 'cli', 'autoArchived') { if ($flagPrevAll.ContainsKey($fk) -and $flagPrevAll[$fk] -isnot [hashtable]) { throw "'$fk' is not an object" } }
  } catch {
    $flagPrevAll = $null
    if (-not $appUp) {
      $flagSkip = $true
      if ($_.Exception -is [IO.IOException] -and ($_.Exception.HResult -band 0xFFFF) -in 32, 33) {
        Write-Warning "flag state file $flagStatePath is in use ($($_.Exception.Message)); archive/pin flags not synced this run. This clears on its own; do not delete it."
      } else {
        Write-Warning "flag state file $flagStatePath is unreadable ($($_.Exception.Message)); archive/pin flags not synced this run. If it is corrupt, delete it to start again (the next run then counts a flag set on any seat as set on all, and, with the app closed, archives every old unpinned session of this workspace with a local transcript and no autoArchiveExempt record once more, un-archived ones included, because deleting it also forgets which sessions were archived for age)"
      }
    }
  }
}
$flagNextAll = @{}
$flagWant = @{}         # cliSessionId -> @{ isArchived; isStarred }: the resolved values, for records pass 2 creates
$pinResolved = @{}      # cliSessionId -> resolved isStarred, kept even for held sessions (pass 2's pinned-copy rule)
$flagByCli = @{}
# If a session's record can't be written, that SESSION keeps last run's baseline (as if this run never
# happened for it), and its new clones are left out. The next run then compares it with that baseline: the
# records we did write read as changed (where they differ) and the failed one as unchanged, so its stale
# value can't outvote the change. Saving the new values instead would let it vote as "known" and undo it.
# A record known last run that can't be read holds back its session the same way (see below).
$flagFail = $false
$flagFailCli = New-Object 'System.Collections.Generic.HashSet[string]'
# Sessions the age rule has handled (cliSessionId -> value), from .flag-state.json. A session is not archived for
# age while it stays in here. The four value kinds are listed in the header (AUTO-ARCHIVE): a plain ISO date, "kept <iso>",
# "seen <iso>" and "revive <iso>". A state file from before this map simply has none yet.
$autoArch = New-Object System.Collections.Hashtable ([StringComparer]::OrdinalIgnoreCase)
if ($flagPrevAll -and -not $flagSkip -and $flagPrevAll['autoArchived'] -is [hashtable]) { foreach ($k in $flagPrevAll['autoArchived'].Keys) { $autoArch[$k] = $flagPrevAll['autoArchived'][$k] } }
# Returns the date of a plain-date entry (UTC), $null for kept / seen / revive entries.
function Get-AutoArchDate($v) {
  if ($v -is [datetime]) { return $v.ToUniversalTime() }
  if ([string]$v -match '^(kept|seen|revive) ') { return $null }
  $d = [datetime]::MinValue
  if ([datetime]::TryParse([string]$v, [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::AssumeUniversal -bor [Globalization.DateTimeStyles]::AdjustToUniversal, [ref]$d)) { return $d }
  return $null
}
$autoDone = 0; $autoFlipped = 0; $autoRevived = 0; $autoKept = 0   # $autoKept: due, but the user had it un-archived: remembered, not archived
# Pass 1 reads every record once (two large fields nulled: Read-Record); pass 1.4, pass 1.5 and the pass 2 retitle each
# write a record back from the whole file, re-read at the write (Read-FullRecord), with their changes applied to it. Each
# checks first that the file is unchanged since pass 1 read it, so none writes over a newer copy (the app writing as it
# starts or quits). A record found changed, or one pass 1.5 could not write, is skipped by the later steps. A failed flag
# write (pass 1.4) is rolled back in memory, so the in-memory copy the later steps decide from matches the value on disk.
$changedOnDisk = New-Object 'System.Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)
# Write a record through a temp file and an atomic replace, so a killed run can't leave it truncated.
function Write-RecordFile([string]$path, [string]$text, $original = $null, [scriptblock]$mayReplace = $null) {
  $tmp = "$path.sync-tmp"
  try {
    Set-Content -LiteralPath $tmp -Value $text -Encoding UTF8 -NoNewline -ErrorAction Stop
    # A scanner can briefly hold the destination. Retry existing records only, rechecking
    # the original before each replacement so an app edit during the wait wins.
    for ($attempt = 0; ; $attempt++) {
      if ($original -and (Test-ChangedSinceRead $original)) { throw 'it changed since it was read' }
      if ($mayReplace -and -not (& $mayReplace)) { throw 'worktree source or transcript changed, or the app opened before the write' }
      try { [IO.File]::Move($tmp, $path, $true); break }
      catch {
        $cause = $_.Exception.GetBaseException()
        if (-not $original -or $attempt -ge 3 -or ($cause.HResult -band 0xffff) -notin 5, 32, 33) { throw }
        Start-Sleep -Milliseconds 150
      }
    }
  }
  catch { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue; throw }
}
function Test-ChangedSinceRead($rec) {
  if ($changedOnDisk.Contains($rec.file.FullName)) { return $true }
  $d = Get-Item -LiteralPath $rec.file.FullName -ErrorAction SilentlyContinue
  if ($d -and $d.LastWriteTimeUtc -eq $rec.file.LastWriteTimeUtc -and $d.Length -eq $rec.file.Length) { return $false }
  [void]$changedOnDisk.Add($rec.file.FullName); return $true
}
$flagHeld = New-Object 'System.Collections.Generic.HashSet[string]'   # "flag|cli|key" of unreadable known records
$flagWarned = New-Object 'System.Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)   # warn once per record
$flagPrevCli = New-Object System.Collections.Hashtable ([StringComparer]::OrdinalIgnoreCase)   # key -> cliSessionId, last run
if ($flagPrevAll -and $flagPrevAll['cli']) {
  foreach ($k in $flagPrevAll['cli'].Keys) {
    $oldCli = $flagPrevAll['cli'][$k]
    if ($oldCli -is [string] -and $oldCli) { $flagPrevCli[$k] = $oldCli }
  }
}
$flagPrevCi = @{}
$seenKeys = New-Object 'System.Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)
if (-not $flagSkip) {
  foreach ($kv in $bucketRecs.GetEnumerator()) {
    foreach ($r in $kv.Value) {
      $r.key = $r.file.FullName.Substring($ccs.Length).TrimStart('\')
      [void]$seenKeys.Add($r.key)        # read, even without a session id: not "unreadable"
      $cli = [string]$r.j.cliSessionId; if (-not $cli) { continue }
      if (-not $flagByCli.ContainsKey($cli)) { $flagByCli[$cli] = New-Object System.Collections.Generic.List[object] }
      $flagByCli[$cli].Add($r)
    }
  }
  foreach ($flag in 'isStarred', 'isArchived') {   # pins first: auto-archive skips a session pinned as resolved this run
    $prev = $null
    if ($flagPrevAll) {   # keys are paths: compare them case-insensitively, like $seenKeys
      $prev = New-Object System.Collections.Hashtable ([StringComparer]::OrdinalIgnoreCase)
      foreach ($k in $flagPrevAll[$flag].Keys) { $prev[$k] = $flagPrevAll[$flag][$k] }
    }
    # A record known last run that was not read this run but still exists (unreadable): its session keeps
    # last run's baseline, like a failed write. The state file says which session each record belongs to;
    # a state file from before that map can't say, so then NO state is saved this run.
    if ($prev) { foreach ($k in @($prev.Keys)) {
      if (-not $seenKeys.Contains($k) -and (Test-Path -LiteralPath (Join-Path $ccs $k))) {
        $hc = $flagPrevCli[$k]
        if ($hc) {
          [void]$flagFailCli.Add("$flag|$hc"); [void]$flagHeld.Add("$flag|$hc|$k")
          if ($flagWarned.Add($k)) { Write-Warning "could not read $(Join-Path $ccs $k); a change to that session still reaches its other records, but its saved state is held back until this one can be read, so changing it back meanwhile may not stick. If it is corrupt, restore or delete it; if it was only in use, this clears on its own" }
        } else {
          if (-not $flagFail) { Write-Warning "could not read $(Join-Path $ccs $k); the flag state $(if ($DryRun) { 'would not be' } else { 'is not' }) saved this run. If it is corrupt, restore or delete it; if it was only in use, this clears on its own" }
          $flagFail = $true
        }
      }
    } }
    $flagPrevCi[$flag] = $prev           # for the save below
    $next = @{}; $flipped = 0
    foreach ($cli in @($flagByCli.Keys)) {
      $rs = $flagByCli[$cli]
      $known = @(); $changed = @()
      foreach ($r in $rs) {
        $r.v = [bool]$r.j.$flag
        if ($prev -and $prev.ContainsKey($r.key)) { $known += $r; if ([bool]$prev[$r.key] -ne $r.v) { $changed += $r } }
        # A record not seen last run (the app made it since, e.g. on a newly used seat) that is ON counts as
        # a change: it was archived/pinned there after the last sync. One that is OFF does not -- a record the
        # app creates starts off, so counting it would un-archive/unpin the session everywhere.
        elseif ($prev -and $r.v) { $changed += $r }
      }
      $want = if ($changed.Count) { [bool]($changed | Where-Object { $_.v }) }
              elseif ($known.Count) { [bool]($known | Where-Object { $_.v }) }
              else { [bool]($rs | Where-Object { $_.v }) }
      if (-not $flagWant.ContainsKey($cli)) { $flagWant[$cli] = @{ isArchived = $false; isStarred = $false } }
      # AUTO-ARCHIVE (the four entry kinds are in the header): a -Cwd session whose transcript is here and older than
      # $MaxAgeDays, not pinned, not held this run, and with no entry. Setting $want lets the writes and the baseline below do
      # the rest; what is remembered is decided after the writes (below). Decided BEFORE $want is overridden:
      # $autoKeep   an un-archive seen this run (a changed record, and the answer is off), at any age and in any run, when the entry
      #             is absent or a date: remembered ("kept"), never archived for age. A record the app marked autoArchiveExempt
      #             (inferred, issue #16) is handled through $autoUserOff when the session comes due (also "kept").
      # $autoDue    old enough: archive it, or just remember it ("seen") if it was already archived on some seat.
      # $autoRevive a plain-date entry whose transcript was written since and is recent, no change this run, every KNOWN record
      #             archived (a new un-archived copy pass 2 made meanwhile is not a change, so it does not block it): un-archive it everywhere.
      # $autoRevFin a "revive" entry left by a held revive: resolved by $want once the session is not held (see the save below).
      $autoDue = $false; $autoKeep = $false; $autoRevive = $false; $autoRevFin = $false; $sessFlips = 0
      $userOffChange = $flag -eq 'isArchived' -and $changed.Count -and -not $want   # as resolved above, before any override
      $autoUserOff = $flag -eq 'isArchived' -and ($userOffChange -or [bool]($rs | Where-Object { $_.j.autoArchiveExempt -eq $true }))
      # in scope: a session of -Cwd whose transcript is here, with auto-archive on and no flag state in doubt
      # (a worktree-only transcript does not bring a session into scope: on main it had no transcript here)
      $inScope = $flag -eq 'isArchived' -and $MaxAgeDays -gt 0 -and -not $flagFail -and $allT.Contains($cli) -and -not $wtCli.Contains($cli) -and @($rs | Where-Object { Test-IsWorkspace $_.j.cwd }).Count
      # An un-archive seen this run is remembered at ANY age, and in ANY run (also with -MaxAgeDays 0, another -Cwd, or no
      # transcript here: the baseline is saved for it either way, so a later run could not see it as a change), or the
      # session would be archived once it grows old. (A plain-date entry the user un-archived becomes a kept entry.)
      if ($userOffChange -and -not $flagFail -and -not $flagFailCli.Contains("isArchived|$cli") -and (-not $autoArch.ContainsKey($cli) -or (Get-AutoArchDate $autoArch[$cli]))) { $autoKeep = $true }
      if ($inScope -and -not $autoArch.ContainsKey($cli) -and
          -not $flagWant[$cli]['isStarred'] -and -not $flagFailCli.Contains("isStarred|$cli") -and -not $flagFailCli.Contains("isArchived|$cli")) {
        # re-read the write time: the session may have been resumed since the transcripts were listed
        $tw = $null; try { $tw = (Get-Item -LiteralPath $tFile[$cli].FullName).LastWriteTimeUtc } catch { }
        if ($tw -and ([DateTime]::UtcNow - $tw).TotalDays -gt $MaxAgeDays) { $autoDue = $true; if (-not $autoUserOff) { $autoOff = -not $want; $want = $true } }
      }
      # REVIVE: a session this sync archived for age (a plain date in autoArch) that was written again since and is recent
      # again, with no change this run and every record known from the last run still archived (a new un-archived copy does not
      # block it), is un-archived on every seat; once every record is
      # written the entry is forgotten, so it is archived again when it goes stale. If a write fails the entry becomes
      # "revive <iso>" (below), so the next run does not read the sync's own writes as the user's un-archive.
      if ($inScope -and $autoArch.ContainsKey($cli) -and -not $changed.Count -and -not $flagFailCli.Contains("isArchived|$cli") -and $known.Count -and -not @($known | Where-Object { -not $_.v }).Count) {
        $archD = Get-AutoArchDate $autoArch[$cli]
        if ($archD) {
          $tw = $null; try { $tw = (Get-Item -LiteralPath $tFile[$cli].FullName).LastWriteTimeUtc } catch { }
          if ($tw -and $tw -gt $archD -and ([DateTime]::UtcNow - $tw).TotalDays -le $MaxAgeDays) { $autoRevive = $true; $want = $false }
        }
      }
      if ($flag -eq 'isArchived' -and -not $flagFail -and $autoArch.ContainsKey($cli) -and ([string]$autoArch[$cli]) -like 'revive *') { $autoRevFin = $true }   # in ANY run: $want is whatever the records say
      $flagWant[$cli][$flag] = $want
      foreach ($r in $rs) {
        if ($r.v -eq $want) { $next[$r.key] = $want; continue }
        if ($DryRun) { $flipped++; $next[$r.key] = $want; continue }
        # One unwritable record (locked, read-only, ...) must not abort the whole run ($ErrorActionPreference
        # is Stop). Warn, and keep this session's last baseline, so the next run tries again from it.
        $oldProp = $null
        try {
          # pass 1 read this a while ago; if the file changed since, don't write our older copy over it
          if (Test-ChangedSinceRead $r) { throw 'it changed since it was read' }
          $dest = Join-Path (Join-Path $flagBackupRoot $stamp) $r.key
          if (-not (Test-Path -LiteralPath $dest)) {
            New-Item -ItemType Directory -Path (Split-Path $dest) -Force | Out-Null
            Copy-Item -LiteralPath $r.file.FullName -Destination $dest -Force
          }
          $oldProp = @{ had = ($null -ne $r.j.PSObject.Properties[$flag]); v = $r.j.$flag }
          $r.j | Add-Member -NotePropertyName $flag -NotePropertyValue $want -Force
          $full = Read-FullRecord $r
          $full | Add-Member -NotePropertyName $flag -NotePropertyValue $want -Force
          # temp file + replace: a run killed mid-write must not leave a truncated (unreadable) record
          Write-RecordFile $r.file.FullName ($full | ConvertTo-Json -Compress -Depth 100) $r
          $r.file = Get-Item -LiteralPath $r.file.FullName   # our own write: the next flag compares with this, not with pass 1
          $flipped++; $sessFlips++; $next[$r.key] = $want
        } catch {
          Remove-Item -LiteralPath "$($r.file.FullName).sync-tmp" -Force -ErrorAction SilentlyContinue   # don't leave it in the app's index
          # undo the in-memory change too: the later steps decide from this copy (writes re-read the file), so it must
          # keep matching the value on disk, which matches the held baseline
          if ($oldProp) { if ($oldProp.had) { $r.j | Add-Member -NotePropertyName $flag -NotePropertyValue $oldProp.v -Force } else { $r.j.PSObject.Properties.Remove($flag) } }
          Write-Warning "could not set $flag on $($r.file.FullName): $($_.Exception.Message) (the session's other records still get the change; its saved state is held back and this record is retried next run)"
          [void]$flagFailCli.Add("$flag|$cli")
        }
      }
      # not held back this run (no failed write, no record known from the last run that can't be read): resolve fully. A
      # held session stores only what the branch below says (a date or a revive entry), or nothing, and is retried next run
      if (-not $flagFailCli.Contains("isArchived|$cli")) {
        if ($autoDue) { if ($autoUserOff) { $autoArch[$cli] = "kept $($nowUtc.ToString('o'))"; if (-not $want) { $autoKept++ } } else { $autoArch[$cli] = if ($autoOff) { $nowUtc.ToString('o') } else { "seen $($nowUtc.ToString('o'))" }; $autoDone++; if ($autoOff) { $autoFlipped++ } } }
        elseif ($autoKeep) { $autoArch[$cli] = "kept $($nowUtc.ToString('o'))" }
        elseif ($autoRevive) { $autoArch.Remove($cli); $autoRevived++ }
        elseif ($autoRevFin) { if ($want) { $autoArch[$cli] = "seen $($nowUtc.ToString('o'))" } else { $autoArch.Remove($cli); $autoRevived++ } }   # still archived: someone archived it again
      }
      # Held (a write failed) after at least one record was written: the next run reads the sync's own writes as a change, so
      # say what they were. A revive becomes "revive <iso>"; an age archive stores its plain date (the failed record is then
      # written through the normal change path). Nothing written: the baseline is held, nothing to say, store nothing.
      elseif ($flag -eq 'isArchived' -and $sessFlips -gt 0) {
        if ($autoRevive) { $autoArch[$cli] = "revive $($nowUtc.ToString('o'))" }
        elseif ($autoDue -and -not $autoUserOff -and $autoOff) { $autoArch[$cli] = $nowUtc.ToString('o'); $autoDone++; $autoFlipped++ }
      }
    }
    $flagNextAll[$flag] = $next
    if (-not $Quiet -and $flipped -gt 0) { "$(if ($DryRun) { 'WOULD set' } else { 'set' }) $flag on $flipped record(s) to match the other seats$(if ($flag -eq 'isArchived') { ' or for the age rule' })$(if (-not $prev) { ' (first run: set on any seat -> set on all)' })" }
  }
  # A session held back this run (a record failed), or every session when no state is saved, gets no resolved
  # flags for the records pass 2 creates: those are written neutral (off), which the next run doesn't count as
  # a change, and the next good run then sets them like any other record.
  foreach ($kv in $flagWant.GetEnumerator()) { $pinResolved[$kv.Key] = [bool]$kv.Value['isStarred'] }
  if ($flagFail) { $flagWant.Clear() } else { foreach ($fc in $flagFailCli) { [void]$flagWant.Remove(($fc -split '\|', 2)[1]) } }
  if (-not $Quiet -and ($autoDone -gt 0 -or $autoKept -gt 0 -or ($DryRun -and $MaxAgeDays -gt 0))) { "$(if ($DryRun) { 'WOULD auto-archive' } else { 'auto-archived' }) $autoFlipped session(s) last used over ${MaxAgeDays}d ago (+$($autoDone - $autoFlipped) already archived on a seat, $(if ($DryRun) { 'would be remembered' } else { 'now remembered' })$(if ($autoKept) { "; +$autoKept left un-archived as the user chose" })$(if ($autoRevived) { "; +$autoRevived $(if ($DryRun) { 'would be un-archived' } else { 'un-archived' }) because their transcript was written again" }))" }
  elseif (-not $Quiet -and $autoRevived -gt 0) { "$(if ($DryRun) { 'WOULD un-archive' } else { 'un-archived' }) $autoRevived session(s) archived for age, because their transcript was written again" }
  # keep only the newest 10 backup folders (names are yyyyMMdd-HHmmss, so name order = age order)
  if (-not $DryRun -and (Test-Path -LiteralPath $flagBackupRoot)) {
    foreach ($old in @(Get-ChildItem -LiteralPath $flagBackupRoot -Directory | Where-Object { $_.Name -match '^\d{8}-\d{6}$' } | Sort-Object Name -Descending | Select-Object -Skip 10)) {
      try { Remove-Item -LiteralPath $old.FullName -Recurse -Force } catch { Write-Warning "could not remove old flag backup $($old.FullName): $($_.Exception.Message)" }
    }
  }
}
$madeRecs = New-Object System.Collections.Generic.List[object]   # records pass 2 creates, for the saved baseline

try {   # the archive list and flag state below are saved even if pass 1.5 or pass 2 stops the run
Add-Stage 'pass1.5'
# ---- pass 1.5: reconcile stale records of the SAME session across buckets -----
# Each account bucket holds its own record per session, cloned/created ONCE and never refreshed.
# The app resumes a session from record.lastAssistantUuid, so a bucket whose record froze at an
# earlier turn (seat A's FABDEM record stopped at 2026-09-29 while the transcript, and seat G's
# record, ran to 2026-10-05) shows only the old part of the work after a seat switch.
# The transcript is the truth: find the record that points at its tip and copy that session
# state into every record that points at an EARLIER assistant turn. Records pointing at a uuid
# not in the transcript (unknown) or at the tip (current) are left alone.
$StateFields = 'lastAssistantUuid','completedTurns','postTurnSummary','postTurnSummaryFor','writtenBranches','titleTurn','latestUserFrameAt','lastFocusedAt','lastActivityAt'
$reconciled = 0
# An encoded path is lossy (e.g. side-a and side.a collide). For a worktree
# require both record cwds to agree and proof in the transcript: the current
# and stale assistant turns both name that cwd and are on the same chain.
function Read-WorktreeResume([IO.StreamReader]$reader, [string]$cwd) {
  $nodes = @{}
  $ambiguous = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
  $uuidRx = '\A[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\z'
  # Parse one line at a time. Only the four scalar identity fields are needed:
  # never deserialize nested prompts/tool results into PowerShell objects or use
  # a text match to infer identity from a nested or escaped property.
  $keys = [Collections.Generic.HashSet[string]]::new([string[]]('type','uuid','parentUuid','cwd'), [StringComparer]::Ordinal)
  $fields = [Collections.Generic.Dictionary[string,string]]::new([StringComparer]::Ordinal)
  $options = [Text.Json.JsonDocumentOptions]@{ MaxDepth = 1024 }
  $tip = $null
  while ($null -ne ($line = $reader.ReadLine())) {
    $doc = $null
    try {
      $doc = [Text.Json.JsonDocument]::Parse($line, $options)
      if ($doc.RootElement.ValueKind -ne 'Object') { continue }
      $fields.Clear()
      foreach ($p in $doc.RootElement.EnumerateObject()) {
        if (-not $keys.Contains($p.Name)) { continue }
        $v = if ($p.Value.ValueKind -eq 'String') { $p.Value.GetString() }
        if (-not $fields.TryAdd($p.Name, $v)) { return @{tip = $null; ancestors = @{}} }  # duplicate identity field: no proof
      }
    } catch { $tip = $null; continue }
    finally { if ($null -ne $doc) { $doc.Dispose() } }
    $assistant = [string]::Equals($fields['type'], 'assistant', [StringComparison]::Ordinal)
    $id = $fields['uuid']
    if ($id -notmatch $uuidRx) { if ($assistant) { $tip = $null }; continue }
    $here = $assistant -and [string]::Equals($fields['cwd'], $cwd, [StringComparison]::OrdinalIgnoreCase)
    $parent = $fields['parentUuid']
    if ($parent -notmatch $uuidRx) { $parent = $null }
    if ($nodes.ContainsKey($id) -and ($nodes[$id].parent -ne $parent -or $nodes[$id].here -ne $here)) { [void]$ambiguous.Add($id) }
    $nodes[$id] = @{ parent = $parent; here = $here }
    if ($assistant) { $tip = if ($here) { $id } }   # the last assistant must itself belong to this exact cwd
  }
  $ancestors = @{}
  $seen = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
  if ($tip -and -not $ambiguous.Contains($tip)) {
    for ($id = $tip; $id -and $nodes.ContainsKey($id) -and -not $ambiguous.Contains($id) -and $seen.Add($id); $id = $nodes[$id].parent) {
      if ($nodes[$id].here) { $ancestors[$id] = $true }
    }
    if ($id -and $seen.Contains($id)) { $ancestors.Clear() }   # a cycle is not a provable ancestry
  }
  @{ tip = $tip; ancestors = $ancestors }
}
$byTranscript = [Collections.Hashtable]::new([StringComparer]::OrdinalIgnoreCase)
foreach ($kv in $bucketRecs.GetEnumerator()) {
  foreach ($r in $kv.Value) {
    $cli = [string]$r.j.cliSessionId
    if (-not $cli -or -not $r.j.lastAssistantUuid) { continue }
    $treeCwd = $null; $tf = $null
    if (Test-IsWorkspace $r.j.cwd) {
      if (-not $wtCli.Contains($cli)) { $tf = $tFile[$cli] }
    } elseif (-not $appUp -and (Test-IsWorkspace $r.j.originCwd) -and $r.j.cwd -is [string] -and
              $r.j.cwd.StartsWith($wtRoot, [StringComparison]::OrdinalIgnoreCase)) {
      # Never coerce an array-valued record ID into a string, then copy its
      # malformed original value as a verified resume pointer onto another seat.
      if ($r.j.cliSessionId -isnot [string] -or $r.j.lastAssistantUuid -isnot [string]) { continue }
      $leaf = $r.j.cwd.Substring($wtRoot.Length)
      if (-not $leaf -or $leaf -in '.', '..' -or $leaf -match '[\\/:*?"<>|\x00-\x1F]|[. ]$') { continue }
      $encoded = $r.j.cwd -creplace '[^A-Za-z0-9]', '-'
      # Do not guess the hash of a truncated path or use a newer copy from another folder.
      if ($encoded.Length -le 200 -and $wtFiles.ContainsKey($encoded)) {
        $tf = $wtFiles[$encoded][$cli]
        $treeCwd = $r.j.cwd
      }
    }
    if (-not $tf) { continue }
    $key = "$($tf.FullName)|$treeCwd"
    if (-not $byTranscript.ContainsKey($key)) {
      $byTranscript[$key] = @{ cli = $cli; file = $tf; cwd = $treeCwd; records = [Collections.Generic.List[object]]::new() }
    }
    $byTranscript[$key].records.Add($r)
  }
}
foreach ($g in $byTranscript.Values) {
 $cli = $g.cli
 try {   # one session's failure (a locked transcript or record) is warned about and skipped, not the whole run
  $rs = $g.records
  if (@($rs | ForEach-Object { [string]$_.j.lastAssistantUuid } | Select-Object -Unique).Count -lt 2) { continue }
  $tf = $g.file
  if ($g.cwd) { $tf.Refresh() }
  if (-not $tf.Exists -or ($nowUtc - $tf.LastWriteTimeUtc).TotalMinutes -le 10) { continue }   # no transcript / still running
  if ($g.cwd) { $originalTime = $tf.LastWriteTimeUtc; $originalLength = $tf.Length }
  $pos = @{}; $tip = $null; $i = 0
  # opened with ReadWrite sharing, so a CLI still appending to it is neither refused nor blocked
  $tfs = [IO.FileStream]::new($tf.FullName, 'Open', 'Read', 'ReadWrite'); $tsr = [IO.StreamReader]::new($tfs)
  try {   # line by line, so a large transcript is never held whole
    if ($g.cwd) {
      $resume = Read-WorktreeResume $tsr $g.cwd
      $tip = $resume.tip; $pos = $resume.ancestors
    } else {
      while ($null -ne ($line = $tsr.ReadLine())) {
        $i++
        if ($line.Contains(',"type":"assistant","uuid":"') -and $line -match ',"type":"assistant","uuid":"([0-9a-f-]{36})"') { $pos[$Matches[1]] = $i; $tip = $Matches[1] }
      }
    }
  } finally { $tsr.Dispose() }
  if (-not $tip) { continue }
  $srcRec = $rs | Where-Object { [string]$_.j.lastAssistantUuid -eq $tip } | Sort-Object { [double]$_.j.completedTurns } -Descending | Select-Object -First 1
  if (-not $srcRec) { continue }
  if ($g.cwd -and ((Test-ChangedSinceRead $srcRec) -or (Test-AppUp))) { continue }
  # A group may update several seats. Check again at actual replacement,
  # including each sharing-violation retry, not just once per group.
  $mayReplace = if ($g.cwd) { {
    $tf.Refresh()
    $tf.Exists -and $tf.LastWriteTimeUtc -eq $originalTime -and $tf.Length -eq $originalLength -and
      -not (Test-ChangedSinceRead $srcRec) -and -not (Test-AppUp)
  } }
  foreach ($r in $rs) {
    $u = [string]$r.j.lastAssistantUuid
    if ($u -eq $tip -or -not $pos.ContainsKey($u)) { continue }
    if ($g.cwd) {
      $tf.Refresh()
      if (-not $tf.Exists -or $tf.LastWriteTimeUtc -ne $originalTime -or $tf.Length -ne $originalLength) { break }
    }
    $wasKnown = $changedOnDisk.Contains($r.file.FullName)
    if (Test-ChangedSinceRead $r) { if (-not $wasKnown) { Write-Warning "left $($r.file.FullName) alone: it changed since it was read (reconciled next run)" }; continue }
    if (-not $DryRun) {
      try {
        $rel = $r.file.FullName.Substring($ccs.Length).TrimStart('\')
        $dest = Join-Path (Join-Path $env:USERPROFILE ".claude-app-seats\.reconcile-backups\$stamp") $rel
        New-Item -ItemType Directory -Path (Split-Path $dest) -Force | Out-Null
        Copy-Item -LiteralPath $r.file.FullName -Destination $dest -Force
        $upd = Read-FullRecord $r   # a separate copy: a failed write leaves $r.j as on disk
        $set = [ordered]@{}
        foreach ($f in $StateFields) {
          if ($g.cwd -and $f -eq 'writtenBranches') { continue }   # keep the destination seat's worktree metadata
          if ($null -eq $srcRec.j.PSObject.Properties[$f]) { continue }
          $v = $srcRec.j.$f
          if ($f -eq 'lastActivityAt' -or $f -eq 'lastFocusedAt') { $v = [Math]::Max([double]$v, [double]$r.j.$f) }
          $set[$f] = $v
        }
        foreach ($f in $set.Keys) { $upd | Add-Member -NotePropertyName $f -NotePropertyValue $set[$f] -Force }
        Write-RecordFile $r.file.FullName ($upd | ConvertTo-Json -Compress -Depth 100) $r $mayReplace
        foreach ($f in $set.Keys) { $r.j | Add-Member -NotePropertyName $f -NotePropertyValue $set[$f] -Force }
        $r.file = Get-Item -LiteralPath $r.file.FullName   # our own write: the retitle compares with this
      } catch {
        Write-Warning "could not reconcile $($r.file.FullName) ($($_.Exception.Message)); retried next run"
        [void]$changedOnDisk.Add($r.file.FullName)   # no later step in this run writes it
        continue
      }
    }
    $reconciled++
  }
  if ($g.cwd) { continue }   # still choose clone sources exactly as in pass 1; do not promote a worktree to a repo source
  # clones for buckets that lack the session must start from the current state too
  # (from a well-titled record now at the tip: the tip record itself, or one this pass just reconciled)
  # (a real title, non-blank and not a date; a record that carries its spawnedFrom link first)
  # (a blank-titled tip record too, when the current source is no better than blank: a real title first, then a linked record)
  $cloneSrc = @($rs | Where-Object { [string]$_.j.lastAssistantUuid -eq $tip -and -not ([string]$_.j.title -match $DateTitleRx) -and -not $changedOnDisk.Contains($_.file.FullName) } | Sort-Object -Stable { -not ([string]$_.j.title).Trim() }, { -not [bool]$_.j.spawnedFrom.sessionId }) | Select-Object -First 1
  $cRank = if ($cloneSrc -and ([string]$cloneSrc.j.title).Trim()) { 2 } else { 1 }
  # (a linkless tip record is fine: pass 2 grafts the link another record of the session carries)
  if (-not $DryRun -and $cloneSrc -and $recIndex.ContainsKey($cli) -and $recIndex[$cli].rank -ge 1 -and $cRank -ge $recIndex[$cli].rank) {
    # the path, as pass 1 keeps it: pass 2 reads it again and copies it only if it still is what this pass chose it for
    $recIndex[$cli] = @{ path = $cloneSrc.file.FullName; good = ($cRank -eq 2); rank = $cRank; sf = [bool]$cloneSrc.j.spawnedFrom.sessionId; fab = (Test-Fabricated $cloneSrc.j) }
  }
 } catch { Write-Warning "could not reconcile session $cli ($($_.Exception.Message)); retried next run" }
}
if (-not $Quiet -and $reconciled -gt 0) { "$(if ($DryRun) { 'WOULD reconcile' } else { 'reconciled' }) $reconciled stale record(s) to their transcript tip (originals backed up under ~\.claude-app-seats\.reconcile-backups\$stamp)" }

Add-Stage 'pass2'
# ---- pass 2: per account -- seed, retitle, add (no record is ever removed) -----
$made = 0; $cloned = 0; $retitled = 0
$wtSkip = New-Object 'System.Collections.Generic.HashSet[string]'   # worktree sessions due on a seat, recorded somewhere, with no titled worktree record to copy
$cliOnly = New-Object 'System.Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)   # sessions due on a seat with no app record on any seat: terminal-only (never added), or pin-only awaiting a flag-synced run
# A pinned session of -Cwd whose transcript is on this machine is copied to the seats that lack it, like a kept
# one, whatever its age. "Pinned" is the records' isStarred flag as this run resolved it ($pinResolved, set in a
# dry run too and for held sessions), else as read. Only the resolved pin is app evidence in pass 2 (the read one may be
# a stale pin this script spread).
$pinnedCli = New-Object 'System.Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)
foreach ($l in $bucketRecs.Values) { foreach ($r in $l) {
  $pc = [string]$r.j.cliSessionId; if (-not $pc) { continue }
  $pin = if ($pinResolved.ContainsKey($pc)) { $pinResolved[$pc] } else { $r.j.isStarred -eq $true }
  if ($pin) { [void]$pinnedCli.Add($pc) }
} }
# FAMILIES: a session kept (or pinned) comes with the sessions linked to it by spawnedFrom (its side sessions, and what it
# was spawned from), so a seat that gets one gets the lot. Union-find over cliSessionIds; links resolve through any seat's record.
$sidCli = @{}
foreach ($l in $bucketRecs.Values) { foreach ($r in $l) { if ($r.j.sessionId -and $r.j.cliSessionId) { $sidCli[[string]$r.j.sessionId] = [string]$r.j.cliSessionId } } }
# A session the app started a side session from is the app's, even if its own records are all fabricated-shape: the parent a
# record names (spawnedFrom, or its chain's first session; the record may be of another workspace, as families link across
# workspaces) joins $hasRec, so pass 2 may copy it when it is kept. Pass 2 writes a spawnedFrom parent, and a chain root
# a record of this workspace names, before the sessions that link to them (clone order: Get-CloneAncestorCount).
foreach ($l in $bucketRecs.Values) { foreach ($r in $l) {
  if ($(if ($r.ContainsKey('fab')) { $r.fab } else { Test-Fabricated $r.j })) { continue }
  foreach ($ps in @([string]$r.j.spawnedFrom.sessionId, [string]$r.j.startChain.firstSessionId)) { if ($ps -and $sidCli.ContainsKey($ps)) { [void]$hasRec.Add($sidCli[$ps]) } }
} }
$uf = @{}
function Get-FamRoot([string]$x) { while ($uf.ContainsKey($x) -and $uf[$x] -ne $x) { $x = $uf[$x] }; return $x }
foreach ($l in $bucketRecs.Values) { foreach ($r in $l) {
  $fc = [string]$r.j.cliSessionId; $fp = $sidCli[[string]$r.j.spawnedFrom.sessionId]
  if ($fc -and $fp) { $ra = Get-FamRoot $fc; $rb = Get-FamRoot $fp; if ($ra -ne $rb) { $uf[$ra] = $rb } }
} }
$fams = @{}
foreach ($x in @($uf.Keys)) { $rt = Get-FamRoot $x; if (-not $fams.ContainsKey($rt)) { $fams[$rt] = New-Object System.Collections.Generic.List[string] }; $fams[$rt].Add($x); if ($x -ne $rt -and -not $fams[$rt].Contains($rt)) { $fams[$rt].Add($rt) } }
$famAdded = 0
foreach ($fm in $fams.Values) {
  if (-not @($fm | Where-Object { $keep.Contains($_) -or ($pinnedCli.Contains($_) -and $allT.Contains($_)) }).Count) { continue }
  foreach ($x in $fm) { if ($allT.Contains($x) -and $keep.Add($x)) { $famAdded++ } }
}
if (-not $Quiet -and $famAdded -gt 0) { "$famAdded linked (side) session(s) added to those eligible for every seat" }
# Pass 2 writes parents, and chain roots this workspace's records name, before the sessions that link to them, so both links can use the ids on that seat.
$cliParent = @{}
$cliChainRoots = @{}
foreach ($l in $bucketRecs.Values) { foreach ($r in $l) {
  $fc = [string]$r.j.cliSessionId; $fp = $sidCli[[string]$r.j.spawnedFrom.sessionId]
  if ($fc -and $fp -and $fp -ne $fc) {
    if (-not $cliParent.ContainsKey($fc)) { $cliParent[$fc] = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase) }
    [void]$cliParent[$fc].Add($fp)   # the clone's spawnedFrom may come from any of the session's records
  }
  $root = $sidCli[[string]$r.j.startChain.firstSessionId]
  if ($fc -and $root -and $root -ne $fc -and (Test-OfRepo $r.j)) {
    if (-not $cliChainRoots.ContainsKey($fc)) { $cliChainRoots[$fc] = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase) }
    [void]$cliChainRoots[$fc].Add($root)   # the clone may keep its own chain or take one from a different record
  }
} }
function Get-CloneAncestorCount([string]$cli) {
  if (-not ($cliParent.ContainsKey($cli) -or $cliChainRoots.ContainsKey($cli))) { return 0 }
  # Every descendant in a valid chain has more ancestors. Visit each id once to handle cycles in saved links.
  $seen = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
  $pending = [System.Collections.Generic.Stack[string]]::new()
  $pending.Push($cli)
  while ($pending.Count) {
    $id = $pending.Pop()
    if (-not $seen.Add($id)) { continue }
    foreach ($parent in $cliParent[$id]) { $pending.Push($parent) }
    foreach ($root in $cliChainRoots[$id]) { $pending.Push($root) }
  }
  return ($seen.Count - 1)
}
$cloneOrder = @($transcripts | Sort-Object -Stable -Property @{ Expression = { Get-CloneAncestorCount $_.BaseName } })
foreach ($acct in $accts) {
  # primary sub for this workspace = the one holding the most of this cwd's records
  $bestSubName = $null; $bestCount = 0
  foreach ($kv in $subCounts[$acct.Name].GetEnumerator()) {
    if ($kv.Value -gt $bestCount) { $bestCount = $kv.Value; $bestSubName = $kv.Key }
  }
  if (-not $bestSubName) {
    # This account never tracked the workspace: seed it with the shared workspace guid
    # (it used to be silently skipped here, leaving new accounts with an empty history).
    if (-not $wsGuid) { continue }
    $bestSubName = $wsGuid
    $seedDir = Join-Path $acct.FullName $wsGuid
    if (-not (Test-Path -LiteralPath $seedDir)) {
      if ($DryRun) { if (-not $Quiet) { "WOULD seed $($acct.Name)\$wsGuid" } }
      else {
        try { New-Item -ItemType Directory -Path $seedDir -Force | Out-Null }
        catch { Write-Warning "could not create $seedDir ($($_.Exception.Message)); this account is skipped, retried next run"; continue }
      }
    }
  }
  $bestSub = Join-Path $acct.FullName $bestSubName
  $destSpelling = $cwdSpelling["$($acct.Name)|$bestSubName"]
  $cwdJson = if ($destSpelling) { $destSpelling -replace '\\', '\\' } else { $sharedCwdJson }   # read by Write-Record

  # Retitle datestamp-titled records; index what's present.
  # Walks EVERY sub of the account, not just the primary one (records for this cwd can sit in a secondary
  # workspace-guid folder).
  $present = New-Object System.Collections.Generic.HashSet[string] ([StringComparer]::OrdinalIgnoreCase)   # letter case aside, like $hasRec: never a second record for a session a seat holds
  $recs = [System.Collections.Generic.List[object]]::new()
  foreach ($subName in @($subCounts[$acct.Name].Keys)) {
    $l = $bucketRecs["$($acct.Name)|$subName"]
    if ($l) { $recs.AddRange($l) }   # note: array + List throws 'Argument types do not match'
  }
  foreach ($r in $recs) {
    $j = $r.j; $f = $r.file
    $cli = [string]$j.cliSessionId
    if (-not $cli) { continue }
    [void]$present.Add($cli)
    if ($j.priorCliSessionIds -is [array]) {
      foreach ($oldId in $j.priorCliSessionIds) {
        if ($oldId -is [string] -and $oldId) { [void]$present.Add($oldId) }
      }
    }
    if (([string]$j.title -match $DateTitleRx) -and $keep.Contains($cli) -and $allT.Contains($cli) -and -not $changedOnDisk.Contains($f.FullName)) {
      $bt = Get-TitleFor $cli
      # checked right before the write, after the (slow) transcript read
      if ($bt -and -not (Test-ChangedSinceRead $r)) {
        if (-not $DryRun) {
          $old = $j.title; $j.title = $bt
          try { $full = Read-FullRecord $r; $full.title = $bt; Write-RecordFile $f.FullName ($full | ConvertTo-Json -Compress -Depth 100) $r }
          catch { $j.title = $old; Write-Warning "could not retitle $($f.FullName) ($($_.Exception.Message)); retried next run"; continue }
        }
        $retitled++
      }
    }
  }

  # cli -> the session id this seat holds for it (first seen), plus what this pass adds: a carried child's links name these.
  $seatSid = @{}
  # Sessions whose local record could not be read or whose clone was skipped because its source
  # changed: linked copies wait rather than point across seats (a copy's links are not refreshed).
  $deferred = New-Object 'System.Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)
  # a record Write-Record just fabricated: its id (the file name it wrote) and presence, so a child cloned later links to it
  function Add-Made([string]$c) { $mr = $madeRecs[$madeRecs.Count - 1]; $seatSid[$c] = [IO.Path]::GetFileNameWithoutExtension($mr.path); [void]$present.Add($c) }
  foreach ($r in $recs) { $sc = [string]$r.j.cliSessionId; if ($sc -and $r.j.sessionId -and -not $seatSid.ContainsKey($sc)) { $seatSid[$sc] = [string]$r.j.sessionId } }

  # Use only the saved identity for this exact path, not another seat's sessionId
  # or the filename (which is not the CLI id). The unreadable file is left alone.
  foreach ($f in $unreadableBySeat[$acct.Name]) {
    $key = $f.FullName.Substring($ccs.Length).TrimStart('\')
    $oldCli = $flagPrevCli[$key]
    if ($oldCli) {
      [void]$present.Add($oldCli)
      if (-not $seatSid.ContainsKey($oldCli)) {
        [void]$deferred.Add($oldCli)
        # With the app open the flag pass did not report this file. Warn only for this
        # workspace's eligible sessions, not for every unreadable record on the seat.
        if ($appUp -and ($keep.Contains($oldCli) -or ($allT.Contains($oldCli) -and $pinnedCli.Contains($oldCli))) -and $flagWarned.Add($key)) {
          Write-Warning "could not read $($f.FullName); this session's copy is held until the record can be read again"
        }
      }
    }
  }

  # Add kept transcripts missing from this sub: clone the best record from another bucket (a real title first, preserving
  # the app's own AI titles; a blank one as a last resort for repo sessions), else fabricate (never a worktree-only session).
  foreach ($m in $cloneOrder) {
    if (-not ($keep.Contains($m.BaseName) -or ($allT.Contains($m.BaseName) -and $pinnedCli.Contains($m.BaseName))) -or $present.Contains($m.BaseName)) { continue }
    # A session no seat has an app record of ran only in the terminal: it stays out of the app (no clone, no fabricated record)
    # (a session pinned as this run resolved it counts as the app's: only the app starts a pin; with flags not synced it waits)
    if (-not ($hasRec.Contains($m.BaseName) -or ($pinnedCli.Contains($m.BaseName) -and $pinResolved.ContainsKey($m.BaseName)))) { [void]$cliOnly.Add($m.BaseName); continue }
    $src = $recIndex[$m.BaseName]
    # A worktree session with no good record to clone is never fabricated: Write-Record would point it at the repo root.
    if ($wtCli.Contains($m.BaseName) -and -not ($src -and $src.good)) { [void]$wtSkip.Add($m.BaseName); continue }
    # Even a date-titled app record carries resume metadata a fabricated stub would lose.
    if ($src -and ($src.good -or (($src.rank -eq 1 -or -not $src.fab) -and -not $wtCli.Contains($m.BaseName)))) {
      if ($deferred.Count) {   # an ancestor's local record or clone was unreadable; wait, including in a preview
        $x = $m.BaseName; $seenA = @{}; $wait = $false
        while ($cliParent.ContainsKey($x) -and -not $seenA.ContainsKey($x) -and $seenA.Count -lt 50) { $seenA[$x] = $true; $x = $cliParent[$x]; if ($deferred.Contains($x)) { $wait = $true; break } }
        if ($wait) { [void]$deferred.Add($m.BaseName); Write-Warning "$($m.BaseName) waits for its parent's copy on $bestSub; retried next run"; continue }
      }
      if ($DryRun) { $cloned++ }
      else {
        # the source is read before the try below: one that cannot be read or parsed now is skipped (retried next run), never replaced by a fabricated stub
        try { $cj = Get-Content -LiteralPath $src.path -Raw | ConvertFrom-Json -NoEnumerate -DateKind String }   # the record pass 1 or pass 1.5 chose, read now
        catch { Write-Warning "could not read the record to clone for $($m.BaseName) ($($_.Exception.Message)); retried next run"; [void]$deferred.Add($m.BaseName); continue }
        if ($cj -isnot [System.Management.Automation.PSCustomObject]) { Write-Warning "the record to clone for $($m.BaseName) is no longer a JSON object; retried next run"; [void]$deferred.Add($m.BaseName); continue }   # emptied or truncated since pass 1: never a stub
        # read again since pass 1 or 1.5 chose it (the app may have rewritten it): copy it only if it still is what it was chosen for
        $cTitle = [string]$cj.title; $cGood = [bool]($cTitle.Trim() -and -not ($cTitle -match $DateTitleRx))
        $cRank2 = if ($cGood) { 2 } elseif (-not ($cTitle -match $DateTitleRx)) { 1 } else { 0 }
        if (-not (Test-CloneSrc $cj) -or [string]$cj.cliSessionId -ne $m.BaseName -or $cRank2 -lt $src.rank -or ($src.sf -and -not $cj.spawnedFrom.sessionId) -or (-not $src.fab -and (Test-Fabricated $cj))) {
          Write-Warning "the record to clone for $($m.BaseName) changed since it was chosen; retried next run"; [void]$deferred.Add($m.BaseName); continue }
        try {
          # The source was chosen for its title; a linkless one, or one whose link names a parent id no seat holds, takes the
          # family link another record of the session carries (a link whose parent id some seat holds, so the remap below can
          # resolve it; a linkless source takes any link when none resolves; startChain from the same record, or, when it has
          # none, the source's own if this seat holds its root)
          $ownTo = [string]$cj.spawnedFrom.sessionId
          if ((-not $ownTo -or -not $sidCli.ContainsKey($ownTo)) -and $linkOf.ContainsKey($m.BaseName)) {
            $lk = $null; foreach ($lkc2 in $linkOf[$m.BaseName]) { if ($null -eq $lk -and -not $ownTo) { $lk = $lkc2 }; if ($sidCli.ContainsKey($lkc2.to)) { $lk = $lkc2; break } }
            if ($lk) {
              $cj | Add-Member -NotePropertyName spawnedFrom -NotePropertyValue ($lk.sf | ConvertFrom-Json -DateKind String) -Force
              if ($lk.sc) { $cj | Add-Member -NotePropertyName startChain -NotePropertyValue ($lk.sc | ConvertFrom-Json -DateKind String) -Force }
              elseif (-not ($cj.startChain.firstSessionId -and $sidCli.ContainsKey([string]$cj.startChain.firstSessionId) -and $seatSid.ContainsKey($sidCli[[string]$cj.startChain.firstSessionId]))) { $cj.PSObject.Properties.Remove('startChain') }   # keep the source's own chain root only if this seat holds it (ancestors are written first)
            }
          }
          # the links as they will be written (after the graft): one naming a session whose clone was skipped above (a chain root
          # off the parent chain, #59, or a grafted parent) waits for it, rather than keep another seat's id for good
          $lkWait = $false; if ($deferred.Count) { foreach ($ls in @([string]$cj.spawnedFrom.sessionId, [string]$cj.startChain.firstSessionId)) { if ($ls -and $sidCli.ContainsKey($ls) -and $deferred.Contains([string]$sidCli[$ls])) { $lkWait = $true } } }
          if ($lkWait) { [void]$deferred.Add($m.BaseName); Write-Warning "$($m.BaseName) waits for a linked session's copy on $bestSub; retried next run"; continue }
          $cj.sessionId = "local_$([guid]::NewGuid().ToString())"   # always a new id (see the header: ids the app shares per machine)
          $seatSid[$m.BaseName] = [string]$cj.sessionId
          # The parent sits on this seat under its own id (an older copy, or one cloned or fabricated this run): point the links at it.
          foreach ($lk in @(@($cj.spawnedFrom, 'sessionId'), @($cj.startChain, 'firstSessionId'))) {
            $lo = $lk[0]; $lpn = $lk[1]; if ($null -eq $lo) { continue }
            $lv = [string]$lo.$lpn; $lc2 = if ($lv) { $sidCli[$lv] } else { $null }
            if ($lc2 -and $seatSid.ContainsKey($lc2) -and $seatSid[$lc2] -ne $lv) { $lo.$lpn = $seatSid[$lc2] }
          }
          # A chain root that was not carried must not point back into the source seat.
          $rootId = [string]$cj.startChain.firstSessionId
          if ($rootId -and $rootId -notin $seatSid.Values) { $cj.PSObject.Properties.Remove('startChain') }
          # the destination folder's spelling of the workspace (else the shared one), not the source seat's: cwd in full when it is the
          # workspace, only its repo part when it is a worktree folder (the copy keeps its worktree folder, where its transcript is), originCwd whenever it names the workspace
          $cloneSpelling = if ($destSpelling) { $destSpelling } else { $cwdSpelling[$wsGuid] }
          if ($cloneSpelling) {
            if (Test-IsWorkspace $cj.originCwd) { $cj.originCwd = $cloneSpelling }
            if (Test-IsWorkspace $cj.cwd) { $cj.cwd = $cloneSpelling }
            elseif ($cj.cwd -is [string] -and $cj.cwd.StartsWith(($Cwd.TrimEnd('\') + '\'), [StringComparison]::OrdinalIgnoreCase)) {   # a worktree folder: the repo part in the same spelling
              $cj.cwd = $cloneSpelling.TrimEnd('\') + '\' + $cj.cwd.Substring(($Cwd.TrimEnd('\') + '\').Length) }
          }
          # the resolved flags, not the source's: pass 2 reads each source from disk, where a flag write may have failed or the seat may differ
          if ($flagWant.ContainsKey($m.BaseName)) { foreach ($fk in 'isArchived', 'isStarred') { $cj | Add-Member -NotePropertyName $fk -NotePropertyValue ([bool]$flagWant[$m.BaseName][$fk]) -Force } }
          else {   # flags not resolved, or not saved, this run: write a neutral (off) record, which the next run
            $cj | Add-Member -NotePropertyName isArchived -NotePropertyValue $false -Force   # doesn't count as a change
            $cj.PSObject.Properties.Remove('isStarred')
          }
          $cpath = Join-Path $bestSub "$($cj.sessionId).json"
          Write-RecordFile $cpath ($cj | ConvertTo-Json -Compress -Depth 100)
          $madeRecs.Add(@{ cli = $m.BaseName; path = $cpath; isArchived = [bool]$cj.isArchived; isStarred = [bool]$cj.isStarred })
          [void]$present.Add($m.BaseName)
          $cloned++
        } catch {
          [void]$seatSid.Remove($m.BaseName)
          if ($wtCli.Contains($m.BaseName)) { Write-Warning "could not add $($m.BaseName) to $bestSub ($($_.Exception.Message)); retried next run" }   # no fabricated fallback for a worktree session
          else {
            try { if (Write-Record $bestSub $m) { $made++; Add-Made $m.BaseName } }
            catch { Write-Warning "could not add $($m.BaseName) to $bestSub ($($_.Exception.Message)); retried next run" }
          }
        }
      }
    } else {
      if ($DryRun) { $made++ }
      else {
        try { if (Write-Record $bestSub $m) { $made++; Add-Made $m.BaseName } }
        catch { Write-Warning "could not add $($m.BaseName) to $bestSub ($($_.Exception.Message)); retried next run" }
      }
    }
  }
}
} finally {
try { Add-Stage 'idx' } catch { }   # the archived-list rebuild (it re-reads every record) and the flag-state save: their own stage, not pass 2's; a timing failure never skips them
# The app also lists each folder's archived records in archived-sessions.idx. Keep it in step with the records'
# isArchived (which pass 1.4 set). The app treats the file as a load-order hint (archived sessions load later)
# and rebuilds it from the records, so the records are the truth; this only keeps a seat's first load right. Entries for records
# that aren't in the folder, or can't be read, are left as they are.
if (-not $DryRun -and -not $flagSkip) {
  $idxChanged = 0
  $idxDirs = @(); try { $idxDirs = @(Get-ChildItem -LiteralPath $ccs -Directory | ForEach-Object { Get-ChildItem -LiteralPath $_.FullName -Directory }) } catch { Write-Warning "could not list the session folders for archived-sessions.idx: $($_.Exception.Message)" }
  foreach ($dir in $idxDirs) {
    $idxPath = Join-Path $dir.FullName 'archived-sessions.idx'
    try {
      $idx = $null
      if (Test-Path -LiteralPath $idxPath) {
        $idx = Get-Content -LiteralPath $idxPath -Raw | ConvertFrom-Json -NoEnumerate -DateKind String
        if ($null -eq $idx -or $idx -isnot [System.Management.Automation.PSCustomObject] -or $null -eq $idx.PSObject.Properties['archived']) { Write-Warning "unexpected format in $idxPath; left as it is"; continue }
      }
      $have = New-Object System.Collections.Generic.List[string]
      if ($idx) { foreach ($sid in @($idx.archived)) { if ($sid) { $have.Add([string]$sid) } } }
      $seen = @{}; $on = New-Object System.Collections.Generic.List[string]
      foreach ($f in Get-ChildItem -LiteralPath $dir.FullName -File -Filter 'local_*.json') {
        try { $j = Read-Record $f.FullName } catch { continue }
        if ($null -eq $j -or $j -isnot [System.Management.Automation.PSCustomObject] -or -not $j.sessionId) { continue }
        $seen[[string]$j.sessionId] = $true
        if ([bool]$j.isArchived) { $on.Add([string]$j.sessionId) }
      }
      $want = New-Object System.Collections.Generic.List[string]
      foreach ($sid in $have) { if ((-not $seen.ContainsKey($sid) -or $on.Contains($sid)) -and -not $want.Contains($sid)) { $want.Add($sid) } }
      foreach ($sid in $on) { if (-not $want.Contains($sid)) { $want.Add($sid) } }
      if ($want.Count -eq $have.Count -and @($want | Where-Object { -not $have.Contains($_) }).Count -eq 0) { continue }
      if ($idx) {
        $dest = Join-Path (Join-Path $flagBackupRoot $stamp) $idxPath.Substring($ccs.Length).TrimStart('\')
        New-Item -ItemType Directory -Path (Split-Path $dest) -Force | Out-Null
        Copy-Item -LiteralPath $idxPath -Destination $dest -Force
      } else { $idx = [pscustomobject]@{ v = 1 } }
      $idx | Add-Member -NotePropertyName archived -NotePropertyValue ([object[]]$want.ToArray()) -Force
      ($idx | ConvertTo-Json -Compress -Depth 5) | Set-Content -LiteralPath "$idxPath.sync-tmp" -Encoding UTF8 -NoNewline
      [System.IO.File]::Move("$idxPath.sync-tmp", $idxPath, $true)
      $idxChanged++
    } catch {
      Remove-Item -LiteralPath "$idxPath.sync-tmp" -Force -ErrorAction SilentlyContinue
      Write-Warning "could not update $($idxPath): $($_.Exception.Message)"
    }
  }
  if (-not $Quiet -and $idxChanged) { "updated the archived list (archived-sessions.idx) in $idxChanged folder(s)" }
}

# Save the flag baseline AFTER pass 2, so the records it created (clone or fabricated) are in it
# with the flags they were written with -- else the next run reads them as brand-new and unions.
# (A session whose write failed keeps last run's values for that flag instead: pass 1.4.)
if (-not $DryRun -and -not $flagSkip -and -not $flagFail) {
  foreach ($mr in $madeRecs) {
    $mk = $mr.path.Substring($ccs.Length).TrimStart('\')
    foreach ($flag in 'isArchived', 'isStarred') {
      if ($flagFailCli.Contains("$flag|$($mr.cli)")) { continue }   # a failed session's clones stay out (pass 1.4)
      $flagNextAll[$flag][$mk] = $mr[$flag]
    }
  }
  # a session whose record could not be written or read keeps last run's baseline for that flag, for all its
  # records (the unreadable ones included, so they are still "known" when they can be read again)
  foreach ($fc in $flagFailCli) {
    $flag, $cli = $fc -split '\|', 2; $p = $flagPrevCi[$flag]
    $ks = @(if ($flagByCli.ContainsKey($cli)) { $flagByCli[$cli] | ForEach-Object { $_.key } })
    $ks += @($flagHeld | Where-Object { $_.StartsWith("$fc|") } | ForEach-Object { ($_ -split '\|', 3)[2] })
    foreach ($k in $ks) {
      if ($p -and $p.ContainsKey($k)) { $flagNextAll[$flag][$k] = [bool]$p[$k] } else { $flagNextAll[$flag].Remove($k) }
    }
  }
  # which session each record belongs to, so a record that later can't be read holds back only its session
  $cliMap = @{}
  foreach ($cli in $flagByCli.Keys) { foreach ($r in $flagByCli[$cli]) { $cliMap[$r.key] = $cli } }
  foreach ($mr in $madeRecs) { $cliMap[$mr.path.Substring($ccs.Length).TrimStart('\')] = $mr.cli }
  foreach ($h in $flagHeld) { $null, $hc, $hk = $h -split '\|', 3; $cliMap[$hk] = $hc }
  $flagNextAll['cli'] = $cliMap
  $flagNextAll['autoArchived'] = $autoArch
  $null = New-Item -ItemType Directory -Path (Split-Path $flagStatePath) -Force
  # Temp file, then an atomic replace: a crash mid-write must not leave a truncated file, and a failed
  # replace must not lose the old one ([IO.File]::Move keeps the destination; Move-Item -Force deletes it first).
  # A failed save warns rather than aborting: pass 2 has already run, and the old state file is still there.
  try {
    ($flagNextAll | ConvertTo-Json -Compress -Depth 5) | Set-Content -LiteralPath "$flagStatePath.tmp" -Encoding UTF8
    try { [System.IO.File]::Move("$flagStatePath.tmp", $flagStatePath, $true) }
    catch { Start-Sleep -Milliseconds 500; [System.IO.File]::Move("$flagStatePath.tmp", $flagStatePath, $true) }   # once more: a scanner may hold it briefly
  } catch {
    Remove-Item -LiteralPath "$flagStatePath.tmp" -Force -ErrorAction SilentlyContinue
    Write-Warning "could not save the flag state $flagStatePath ($($_.Exception.Message)); the next run compares with the previous one, so a change you make before the next successful sync may be undone"
  }
}
}

if (-not $Quiet) {
  $verb = if ($DryRun) { 'WOULD: ' } else { '' }
  "${verb}added $made, cloned $cloned, retitled $retitled record(s) for $Cwd"
  if ($wtSkip.Count) { "$($wtSkip.Count) worktree session(s) not carried: no well-titled worktree record on any seat to copy from" }
  if ($cliOnly.Count) { "$($cliOnly.Count) session(s) with no app record not copied to the seats that lack them: no seat has a record of them the sync did not write (terminal-only sessions, or ones only this sync wrote records of)$(if ($flagSkip -and @($cliOnly | Where-Object { $pinnedCli.Contains($_) }).Count) { '; the pinned ones among them wait for a run that syncs flags' })$(if ($unreadableRecs) { " ($unreadableRecs record(s) could not be read$(if ($appUp) { ': retry after the desktop app closes' }))" })" }
  if ($DryRun) { "(dry run -- no session record changed. Re-run without -DryRun to apply.)" }
}
} finally {
  try {
    Add-Stage 'end'
    $null = New-Item -ItemType Directory -Path (Join-Path $env:USERPROFILE '.claude-app-seats') -Force
    $tlog = Join-Path $env:USERPROFILE '.claude-app-seats\.sync-timing.log'
    Add-Content -LiteralPath $tlog -Encoding UTF8 -Value ([string]::Format([Globalization.CultureInfo]::InvariantCulture, '{0}{1} stage wall/cpu s: {2}; slim fallbacks {3}; process peak {4:0} MB{5}', (Get-Date).ToString('yyyy-MM-dd HH:mm:ss', [Globalization.CultureInfo]::InvariantCulture), ($(if ($DryRun) { ' dry-run' } else { '' }) + $(if ($Foreground) { ' foreground' } else { '' })), ($stageLog -join ', '), $slimFallbacks, ($selfProc.PeakWorkingSet64 / 1MB), $(if ($slimCached) { '; records from cache ' + $slimType::Hits + ', read ' + $slimType::Misses } else { '' })))   # invariant culture, like the stages; process peak: the whole process's, the rotator's too when it runs this in its own shell
    if ($runLock -and $slimCached -and ($slimType::Hits + $slimType::Misses) -and $slimType::Changed) { try { $slimType::SaveCache($slimCachePath) } catch { } }   # only under the run lock, like the trim below, and never from a run that read no record (it would empty the cache)
    if ($runLock) {   # trimmed only under the run lock (a run that skipped for the lock only appends), through a temp file
      $tl = @(Get-Content -LiteralPath $tlog)
      if ($tl.Count -gt 2000) { Set-Content -LiteralPath "$tlog.tmp" -Encoding UTF8 -Value $tl[-1000..-1]; [IO.File]::Move("$tlog.tmp", $tlog, $true) }   # back to the newest 1000
    }
  } catch { }
  try { if ($runLock) { $runLock.Dispose() } }
  finally { try { $selfProc.PriorityClass = $prevPriority } catch { } }
}
