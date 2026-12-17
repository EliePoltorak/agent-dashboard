# Pass 2 must not duplicate a known unreadable app record, even while flags
# are skipped. A filename without a seat-local baseline is not an identity.
$ErrorActionPreference = 'Stop'
$sync = if ($args[0]) { $args[0] } else { Join-Path $PSScriptRoot 'sync-app-history.ps1' }
$root = Join-Path ([IO.Path]::GetTempPath()) "history-identity-$([guid]::NewGuid())"
$priorHome, $priorApp = $env:USERPROFILE, $env:APPDATA
$cwd = 'C:\history-sync-fixture\repo'
$ok = $false

function New-Transcript {
  $id = [guid]::NewGuid().ToString()
  $lines = @('{"type":"user","message":{"role":"user","content":"Work on the fixture"}}')
  for ($i = 0; $i -lt 7; $i++) {
    $lines += '{"type":"assistant","uuid":"' + [guid]::NewGuid().ToString() + '","message":{"role":"assistant","stop_reason":"end_turn","content":[{"type":"text","text":"Fixture response"}]}}'
  }
  Set-Content -LiteralPath (Join-Path $project "$id.jsonl") -Value $lines
  $id
}
function New-Record($folder, $cli, $parent = $null) {
  $sid = "local_$([guid]::NewGuid())"
  $file = Join-Path $folder "$sid.json"
  $record = @{sessionId = $sid; cliSessionId = $cli; cwd = $cwd; originCwd = $cwd; title = 'Fixture title'; isArchived = $false}
  if ($parent) { $record.spawnedFrom = @{sessionId = $parent}; $record.startChain = @{firstSessionId = $parent; depth = 1} }
  $record | ConvertTo-Json -Compress | Set-Content -LiteralPath $file -NoNewline
  $file
}
function Read-Seat($folder, $cli) {
  foreach ($f in Get-ChildItem -LiteralPath $folder -Filter 'local_*.json') {
    try { $j = Get-Content -LiteralPath $f.FullName -Raw | ConvertFrom-Json } catch { continue }
    if ($j.cliSessionId -eq $cli) { $j }
  }
}
function Check($name, $condition) {
  if (-not $condition) { throw $name }
  "PASS $name"
}
function Sync-Fixture([switch]$Open, [switch]$Preview) {
  & $sync -Cwd $cwd -AssumeAppClosed:(-not $Open) -AssumeAppRunning:$Open -MaxAgeDays 0 -DryRun:$Preview -NoWait
}

try {
  $env:USERPROFILE = Join-Path $root 'home'
  $env:APPDATA = Join-Path $root 'app'
  $project = Join-Path $env:USERPROFILE '.claude/projects/C--history-sync-fixture-repo'
  $index = Join-Path $env:APPDATA 'Claude/claude-code-sessions'
  $seatA, $seatB, $seatC = @('A', 'B', 'C' | ForEach-Object { Join-Path $index "$_/workspace" })
  foreach ($dir in $project, $seatA, $seatB) { [void][IO.Directory]::CreateDirectory($dir) }

  $parent = New-Transcript
  $aParent = New-Record $seatA $parent
  $bParent = New-Record $seatB $parent
  $statePath = Join-Path $env:USERPROFILE '.claude-app-seats/.flag-state.json'
  Sync-Fixture
  $saved = Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json -AsHashtable
  Check 'baseline has both distinct record paths for the same CLI session' (@($saved.cli.Keys | Where-Object { $saved.cli[$_] -eq $parent }).Count -eq 2)

  $original = [IO.File]::ReadAllBytes($bParent)
  [IO.File]::WriteAllBytes($bParent, [byte[]]@())
  [void][IO.Directory]::CreateDirectory($seatC)
  $unknown = Join-Path $seatC (Split-Path -Leaf $bParent)
  Set-Content -LiteralPath $unknown 'unknown unreadable record' -NoNewline
  $other = New-Transcript
  $null = New-Record $seatA $other
  $child = New-Transcript
  $null = New-Record $seatA $child ([IO.Path]::GetFileNameWithoutExtension($aParent))

  $stateHash = (Get-FileHash -LiteralPath $statePath).Hash
  Sync-Fixture -Open -Preview
  Check 'preview changed no seat records' (@(Get-ChildItem -LiteralPath $seatB -File -Filter '*.json').Count -eq 1)
  $heldWarnings = @(Sync-Fixture -Open 3>&1 | Where-Object { $_ -is [System.Management.Automation.WarningRecord] -and $_.Message.Contains("this session's copy is held") })
  Check 'app-open sync warns once at the known held path, not the same filename on another seat' ($heldWarnings.Count -eq 1 -and $heldWarnings[0].Message.Contains($bParent))
  Check 'flag baseline is unchanged while the app is open' ((Get-FileHash -LiteralPath $statePath).Hash -eq $stateHash)
  Check 'known empty file is left alone and no duplicate parent is made' ((Get-Item -LiteralPath $bParent).Length -eq 0 -and @(Read-Seat $seatB $parent).Count -eq 0)
  Check 'child waits for the unreadable parent to recover' (@(Read-Seat $seatB $child).Count -eq 0)
  Check 'a different session is still copied on the same seat' (@(Read-Seat $seatB $other).Count -eq 1)
  Check 'same filename on another seat does not imply a session identity' (@(Read-Seat $seatC $parent).Count -eq 1 -and (Get-Content -LiteralPath $unknown -Raw) -eq 'unknown unreadable record')

  [IO.File]::WriteAllBytes($bParent, $original)
  Sync-Fixture
  Check 'restored record is the only parent on its seat' (@(Read-Seat $seatB $parent).Count -eq 1)
  $copiedChild = @(Read-Seat $seatB $child)
  Check 'child now links to its own seat parent' ($copiedChild.Count -eq 1 -and $copiedChild[0].spawnedFrom.sessionId -eq [IO.Path]::GetFileNameWithoutExtension($bParent))
  $ok = $true
} finally {
  $env:USERPROFILE, $env:APPDATA = $priorHome, $priorApp
  if ($ok) { Remove-Item -LiteralPath $root -Recurse -Force }
  else { "Fixture kept: $root" }
}
