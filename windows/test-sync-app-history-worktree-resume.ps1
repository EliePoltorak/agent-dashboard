# Worktree resume fixtures: no real transcripts, accounts, or app process.
$ErrorActionPreference = 'Stop'
$sync = if ($args[0]) { $args[0] } else { Join-Path $PSScriptRoot 'sync-app-history.ps1' }
$root = Join-Path ([IO.Path]::GetTempPath()) "history-worktree-$([guid]::NewGuid())"
$priorHome, $priorApp = $env:USERPROFILE, $env:APPDATA
$repo = 'C:\history-sync-fixture\repo'
$tree = "$repo\.claude\worktrees\side-a"
$otherTree = "$repo\.claude\worktrees\side-b"
$alias = "$repo\.claude\worktrees\side.a"
$ok = $false

function Id { [guid]::NewGuid().ToString() }
function Event($id, $parent, $cwd, $type = 'assistant') {
  [ordered]@{parentUuid = $parent; type = $type; uuid = $id; cwd = $cwd
    message = @{role = $type; stop_reason = 'end_turn'; content = @(@{type = 'text'; text = 'Fixture turn'})}}
}
function Transcript($cwd, $cli, $events, [int]$age = 40) {
  $dir = Join-Path $env:USERPROFILE ('.claude/projects/' + ($cwd -creplace '[^A-Za-z0-9]', '-'))
  [void][IO.Directory]::CreateDirectory($dir)
  $path = Join-Path $dir "$cli.jsonl"
  $events | ForEach-Object { $_ | ConvertTo-Json -Compress -Depth 6 } | Set-Content -LiteralPath $path
  (Get-Item -LiteralPath $path).LastWriteTimeUtc = [DateTime]::UtcNow.AddMinutes(-$age)
}
function Record($dir, $cwd, $cli, $turn, [int]$n = 1) {
  $sid = "local_$(Id)"
  $path = Join-Path $dir "$sid.json"
  @{sessionId = $sid; cliSessionId = $cli; cwd = $cwd; originCwd = $repo; title = 'Fixture title';
    isArchived = $false; lastAssistantUuid = $turn; completedTurns = $n; lastActivityAt = 100; writtenBranches = @($sid);
    spawnedFrom = @{sessionId = 'local_fixture_parent'; sideSession = $true}} |
    ConvertTo-Json -Compress | Set-Content -LiteralPath $path -NoNewline
  $path
}
function Read-RecordFixture($path) { Get-Content -LiteralPath $path -Raw | ConvertFrom-Json }
function Check($name, $condition) {
  if (-not $condition) { throw $name }
  "PASS $name"
}

