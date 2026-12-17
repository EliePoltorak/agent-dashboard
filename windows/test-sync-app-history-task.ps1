# Exercise the scheduled launcher in a fresh profile, never the registered task.
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false   # failure statuses are the subject of the test
$root = Join-Path ([IO.Path]::GetTempPath()) "history task's [fixture] $([guid]::NewGuid())"
$task = Join-Path $root 'sync-app-history-task.ps1'
$vbs = Join-Path $root 'sync-app-history-hidden.vbs'
$sync = Join-Path $root 'sync-app-history.ps1'
$originalHome, $originalApp = $env:USERPROFILE, $env:APPDATA

function Check-Task([string]$name, [int]$expected) {
  if ($IsWindows) {
    & cscript.exe //B //NoLogo $vbs
  } else {
    & (Join-Path $PSHOME 'pwsh') -NoProfile -NonInteractive -File $task 2>$null
  }
  if ($LASTEXITCODE -ne $expected) { throw "$name returned $LASTEXITCODE, expected $expected" }
  "PASS $name ($expected)"
}

try {
  $env:USERPROFILE = Join-Path $root 'home'
  $env:APPDATA = Join-Path $root 'app'
  $config = Join-Path $env:USERPROFILE '.claude'
  $index = Join-Path $env:APPDATA 'Claude/claude-code-sessions'
  [void][IO.Directory]::CreateDirectory($config)
  [void][IO.Directory]::CreateDirectory($index)
  foreach ($file in $task, $vbs, $sync) {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot (Split-Path $file -Leaf)) -Destination $file
  }

  # Real configuration checks, including two normal returns that -Quiet used to hide.
  $setting = Join-Path $config 'history-sync-workspace.txt'
  Check-Task 'missing setting' 1
  [IO.File]::WriteAllBytes($setting, [byte[]](0xC3, 0x28))
  Check-Task 'invalid UTF-8' 1
  if ($IsWindows) {
    Set-Content -LiteralPath $setting -Value 'C:\test'
    Check-Task 'no transcripts' 2
    $project = Join-Path $config 'projects/C--test'
    [void][IO.Directory]::CreateDirectory($project)
    Set-Content -LiteralPath (Join-Path $project "$([guid]::NewGuid()).jsonl") -Value '{}'
    Check-Task 'no matching app record' 3
  }

  # Also test both normal returns off Windows and the alternate unreadable-record diagnostic.
  foreach ($case in @(
    @{ code = 2; line = 'no transcripts for C:\test' },
    @{ code = 3; line = 'no app record on any seat has workspace C:\test' },
    @{ code = 3; line = 'no readable app record on any seat has workspace C:\test' },
    @{ code = 0; line = 'added 0, cloned 0, retitled 0 record(s)' }
  )) {
    Set-Content -LiteralPath $sync -Value @(
      'param([switch]$NoWait)'
      'if (-not $NoWait) { throw "expected -NoWait" }'
      "'$($case.line)'"
    )
    Check-Task $case.line $case.code
  }
  Set-Content -LiteralPath $sync -Value "Write-Warning 'another history sync is still running'; return"
  Check-Task 'busy lock is an intentional skip' 0
  Set-Content -LiteralPath $sync -Value "Start-Sleep -Milliseconds 150; exit 17"
  Check-Task 'wait for child and preserve its exit code' 17
} finally {
  $env:USERPROFILE, $env:APPDATA = $originalHome, $originalApp
  if (Test-Path -LiteralPath $root) { Remove-Item -LiteralPath $root -Recurse -Force }
}
