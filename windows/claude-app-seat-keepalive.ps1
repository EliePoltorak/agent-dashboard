<#
claude-app-seat-keepalive.ps1 — keep every IDLE desktop-app seat's OAuth refresh tokens alive,
so rotating onto a seat never lands on "Sign in again".

ROOT CAUSE (proven 2026-09-22 from %LOCALAPPDATA%\Claude\Logs\main*.log + the app's own code):
  On a seat switch-in the app refreshes its Claude Code token and gets
  400 invalid_grant "Refresh token expired"; its fallback /authorize then gets
  403 session_stale_relogin ("Session is not fresh enough ... Sign in again"). The app asks for a
  30-DAY access token (expires_in=2592000 for user:sessions:claude_code) but only refreshes once
  that access token is expired/near expiry, while the refresh token behind it dies much sooner
  (shortest observed: 14.0 days after issue). Nothing refreshes a seat snapshot in between, live
  or idle, so each seat hits a re-login roughly every 2-4 weeks => "every few days" across 7 seats.
  (Evidence gathered from the app's own logs and code on 2026-09-22.)

WHAT THIS DOES
  For each captured seat that is NOT the live login (uuid in %APPDATA%\Claude\config.json):
  decrypt config.json's oauth:tokenCacheV2 (Electron safeStorage v10 = AES-256-GCM, key from
  %APPDATA%\Claude\Local State via DPAPI), and refresh every entry that
    - has a refresh token,
    - is not long-lived (access token > LongLivedDays left — refreshing would SHORTEN it), and
    - was not refreshed by us within EveryDays (or its refresh token changed since, e.g. the app
      rotated it while the seat was live).
  The request is byte-for-byte the app's own (POST {apiHost}/v1/oauth/token, see e0t/$1t in
  app.asar). The new blob is re-encrypted with the same key and swapped into config.json.

SAFETY CONTRACT (mirrors codex_failover_review.py -> refresh_auth)
  - Never touches the LIVE seat (the app owns that chain; refreshing it would revoke the app's token).
  - One lock, shared with claude-app-rotator.ps1 (.seat-write.lock, DeleteOnClose so a crash can't
    wedge it): a switch/capture never interleaves with a refresh. Busy => skip this run.
  - A seat's config.json is copied to .keepalive-backups\<seat>\ BEFORE each request; no copy, no
    request. It replaces only this seat's previous copy of that name, once read back (still encrypted,
    same parent folder as the seats). Dated copies left by older versions are never deleted.
  - Each new key is saved as soon as its reply arrives, before the next request: written and flushed to a
    sibling file, then renamed over config.json, so either the old or the new file is whole. If the rename
    keeps failing, the sibling stays and the next run puts it in place before it asks for anything.
    Only the one encrypted string is replaced in the raw text; nothing else is re-serialized.
  - A failed save is logged as SAVE FAILED and makes the run exit 1, whatever the other seats did.
  - NOT covered: a reply lost on the network (or a crash before the save) after the server has replaced
    the key. The new key is then gone and the seat needs one sign-in; the backup holds only the old key.
  - invalid_grant => the seat is already dead: reported, file untouched (needs ONE re-login).
  - Never prints, logs or stores a token: only 8-hex SHA-256 prefixes, to prove rotation.
  - Try each eligible seat independently. Exit 1 on an aborted run, a failed save, or when all attempts fail; idle runs exit 0.

USAGE (pwsh 7)
  claude-app-seat-keepalive.ps1              # refresh what is due (the scheduled task runs this)
  claude-app-seat-keepalive.ps1 -Status      # per seat/entry: access expiry, last refresh, result
  claude-app-seat-keepalive.ps1 -DryRun      # say what would be refreshed, change nothing
  claude-app-seat-keepalive.ps1 -Seat f      # limit to one seat
  claude-app-seat-keepalive.ps1 -Force       # ignore the EveryDays gate (e.g. to rotate a leaked token)
  claude-app-seat-keepalive.ps1 -SelfTest    # crypto round-trip + helper checks, no network
  Log: ~\.claude-app-seats\.keepalive-log.txt   Scheduled task: 'Claude app-seat keepalive'.
