# Offline regression tests: exercise the real state helpers and top-level loop under a temporary
# profile. No live account files, crypto, network functions or scheduled tasks are loaded.
# The parts share nothing (own temp folder), so they can run at the same time: -Part loop, -Part save.
param([ValidateSet('all','loop','save')][string]$Part = 'all')
$ErrorActionPreference = 'Stop'
$source = [IO.File]::ReadAllText((Join-Path $PSScriptRoot 'claude-app-seat-keepalive.ps1'))
$errors = $null
$tree = [Management.Automation.Language.Parser]::ParseInput($source, [ref]$null, [ref]$errors)
if ($errors) { throw $errors[0] }
$helpers = $tree.EndBlock.Statements | Where-Object {
  $_ -is [Management.Automation.Language.FunctionDefinitionAst] -and $_.Name -in 'Read-State','Save-State','Enter-SeatLock','Write-Log','Get-TokId','Get-SavePath','Publish-File','Backup-Seat'
}
$run = @($tree.EndBlock.Statements | Where-Object { $_ -is [Management.Automation.Language.TryStatementAst] })
if ($helpers.Count -ne 8 -or $run.Count -ne 1) { throw 'keepalive entry point or helpers changed' }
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
function Split-CacheKey { @{ client='fixture1'; scope='test' } }
function Unprotect-Blob($key, $blob) {
  if ($blob -eq 'read-error') { throw 'fixture read error' }
  if ($blob.StartsWith('saved:')) { return [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($blob.Substring(6))) }
  if ($blob -eq 'two') { return '{"test":{"refreshToken":"rotate","expiresAt":1000},"test2":{"refreshToken":"die","expiresAt":1000}}' }
  @{ test = @{ refreshToken=$blob; expiresAt=1000 } } | ConvertTo-Json
}
function Protect-Blob($key, $text) {
  if ($text.Contains('write-error')) { throw 'fixture write error' }
  if ($text.Contains('stop-before-save')) { [Environment]::Exit(9) }
  'saved:' + [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($text))
}
function Invoke-Refresh($ck, $entry) {
  # Every request: what is on disk at that moment must already be in the backup.
  Add-Content (Join-Path $PSScriptRoot 'requests.txt') $entry.refreshToken
  $n = $s.Name
  if ([IO.File]::ReadAllText("$BackupRoot/$n/config.json") -cne $raw) { throw 'fixture: no backup before the request' }
  if ($entry.refreshToken -eq 'locked') { $script:held = [IO.File]::Open($cfgPath, 'Open', 'Read', 'Read') }
  switch ($entry.refreshToken) {
    'http-error' { return @{ StatusCode=503; Content='{}' } }
    'empty-ok'   { return @{ StatusCode=200; Content='{}' } }
    'dead'       { return @{ StatusCode=400; Content='{"error":"invalid_grant"}' } }
    'exception'  { throw 'fixture error' }
    'die'        { [Environment]::Exit(9) }
    { $_ -in 'rotate','locked' } { return @{ StatusCode=200; Content='{"access_token":"fixture","refresh_token":"rotated","expires_in":600}' } }
    default      { return @{ StatusCode=200; Content='{"access_token":"fixture","expires_in":600}' } }
  }
}
function Get-ErrCode { 'fixture' }
function Start-Sleep {}   # the retries, without their waits
'@
  [IO.File]::WriteAllText($child, ($fake, $defs, $source.Substring($run[0].Extent.StartOffset) -join "`n"))
  [IO.File]::WriteAllText((Join-Path $root 'config.json'), '{"lastKnownAccountUuid":"live"}')
  Fixture live 'read-error'
  if ($Part -ne 'save') {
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
  }
  if ($Part -ne 'loop') {
    if ([IO.Directory]::Exists($StatePath)) { [IO.Directory]::Delete($StatePath) }
    # --- a new key is never held only in memory longer than needed, and a failed save is loud ---
    $cfgA = Join-Path $SeatRoot 'A/config.json'
    $bkA = Join-Path $root 'backups/A/config.json'
    $asked = Join-Path $root 'requests.txt'
    $tokens = { $b = ([IO.File]::ReadAllText($cfgA) | ConvertFrom-Json).'oauth:tokenCacheV2'
      if ($b.StartsWith('saved:')) { [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($b.Substring(6))) | ConvertFrom-Json } else { $b } }
    $reset = { param($mode) [IO.File]::WriteAllText($StatePath, '{}'); Fixture A $mode; Fixture B 'success'; [IO.File]::Delete($asked) }

    # one backup of its own per seat; dated copies left by older versions stay
    & $reset 'rotate'
    foreach ($n in 'A','Z') { [void][IO.Directory]::CreateDirectory("$root/backups/20260101-000000/$n"); [IO.File]::WriteAllText("$root/backups/20260101-000000/$n/config.json", 'old') }
    $old = [IO.File]::ReadAllText($cfgA)
    Run 0 'snapshot updated'
    Check ([IO.File]::ReadAllText($bkA) -ceq $old) 'the backup is not the login from before the request'
    Check ((& $tokens).test.refreshToken -eq 'rotated') 'new key not saved'
    foreach ($n in 'A','Z') { Check ([IO.File]::ReadAllText("$root/backups/20260101-000000/$n/config.json") -ceq 'old') "older dated backup of $n deleted or changed" }
    Check (@(Get-ChildItem "$root/backups/A" -Force).Count -eq 1) 'more than one backup for a seat'

    # a bad new copy never replaces the previous backup
    $BackupRoot = Join-Path $root 'backups'
    $before = [IO.File]::ReadAllText($bkA)
    $refused = & {
      function Publish-File($path, $tmp, $text) { if ($null -ne $text) { [IO.File]::WriteAllText($path, 'cut') } else { [IO.File]::Move($tmp, $path, $true) } }
      try { Backup-Seat 'A' 'whole'; $false } catch { $true }
    }
    Check ($refused -and [IO.File]::ReadAllText($bkA) -ceq $before) 'a bad copy replaced the previous backup'

    # no backup, no request
    & $reset 'rotate'
    [IO.Directory]::Delete("$root/backups/A", $true); [IO.File]::WriteAllText("$root/backups/A", '')
    Run 0 'ERROR seat A'
    Check (@(Get-Content $asked) -notcontains 'rotate') 'asked for a renewal without a backup'
    [IO.File]::Delete("$root/backups/A")

    # no reply: the run asks for nothing more, so B keeps its key for the next run
    & $reset 'exception'
    Run 1 '(?s)no reply.*STOPPED'
    Check ("$(Get-Content $asked)" -ceq 'exception') 'went on asking after a lost reply'

    # a reply without a new key, then a failed save: the old key still counts, so this is not SAVE FAILED
    & $reset 'write-error'
    Run 0 '(?s)^(?!.*SAVE FAILED).*ERROR seat A.*seat B.*snapshot updated'

    # stopped between the reply and the save: the old file and its backup are whole
    & $reset 'stop-before-save'
    $old = [IO.File]::ReadAllText($cfgA)
    Run 9 ''
    Check ([IO.File]::ReadAllText($cfgA) -ceq $old -and [IO.File]::ReadAllText($bkA) -ceq $old) 'stop before the save damaged a file'

    # stopped at the second entry's request: the first entry's new key is already on disk
    & $reset 'two'
    Run 9 'snapshot updated'
    Check ((& $tokens).test.refreshToken -eq 'rotated' -and (& $tokens).test2.refreshToken -eq 'die') 'first new key was not saved before the next request'

    # the save fails without a whole sibling (a folder is in its place): old file whole, loud, exit 1 although B succeeded
    & $reset 'rotate'
    $old = [IO.File]::ReadAllText($cfgA)
    $wait = Get-SavePath $cfgA $old
    [void][IO.Directory]::CreateDirectory($wait)
    Run 1 '(?s)SAVE FAILED seat A.*may be lost.*seat B.*snapshot updated'
    Check ([IO.File]::ReadAllText($cfgA) -ceq $old) 'failed save changed the seat file'
    Check ((Read-State).Contains('B|test') -and -not (Read-State).Contains('A|test')) 'failed save recorded as done'
    [IO.Directory]::Delete($wait)

    # a truncated sibling is never used
    [IO.File]::WriteAllText($wait, $old.Substring(0, 20))
    [IO.File]::WriteAllText($StatePath, '{}')
    Run 0 '(?s)^(?!.*older config).*not a whole login'
    Check ((& $tokens).test.refreshToken -eq 'rotated') 'truncated sibling blocked the seat'

    # a sibling made for another config.json is left alone and reported
    & $reset 'rotate'
    [IO.File]::WriteAllText("$cfgA.keepalive-00000000", $old)
    Run 0 'older config.json - not used'
    Check ([IO.File]::ReadAllText("$cfgA.keepalive-00000000") -ceq $old) 'unrelated sibling touched'
    [IO.File]::Delete("$cfgA.keepalive-00000000")

    if ($IsWindows) {   # an open file blocks the rename only there
      & $reset 'locked'
      $old = [IO.File]::ReadAllText($cfgA)
      $wait = Get-SavePath $cfgA $old
      Run 1 '(?s)SAVE FAILED seat A.*next run puts it in place'
      Check ([IO.File]::ReadAllText($cfgA) -ceq $old -and [IO.File]::Exists($wait)) 'blocked save lost a file'
      [IO.File]::Delete($asked)
      Run 0 'put the login an earlier run could not save in place'
      Check (@(Get-Content $asked) -notcontains 'locked') 'sent the replaced key again'
      Check (-not [IO.File]::Exists($wait) -and (& $tokens).test.refreshToken -eq 'rotated') 'waiting login not put in place'
    }
  }
  Write-Host "app-seat keepalive offline tests passed ($Part)"
} finally {
  if ([IO.Directory]::Exists($root)) { [IO.Directory]::Delete($root, $true) }
}
