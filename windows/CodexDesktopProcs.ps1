<#
CodexDesktopProcs.ps1 — dot-source to load Get-CodexDesktopProcs, the one detector for the packaged Codex
desktop app, shared by codex-app-rotator.ps1, codex-cli-account.ps1 and codex-resume-sessions.ps1, and
Close-CodexDesktopApp, the one way the first and the last of those close it.
#>
. (Join-Path $PSScriptRoot 'AppEndSession.ps1')   # Send-AppEndSession
function Get-CodexDesktopProcs {
  # The desktop app's window is ChatGPT.exe inside the OpenAI.Codex package. Its backend is a
  # local-bin codex.exe app-server (codex-app-tools / code_mode_host), not a WindowsApps\Codex.exe.
  # A headless `codex app-server` usage read matches none of these, so a review does not block a
  # switch. Never match by the bare name "Codex": CLI sessions and review processes share it.
  # The whole tree counts: a surviving child keeps the cached token and rewrites auth.json.
  $all = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue)
  # A machine always has processes: none back means the query failed, not that the app is closed. `exit` ends the calling script.
  if ($all.Count -eq 0) { [Console]::Error.WriteLine('Could not list the running processes (Win32_Process returned nothing); cannot tell whether the Codex app is running. Stopping.'); exit 2 }
  $byId = @{}; foreach ($p in $all) { $byId[[int]$p.ProcessId] = $p }
  $ids = New-Object 'System.Collections.Generic.HashSet[int]'
  foreach ($p in $all) {
    $path = [string]$p.ExecutablePath
    $cmd = [string]$p.CommandLine
    $desktop = ($p.Name -eq 'ChatGPT.exe' -and $path -like '*\WindowsApps\OpenAI.Codex*\ChatGPT.exe') -or
               ($p.Name -eq 'Codex.exe' -and $path -like '*\WindowsApps\OpenAI.Codex*') -or
               ($p.Name -eq 'codex.exe' -and $cmd -match 'codex-app-tools|code_mode_host') -or
               ($p.Name -eq 'codex.exe' -and $cmd -match 'exec-server' -and $cmd -match 'codex-cloud-environments')
    if ($desktop) { [void]$ids.Add([int]$p.ProcessId) }
  }
  $changed = $true
  while ($changed) {
    $changed = $false
    foreach ($p in $all) {
      if ($ids.Contains([int]$p.ParentProcessId) -and -not $ids.Contains([int]$p.ProcessId)) {
        # A child older than its "parent" is an orphan of an earlier process that had that PID (PIDs are
        # reused), not a descendant. Skip the check only when Windows gives no creation time for one of them.
        $par = $byId[[int]$p.ParentProcessId]
        if ($par -and $p.CreationDate -and $par.CreationDate -and $p.CreationDate -lt $par.CreationDate) { continue }
        [void]$ids.Add([int]$p.ProcessId)
        $changed = $true
      }
    }
  }
  if ($ids.Count -eq 0) { return @() }
  @(Get-Process -Id @($ids) -ErrorAction SilentlyContinue)
}

$script:CodexCloseWaitSec = 60     # the app ends about a second after the request; the rest is for a loaded PC. Keep it well below the dashboard's SWITCH_TIMEOUT (120 s)
function Get-CodexLoginRisk {
  # Why closing the app now could lose its login, or nothing when it is safe. The app's codex.exe renews the login within 5 minutes of its
  # access token's expiry (openai/codex, login/src/auth/manager.rs) and then writes auth.json; ended in between, the renewed login is lost.
  # Not seen from here: a renewal because the server rejected a token that has not expired.
  $file = Join-Path $env:USERPROFILE '.codex\auth.json'
  if (-not (Test-Path -LiteralPath $file)) { return }     # signed out: no login to lose
  try {
    $tokens = (Get-Content -LiteralPath $file -Raw -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop).tokens
    if (-not $tokens) { return }     # an API key is never renewed
    $part = ([string]$tokens.access_token).Split('.')[1].Replace('-', '+').Replace('_', '/')
    $exp = [int64]([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($part.PadRight([int][Math]::Ceiling($part.Length / 4) * 4, '='))) | ConvertFrom-Json).exp
    if ($exp -lt [DateTimeOffset]::UtcNow.AddMinutes(10).ToUnixTimeSeconds()) { return 'may be renewing its login right now' }
    if ((Get-Item -LiteralPath $file).LastWriteTimeUtc -gt [DateTime]::UtcNow.AddSeconds(-30)) { return 'saved its login a moment ago' }
  } catch { return 'has a saved login that could not be checked' }
}
function Close-CodexDesktopApp {
  # Closes the app and waits until no process of it is left. -> nothing once it is closed, else why it is not (the rest of "The Codex app ...").
  # A plain window close never ends this app: it hides in the tray. The log-off messages do end it, but at once: it does not run its own quit,
  # and its codex.exe ends with it (measured on a stand-in Electron app, 2026-12-31). Hence the login check before every request.
  function Test-AppProc($q) { $q.Path -like '*\WindowsApps\OpenAI.Codex*' }     # for Send-AppEndSession: never a program the app started
  $p = @(Get-CodexDesktopProcs); $asked = $false
  if ($p.Id -contains $PID) { return 'started this run, which would end with it. Run it from a terminal outside the Codex app' }
  $deadline = (Get-Date).AddSeconds($script:CodexCloseWaitSec)
  while ($p.Count) {
    if ((Get-Date) -ge $deadline) { return "was still running after $($script:CodexCloseWaitSec) s" }
    if (-not $asked) {     # an app still starting has no window yet: asked again until one takes the request
      $risk = Get-CodexLoginRisk; if ($risk) { return $risk }
      try { $sent = Send-AppEndSession @($p.Id) } catch { return "could not be asked to close: $($_.Exception.Message)" }
      if ($sent -in 0, 3) { return 'refused to close, or did not answer' }
      $asked = $sent -in 1, 2
    }
    Start-Sleep -Milliseconds 500
    $p = @(Get-CodexDesktopProcs)
  }
}
