# Offline regression tests: exercise the real state helpers and top-level loop under a temporary
# profile. No live account files, crypto, network functions or scheduled tasks are loaded.
$ErrorActionPreference = 'Stop'
$source = [IO.File]::ReadAllText((Join-Path $PSScriptRoot 'claude-app-seat-keepalive.ps1'))
$errors = $null
$tree = [Management.Automation.Language.Parser]::ParseInput($source, [ref]$null, [ref]$errors)
if ($errors) { throw $errors[0] }
$helpers = $tree.EndBlock.Statements | Where-Object {
  $_ -is [Management.Automation.Language.FunctionDefinitionAst] -and $_.Name -in 'Read-State','Save-State','Enter-SeatLock','Write-Log'
}
$run = @($tree.EndBlock.Statements | Where-Object { $_ -is [Management.Automation.Language.TryStatementAst] })
if ($helpers.Count -ne 4 -or $run.Count -ne 1) { throw 'keepalive entry point or helpers changed' }
$defs = ($helpers | ForEach-Object { $_.Extent.Text }) -join "`n"
. ([scriptblock]::Create($defs))

$root = Join-Path ([IO.Path]::GetTempPath()) ('keepalive test ' + [guid]::NewGuid().ToString('N'))
$SeatRoot = Join-Path $root 'seats'
$StatePath = Join-Path $SeatRoot '.keepalive-state.json'
$Utf8NoBom = [Text.UTF8Encoding]::new($false)
$child = Join-Path $root 'fixture.ps1'
function Check($ok, $message) { if (-not $ok) { throw $message } }
function Fixture($name, $mode) {
  $dir = Join-Path $SeatRoot $name
  [void][IO.Directory]::CreateDirectory($dir)
  [IO.File]::WriteAllText((Join-Path $dir 'owner-uuid.txt'), $name)
  [IO.File]::WriteAllText((Join-Path $dir 'config.json'), (@{'oauth:tokenCacheV2'=$mode} | ConvertTo-Json))
}
function Run([int]$rc, [string]$line, [string[]]$options = @()) {
  $log = & (Join-Path $PSHOME 'pwsh') -NoProfile -File $child @options 2>&1 | Out-String
  Check ($LASTEXITCODE -eq $rc -and $log -match $line) "expected $rc / $line; got $LASTEXITCODE / $log"
}
try {
  [void][IO.Directory]::CreateDirectory($SeatRoot)
  Check ((Read-State) -is [Collections.IDictionary]) 'missing state'
  foreach ($raw in '', '  ', '{', 'null', 'false', '0', '"text"', '[]', '[{"key":1}]') {
    [IO.File]::WriteAllText($StatePath, $raw)
    $map = Read-State
    Check ($map -is [Collections.IDictionary] -and $map.Count -eq 0) "invalid state accepted: [$raw]"
    $map['test'] = 1
  }
  Save-State @{ original = @{ result = 'ok' } }
  Check ((Read-State).original.result -eq 'ok') 'valid nested state lost'
  $before = [IO.File]::ReadAllText($StatePath)
  $deep = @{}; 1..8 | ForEach-Object { $deep = @{ nested = $deep } }
  $refused = $false
  try { Save-State $deep } catch { $refused = $true }
  Check ($refused -and [IO.File]::ReadAllText($StatePath) -ceq $before) 'failed save destroyed the previous state'

  $fake = @'
param([switch]$DryRun, [switch]$Status)
$ErrorActionPreference = 'Stop'
$AppDir = $PSScriptRoot
$SeatRoot = Join-Path $PSScriptRoot 'seats'
$StatePath = Join-Path $SeatRoot '.keepalive-state.json'
$LockPath = Join-Path $SeatRoot '.lock'
$LogPath = Join-Path $SeatRoot '.log'
$BackupRoot = Join-Path $PSScriptRoot 'backups'
$Utf8NoBom = [Text.UTF8Encoding]::new($false)
$LongLivedDays = 60; $EveryDays = 2
function Get-AppKey { return 0 }
function Get-TokId($s) { $s }
function Split-CacheKey { @{ client='fixture1'; scope='test' } }
function Unprotect-Blob($key, $blob) {
  if ($blob -eq 'read-error') { throw 'fixture read error' }
  if ($blob -eq 'saved') { return $script:written }
  @{ test = @{ refreshToken=$blob; expiresAt=1000 } } | ConvertTo-Json
}
function Protect-Blob($key, $text) {
  if ($text.Contains('write-error')) { throw 'fixture write error' }
  $script:written = $text; 'saved'
}
function Invoke-Refresh($ck, $entry) {
  switch ($entry.refreshToken) {
    'http-error' { return @{ StatusCode=503; Content='{}' } }
    'empty-ok'   { return @{ StatusCode=200; Content='{}' } }
    'dead'       { return @{ StatusCode=400; Content='{"error":"invalid_grant"}' } }
    'exception'  { throw 'fixture error' }
    default      { return @{ StatusCode=200; Content='{"access_token":"fixture","expires_in":600}' } }
  }
}
function Get-ErrCode { 'fixture' }
'@
  [IO.File]::WriteAllText($child, ($fake, $defs, $source.Substring($run[0].Extent.StartOffset) -join "`n"))
  [IO.File]::WriteAllText((Join-Path $root 'config.json'), '{"lastKnownAccountUuid":"live"}')
  Fixture live 'read-error'
  Run 0 'LIVE - skipped'
  Fixture A 'success'
  [IO.File]::WriteAllText($StatePath, '')
  Run 0 'last keepalive: never' @('-Status')
  Run 0 'DRY-RUN' @('-DryRun')
  Check ((Get-Item -LiteralPath $StatePath -Force).Length -eq 0) 'read-only modes rewrote state'
  Run 0 'snapshot updated'
  Check ((Read-State)['A|test'].result -eq 'ok') 'first save after zero-byte file'
  foreach ($mode in 'read-error','http-error','empty-ok','exception','write-error','dead') {
    [IO.File]::WriteAllText($StatePath, '{}')
    Fixture A $mode
    Run 1 'ERROR|DEAD'
    Check ((Read-State)['A|test'].result -ne 'ok') "$mode incorrectly marked successful"
  }
  Fixture A 'read-error'
  Fixture B 'success'
  Run 0 'snapshot updated'
  Check ((Read-State)['B|test'].result -eq 'ok') 'partial success not saved'
  [IO.File]::Delete($StatePath)
  [void][IO.Directory]::CreateDirectory($StatePath)   # fail the final rename
  Run 1 'run aborted'
  Check ([IO.Directory]::GetFiles($SeatRoot, '*.tmp').Count -eq 0) 'state temp file leaked'

  if ($IsWindows -and (Get-Command cscript.exe -ErrorAction SilentlyContinue)) {
    $wrapper = Join-Path $root 'app-seat-keepalive-hidden.vbs'
    Copy-Item (Join-Path $PSScriptRoot 'app-seat-keepalive-hidden.vbs') $wrapper
    [IO.File]::WriteAllText((Join-Path $root 'claude-app-seat-keepalive.ps1'), 'exit 17')
    & cscript.exe //nologo $wrapper
    Check ($LASTEXITCODE -eq 17) 'scheduled task wrapper discarded the child exit code'

    # Force a missing executable in the disposable copy; no system PATH or scheduler changes.
    $launcher = [IO.File]::ReadAllText($wrapper)
    $missing = 'missing-' + [guid]::NewGuid().ToString('N') + '.exe'
    $missingLauncher = $launcher.Replace('shell.Run("pwsh ', ('shell.Run("' + $missing + ' '))
    Check ($missingLauncher -cne $launcher) 'could not isolate the missing-executable path'
    [IO.File]::WriteAllText($wrapper, $missingLauncher)
    $diagnostic = & cscript.exe //nologo $wrapper 2>&1 | Out-String
    Check ($LASTEXITCODE -eq 1 -and [string]::IsNullOrWhiteSpace($diagnostic)) 'failed launch was not reported quietly'
  }
  Write-Host 'app-seat keepalive offline tests passed'
} finally {
  if ([IO.Directory]::Exists($root)) { [IO.Directory]::Delete($root, $true) }
}