try {
  $env:USERPROFILE = Join-Path $root 'home'
  $env:APPDATA = Join-Path $root 'app'
  $index = Join-Path $env:APPDATA 'Claude/claude-code-sessions'
  $seatA, $seatB = @('A', 'B' | ForEach-Object { Join-Path $index "$_/workspace" })
  foreach ($dir in $seatA, $seatB) { [void][IO.Directory]::CreateDirectory($dir) }

  # Same session id in the repo and two worktrees, all with different tips.
  $cli, $rootTurn, $repoTip, $treeTurn, $treeTip, $otherTip = 1..6 | ForEach-Object { Id }
  Transcript $repo $cli @((Event $rootTurn $null $repo), (Event $repoTip $rootTurn $repo))
  $user = Id
  Transcript $tree $cli @((Event $treeTurn $rootTurn $tree), (Event $user $treeTurn $tree 'user'), (Event $treeTip $user $tree))
  Transcript $otherTree $cli @((Event $treeTurn $rootTurn $otherTree), (Event $otherTip $treeTurn $otherTree)) 20
  $repoStale = Record $seatA $repo $cli $rootTurn
  $null = Record $seatB $repo $cli $repoTip 2
  $treeStale = Record $seatA $tree.ToLowerInvariant() $cli $treeTurn
  $null = Record $seatB $tree $cli $treeTip 3
  $otherStale = Record $seatA $otherTree $cli $treeTurn
  $null = Record $seatB $otherTree $cli $otherTip 4

  # Same encoded path, but the log does not prove either aliased record belongs to it.
  $collision, $a1, $a2 = 1..3 | ForEach-Object { Id }
  Transcript $tree $collision @((Event $a1 $null $tree), (Event $a2 $a1 $tree))
  $aliased = Record $seatA $alias $collision $a1
  $null = Record $seatB $alias $collision $a2 2

  # An earlier assistant turn at the same cwd can be a sibling rather than an ancestor.
  $fork, $base, $side, $tip = 1..4 | ForEach-Object { Id }
  Transcript $tree $fork @((Event $base $null $tree), (Event $side $base $tree), (Event $tip $base $tree))
  $forked = Record $seatA $tree $fork $side
  $null = Record $seatB $tree $fork $tip 2

  # An array containing assistant is not a scalar transcript event kind.
  $bad, $badRoot, $badTip = 1..3 | ForEach-Object { Id }
  $badEvent = Event $badTip $badRoot $tree
  $badEvent.type = @('assistant')
  Transcript $tree $bad @((Event $badRoot $null $tree), $badEvent)
  $badStale = Record $seatA $tree $bad $badRoot
  $null = Record $seatB $tree $bad $badTip 2

  # A one-element array coerces to its member when cast to string. It must not
  # be treated as a scalar resume UUID and then copied to another seat as an array.
  $shape, $s1, $s2 = 1..3 | ForEach-Object { Id }
  Transcript $tree $shape @((Event $s1 $null $tree), (Event $s2 $s1 $tree))
  $shapeStale = Record $seatA $tree $shape $s1
  $shapeSource = Record $seatB $tree $shape $s2 2
  $j = Read-RecordFixture $shapeSource
  $j.lastAssistantUuid = @($s2)
  $j | ConvertTo-Json -Compress -Depth 6 | Set-Content -LiteralPath $shapeSource -NoNewline

  # Nested keys are decoys. Duplicate top-level identity keys, including an
  # escaped spelling of the same key, are not proof of an unambiguous event.
  $dupe, $d1, $d2 = 1..3 | ForEach-Object { Id }
  Transcript $tree $dupe @((Event $d1 $null $tree), (Event $d2 $d1 $tree))
  $dir = Join-Path $env:USERPROFILE ('.claude/projects/' + ($tree -creplace '[^A-Za-z0-9]', '-'))
  $dupePath = Join-Path $dir "$dupe.jsonl"
  $dupLine = '{"type":"assistant","uuid":"'+$d2+'","parentUuid":"'+$d1+'","cwd":"other","c\u0077d":'+(ConvertTo-Json $tree -Compress)+'}'
  Add-Content -LiteralPath $dupePath $dupLine
  (Get-Item -LiteralPath $dupePath).LastWriteTimeUtc = [DateTime]::UtcNow.AddMinutes(-40)
  $dupeStale = Record $seatA $tree $dupe $d1
  $null = Record $seatB $tree $dupe $d2 2

  $decoy, $n1, $n2 = 1..3 | ForEach-Object { Id }
  $nested = Event $n2 $n1 $tree 'user'
  $nested.message = Event $n2 $n1 $tree
  Transcript $tree $decoy @((Event $n1 $null $tree), $nested)
  $decoyStale = Record $seatA $tree $decoy $n1
  $null = Record $seatB $tree $decoy $n2 2

  # An old, worktree-only session is not auto-archived even after it is reconciled.
  $old, $o1, $o2 = 1..3 | ForEach-Object { Id }
  Transcript $otherTree $old @((Event $o1 $null $otherTree), (Event $o2 $o1 $otherTree)) (20 * 1440)
  $oldStale = Record $seatA $otherTree $old $o1
  $null = Record $seatB $otherTree $old $o2 2
  $original = Read-RecordFixture $treeStale
  $hash = (Get-FileHash -LiteralPath $treeStale).Hash

  & $sync -Cwd $repo -AssumeAppClosed -DryRun
  Check 'preview leaves the worktree record untouched' ((Get-FileHash -LiteralPath $treeStale).Hash -eq $hash)
  & $sync -Cwd $repo -AssumeAppRunning
  Check 'an open app leaves the worktree record untouched' ((Get-FileHash -LiteralPath $treeStale).Hash -eq $hash)
  & $sync -Cwd $repo -AssumeAppClosed

  Check 'repo still uses its own tip, not a newer worktree copy' ((Read-RecordFixture $repoStale).lastAssistantUuid -eq $repoTip)
  $after = Read-RecordFixture $treeStale
  Check 'stale worktree catches up through its own user and assistant chain' ($after.lastAssistantUuid -eq $treeTip -and $after.completedTurns -eq 3)
  Check 'lease metadata, links, exact cwd spelling and ids stay local' ($after.sessionId -eq $original.sessionId -and
    $after.cwd -ceq $original.cwd -and $after.spawnedFrom.sessionId -eq $original.spawnedFrom.sessionId -and
    $after.writtenBranches[0] -eq $original.writtenBranches[0])
  Check 'other worktree for the same session uses its own tip' ((Read-RecordFixture $otherStale).lastAssistantUuid -eq $otherTip)
  Check 'encoding collision does not establish cwd identity' ((Read-RecordFixture $aliased).lastAssistantUuid -eq $a1)
  Check 'a sibling branch is not an earlier turn of the tip chain' ((Read-RecordFixture $forked).lastAssistantUuid -eq $side)
  Check 'a malformed event kind is not evidence of an assistant tip' ((Read-RecordFixture $badStale).lastAssistantUuid -eq $badRoot)
  Check 'array-valued source resume UUID never overwrites a scalar pointer' ((Read-RecordFixture $shapeStale).lastAssistantUuid -ceq $s1)
  Check 'duplicate escaped top-level identity keys are inconclusive' ((Read-RecordFixture $dupeStale).lastAssistantUuid -ceq $d1)
  Check 'nested message fields never establish a transcript tip' ((Read-RecordFixture $decoyStale).lastAssistantUuid -ceq $n1)
  $oldAfter = Read-RecordFixture $oldStale
  Check 'old worktree-only session refreshed without bringing it into auto-archive' ($oldAfter.lastAssistantUuid -eq $o2 -and -not $oldAfter.isArchived)
  Check 'no new record was needed' (@(Get-ChildItem -LiteralPath $index -Recurse -Filter 'local_*.json').Count -eq 20)
  # Force an edit during backup, after the group's initial snapshot check.
  # The real replacement path must recheck both the transcript and source.
  foreach ($change in 'transcript','source') {
    $race, $r1, $r2 = 1..3 | ForEach-Object { Id }
    Transcript $tree $race @((Event $r1 $null $tree), (Event $r2 $r1 $tree))
    $raceDest = Record $seatA $tree $race $r1
    $raceSrc  = Record $seatB $tree $race $r2 2
    $changedFile = if ($change -eq 'source') { $raceSrc } else { Join-Path $dir "$race.jsonl" }
    $fired = @{ yes = $false }
    & {
      function Copy-Item([string]$LiteralPath, [string]$Destination, [switch]$Force) {
        Microsoft.PowerShell.Management\Copy-Item @PSBoundParameters
        if (-not $fired.yes -and $LiteralPath -eq $raceDest) {
          [IO.File]::AppendAllText($changedFile, ' ')
          $fired.yes = $true
        }
      }
      & $sync -Cwd $repo -AssumeAppClosed
    }
    Check "$change changed during backup: destination stays untouched" ($fired.yes -and (Read-RecordFixture $raceDest).lastAssistantUuid -ceq $r1)
  }
  $ok = $true
} finally {
  $env:USERPROFILE, $env:APPDATA = $priorHome, $priorApp
  if ($ok) { Remove-Item -LiteralPath $root -Recurse -Force }
  else { "Fixture kept: $root" }
}
