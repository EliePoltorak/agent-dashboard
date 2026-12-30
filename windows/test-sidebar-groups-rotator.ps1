<#
test-sidebar-groups-rotator.ps1 — the rotator's part of the sidebar GROUPS sync (agent-dashboard #10, PR 2), against a temp seat root. Nothing real is read, closed or launched.

  pwsh -NoProfile -File windows/test-sidebar-groups-rotator.ps1

Covers: the machine-local switch (rotator.local.json "sidebarGroups", default off), the `--groups` argument of the stage and the verify, and the rule that with the
switch OFF a departure marker is acknowledged by the pin state alone (exactly the pin sync), with it ON by both state files. Also tests the journey's
evidence gate against synthetic reports, never invoking a switch or the live journey.
#>
$ErrorActionPreference = 'Stop'
(Get-Process -Id $PID).PriorityClass = 'Idle'      # first: every child inherits Idle
$fail = 0
function Check([string]$name, [bool]$ok, [string]$detail = '') {
  if ($ok) { Write-Host "  PASS  $name" -ForegroundColor Green }
  else { $script:fail++; Write-Host "  FAIL  $name  $detail" -ForegroundColor Red }
}
$script_ = Join-Path $PSScriptRoot 'claude-app-rotator.ps1'
$root = Join-Path ([IO.Path]::GetTempPath()) ("groups-rotator-" + [guid]::NewGuid().ToString('N'))
$envSnap = @{}; Get-ChildItem Env: | Where-Object { -not $_.Name.StartsWith('=') } | ForEach-Object { $envSnap[$_.Name] = $_.Value }
try {
  New-Item -ItemType Directory -Path $root -Force | Out-Null
  $env:USERPROFILE = $root
  $env:APPDATA = Join-Path $root 'AppData'
  $env:LOCALAPPDATA = Join-Path $root 'Local'
  New-Item -ItemType Directory -Path $env:APPDATA, $env:LOCALAPPDATA -Force | Out-Null
  . $script_          # functions only (the dot-source guard returns before any mode runs)

  # 0. the last line: a group-only loss (`groups_redo`) is worded apart and never joins the seats whose pins were not synced; without it the note is unchanged
  $script:LostDepartures = @()
  Check 'note: no groups_redo -> the note is unchanged' ((Register-NotSyncedSeats 'Sidebar: synced 1 pins.' @{ not_synced = @() }) -ceq 'Sidebar: synced 1 pins.' -and (Register-NotSyncedSeats 'Sidebar: nothing to sync.' $null) -ceq 'Sidebar: nothing to sync.')
  Check 'note: groups_redo -> group edits named first, the seat is not a lost departure' ((Register-NotSyncedSeats 'Sidebar: synced 1 pins.' @{ not_synced = @(); groups_redo = @('D') }) -ceq 'Sidebar: group edits on D not synced; synced 1 pins.' -and $script:LostDepartures.Count -eq 0)
  Check 'note: a seat in both lists is named once, as a lost departure' ((Register-NotSyncedSeats 'Sidebar: synced 1 pins.' @{ not_synced = @('D'); groups_redo = @('D') }) -ceq 'Sidebar: synced 1 pins.' -and @($script:LostDepartures) -ccontains 'D')
  $script:LostDepartures = @()

  # 0b. after a failed install: the failed attempt's result.json (or decision.json) is asked for dropped group edits apart from the pins
  foreach ($c in @(@{ f = 'result.json'; j = '{"not_synced":[],"dismissed":[],"groups_redo":["D"]}'; pins = $false; groups = $true },
                   @{ f = 'decision.json'; j = '{"not_synced":[],"dismissed":[],"groups_redo":["D"]}'; pins = $false; groups = $true },
                   @{ f = 'result.json'; j = '{"not_synced":[],"dismissed":[]}'; pins = $false; groups = $false },
                   @{ f = 'result.json'; j = '{"not_synced":["D"],"dismissed":[]}'; pins = $true; groups = $false },
                   @{ f = 'result.json'; j = '{"not_synced":["D"],"dismissed":[],"groups_redo":["D"]}'; pins = $true; groups = $true })) {
    $SidebarWork = Join-Path $root "work-$([guid]::NewGuid().ToString('N'))"
    New-Item -ItemType Directory -Path (Join-Path $SidebarWork 'gx') -Force | Out-Null
    $c.j | Set-Content -LiteralPath (Join-Path $SidebarWork "gx\$($c.f)".Replace('\', [IO.Path]::DirectorySeparatorChar))
    $fj = @{ gen = 'gx'; leaving = 'D'; attempts = @() }
    Check "failed install, $($c.f) $($c.j): pins redo $($c.pins), group edits redo $($c.groups)" ((Test-LeavingNeedsRedo $fj) -eq $c.pins -and (Test-LeavingNeedsRedo $fj @('groups_redo')) -eq $c.groups)
    Check "failed install, $($c.f) $($c.j): the report sentence is $(if ($c.groups) { 'there' } else { 'empty' })" (((Get-LeavingGroupsLost $fj) -cmatch 'made on D before .* switch to a seat that does not .*\. If you changed no groups on D, leave the groups on D as they are$') -eq $c.groups -and ($c.groups -or (Get-LeavingGroupsLost $fj) -ceq ''))
  }

  $SidebarWork = Join-Path $root 'work-none'
  Check 'failed install, no stage file readable: no group sentence (nothing names the seat)' ((Get-LeavingGroupsLost @{ gen = 'gx'; leaving = 'D'; attempts = @() }) -ceq '')

  # 0d. the visible notes after a failed install: with dropped group edits the seat is named within 80 characters whatever its name; without them the texts are the old ones
  $n30 = 'abcdefghijklmnopqrstuvwxyz0123'
  foreach ($n in @('D', $n30)) {
    $a = Get-FailedInstallPinNote $n $false $true; $b = Get-FailedInstallPinNote $n $true $true; $c2 = Get-CombinedPinNote $n30 $n $false $true
    Check "failed-install notes with dropped group edits of '$n' fit and name the seat" ($a.Length -le 80 -and $b.Length -le 80 -and $c2.Length -le 80 -and $a.StartsWith("Sidebar: group edits on $($n[0])") -and $b.StartsWith("Sidebar: edits on $($n[0])") -and $c2 -match ", groups on $($n[0]).* not synced; see report.txt$" -and (Get-CombinedPinNote $n30 $n $true $true) -match ", $($n[0]).* not synced; see report.txt$" -and $a -match 'install failed: see report.txt$') "[$a] [$b] [$c2]"
  }
  $p1 = Get-PendingGroupsNote $n30 $n30; $p2 = Get-PendingGroupsNote 'C' 'D'; $p3 = Get-PendingGroupsNote 'C' ''; $p4 = Get-PendingGroupsNote $n30 $n30 $true
  Check 'repair path, groups pending: the seat whose edits were lost stays named, within 80 characters' ($p1.Length -le 80 -and $p4.Length -le 80 -and $p4 -match '; edits on a' -and $p2 -ceq 'Sidebar: groups on C pending; groups on D not synced; see report.txt' -and $p3 -ceq 'Sidebar: group edits on C pending; see report.txt') "[$p1] [$p2] [$p3]"
  Check 'failed-install notes without dropped group edits are unchanged' ((Get-FailedInstallPinNote 'D' $true) -ceq 'Sidebar: skipped (install failed; redo pins made on D)' -and (Get-FailedInstallPinNote 'D' $false $false) -ceq 'Sidebar: skipped (install failed; pins from D: see report.txt)' -and (Get-CombinedPinNote 'C' 'D' $true $false) -ceq 'Sidebar: edits on C not synced; redo pins on D; see report.txt')
  $py = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'sidebar-sync.py') -Raw
  Check 'both scripts give the same advice for dropped group edits' ($py -match "(?m)^GREDO = '([^']+)'" -and (Get-Content -LiteralPath $script_ -Raw).Contains($Matches[1]))

  # 0c. a stage cut short: the report line from its decision.json
  Check 'cut short: no decision.json, or one that names nobody -> nothing added' ((Get-CutShortLine $null) -ceq '' -and (Get-CutShortLine @{ not_synced = @(); dismissed = @() }) -ceq '')
  Check 'cut short: groups_redo -> the group edits are named, not the pins' ((Get-CutShortLine @{ not_synced = @(); groups_redo = @('D') }) -ceq "; group edits on D were not synced (the stage was cut short; its state commit may not have happened); group edits, unless the next switch syncs them: $GroupRedoAdvice. If you changed no groups on D, leave the groups on D as they are")
  Check 'cut short: a seat in both lists is named once, with the group advice' ((Get-CutShortLine @{ not_synced = @('D'); groups_redo = @('D') }) -ceq "; edits on D were not synced (the stage was cut short; its state commit may not have happened); group edits, unless the next switch syncs them: $GroupRedoAdvice. If you changed no groups on D, leave the groups on D as they are")
  Check 'cut short: not_synced only -> no word about groups' ((Get-CutShortLine @{ not_synced = @('D') }) -ceq '; edits on D were not synced (the stage was cut short; its state commit may not have happened)')
  Check 'cut short: two seats -> the condition names both' ((Get-CutShortLine @{ not_synced = @(); groups_redo = @('C', 'D') }).EndsWith('. If you changed no groups on C or D, leave the groups on C or D as they are'))
  $src_ = Get-Content -LiteralPath $script_ -Raw          # each use of the advice: the definition's own name aside, it is followed by the condition, but for the dismissed-departure line ("for any others ...")
  Check 'every report line built from groups_redo says when there is nothing to redo' (([regex]::Matches($src_, '\$GroupRedoAdvice\$\(Get-GroupRedoIf ')).Count -eq 3 -and ([regex]::Matches($src_, '\$GroupRedoAdvice(?! = |\$\(Get-GroupRedoIf )')).Count -eq 1 -and $src_ -match 'for any others \$GroupRedoAdvice"')
  Check 'both scripts word that condition the same' ($py.Contains("'" + (Get-GroupRedoIf '%s') + "' % (seat, seat)"))
  Check 'the advice names no word of the last line (it is reworded and cut at 80 characters)' ($GroupRedoAdvice -notmatch 'skipped|partial|last line')

  # 1. the switch: default off, true only when the file says so
  $script:RotatorLocalJson = Join-Path $root 'rotator.local.json'
  Check 'switch: no rotator.local.json -> off' (-not (Get-SidebarGroupsOn))
  '{ "sidebarGroups": false }' | Set-Content -LiteralPath $script:RotatorLocalJson
  Check 'switch: sidebarGroups false -> off' (-not (Get-SidebarGroupsOn))
  '{ "sidebarGroups": "true" }' | Set-Content -LiteralPath $script:RotatorLocalJson
  Check 'switch: only the JSON value true turns it on (a string does not)' (-not (Get-SidebarGroupsOn))
  'not json' | Set-Content -LiteralPath $script:RotatorLocalJson
  Check 'switch: an unreadable file -> off' (-not (Get-SidebarGroupsOn))
  '{ "sidebarGroups": true }' | Set-Content -LiteralPath $script:RotatorLocalJson
  Check 'switch: true -> on' (Get-SidebarGroupsOn)

  # 1b. one switch, ONE read of the setting: a value cached at the start of the switch is used even when the file changes (or becomes unreadable) meanwhile; outside a switch the file is read each time
  $script:SwitchGroupsOn = $null; $script:SwitchGroupsOn = Get-SidebarGroupsOn
  '{ "sidebarGroups": false }' | Set-Content -LiteralPath $script:RotatorLocalJson
  Check 'one switch, one read: the file turned off mid-switch does not change the switch (still on)' (Get-SidebarGroupsOn)
  'not json' | Set-Content -LiteralPath $script:RotatorLocalJson
  Check 'one switch, one read: the file turning unreadable mid-switch does not turn the switch off' (Get-SidebarGroupsOn)
  $script:SwitchGroupsOn = $null
  Check 'outside a switch the file is read again (unreadable -> off)' (-not (Get-SidebarGroupsOn))
  '{ "sidebarGroups": true }' | Set-Content -LiteralPath $script:RotatorLocalJson
  Check 'outside a switch the file is read again (true -> on)' (Get-SidebarGroupsOn)
  Check 'Invoke-Switch reads the setting once, first' ((Get-Content -LiteralPath $script_ -Raw) -match '(?s)function Invoke-Switch\(\[string\]\$label\) \{\s*\$script:SwitchGroupsOn = \$null; \$script:SwitchGroupsOn = Get-SidebarGroupsOn')

  # 2. marker acknowledgment: pin state alone with the switch off; both state files with it on
  $SeatRoot = Join-Path $root 'seats'
  New-Item -ItemType Directory -Path $SeatRoot -Force | Out-Null
  '{"version":2,"gen":"g","pins":{},"seats":{"C":{"dep":"d1"}}}' | Set-Content -LiteralPath (Join-Path $SeatRoot '.sidebar-sync-state.json')
  '{ "sidebarGroups": false }' | Set-Content -LiteralPath $script:RotatorLocalJson
  Check 'OFF: a marker the pin state recorded is acknowledged without any group state (exactly PR 1)' (Test-DepAcknowledged 'C' 'd1')
  Check 'OFF: another dep is not acknowledged' (-not (Test-DepAcknowledged 'C' 'd2'))
  Check 'OFF: an empty dep is never acknowledged' (-not (Test-DepAcknowledged 'C' ''))
  '{ "sidebarGroups": true }' | Set-Content -LiteralPath $script:RotatorLocalJson
  Check 'ON: the pin state alone is not enough (no group state yet)' (-not (Test-DepAcknowledged 'C' 'd1'))
  '{"version":1,"head":0,"ops":[],"cursor":{},"deferred":{},"gdeps":{"C":"d0"},"gids":{},"names":{},"dead":{},"gobs":{}}' | Set-Content -LiteralPath (Join-Path $SeatRoot '.sidebar-groups-state.json')
  Check 'ON: a group state that acknowledges an OLDER marker does not acknowledge this one' (-not (Test-DepAcknowledged 'C' 'd1'))
  '{"version":1,"head":0,"ops":[],"cursor":{},"deferred":{},"gdeps":{"C":"d1"},"gids":{},"names":{},"dead":{},"gobs":{}}' | Set-Content -LiteralPath (Join-Path $SeatRoot '.sidebar-groups-state.json')
  Check 'ON: both state files acknowledge it' (Test-DepAcknowledged 'C' 'd1')
  '{"version":2,"gen":"g","pins":{},"seats":{}}' | Set-Content -LiteralPath (Join-Path $SeatRoot '.sidebar-sync-state.json')
  Check 'ON: a group acknowledgment without the pin one is not enough' (-not (Test-DepAcknowledged 'C' 'd1'))

  # 3. the script text: the stage and the verify pass --groups only through the switch, and the example file ships it off
  $src = Get-Content -LiteralPath $script_ -Raw
  Check 'stage and verify add --groups only behind Get-SidebarGroupsOn' (([regex]::Matches($src, "if \(Get-SidebarGroupsOn\) \{ \`$argv \+= '--groups' \}")).Count -eq 2)
  $ex = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'rotator.local.example.json') -Raw | ConvertFrom-Json -AsHashtable
  Check 'rotator.local.example.json carries sidebarGroups, default false' ($ex.ContainsKey('sidebarGroups') -and $ex['sidebarGroups'] -eq $false)

  # 4. Load the journey's checking functions only. Never dot-source the interactive journey itself.
  $journey = Join-Path $PSScriptRoot 'journey-sidebar-groups.ps1'
  $errors = $null
  $ast = [System.Management.Automation.Language.Parser]::ParseFile($journey, [ref]$null, [ref]$errors)
  if ($errors) { throw ($errors -join '; ') }
  foreach ($fn in 'Wait-Verify', 'Check-Switch', 'Test-Row', 'GroupsText', 'GroupsDetail', 'G', 'Rel-Order', 'Test-Step2Move', 'Test-HasSection', 'Test-InNoGroup') {
    $def = $ast.Find({ param($node) $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $fn }, $false)
    . ([scriptblock]::Create($def.Extent.Text))
  }
  # the result rows go into a PUBLIC PR comment: only the Journey test groups, and member counts, never other titles
  $snap = [pscustomobject]@{ seat = 'C'; groups = @(
      [pscustomobject]@{ name = 'Journey A'; members = @('my private title'); member_cli = @('cli-1'); pos = 0 },
      [pscustomobject]@{ name = 'Taxes 2026'; members = @('secret session'); member_cli = @('cli-2', 'cli-3'); pos = 1 },
      [pscustomobject]@{ name = 'journey a'; members = @(); member_cli = @(); pos = 2 },
      [pscustomobject]@{ name = 'Journey to Rome'; members = @('trip'); member_cli = @('cli-4'); pos = 3 }) }
  $det = GroupsDetail $snap
  Check 'journey: a result row names the Journey groups with member COUNTS only (no unrelated group or session title)' ($det -ceq 'Journey A[1 sessions]; journey a[0 sessions]' -and $det -notmatch 'private|secret|Taxes|Rome') $det
  Check 'journey: Rel-Order reads the relative order of two groups (first above second, or the reverse; a missing group is $null)' ((Rel-Order $snap 'Journey A' 'journey a') -eq 'first' -and (Rel-Order $snap 'journey a' 'Journey A') -eq 'second' -and $null -eq (Rel-Order $snap 'Journey A' 'nope'))
  Check 'journey: a store that cannot be read puts no error text in a result row' ((GroupsDetail ([pscustomobject]@{ error = 'C:\Users\someone\x: denied' })) -ceq 'no groups could be read from the live store')
  Check 'journey: a store read cleanly with no groups is not called a failed read' ((GroupsDetail ('{"seat":"D","groups":[]}' | ConvertFrom-Json)) -ceq 'the active workspace holds no groups')
  Check 'journey: the prompt text of a seat with no groups says so, and an error stays an error' ((GroupsText ('{"seat":"D","groups":[]}' | ConvertFrom-Json)) -ceq 'no groups' -and (GroupsText ([pscustomobject]@{ error = 'x' })) -ceq 'x' -and (GroupsText $snap) -match '^Journey A\[')
  # step 2: both sides of the move
  $s2 = { param([string[]]$inA, [string[]]$inB) [pscustomobject]@{ groups = @([pscustomobject]@{ name = 'journey a'; members = $inA; member_cli = $inA }, [pscustomobject]@{ name = 'Journey B'; members = $inB; member_cli = $inB }) } }
  # step 3 (a group made elsewhere keeps its section) and step 4 (un-grouped = in no group at all)
  $s3 = { param($sec, $pos) [pscustomobject]@{ groups = @([pscustomobject]@{ name = 'Journey E'; section_name = $sec; pos = $pos }) } }
  Check 'journey step 3: the group with its own section and place passes; without the section, without a place, or missing it fails' ((Test-HasSection (& $s3 'Journey E' 0) 'Journey E') -and -not (Test-HasSection (& $s3 $null $null) 'Journey E') -and -not (Test-HasSection (& $s3 'Journey E' $null) 'Journey E') -and -not (Test-HasSection (& $s3 'Journey E' 0) 'Journey X'))
  Check 'journey step 4: a session in no group passes; one moved to another group fails' ((Test-InNoGroup (& $s2 @('1') @()) '2') -and -not (Test-InNoGroup (& $s2 @('1') @('2')) '2'))
  $jt = Get-Content $journey -Raw
  Check 'journey: both step 3 checks use Test-HasSection; step 4 uses Test-InNoGroup in its prompt loop and in its check; step 1 compares cross-seat ids' (([regex]::Matches($jt, "t = \{ param\(\`$g\) Test-HasSection \`$g 'Journey E' \}")).Count -eq 2 -and $jt.Contains('(Test-InNoGroup $now $gone[0])) { break }') -and $jt.Contains('(Test-InNoGroup $g $cU) }') -and $jt -notmatch 'member_sids')
  Check 'journey step 2: both sessions in the renamed group and Journey B empty passes' (Test-Step2Move (& $s2 @('1', '2') @()) '1' '2')
  Check 'journey step 2: the original member lost fails' (-not (Test-Step2Move (& $s2 @('2') @()) '1' '2'))
  Check 'journey step 2: the moved session still in Journey B fails' (-not (Test-Step2Move (& $s2 @('1', '2') @('2')) '1' '2'))
  Check 'journey step 2: Journey B missing fails' (-not (Test-Step2Move ([pscustomobject]@{ groups = @((& $s2 @('1', '2') @()).groups[0]) }) '1' '2'))
  $work = Join-Path $root 'work'
  $gen = 'g-1'
  $report = Join-Path (New-Item -ItemType Directory -Path (Join-Path $work $gen) -Force).FullName 'verify.txt'
  $clean = "seat C`ngen g-1`ndifferences=0`nLocal Storage: OK`nIndexedDB: OK`nconfig: OK`ngroups: confirmed 2 of 2 workspaces`n"
  $stageFile = Join-Path $work $gen 'result.json'
  $clean | Set-Content -LiteralPath $report -NoNewline
  Check 'journey: a missing stage is not proof of zero edits' (-not (Wait-Verify C $gen).ok)
  foreach ($result in @(
    '{"target":"C","gen":"g-1","status":"skipped","groups_status":"skipped"}',
    '{"target":"C","gen":"g-1","status":"nothing","groups_status":"skipped","not_synced":[]}',
    '{"target":"C","gen":"g-1","status":"synced","groups_status":"skipped","not_synced":[]}',
    '{"target":"C","gen":"g-1","status":"nothing","not_synced":[]}',
    '{"target":"C","gen":"g-1","status":"nothing","groups_status":["complete"],"not_synced":[]}',
    '{"target":"C","gen":"g-1","status":"synced","groups_status":"complete","gerror":"group step failed"}',
    '{"target":"C","gen":"g-1","status":"synced","groups_status":"complete","not_synced":["D"]}',
    '{"target":"C","gen":"g-1","status":"synced","groups_status":"complete","not_synced":[],"groups_redo":["D"]}',
    '{"target":"C","gen":"g-2","status":"nothing","groups_status":"complete"}'
  )) {
    $result | Set-Content -LiteralPath $stageFile
    Check 'journey: no clean verdict on a failed or mismatched stage' (-not (Wait-Verify C $gen).ok) $result
  }
  '{"target":"C","gen":"g-1","status":"nothing","groups_status":"complete","not_synced":[]}' | Set-Content -LiteralPath $stageFile
  foreach ($sep in "`n", "`r`n") {
    $clean.Replace("`n", $sep) | Set-Content -LiteralPath $report -NoNewline
    Check 'journey: a clean report for this generation and seat passes' (Wait-Verify C $gen).ok
  }
  ($clean + 'groups, changed elsewhere: session My tax return is in group Taxes 2026; group Taxes 2026, disputed (the app did not keep it)') | Set-Content -LiteralPath $report -NoNewline
  $w = Wait-Verify C $gen
  Check 'journey: the pasted text of a check holds counts and fixed phrases only, never a title from the report' (-not $w.ok -and $w.text -notmatch 'tax' -and $w.text -match 'differences=0.*2 of 2.*the check says: disputed;.*verify\.txt') $w.text
  ($clean + 'groups, changed elsewhere: group Skipped lessons') | Set-Content -LiteralPath $report -NoNewline
  $w = Wait-Verify C $gen
  Check 'journey: a word in any case that makes the check unclean is named in the pasted text' (-not $w.ok -and $w.text -cmatch 'the check says: skipped;' -and $w.text -notmatch 'lessons') $w.text
  $clean.Replace('seat C', 'seat D') | Set-Content -LiteralPath $report -NoNewline
  $w = Wait-Verify C $gen
  Check 'journey: a check for another seat says so in the pasted text' (-not $w.ok -and $w.text -match 'for another seat or switch') $w.text
  $d = 'DIFFERS (app revert or an edit within 75 s)'
  $pinsOnly = $clean.Replace('differences=0', 'differences=3').Replace('Local Storage: OK', "Local Storage: $d").Replace('IndexedDB: OK', "IndexedDB: $d").Replace('config: OK', "config: $d")
  $pinsOnly | Set-Content -LiteralPath $report -NoNewline
  Check 'journey: pins the app dropped (issue 112) do not spoil the group evidence' (Wait-Verify C $gen).ok
  foreach ($bad in @(
    $pinsOnly.Replace('differences=3', 'differences=4'),      # one more than the pin stores: a group difference
    $clean.Replace('differences=0', 'differences=2'),
    $clean.Replace('differences=0', 'differences=01'),
    $clean.Replace('differences=0', 'differences=-'),
    $clean.Replace('differences=0', "differences=1`ndifferences=0"),
    $clean.Replace('seat C', 'seat C-old'),
    $clean.Replace('gen g-1', 'gen g-1-old'),
    $clean.Replace('2 of 2', '1 of 2'),
    $clean.Replace('2 of 2', '0 of 0'),
    ($clean + 'groups, disputed (the app did not keep it; not sent again): group X'),
    ($clean + 'groups, did not reach the server; redo it: group Y'),
    ($clean + 'groups: workspace A is not in the live store yet; not confirmed'),
    ($clean + 'groups: the stash pair was installed; the log position did not move'),
    ($clean + 'groups: the log position could not be saved (busy)')
  )) {
    $bad | Set-Content -LiteralPath $report -NoNewline
    Check 'journey: no clean verdict on a mismatched or dirty report' (-not (Wait-Verify C $gen).ok) $bad
  }
  & {
    function Wait-Taken { @{ seat = 'C'; groups = @('before') } }
    function Incomplete { $script:tooLate = $true }
    $script:tooLate = $false
    $clean | Set-Content -LiteralPath $report -NoNewline
    $null = Check-Switch C $gen @()
    Check 'journey: a report already published when the first snapshot arrives is too late' $script:tooLate

    Remove-Item -LiteralPath $report
    function Start-Sleep { $clean | Set-Content -LiteralPath $report -NoNewline }
    function Get-Groups { @{ seat = 'C'; groups = @('after') } }
    function Record($name, $ok) { if ($name -like '*at launch*') { $script:launch = $ok } }
    $script:launch = $null
    $null = Check-Switch C $gen @(@{ n = 'edited'; t = { param($g) $g.groups -contains 'after' } })
    Check 'journey: no replacing a failed launch with a passing snapshot after publication' ($script:launch -eq $false)
  }

  # One process path query is enough. A later failure must not hide a running desktop app.
  & {
    $script:reads = 0
    function Get-Process { [pscustomobject]@{ Id = 7; HasExited = $false } }
    function Get-ProcPath { if (++$script:reads -eq 1) { 'C:\AnthropicClaude\app-1.2.3\claude.exe' } }
    Check 'process guard: classify the same path that was checked' (@(Get-AppProcs).Count -eq 1 -and $script:reads -eq 1)
  }
}
finally {
  Get-ChildItem Env: | Where-Object { -not $_.Name.StartsWith('=') -and -not $envSnap.ContainsKey($_.Name) } | ForEach-Object { Remove-Item "Env:\$($_.Name)" -ErrorAction SilentlyContinue }
  foreach ($k in $envSnap.Keys) { Set-Item "Env:\$k" $envSnap[$k] }
  Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
}
if ($fail) { Write-Host "`n$fail FAILED" -ForegroundColor Red; exit 1 }
Write-Host "`ntest-sidebar-groups-rotator: all checks passed" -ForegroundColor Green