#>
param([switch]$Status, [switch]$DryRun, [switch]$SelfTest, [string]$Seat, [switch]$Force,
      [double]$EveryDays = 2, [double]$LongLivedDays = 60, [int]$ExpiresIn = 0)

$ErrorActionPreference = 'Stop'
$AppDir     = "$env:APPDATA\Claude"
$SeatRoot   = "$env:USERPROFILE\.claude-app-seats"
$LockPath   = Join-Path $SeatRoot '.seat-write.lock'
$StatePath  = Join-Path $SeatRoot '.keepalive-state.json'
$LogPath    = Join-Path $SeatRoot '.keepalive-log.txt'
$BackupRoot = Join-Path $SeatRoot '.keepalive-backups'
$Utf8NoBom  = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Security

function Write-Log([string]$m) {
  $line = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss zzz')  $m"
  Write-Host $line
  if (-not $Status -and -not $SelfTest) { try { Add-Content -Path $LogPath -Value $line -Encoding UTF8 } catch {} }
}
function Get-TokId([string]$s) {
  if (-not $s) { return '-' }
  $h = [Security.Cryptography.SHA256]::HashData([Text.Encoding]::UTF8.GetBytes($s))
  ([BitConverter]::ToString($h, 0, 4) -replace '-', '').ToLower()
}
function Get-AppKey {
  $ls = Get-Content (Join-Path $AppDir 'Local State') -Raw | ConvertFrom-Json
  $ek = [Convert]::FromBase64String($ls.os_crypt.encrypted_key)
  [Security.Cryptography.ProtectedData]::Unprotect($ek[5..($ek.Length - 1)], $null, 'CurrentUser')  # strip 'DPAPI'
}
function Unprotect-Blob([byte[]]$key, [string]$b64) {
  $b = [Convert]::FromBase64String($b64)
  if ([Text.Encoding]::ASCII.GetString($b, 0, 3) -ne 'v10') { throw 'not a v10 safeStorage blob' }
  $ct = $b[15..($b.Length - 17)]; $pt = [byte[]]::new($ct.Length)
  $g = [Security.Cryptography.AesGcm]::new($key, 16)
  try { $g.Decrypt($b[3..14], $ct, $b[($b.Length - 16)..($b.Length - 1)], $pt) } finally { $g.Dispose() }
  [Text.Encoding]::UTF8.GetString($pt)
}
function Protect-Blob([byte[]]$key, [string]$plain) {
  $pt = [Text.Encoding]::UTF8.GetBytes($plain)
  $nonce = [Security.Cryptography.RandomNumberGenerator]::GetBytes(12)
  $ct = [byte[]]::new($pt.Length); $tag = [byte[]]::new(16)
  $g = [Security.Cryptography.AesGcm]::new($key, 16)
  try { $g.Encrypt($nonce, $pt, $ct, $tag) } finally { $g.Dispose() }
  [Convert]::ToBase64String([byte[]]([Text.Encoding]::ASCII.GetBytes('v10') + $nonce + $ct + $tag))
}
function Split-CacheKey([string]$k) {
  # acct:<account>|<clientId>:<orgId>:<apiHost>:<scope>
  if ($k -match '^acct:([^|]+)\|([^:]+):([^:]+):(https?://[^:/]+(?::\d+)?):(.*)$') {
    return @{ account = $Matches[1]; client = $Matches[2]; org = $Matches[3]; api = $Matches[4]; scope = $Matches[5] }
  }
  $null
}
function Get-ExpiresIn([string]$scope) {
  # Mirrors the app's Q1t(): none for org:desktop_config, 1 y for other non-Claude-Code scopes,
  # 30 d for user:sessions:claude_code and bare user:profile.
  if (($scope -split ' ') -contains 'org:desktop_config') { return $null }
  if (-not $scope.Contains('user:sessions:claude_code') -and $scope -ne 'user:profile') { return 31536000 }
  2592000
}
function Get-ErrCode([string]$body) {
  # Server error fields only (e.g. invalid_grant / "Refresh token expired") - never the raw body.
  try { $j = $body | ConvertFrom-Json; $d = "$($j.error_description)"; if (-not $d -and $j.error.type) { return "$($j.error.type)" }
        return ("$($j.error) $d".Trim()).Substring(0, [Math]::Min(80, ("$($j.error) $d".Trim()).Length)) } catch { return '(non-json)' }
}
function Invoke-Refresh($ck, $entry) {
  $body = [ordered]@{ grant_type = 'refresh_token'; client_id = $ck.client; refresh_token = $entry.refreshToken; scope = $ck.scope }
  $exp = if ($ExpiresIn -gt 0) { $ExpiresIn } else { Get-ExpiresIn $ck.scope }
  foreach ($withExp in @($true, $false)) {
    $b = [ordered]@{}; foreach ($kv in $body.GetEnumerator()) { $b[$kv.Key] = $kv.Value }
    if ($withExp -and $exp) { $b.expires_in = $exp }
    $r = Invoke-WebRequest -Method Post -Uri "$($ck.api)/v1/oauth/token" -Headers @{ 'anthropic-version' = '2023-06-01' } `
          -ContentType 'application/json' -Body ($b | ConvertTo-Json -Compress) -SkipHttpErrorCheck -TimeoutSec 30
    # same retry the app does when the server refuses a custom expires_in
    if ($withExp -and $exp -and $r.StatusCode -eq 400 -and $r.Content -match 'expires_in|expiry' -and $r.Content -notmatch 'invalid_grant') { continue }
    return $r
  }
}
function Enter-SeatLock {
  try { [IO.FileStream]::new($LockPath, 'CreateNew', 'Write', 'None', 1, [IO.FileOptions]::DeleteOnClose) } catch { $null }
}
function Get-SavePath([string]$cfgPath, [string]$raw) {
  # The sibling a new login is written to. Named after the content it replaces, so a leftover is only ever
  # put in place over that same file, never over a login captured since.
  "$cfgPath.keepalive-$(Get-TokId $raw)"
}
function Publish-File([string]$path, [string]$tmp, $text) {
  # On disk in $tmp first, then one rename over $path. $null text: $tmp is already whole, only rename it.
  # Retries because a scanner or reader can hold the file for a moment. Once $tmp is whole it is never rewritten.
  $whole = $null -eq $text
  for ($try = 1; ; $try++) {
    try {
      if (-not $whole) {
        $bytes = $Utf8NoBom.GetBytes([string]$text)
        $fs = [IO.FileStream]::new($tmp, 'Create', 'Write', 'None', 4096, [IO.FileOptions]::WriteThrough)
        try { $fs.Write($bytes, 0, $bytes.Length); $fs.Flush($true) } finally { $fs.Dispose() }
        $whole = $true
      }
      [IO.File]::Move($tmp, $path, $true)
      return
    } catch {
      if ($try -ge 6) {
        if (-not $whole) { try { [IO.File]::Delete($tmp) } catch {} }   # a half-written file helps nobody
        throw
      }
      Start-Sleep -Milliseconds (200 * $try)
    }
  }
}
function Backup-Seat([string]$name, [string]$raw) {
  $dir = Join-Path $BackupRoot $name
  [void][IO.Directory]::CreateDirectory($dir)
  $bk = Join-Path $dir 'config.json'
  # Read back before it replaces this seat's previous backup. Nothing else in $BackupRoot is touched: the
  # dated copies older versions left there may be the only way back into an account.
  Publish-File "$bk.new" "$bk.tmp" $raw
  if ([IO.File]::ReadAllText("$bk.new") -cne $raw) { throw 'the new backup does not match the seat file' }
  Publish-File $bk "$bk.new" $null
}
function Read-State {
  # An empty file can produce no pipeline output, not an exception. Don't unwrap [ {} ] as a valid map either.
  if (-not [IO.File]::Exists($StatePath)) { return @{} }
  $raw = [IO.File]::ReadAllText($StatePath)   # a real I/O failure must not overwrite existing state
  try { $saved = ConvertFrom-Json -InputObject $raw -AsHashtable -NoEnumerate } catch { return @{} }
  if ($saved -is [Collections.IDictionary]) { return $saved }
  return @{}
}
function Save-State([Collections.IDictionary]$value) {
  # Finish serializing and close the sibling file before replacing the last good state.
  $path = "$StatePath.$([guid]::NewGuid().ToString('N')).tmp"
  try {
    $json = ConvertTo-Json -InputObject $value -Depth 5 -WarningAction Stop
    [IO.File]::WriteAllText($path, $json, $Utf8NoBom)
    [IO.File]::Move($path, $StatePath, $true)
  } finally { if ([IO.File]::Exists($path)) { [IO.File]::Delete($path) } }
}

if ($SelfTest) {
  $key = Get-AppKey
  $s = '{"acct:x|c:o:https://api.anthropic.com:user:profile":{"token":"t","refreshToken":"r","expiresAt":1790744954090}}'
  $enc = Protect-Blob $key $s
  if ((Unprotect-Blob $key $enc) -ne $s) { throw 'round-trip FAILED' }
  $ck = Split-CacheKey 'acct:a1|9d1c250a-e61b:5dc37287-65bb:https://api.anthropic.com:user:inference user:profile user:sessions:claude_code'
  if ($ck.client -ne '9d1c250a-e61b' -or $ck.api -ne 'https://api.anthropic.com' -or $ck.scope -notmatch 'claude_code$') { throw 'Split-CacheKey FAILED' }
  if ((Get-ExpiresIn 'user:inference user:profile user:sessions:claude_code') -ne 2592000) { throw 'expires_in cc FAILED' }
  if ((Get-ExpiresIn 'user:inference user:file_upload user:profile') -ne 31536000) { throw 'expires_in 1y FAILED' }
  if ((Get-ExpiresIn 'user:profile') -ne 2592000 -or $null -ne (Get-ExpiresIn 'org:desktop_config user:profile')) { throw 'expires_in edge FAILED' }
  # every real seat blob must decrypt with this key (read-only)
  Get-ChildItem $SeatRoot -Directory | Where-Object { $_.Name -notmatch '^\.' -and (Test-Path "$($_.FullName)\config.json") } | ForEach-Object {
    $v = (Get-Content "$($_.FullName)\config.json" -Raw | ConvertFrom-Json).'oauth:tokenCacheV2'
    if ($v) { $n = @((Unprotect-Blob $key $v | ConvertFrom-Json -AsHashtable).Keys).Count; Write-Host "  seat $($_.Name): decrypts, $n entries" }
  }
  Write-Host 'SELFTEST OK'; exit 0
}

try {
  $lock = if ($Status) { $null } else { Enter-SeatLock }
  if (-not $Status -and -not $lock) { Write-Log 'SKIP: seat lock busy (a rotator switch/capture is running)'; exit 0 }
  try {
    $key = Get-AppKey
    $state = Read-State
    $nowMs = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
    $liveUuid = try { (Get-Content (Join-Path $AppDir 'config.json') -Raw | ConvertFrom-Json).lastKnownAccountUuid } catch { '' }
    if (-not $liveUuid) { Write-Log 'SKIP: cannot read the live account uuid - refusing to guess which seat is live'; exit 0 }
    $seats = Get-ChildItem $SeatRoot -Directory | Where-Object { $_.Name -notmatch '^\.' -and (Test-Path "$($_.FullName)\config.json") -and (Test-Path "$($_.FullName)\owner-uuid.txt") }
    if ($Seat) { $seats = $seats | Where-Object { $_.Name -ieq $Seat } }
    # A live/not-due seat is not a successful attempt. Count a refresh only after its snapshot verifies.
    $failed = $false; $succeeded = $false; $saveFailed = $false; $noReply = $false
    foreach ($s in $seats) {
      if ($noReply) { Write-Log 'STOPPED: no more requests in this run, so a bad connection cannot cost another seat its key. The next run goes on'; break }
      $tmp = $null; $unsaved = $false   # $unsaved: the server has replaced a key and config.json does not have the new one yet
      try {
        $owner = "$(Get-Content "$($s.FullName)\owner-uuid.txt" -Raw)".Trim()
        if (-not $owner) { Write-Log "seat $($s.Name): owner-uuid.txt is empty - skipped (re-capture the seat)"; continue }
        if ($owner -eq $liveUuid) { Write-Log "seat $($s.Name): LIVE - skipped (the app owns this chain)"; continue }
        $cfgPath = Join-Path $s.FullName 'config.json'
        $raw = [IO.File]::ReadAllText($cfgPath)
        $cfg = $raw | ConvertFrom-Json
        if ($cfg.lastKnownAccountUuid -and $cfg.lastKnownAccountUuid -ne $owner) { Write-Log "seat $($s.Name): snapshot uuid != owner-uuid - skipped (poisoned snapshot)"; continue }
        $b64 = $cfg.'oauth:tokenCacheV2'
        if (-not $b64) { Write-Log "seat $($s.Name): no tokenCacheV2 - skipped"; continue }
        if (-not $Status -and -not $DryRun) {
          $tmp = Get-SavePath $cfgPath $raw
          if ([IO.File]::Exists($tmp)) {
            # An earlier run got a new key but could not finish the save. The key in config.json is dead: never send it.
            $unsaved = $true
            $new = [IO.File]::ReadAllText($tmp)
            $whole = try {
              $nc = $new | ConvertFrom-Json
              $nc.lastKnownAccountUuid -eq $cfg.lastKnownAccountUuid -and (Unprotect-Blob $key $nc.'oauth:tokenCacheV2' | ConvertFrom-Json -AsHashtable).Count -gt 0
            } catch { $false }
            if ($whole) {
              Publish-File $cfgPath $tmp $null
              Write-Log "seat $($s.Name): put the login an earlier run could not save in place"
              $raw = $new; $b64 = $nc.'oauth:tokenCacheV2'
            } else { Write-Log "WARN seat $($s.Name): $tmp is not a whole login - ignored" }
            $unsaved = $false
          }
          foreach ($f in [IO.Directory]::GetFiles($s.FullName, 'config.json.keepalive-*')) {
            if ($f -ne $tmp) { Write-Log "NOTE seat $($s.Name): $f was made for an older config.json - not used. It can be deleted once this seat signs in without asking" }
          }
          $tmp = $null
        }
        $cache = Unprotect-Blob $key $b64 | ConvertFrom-Json -AsHashtable
        foreach ($k in @($cache.Keys)) {
          $e = $cache[$k]; $ck = Split-CacheKey $k
          if (-not $e -or -not $e.refreshToken -or -not $ck) { continue }
          $tag = "seat $($s.Name) [$($ck.client.Substring(0,8)) $($ck.scope)]"
          $sk = "$($s.Name)|$k"; $st = $state[$sk]
          $leftD = ([double]$e.expiresAt - $nowMs) / 86400000
          $expL = [DateTimeOffset]::FromUnixTimeMilliseconds([int64]$e.expiresAt).ToLocalTime().ToString('yyyy-MM-dd HH:mm')
          $rtId = Get-TokId $e.refreshToken
          $ageD = if ($st -and $st.rtId -eq $rtId) { ($nowMs - [double]$st.lastRefreshMs) / 86400000 } else { $null }
          if ($Status) {
            $lr = if ($st) { "$($st.result) $([DateTimeOffset]::FromUnixTimeMilliseconds([int64]$st.lastRefreshMs).ToLocalTime().ToString('MM-dd HH:mm'))" } else { 'never' }
            $succeeded = $true
            Write-Host ("{0,-70} access exp {1}  last keepalive: {2}{3}" -f $tag, $expL, $lr, $(if ($st -and $st.rtId -ne $rtId) { ' (rt changed since - app refreshed it)' } else { '' }))
            continue
          }
          if ($leftD -gt $LongLivedDays) { continue }                       # long-lived: refreshing would shorten it
          if (-not $Force -and $null -ne $ageD -and $ageD -lt $EveryDays) { continue }  # ours, and recent enough
          if ($st -and $st.result -eq 'dead' -and $st.rtId -eq $rtId) { continue }  # already reported dead; needs a login
          if ($DryRun) { $succeeded = $true; Write-Log "DRY-RUN would refresh $tag (access exp $expL)"; continue }
          # Everything that can fail without a new key in hand comes before the request.
          $i = $raw.IndexOf($b64)
          if ($i -lt 0 -or $i -ne $raw.LastIndexOf($b64)) { throw 'tokenCacheV2 not found exactly once in raw config.json' }
          Backup-Seat $s.Name $raw   # before every request: the second one's copy holds the first one's new key
          try { $r = Invoke-Refresh $ck $e }
          catch {
            $failed = $true; $noReply = $true
            Write-Log "ERROR $tag : $($_.Exception.GetType().Name) - no reply. File left as is; if the server did replace the key, the next run reports DEAD"
            break
          }
          if ($r.StatusCode -eq 200) {
            $unsaved = $true
            $j = $r.Content | ConvertFrom-Json
            if (-not $j.access_token) { $unsaved = $false; $failed = $true; Write-Log "ERROR $tag : 200 without access_token - left as is"; continue }
            $e.token = $j.access_token
            if ($j.refresh_token) { $e.refreshToken = $j.refresh_token } else { $unsaved = $false }   # no new key: the old one still counts
            $e.expiresAt = $nowMs + [int64]($j.expires_in -as [int64]) * 1000   # a bad expires_in must not cost the key
            $plain = $cache | ConvertTo-Json -Compress -Depth 10
            $nb64 = Protect-Blob $key $plain
            if ((Unprotect-Blob $key $nb64) -cne $plain) { throw 're-encrypt round-trip mismatch' }
            $new = $raw.Substring(0, $i) + $nb64 + $raw.Substring($i + $b64.Length)
            $tmp = Get-SavePath $cfgPath $raw
            Publish-File $cfgPath $tmp $new
            if ([IO.File]::ReadAllText($cfgPath) -cne $new) { throw 'post-write verify failed' }
            $unsaved = $false
            $raw = $new; $b64 = $nb64
            $newId = Get-TokId $e.refreshToken
            $state[$sk] = @{ rtId = $newId; lastRefreshMs = $nowMs; result = 'ok' }
            $succeeded = $true
            Write-Log "refreshed $tag : rt $rtId -> $newId, access now expires $([DateTimeOffset]::FromUnixTimeMilliseconds([int64]$e.expiresAt).ToLocalTime().ToString('yyyy-MM-dd HH:mm')); snapshot updated"
          } elseif ($r.StatusCode -eq 400 -and $r.Content -match 'invalid_grant') {
            $failed = $true
            $state[$sk] = @{ rtId = $rtId; lastRefreshMs = $nowMs; result = 'dead' }
            Write-Log "DEAD $tag : $(Get-ErrCode $r.Content). Seat needs ONE re-login on its next switch-in; left untouched."
          } else {
            $failed = $true
            Write-Log "ERROR $tag : HTTP $($r.StatusCode) $(Get-ErrCode $r.Content) - left as is, will retry next run"
          }
        }
      } catch {
        $failed = $true
        $why = "$($_.Exception.GetType().Name): $($_.Exception.Message -replace 'sk-ant-[A-Za-z0-9_-]+','[REDACTED]')"
        if ($unsaved) {
          $saveFailed = $true
          $where = if ($tmp -and [IO.File]::Exists($tmp)) { "The new login is in $tmp and the next run puts it in place. Do not switch to this seat before that." }
                   else { 'The new key may be lost: if the next run reports DEAD, this seat needs ONE sign-in.' }
          Write-Log "SAVE FAILED seat $($s.Name): the server replaced this seat's key but config.json does not have the new one. $where ($why)"
        } else { Write-Log "ERROR seat $($s.Name): $why - nothing was lost; earlier 'snapshot updated' lines stand" }
      }
    }
    if (-not $Status -and -not $DryRun) { Save-State $state }
    if ($saveFailed -or ($failed -and -not $succeeded)) { exit 1 }
  } finally { if ($lock) { $lock.Dispose() } }
} catch {
  Write-Log "ERROR (run aborted, nothing changed after this point): $($_.Exception.GetType().Name)"
  exit 1
}
exit 0
