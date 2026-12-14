<#
test-sidebar-groups-rotator.ps1 — the rotator's part of the sidebar GROUPS sync (agent-dashboard #10, PR 2), against a temp seat root. Nothing real is read, closed or launched.

  pwsh -NoProfile -File windows/test-sidebar-groups-rotator.ps1

Covers: the machine-local switch (rotator.local.json "sidebarGroups", default off), the `--groups` argument of the stage and the verify, and the rule that with the
switch OFF a departure marker is acknowledged by the pin state alone (exactly the pin sync), with it ON by both state files.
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
}
finally {
  Get-ChildItem Env: | Where-Object { -not $_.Name.StartsWith('=') -and -not $envSnap.ContainsKey($_.Name) } | ForEach-Object { Remove-Item "Env:\$($_.Name)" -ErrorAction SilentlyContinue }
  foreach ($k in $envSnap.Keys) { Set-Item "Env:\$k" $envSnap[$k] }
  Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
}
if ($fail) { Write-Host "`n$fail FAILED" -ForegroundColor Red; exit 1 }
Write-Host "`ntest-sidebar-groups-rotator: all checks passed" -ForegroundColor Green
