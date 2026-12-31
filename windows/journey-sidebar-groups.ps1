<#
journey-sidebar-groups.ps1 -- the OWNER-run pre-merge journey for the sidebar GROUPS sync (agent-dashboard issue #10, PR 2).

  RUN BY THE OWNER, in a plain PowerShell window, not from inside a Claude session. IT CLOSES AND REOPENS THE CLAUDE APP (through
  claude-app-rotator.ps1 --switch <seat> --relaunch) and asks you to click in the app. Nothing here is run by the build agent.

  pwsh -NoProfile -File windows\journey-sidebar-groups.ps1 [-From C] [-To D]

PREREQUISITE: rotator.local.json on THIS machine has  "sidebarGroups": true  (the journey checks and refuses otherwise; it never edits that file).
START WITH THE APP ON THE -From SEAT. Use two seats of DIFFERENT accounts in the same workspace (organisation). Leave sidebarGroups off everywhere else until this passes; it is
run again after every Claude desktop app update (the app's merge code can change).

After every relaunch the journey reads the LIVE app's groups (read-only snapshot) TWICE: a LAUNCH snapshot once the app has taken the staged upload (its pending marker and base
are clear; up to 3 minutes, else INCOMPLETE), before the sync's own check has
published (.sidebar-sync-work\<gen>\verify.txt is written only after the check's second read, ~3 minutes in), and a POST-RE-READ snapshot once verify.txt for THAT switch
(same gen) exists and says its group re-read was clean. The matching result.json must also say the group stage completed (a clean no-op counts). Every expectation is checked at both phases. Evidence that is not clean or not for this gen makes the run INCOMPLETE,
never a passed row. The result block at the end is what goes into the PR comment: JOURNEY: PASS only when all 36 required checks ran and passed; JOURNEY: INCOMPLETE when
the run stopped, was declined, or lacked clean evidence; JOURNEY: FAIL when a check failed.

Steps (seats From = C, To = D):
  0  initialization: one switch to -To and back to -From, so both seats have a baseline
  1  on From: CREATE group "Journey A" with one session and group "Journey B" with another (sessions that were in NO group before, and that exist on both seats)   -> switch to To: both groups, with their sessions, each at the position
     the origin seat shows (rank among the groups both seats have)
  1b a LATER visit: switch to From and back to To touching nothing, so the two journey groups are delivered, confirmed and untouched
  2  on To (that later visit): rename "Journey A" to "journey a" (case only), MOVE the session of B into A, REVERSE the order of the two groups (the script reads the
     order they have and names the one to make)   -> switch to From: all three arrived, and the reversed order is the one shown
  3  (first an untouched round trip to To and back, so the two groups count as untouched on From) ELSEWHERE EDIT + A REAL UPLOAD: while the app is on From, you also REVERSE the order of "journey a" and "Journey B" there (a group edit of the departing seat), and on
     ANOTHER device or client of To's account create "Journey E" (it changes the server's groups AND sections), then switch to To (its stash is older than that edit): the switch
     must install a group upload (the generation's result.json shows group edits delivered) that the app takes, and BOTH edits must survive on To (at both phases); Journey E
     must then reach From. Not checked: whether a group is collapsed; the app keeps that per device (its merge of the server copy puts the local value back)
  4  on From: DELETE "Journey B" and UN-GROUP a session of A (you name it)   -> switch to To: both arrived, that session is no longer a member (a reorder made elsewhere
     in step 3 may be lost here: expected)
  5  ELSEWHERE DELETE: delete "Journey E" elsewhere, switch to From, then To: it is gone on both
  6  an UNCHANGED visit: switch to From, then to To touching nothing: the departure logs ZERO ops (the app alters no untouched item at load)
  7  you restore the original state (delete only the groups this run made, by hand); the script prints PASS/FAIL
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
$script:failed = 0          # rows that ran and FAILED
$script:passed = 0          # required rows that ran and passed
$script:incomplete = $false # a row lacked clean, generation-matched evidence, or the run stopped / was declined
$script:finished = $false   # set only by the last statement of the run
$REQUIRED = 36           # every Record/Check row below that must pass: step 0 (1), 1 (5), 1b (2), 2 (7), 3 (9), 4 (3), 5 (6), 6 (3)

function Say([string]$m, [string]$c = 'Cyan') { Write-Host $m -ForegroundColor $c }
function Ask([string]$q) { (Read-Host "$q [y/n]") -match '^(y|yes)$' }
function Record([string]$name, [bool]$ok, [string]$detail = '') {
  if ($ok) { $script:passed++ } else { $script:failed++ }
  $line = "{0}  {1}{2}" -f $(if ($ok) { 'PASS' } else { 'FAIL' }), $name, $(if ($detail) { "  ($detail)" } else { '' })
  $script:results.Add($line); Say $line $(if ($ok) { 'Green' } else { 'Red' })
}
function Incomplete([string]$name, [string]$why) {
  $script:incomplete = $true
  $line = "INCOMPLETE  $name  ($why)"
  $script:results.Add($line); Say $line 'Yellow'
}
function Invoke-Sync([string[]]$a) {
  $all = @(& py -3 -I $sync @a --seats $seats 2>&1)
  $rc = $LASTEXITCODE
  $text = (($all | Where-Object { $_ -isnot [System.Management.Automation.ErrorRecord] } | Out-String).Trim())
  if ($rc -ne 0) { throw ("sidebar-sync {0} failed (exit {1}): {2}" -f ($a -join ' '), $rc, (($all | ForEach-Object { "$_" } | Out-String).Trim())) }
  $text
}
# the helper refuses a store that is not clean (a read torn by the app's own write): retry a few times, then the run is INCOMPLETE (the exception stops it)
function Get-Groups {
  for ($i = 1; ; $i++) {
    try { return ((Invoke-Sync @('--journey', 'groups')) | ConvertFrom-Json) } catch { if ($i -ge 4) { throw }; Start-Sleep -Seconds 3 }
  }
}
function Get-OpLog { (Invoke-Sync @('--journey', 'oplog')) | ConvertFrom-Json }
function Switch-To([string]$seat) {
  Say "Switching to seat $seat (the app will close and reopen)..." 'Yellow'
  $out = & pwsh -NoProfile -File $rot --switch $seat --relaunch 2>&1 | ForEach-Object { $_.ToString() }
  $rc = $LASTEXITCODE
  $out | ForEach-Object { Write-Host $_ }
  if ($rc -ne 0) { Record "switch to $seat succeeded" $false "the rotator exited $rc; the journey stops here"; throw "rotator exit $rc" }
  $m = $out | ForEach-Object { [regex]::Match($_, 'sidebar gen:\s*(\S+)') } | Where-Object { $_.Success } | Select-Object -First 1
  if (-not $m) { Incomplete "switch to $seat reported its sidebar generation" 'no "sidebar gen:" line in the rotator output'; throw 'no generation' }
  $m.Groups[1].Value
}
# verify.txt of THIS switch (same gen, same seat), written after the check's second read: clean evidence only
function Wait-Verify([string]$seat, [string]$gen) {
  $d = Join-Path $work $gen; $v = Join-Path $d 'verify.txt'; $note = ''
  $dirty = 'could not read|could not be read cleanly|could not check|incomplete|nothing to confirm|skipped|disputed|did not reach the server|not confirmed|log position (did not move|could not be saved)'
  $end = (Get-Date).AddMinutes(6)
  if (-not (Test-Path $v)) { Say "Waiting for the sync's own check on seat $seat (3 to 6 minutes, nothing is printed meanwhile). STILL RUNNING: do not close this window." 'Yellow' }
  while ((Get-Date) -lt $end) {
    if (Test-Path $v) {
      $t = Get-Content $v -Raw
      if ($t -notmatch 'differences=') { Start-Sleep -Seconds 2; continue }
      # Match the actual header, never a substring of the report or of a different generation.
      $lines = $t -split '\r?\n'
      # The app drops synced pins after a launch (issue 112): each such pin store is one DIFFERS line and one difference. The count must be exactly those, so no GROUP difference.
      $pins = @($lines | Where-Object { $_ -cmatch '^(Local Storage|IndexedDB|config): DIFFERS \(' }).Count
      $cm = [regex]::Matches($t, '(?m)^groups: confirmed (\d+) of (\d+) workspaces\r?$')
      $ok = ($lines[0] -ceq "seat $seat") -and ($lines[1] -ceq "gen $gen") -and ($lines[2] -ceq "differences=$pins") -and
            ($cm.Count -eq 1) -and ($cm[0].Groups[1].Value -eq $cm[0].Groups[2].Value) -and ([int]$cm[0].Groups[1].Value -gt 0) -and
            ($t -notmatch $dirty)
      # Even a skipped or failed stage can leave a stash baseline that the app later confirms.
      # In particular an unchanged log in step 6 proves nothing unless all three stages ran.
      $stage = try { Get-Content -LiteralPath (Join-Path $d 'result.json') -Raw -ErrorAction Stop | ConvertFrom-Json -AsHashtable -ErrorAction Stop } catch { $null }
      if (-not ($stage -is [System.Collections.IDictionary] -and $stage['gen'] -ceq $gen -and $stage['target'] -ceq $seat -and
                $stage['status'] -cin @('synced', 'nothing') -and -not $stage['gerror'] -and -not $stage['not_synced'] -and -not $stage['groups_redo'])) {
        $ok = $false
        $note = '; stage result missing, mismatched, skipped or incomplete (see report.txt)'
      } elseif (-not ($stage['groups_status'] -is [string] -and $stage['groups_status'] -ceq 'complete')) {
        $ok = $false
        $note = '; group stage did not report completion (see report.txt)'
      }
      # This text goes into the RESULT block, which is pasted into a public PR comment: fixed phrases and counts only. The report itself can hold titles of sessions and groups.
      $said = @([regex]::Matches($t, $dirty, 'IgnoreCase') | ForEach-Object { $_.Value.ToLowerInvariant() } | Sort-Object -Unique)      # any case, as -notmatch above
      $dm = [regex]::Match($t, '(?m)^differences=(\d+|-)\r?$')
      $sum = "differences=$(if ($dm.Success) { $dm.Groups[1].Value } else { '?' }), pin stores that differ: $pins, workspaces confirmed: $(if ($cm.Count) { $cm[0].Groups[1].Value + ' of ' + $cm[0].Groups[2].Value } else { 'none' })"
      if ($said.Count) { $sum += "; the check says: $($said -join ', ')" }
      if ($lines[0] -cne "seat $seat" -or $lines[1] -cne "gen $gen") { $sum += '; the check is for another seat or switch' }
      return @{ dir = $d; ok = $ok; text = "$sum$note; full text, NOT for pasting: .sidebar-sync-work\$gen\verify.txt" }
    }
    Start-Sleep -Seconds 5
  }
  return @{ dir = $d; ok = $false; text = 'no verify.txt within 6 min' }
}
function GroupsText($g) { if (-not $g.error) { if (-not @($g.groups).Count) { return 'no groups' }; ($g.groups | ForEach-Object { "$($_.name)[$($_.members -join ',')]" }) -join '; ' } else { $g.error } }
# the detail of a RESULT row (it is pasted into a public PR comment): only the Journey test groups and a member COUNT, never a title of a session or a group this run did not make
function GroupsDetail($g) {
  if ($g.error) { return 'no groups could be read from the live store' }      # never the error text: it can hold a path of this PC
  $j = @($g.groups | Where-Object { @('Journey A', 'journey a', 'Journey B', 'Journey E') -ccontains $_.name })
  if ($j.Count -eq 0) { return $(if (@($g.groups).Count) { 'no Journey group shown' } else { 'the active workspace holds no groups' }) }
  ($j | ForEach-Object { "$($_.name)[$(@($_.member_cli).Count) sessions]" }) -join '; '
}
# the relative order of two groups on one snapshot: 'first' when $first is shown above $second, 'second' when below, $null when either is missing or has no position
function Rel-Order([object]$g, [string]$first, [string]$second) {
  $a = G $g $first; $b = G $g $second
  if (-not $a -or -not $b -or $null -eq $a.pos -or $null -eq $b.pos) { return $null }
  if ([int]$a.pos -lt [int]$b.pos) { 'first' } else { 'second' }
}
# the stage's result.json for THIS generation: did the switch deliver group edits (gn > 0) as a STAGED upload?
function Get-GroupUpload([string]$seat, [string]$gen) {
  $stage = try { Get-Content -LiteralPath (Join-Path (Join-Path $work $gen) 'result.json') -Raw -ErrorAction Stop | ConvertFrom-Json -AsHashtable -ErrorAction Stop } catch { $null }
  if (-not ($stage -is [System.Collections.IDictionary] -and $stage['gen'] -ceq $gen -and $stage['target'] -ceq $seat)) { return @{ ok = $false; gn = $null } }
  $gn = if ($stage['gn'] -is [int] -or $stage['gn'] -is [long]) { [int]$stage['gn'] } else { 0 }
  @{ ok = ($stage['pair'] -ceq 'staged' -and $gn -gt 0); gn = $gn }
}
# One switch, all its expectations: LAUNCH snapshot first (before verify.txt can exist), then the sync's own check for THIS gen, then the POST-RE-READ snapshot.
# $tests: @( @{ n = 'what'; t = { param($g) ... } }, ... ). Each runs at both phases = 2 rows; the verify row is 1 more.
# The launch snapshot is taken only once the app has TAKEN the staged upload on the target seat (its pending marker and base are clear): an elsewhere edit cannot be in the
# store before the app has fetched. Up to 3 minutes; a timeout makes the run INCOMPLETE.
function Wait-Taken([string]$seat) {
  $end = (Get-Date).AddMinutes(3)
  while ($true) {
    $g = Get-Groups
    if ($g.seat -eq $seat -and -not $g.marker -and -not $g.base_pending) { return $g }
    if ((Get-Date) -ge $end) { return $null }
    Start-Sleep -Seconds 5
  }
}
# One row's verdict on one snapshot (also the retry's stop test)
function Test-Row([object]$g, [string]$seat, [scriptblock]$t) { [bool]($g.seat -eq $seat -and $g.groups -and (& $t $g)) }
function Check-Switch([string]$seat, [string]$gen, [object[]]$tests) {
  $vf = Join-Path (Join-Path $work $gen) 'verify.txt'
  $launch = Wait-Taken $seat
  if (Test-Path $vf) { Incomplete "a launch snapshot on seat $seat before the sync published its check" "gen $gen"; return $null }
  if (-not $launch) { Incomplete "the app took the staged upload on seat $seat (marker and base clear) within 3 minutes" "gen $gen"; return $null }
  # The launch snapshot can still be taken before an elsewhere edit has reached the store (nothing was staged, so there was no upload to wait for): re-take it every ~15 s, up to 3 minutes,
  # until every launch-phase row passes, and only then record. It stops as soon as the sync's own check for this gen has started writing (verify.txt), so it stays a LAUNCH snapshot.
  # A re-taken snapshot that is not clean (Get-Groups throws) or is not this seat's with the upload taken makes the run INCOMPLETE.
  $end = (Get-Date).AddMinutes(3)
  while (@($tests | Where-Object { -not (Test-Row $launch $seat $_.t) }).Count -gt 0 -and (Get-Date) -lt $end -and -not (Test-Path $vf)) {
    Start-Sleep -Seconds 15
    if (Test-Path $vf) { break }
    $retry = Get-Groups
    if (Test-Path $vf) { break }  # published during the read: keep the last genuine launch snapshot
    $launch = $retry
    if ($launch.seat -ne $seat -or $launch.marker -or $launch.base_pending) { Incomplete "the launch snapshot re-taken on seat $seat was this seat's, with the upload taken" "gen $gen"; return $null }
  }
  $v = Wait-Verify $seat $gen
  if (-not $v.ok) { Incomplete "the sync's own check for gen $gen ran clean on seat $seat" $v.text; return $null }
  Record "the sync's own check for THIS switch (gen $gen) ran, clean" $true $v.text
  $post = Get-Groups
  foreach ($t in $tests) {
    foreach ($ph in @(@('at launch', $launch), @('after the re-read', $post))) {
      $g = $ph[1]
      Record "$($t.n) ($($ph[0]))" (Test-Row $g $seat $t.t) (GroupsDetail $g)
    }
  }
  $post
}
function G([object]$g, [string]$name) { @($g.groups | Where-Object { $_.name -ceq $name }) | Select-Object -First 1 }
# step 2's move, both sides of it: the renamed group holds BOTH sessions, and Journey B is still there and empty
function Test-Step2Move([object]$g, [string]$cA, [string]$cB) {
  $a = G $g 'journey a'; $b = G $g 'Journey B'
  [bool]($a -and $b -and ($a.member_cli -ccontains $cA) -and ($a.member_cli -ccontains $cB) -and @($b.members).Count -eq 0 -and $null -eq (G $g 'Journey A'))
}
# step 3's group made elsewhere: it is there WITH its own section and place, not only in the group list (the app's merge handles the two separately)
function Test-HasSection([object]$g, [string]$name) { $x = G $g $name; [bool]($x -and $x.section_name -ceq $x.name -and $null -ne $x.pos) }
# step 4's un-grouping: the session is in NO group at all (moved to another group is not un-grouped)
function Test-InNoGroup([object]$g, [string]$cli) { @(@($g.groups) | Where-Object { $_.member_cli -ccontains $cli }).Count -eq 0 }
# the rank of a group among the groups BOTH seats have (by position), -1 when it has no position
function Rank([object]$g, [string]$name, [string[]]$common) {
  $ordered = @($g.groups | Where-Object { $null -ne $_.pos -and ($common -ccontains $_.name) } | Sort-Object { [int]$_.pos } | ForEach-Object { $_.name })
  [array]::IndexOf($ordered, $name)
}
function Remind-Restore { Say 'Step 7 still applies: delete ONLY the groups this run made, on both seats, by hand, in the app: "Journey A" (it may now be called "journey a"), "Journey B" and "Journey E" (if they exist). Keep any group with one of those names that you already had before this run.' 'Yellow' }

try {
  $lj = try { Get-Content (Join-Path $here 'rotator.local.json') -Raw | ConvertFrom-Json } catch { $null }
  if (-not ($lj -and $lj.sidebarGroups -is [bool] -and $lj.sidebarGroups)) { Say 'rotator.local.json does not say "sidebarGroups": true on this machine; set it first (the journey never edits that file).' 'Red'; return }
  Say "Journey: groups must follow you from seat $From to seat $To and back. Seats come from $seats." 'White'
  Say 'Make sure nothing in the app is mid-task: it will be closed and reopened many times. Allow about an hour: every check waits for the sync''s own ~3 minute re-read.' 'Yellow'
  if (-not (Ask 'Start?')) { return }

  Say "Step 0. Initialization: switching to seat $To and back to seat $From once. Do not touch the app." 'White'
  $null = Switch-To $To
  $g0 = Switch-To $From
  $v = Wait-Verify $From $g0
  if ($v.ok) { Record "step 0: the sync's own check for the initialization (gen $g0) ran, clean" $true $v.text } else { Incomplete "step 0: the initialization check (gen $g0)" $v.text; return }

  # the sessions already in a group on From before anything is created: the two sessions picked now must NOT be among them (the run ends by un-grouping them, which must restore what was)
  $g0From = Get-Groups
  $grouped0 = @(@($g0From.groups) | ForEach-Object { @($_.member_cli) })     # by the cross-seat id: another copy of the same session in a group counts too
  Say "Step 1. In the app on seat ${From}: create the group ""Journey A"" and put ONE session in it; create the group ""Journey B"" and put ANOTHER session in it. Pick two sessions that are in NO group now and that already existed on BOTH seats before this run started (a session with no copy on seat $To cannot arrive there)." 'White'
  while ($true) {     # the titles and ids are read from the app, never typed
    if (-not (Ask 'Both groups exist on this seat now?')) { Remind-Restore; return }
    $gFrom = Get-Groups; $a = G $gFrom 'Journey A'; $b = G $gFrom 'Journey B'
    if ($a -and $b -and @($a.members).Count -eq 1 -and @($b.members).Count -eq 1) {
      $was = @(@($a.member_cli) + @($b.member_cli) | Where-Object { $grouped0 -ccontains $_ })
      if ($was.Count -eq 0) { break }
      Say "One of those sessions was already in a group before this run (the run un-groups them at the end and could not put it back). Take it out, pick a session that was in no group, and answer again." 'Yellow'
      continue
    }
    Say "The app does not show exactly that yet (it saves with a short delay). It shows: $(GroupsText $gFrom). Fix it or wait 10 seconds, then answer again." 'Yellow'
  }
  $tA = @($a.members)[0]; $tB = @($b.members)[0]            # titles: for the messages only
  $cA = @($a.member_cli)[0]; $cB = @($b.member_cli)[0]       # the sessions' ids (the same on both seats): every membership check compares these
  Say "Journey A holds ""$tA""; Journey B holds ""$tB""." 'DarkGray'
  $gen = Switch-To $To
  # the expected position of a new group on the target = its rank among the groups both seats have (the origin's own order, projected)
  $step1 = @(
    @{ n = 'step 1: both groups arrived with their sessions on the target'; t = { param($g) $a = G $g 'Journey A'; $b = G $g 'Journey B'; $a -and $b -and ($a.member_cli -ccontains $cA) -and ($b.member_cli -ccontains $cB) } },
    @{ n = 'step 1: each new group sits at the position the origin seat shows (rank among the groups both seats have)'; t = { param($g)
        $common = @($g.groups | ForEach-Object { $_.name } | Where-Object { $n = $_; @($gFrom.groups | Where-Object { $_.name -ceq $n }).Count -gt 0 })
        $ra = Rank $g 'Journey A' $common; $rb = Rank $g 'Journey B' $common
        ($ra -ge 0) -and ($rb -ge 0) -and ($ra -eq (Rank $gFrom 'Journey A' $common)) -and ($rb -eq (Rank $gFrom 'Journey B' $common)) } })
  $null = Check-Switch $To $gen $step1

  Say "Step 1b. A LATER visit with nothing touched: I switch to seat $From and back to seat $To, so the two journey groups are delivered, confirmed and untouched. Do not touch the app." 'White'
  $gen = Switch-To $From
  $v = Wait-Verify $From $gen
  if ($v.ok) { Record "step 1b: the check for the visit to $From (gen $gen) ran, clean" $true $v.text } else { Incomplete "step 1b: the check for the visit to $From (gen $gen)" $v.text; return }
  $gen = Switch-To $To
  $v = Wait-Verify $To $gen
  if ($v.ok) { Record "step 1b: the check for the return to $To (gen $gen) ran, clean" $true $v.text } else { Incomplete "step 1b: the check for the return to $To (gen $gen)" $v.text; return }

  # the order the two groups have NOW on To: the step asks for the REVERSE of it, so a reorder is always really made (and a pass cannot come from an order that was already there)
  $oTo = Rel-Order (Get-Groups) 'Journey A' 'Journey B'
  if (-not $oTo) { Incomplete 'step 2: the order of Journey A and Journey B could be read on the visit to the target' 'a group has no position'; return }
  $bAbove = ($oTo -eq 'first')            # A is above B now -> B must end up above A; B above A now -> A must end up above B
  $want2 = if ($bAbove) { 'Journey B above journey a' } else { 'journey a above Journey B' }
  Say "Step 2. On seat ${To}, in THIS visit: rename ""Journey A"" to ""journey a"" (lower case only), MOVE the session of Journey B into it, then REVERSE the order of the two groups: they are shown $(if ($bAbove) { 'Journey A above Journey B' } else { 'Journey B above Journey A' }) now, so DRAG the groups until $want2." 'White'
  if (-not (Ask 'Done?')) { Remind-Restore; return }
  $gen = Switch-To $From
  $step2 = @(
    @{ n = 'step 2: the case-only rename and the move arrived on the origin seat'; t = { param($g) Test-Step2Move $g $cA $cB } },
    @{ n = 'step 2: the group''s own section carries the new name too (section name = group name)'; t = { param($g) $a = G $g 'journey a'; $a -and $a.section_name -ceq $a.name } },
    @{ n = "step 2: the reversed order arrived ($want2)"; t = { param($g) (Rel-Order $g 'journey a' 'Journey B') -eq $(if ($bAbove) { 'second' } else { 'first' }) } })
  $null = Check-Switch $From $gen $step2

  # The switch to $From has just delivered both groups there, and the sync does not read a new order of groups a delivery touched in the same visit: one untouched round trip first
  # (as step 1b), or step 3's reorder would never be uploaded. No result rows of its own; a check that is not clean stops the run.
  Say "Before step 3: I switch to seat $To and back to seat $From. Do not touch the app." 'White'
  foreach ($s3 in @($To, $From)) {
    $gen = Switch-To $s3
    $v = Wait-Verify $s3 $gen
    if (-not $v.ok) { Incomplete "before step 3: the check for the visit to $s3 (gen $gen)" $v.text; return }
  }

  # The app hides a group with no visible session on that device (its "Empty groups" option is off by default), and the journey's sessions exist only on this PC.
  Say "First, on the OTHER device: look at the ACCOUNT the app shows. It must be seat ${To}'s own account; a seat switch there can report success and leave the app on another account. If it is not, sign the app in to it." 'Yellow'
  Say "Then show empty groups there: on the heading above the ungrouped sessions, the ""Group and sort"" button > Show > ""Empty groups"" (or ask Claude in a Code session there: ""use the sidebar set_view tool to set show_empty_groups to true""). You must see ""journey a"" and ""Journey B"" before you go on. Leave it on until the end." 'White'
  # a REAL three-way upload needs a group edit made on the DEPARTING seat as well: here, reverse the order of the two journey groups on From (a clean no-op would pass without it)
  $o3 = Rel-Order (Get-Groups) 'journey a' 'Journey B'
  if (-not $o3) { Incomplete 'step 3: the order of journey a and Journey B could be read on the departing seat' 'a group has no position'; return }
  $want3 = if ($o3 -eq 'first') { 'Journey B above journey a' } else { 'journey a above Journey B' }
  Say "Step 3. ELSEWHERE EDIT + A REAL UPLOAD. Seat ${To}'s stash is now older than the server. (a) On THIS seat ($From), in the app: REVERSE the order of ""journey a"" and ""Journey B"" again, so that $want3. (b) On ANOTHER device or client logged in to seat ${To}'s account (this workspace), CREATE the group ""Journey E"". Wait ~3 minutes." 'White'
  while ($true) {
    if (-not (Ask 'Both done?')) { Remind-Restore; return }
    if ((Rel-Order (Get-Groups) 'journey a' 'Journey B') -ne $o3) { break }
    Say "The app still shows the old order here ($(GroupsDetail (Get-Groups))): it saves with a short delay. Fix it or wait 10 seconds, then answer again." 'Yellow'
  }
  $gen = Switch-To $To
  $up = Get-GroupUpload $To $gen
  Record "step 3: THIS switch (gen $gen) staged a group upload: the stage delivered group edits (gn > 0) as a staged pair" $up.ok "group edits delivered: $($up.gn)"
  $step3 = @(
    @{ n = 'step 3: the elsewhere edit SURVIVED on the target (Journey E is there, with its own section)'; t = { param($g) Test-HasSection $g 'Journey E' } },
    @{ n = "step 3: the departing seat's order edit SURVIVED on the target ($want3)"; t = { param($g) (Rel-Order $g 'journey a' 'Journey B') -eq $(if ($o3 -eq 'first') { 'second' } else { 'first' }) } })
  $null = Check-Switch $To $gen $step3
  $gen = Switch-To $From
  $null = Check-Switch $From $gen @(@{ n = 'step 3: Journey E reached the other seat, with its own section'; t = { param($g) Test-HasSection $g 'Journey E' } })

  Say "If ""Journey B"" is not shown (it is empty now): open ""Group and sort"" in the Code sidebar and tick Show > ""Empty groups""." 'White'
  Say "Step 4. On seat ${From}: DELETE ""Journey B"" and take one session out of ""journey a"" (un-group it; do not move it to another group)." 'White'
  $before = @((G (Get-Groups) 'journey a').member_cli)
  while ($true) {
    if (-not (Ask 'Done?')) { Remind-Restore; return }
    $now = Get-Groups; $j = G $now 'journey a'
    $gone = @($before | Where-Object { $j -and $j.member_cli -cnotcontains $_ })
    if ($gone.Count -eq 1 -and -not (G $now 'Journey B') -and (Test-InNoGroup $now $gone[0])) { break }
    Say "The app does not show exactly that yet (it saves with a short delay). It shows: $(GroupsText $now). Fix it or wait 10 seconds, then answer again." 'Yellow'
  }
  $cU = $gone[0]                                             # the un-grouped session's id (the same on both seats)
  Say "Un-grouped one session of ""journey a""." 'DarkGray'
  $gen = Switch-To $To
  $null = Check-Switch $To $gen @(@{ n = 'step 4: the deletion and the un-grouping arrived (Journey B gone, journey a exists, that session in no group)'; t = { param($g) (G $g 'Journey B') -eq $null -and (G $g 'journey a') -and (Test-InNoGroup $g $cU) } })
  Say 'Note: a reorder made elsewhere since the stash was taken may be lost here (expected, README: Sidebar groups, Sections).' 'DarkGray'

  Say "Step 5. ELSEWHERE DELETE. On the other device or client delete ""Journey E"". Wait ~3 minutes, then I switch to $From and back to $To." 'White'
  if (-not (Ask 'Done?')) { Remind-Restore; return }
  $null = Switch-To $From
  $gen = Switch-To $To
  $null = Check-Switch $To $gen @(@{ n = 'step 5: the elsewhere DELETE reached the target'; t = { param($g) (G $g 'Journey E') -eq $null } })
  $gen = Switch-To $From
  $null = Check-Switch $From $gen @(@{ n = 'step 5: ...and the other seat'; t = { param($g) (G $g 'Journey E') -eq $null } })

  Say 'Step 6. An UNCHANGED visit: I switch to the other seat and back; touch NOTHING in the app.' 'White'
  $n0 = (Get-OpLog).head
  $gen = Switch-To $To
  $v = Wait-Verify $To $gen
  if ($v.ok) { Record "step 6: the check for the first switch (gen $gen) ran, clean" $true $v.text } else { Incomplete "step 6: the first switch's check (gen $gen)" $v.text; return }
  $gen = Switch-To $From
  $v = Wait-Verify $From $gen
  if ($v.ok) { Record "step 6: the check for the second switch (gen $gen) ran, clean" $true $v.text } else { Incomplete "step 6: the second switch's check (gen $gen)" $v.text; return }
  $gen = Switch-To $To
  $v = Wait-Verify $To $gen
  if (-not $v.ok) { Incomplete "step 6: the last switch's check (gen $gen)" $v.text; return }
  $log = Get-OpLog
  Record 'step 6: a visit with nothing changed logged ZERO ops at departure (the app altered no untouched item at load)' ($log.head -eq $n0) "log head $n0 -> $($log.head)"

  Remind-Restore
  Say 'Step 7. Delete only the groups this run made ("Journey A" / "journey a", "Journey B", "Journey E") by hand on both seats, then answer.' 'White'
  if (-not (Ask 'Restored?')) { return }
  $script:finished = $true
}
catch { Say "Journey stopped: $($_.Exception.Message)" 'Red'; $script:incomplete = $true; Remind-Restore }
finally {
  Say "`n===== RESULT (paste into the PR comment) =====" 'White'
  $results | ForEach-Object { Write-Host $_ }
  Say "required checks that passed: $($script:passed) of $REQUIRED; failed: $($script:failed)" 'White'
  if ($script:failed -gt 0) { $verdict = 'JOURNEY: FAIL'; $col = 'Red' }
  elseif ($script:finished -and -not $script:incomplete -and $script:passed -eq $REQUIRED) { $verdict = 'JOURNEY: PASS'; $col = 'Green' }
  else { $verdict = 'JOURNEY: INCOMPLETE (a check did not run, was not clean, or the run stopped early)'; $col = 'Yellow' }
  Say $verdict $col
}
