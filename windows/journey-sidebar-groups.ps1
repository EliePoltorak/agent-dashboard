<#
journey-sidebar-groups.ps1 -- the OWNER-run pre-merge journey for the sidebar GROUPS sync (agent-dashboard issue #10, PR 2).

  RUN BY THE OWNER, in a plain PowerShell window, not from inside a Claude session. IT CLOSES AND REOPENS THE CLAUDE APP (through
  claude-app-rotator.ps1 --switch <seat> --relaunch) and asks you to click in the app. Nothing here is run by the build agent.

  pwsh -NoProfile -File windows\journey-sidebar-groups.ps1 [-From C] [-To D]

PREREQUISITE: rotator.local.json on THIS machine has  "sidebarGroups": true  (the journey checks and refuses otherwise; it never edits that file).
START WITH THE APP ON THE -From SEAT. Use two seats of DIFFERENT accounts in the same workspace (organisation). The PR stays a DRAFT until this passes, and it is
run again after every Claude desktop app update (the app's merge code can change).

After every relaunch it waits (at most 5 min) for the sync's own check (.sidebar-sync-work\<gen>\verify.txt; that check re-reads the app a second time ~3 minutes
in, so it ends later than a pin check), then reads the LIVE app's groups (read-only snapshot) and prints them next to your answer. Each expectation is checked
twice: right after the relaunch, and once more after that ~3 minute poll. The result block at the end is what goes into the PR comment.

Steps (seats From = C, To = D):
  0  initialization: one switch to -To and back to -From, so both seats have a baseline
  1  on From: CREATE group "Journey A" with one session and group "Journey B" with another   -> switch to To: both groups, with their sessions; WHERE the new
     group sits on To (you say: at the end / at the top / somewhere else)
  2  on To: rename "Journey A" to "journey a" (case only), MOVE the session of B into A, REORDER (B above A)   -> switch to From: all three arrived
  3  ELSEWHERE EDIT: while the app is on From, on ANOTHER device or client of To's account make a change that touches the server's groups AND sections (create
     "Journey E" and collapse another group), then switch to To (its stash is older than that edit): the elsewhere edit must survive on To and reach From
  4  on From: DELETE "Journey B" and UN-GROUP a session of A   -> switch to To: both arrived (a reorder made elsewhere in step 3 may be lost here: expected)
  5  ELSEWHERE DELETE: delete "Journey E" elsewhere, switch to From, then To: it is gone on both
  6  an UNCHANGED visit: switch to From, then to To touching nothing: the departure logs ZERO ops (the app alters no untouched item at load)
  7  you restore the original state (delete the Journey groups by hand); the script prints PASS/FAIL
#>
param([string]$From = 'C', [string]$To = 'D')

$ErrorActionPreference = 'Stop'
(Get-Process -Id $PID).PriorityClass = 'Idle'      # first: every child below inherits Idle (owner rule 10e)
$here = $PSScriptRoot
$rot = Join-Path $here 'claude-app-rotator.ps1'
$sync = Join-Path $here 'sidebar-sync.py'
$seats = Join-Path $env:USERPROFILE '.claude-app-seats'
$work = Join-Path $seats '.sidebar-sync-work'
$results = New-Object System.Collections.Generic.List[string]
$allOk = $true

function Say([string]$m, [string]$c = 'Cyan') { Write-Host $m -ForegroundColor $c }
function Ask([string]$q) { (Read-Host "$q [y/n]") -match '^(y|yes)$' }
function Record([string]$name, [bool]$ok, [string]$detail = '') {
  $script:allOk = $script:allOk -and $ok
  $line = "{0}  {1}{2}" -f $(if ($ok) { 'PASS' } else { 'FAIL' }), $name, $(if ($detail) { "  ($detail)" } else { '' })
  $script:results.Add($line); Say $line $(if ($ok) { 'Green' } else { 'Red' })
}
function Invoke-Sync([string[]]$a) {
  $all = @(& py -3 -I $sync @a --seats $seats 2>&1)
  $rc = $LASTEXITCODE
  $text = (($all | Where-Object { $_ -isnot [System.Management.Automation.ErrorRecord] } | Out-String).Trim())
  if ($rc -ne 0) { throw ("sidebar-sync {0} failed (exit {1}): {2}" -f ($a -join ' '), $rc, (($all | ForEach-Object { "$_" } | Out-String).Trim())) }
  $text
}
function Get-Groups { (Invoke-Sync @('--journey', 'groups')) | ConvertFrom-Json }
function Get-OpLog { (Invoke-Sync @('--journey', 'oplog')) | ConvertFrom-Json }
function Switch-To([string]$seat) {
  Say "Switching to seat $seat (the app will close and reopen)..." 'Yellow'
  $out = & pwsh -NoProfile -File $rot --switch $seat --relaunch 2>&1 | ForEach-Object { $_.ToString() }
  $rc = $LASTEXITCODE
  $out | ForEach-Object { Write-Host $_ }
  if ($rc -ne 0) { Record "switch to $seat succeeded" $false "the rotator exited $rc; the journey stops here"; throw "rotator exit $rc" }
  $m = $out | ForEach-Object { [regex]::Match($_, 'sidebar gen:\s*(\S+)') } | Where-Object { $_.Success } | Select-Object -First 1
  if (-not $m) { Record "switch to $seat reported its sidebar generation" $false 'no "sidebar gen:" line in the rotator output'; throw 'no generation' }
  $m.Groups[1].Value
}
function Wait-Verify([string]$seat, [string]$gen) {
  $d = Join-Path $work $gen; $v = Join-Path $d 'verify.txt'
  $end = (Get-Date).AddMinutes(5)
  while ((Get-Date) -lt $end) {
    if (Test-Path $v) {
      $t = Get-Content $v -Raw
      if ($t -notmatch 'differences=') { Start-Sleep -Seconds 2; continue }
      $ok = ($t -match "seat $seat\b") -and ($t -match "gen $([regex]::Escape($gen))\b") -and ($t -notmatch 'could not read') -and ($t -notmatch 'incomplete')
      return @{ dir = $d; ok = $ok; text = ($t -replace "\s+", ' ') }
    }
    Start-Sleep -Seconds 5
  }
  return @{ dir = $d; ok = $false; text = 'no verify.txt within 5 min' }
}
function Check-Groups([string]$what, [string]$seat, [scriptblock]$test) {
  # right after the relaunch (the verify has run) AND once more after the ~3 minute poll: the app polls the server about every 2 minutes and may change its mind
  foreach ($phase in 'after the relaunch', 'after the ~3 minute poll') {
    if ($phase -ne 'after the relaunch') { Say 'Waiting 3 minutes for the app''s own poll...' 'DarkGray'; Start-Sleep -Seconds 180 }
    $g = Get-Groups
    $names = if ($g.groups) { ($g.groups | ForEach-Object { "$($_.name)[$($_.members -join ',')]" }) -join '; ' } else { $g.error }
    Record "$what ($phase)" ([bool]($g.seat -eq $seat -and $g.groups -and (& $test $g))) $names
  }
}
function G([object]$g, [string]$name) { @($g.groups | Where-Object { $_.name -ceq $name }) | Select-Object -First 1 }
function Remind-Restore { Say 'Step 7 still applies: delete every group whose name starts with "Journey" or "journey" on both seats, by hand, in the app.' 'Yellow' }

try {
  $lj = try { Get-Content (Join-Path $here 'rotator.local.json') -Raw | ConvertFrom-Json } catch { $null }
  if (-not ($lj -and $lj.sidebarGroups -eq $true)) { Say 'rotator.local.json does not say "sidebarGroups": true on this machine; set it first (the journey never edits that file).' 'Red'; return }
  Say "Journey: groups must follow you from seat $From to seat $To and back. Seats come from $seats." 'White'
  Say 'Make sure nothing in the app is mid-task: it will be closed and reopened many times. Allow about an hour: every check waits for the app''s ~3 minute poll.' 'Yellow'
  if (-not (Ask 'Start?')) { return }

  Say "Step 0. Initialization: switching to seat $To and back to seat $From once. Do not touch the app." 'White'
  $null = Switch-To $To
  $g0 = Switch-To $From
  $null = Wait-Verify $From $g0

  Say "Step 1. In the app on seat ${From}: create the group ""Journey A"" and put ONE session in it; create the group ""Journey B"" and put ANOTHER session in it. Note the two session titles." 'White'
  $tA = Read-Host 'Title of the session in Journey A'
  $tB = Read-Host 'Title of the session in Journey B'
  if (-not (Ask 'Both groups exist on this seat now?')) { Remind-Restore; return }
  $gen = Switch-To $To
  $v = Wait-Verify $To $gen
  Record "step 1: the sync's own check for THIS switch (gen $gen) ran" $v.ok $v.text
  Check-Groups 'step 1: both groups arrived with their sessions on the target' $To { param($g) $a = G $g 'Journey A'; $b = G $g 'Journey B'; $a -and $b -and ($a.members -contains $tA) -and ($b.members -contains $tB) }
  $pos = Read-Host "Look at seat ${To}'s sidebar: where do Journey A and Journey B sit among the groups? (end / top / other)"
  Record 'step 1: position of the new groups on the target (recorded for the PR: the app places a group no order op positions at its default spot)' $true $pos

  Say "Step 2. On seat ${To}: rename ""Journey A"" to ""journey a"" (lower case only), MOVE the session of Journey B into it, then DRAG Journey B above ""journey a""." 'White'
  if (-not (Ask 'Done?')) { Remind-Restore; return }
  $gen = Switch-To $From
  $v = Wait-Verify $From $gen
  Record "step 2: the sync's check (gen $gen) ran" $v.ok $v.text
  Check-Groups 'step 2: the case-only rename, the move and the order arrived on the origin seat' $From { param($g) $a = G $g 'journey a'; $a -and ($a.members -contains $tB) -and (G $g 'Journey A') -eq $null -and ((G $g 'Journey B').pos -lt $a.pos) }

  Say "Step 3. ELSEWHERE EDIT. Seat ${To}'s stash is now older than the server. On ANOTHER device or client logged in to seat ${To}'s account (this workspace), CREATE the group ""Journey E"" and COLLAPSE another group. Wait ~3 minutes." 'White'
  if (-not (Ask 'Done?')) { Remind-Restore; return }
  $gen = Switch-To $To
  $v = Wait-Verify $To $gen
  Record "step 3: the sync's check (gen $gen) ran" $v.ok $v.text
  Check-Groups 'step 3: the elsewhere edit SURVIVED on the target (Journey E is there)' $To { param($g) (G $g 'Journey E') -ne $null }
  $gen = Switch-To $From
  $v = Wait-Verify $From $gen
  Check-Groups 'step 3: ...and reached the other seat' $From { param($g) (G $g 'Journey E') -ne $null }

  Say "Step 4. On seat ${From}: DELETE ""Journey B"" and take one session out of ""journey a"" (un-group it)." 'White'
  if (-not (Ask 'Done?')) { Remind-Restore; return }
  $gen = Switch-To $To
  $v = Wait-Verify $To $gen
  Check-Groups 'step 4: the deletion and the un-grouping arrived (Journey B gone, journey a lost a session)' $To { param($g) (G $g 'Journey B') -eq $null -and (G $g 'journey a') -ne $null }
  Say 'Note: a reorder made elsewhere since the stash was taken may be lost here (expected, README: Sidebar groups, Sections).' 'DarkGray'

  Say "Step 5. ELSEWHERE DELETE. On the other device or client delete ""Journey E"". Wait ~3 minutes, then I switch to $From and back to $To." 'White'
  if (-not (Ask 'Done?')) { Remind-Restore; return }
  $null = Switch-To $From
  $gen = Switch-To $To
  $v = Wait-Verify $To $gen
  Check-Groups 'step 5: the elsewhere DELETE reached the target' $To { param($g) (G $g 'Journey E') -eq $null }
  $gen = Switch-To $From
  $v = Wait-Verify $From $gen
  Check-Groups 'step 5: ...and the other seat' $From { param($g) (G $g 'Journey E') -eq $null }

  Say 'Step 6. An UNCHANGED visit: I switch to the other seat and back; touch NOTHING in the app.' 'White'
  $n0 = (Get-OpLog).head
  $null = Switch-To $To
  $gen = Switch-To $From
  $null = Wait-Verify $From $gen
  $gen = Switch-To $To
  $null = Wait-Verify $To $gen
  $log = Get-OpLog
  Record 'step 6: a visit with nothing changed logged ZERO ops at departure (the app altered no untouched item at load)' ($log.head -eq $n0) "log head $n0 -> $($log.head)"

  Remind-Restore
  Say 'Step 7. Delete the Journey groups by hand on both seats, then answer.' 'White'
  $null = Ask 'Restored?'
}
catch { Say "Journey stopped: $($_.Exception.Message)" 'Red'; $allOk = $false; Remind-Restore }
finally {
  Say "`n===== RESULT (paste into the PR comment) =====" 'White'
  $results | ForEach-Object { Write-Host $_ }
  Say $(if ($allOk) { 'JOURNEY: PASS' } else { 'JOURNEY: FAIL (or stopped early)' }) $(if ($allOk) { 'Green' } else { 'Red' })
}
