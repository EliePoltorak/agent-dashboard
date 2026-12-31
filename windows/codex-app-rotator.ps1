<#
codex-app-rotator.ps1 — switch the Codex DESKTOP APP between accounts, the Codex counterpart
of claude-app-rotator.ps1.

Unlike Claude (where the app has its OWN login store separate from the CLI), the Codex app's
backend is `codex app-server`, which authenticates through the SAME ~/.codex/auth.json as the
CLI. So there is nothing app-specific to swap — switching the account is just the CLI rotator's
job. What the APP additionally needs is a clean restart, because a running app caches the token
in memory and rewrites auth.json on refresh (which would clobber a switch made underneath it).

This script therefore: closes the app (and exits 3, changing nothing, if it cannot do so safely or it is still
running 60 s later: quit it from its tray icon and retry) -> switches the shared login via codex-cli-account.ps1 ->
relaunches the app so its app-server reads the new account. --status/--list/--usage delegate to
the CLI rotator (same accounts).

USAGE  (run from a normal terminal)
  codex-app-rotator.ps1 --status
  codex-app-rotator.ps1 --list
  codex-app-rotator.ps1 --usage [--refresh]
  codex-app-rotator.ps1 --switch <label>     (aliases: --use/--to, or just <label>)
  codex-app-rotator.ps1 --rotate              (aliases: --toggle/--swap/--next)
  codex-app-rotator.ps1 --no-relaunch <...>   (switch but leave the app closed)
  codex-app-rotator.ps1 --force <...>         (only if the app will not close: stop what is left by PID)
#>
param([Parameter(ValueFromRemainingArguments=$true)][string[]]$Args)
$ErrorActionPreference = 'Continue'

$here  = Split-Path -Parent $PSCommandPath
$Cli   = Join-Path $here 'codex-cli-account.ps1'
$Aumid = 'OpenAI.Codex_2p2nqsd0c76g0!App'
. (Join-Path $here 'CodexDesktopProcs.ps1')   # Get-CodexDesktopProcs, Close-CodexDesktopApp: quit the whole tree or a surviving child keeps the cached token and rewrites auth.json

if (-not (Get-Command Get-CodexDesktopProcs -ErrorAction SilentlyContinue)) { [Console]::Error.WriteLine('CodexDesktopProcs.ps1 did not load (Get-CodexDesktopProcs is missing); cannot tell whether the Codex app is running. Stopping.'); exit 2 }
function App-Procs { @(Get-CodexDesktopProcs) }
function Quit-App {
  $p = @(App-Procs)
  if (-not $p) { return }
  Write-Host "Quitting the Codex app (PIDs $($p.Id -join ', '))..." -ForegroundColor DarkGray
  # A force-kill while the app renews its login loses the new token and leaves a revoked one on disk, so if the app does not
  # close we stop and say so; only an explicit --force (never passed by the dashboard) stops what is left, by PID.
  $script:AppEnded = $true
  $why = Close-CodexDesktopApp
  if (-not $why) { return }
  if (-not $Force) {
    # the dashboard shows only this last line
    Write-Host "The Codex app $why. Nothing was changed. Quit it from its icon in the system tray, then retry." -ForegroundColor Red
    exit 3
  }
  $left = @(App-Procs)
  if ($left) {
    Write-Host "The Codex app $why; --force given, force-closing PIDs $($left.Id -join ', ')." -ForegroundColor DarkYellow
    $left | Stop-Process -Force -ErrorAction SilentlyContinue
    Start-Sleep 2
  }
}
function Launch-App {
  Write-Host "Relaunching the Codex app..." -ForegroundColor DarkGray
  Start-Process "shell:AppsFolder\$Aumid"
}
function RunCli([string[]]$cliArgs) { & pwsh -NoProfile -File $Cli @cliArgs }

# ---- flag parse ----
$mode=$null; $label=$null; $Refresh=$false; $NoRelaunch=$false; $AllowShared=$false; $Force=$false
$a = @($Args | Where-Object { $_ })
for ($i=0; $i -lt $a.Count; $i++) {
  switch -regex ($a[$i]) {
    '^--?(status|st)$'                 { $mode='status' }
    '^--?(list|ls)$'                   { $mode='list' }
    '^--?(usage|u)$'                   { $mode='usage' }
    '^--?refresh$'                     { $Refresh=$true }
    '^--?no-?relaunch$'                { $NoRelaunch=$true }
    '^--?force$'                       { $Force=$true }
    '^--?allow-vm-shared$'             { $AllowShared=$true }
    '^--?(rotate|toggle|swap|next)$'   { $mode='rotate' }
    '^--?(switch|use|to)$'             { $mode='switch'; if ($i+1 -lt $a.Count){ $label=$a[$i+1]; $i++ } }
    '^--?(help|h|\?)$'                 { $mode='help' }
    default { if (-not $mode -and $a[$i] -notmatch '^-') { $mode='switch'; $label=$a[$i] }
              else { Write-Host "Unknown: $($a[$i])" -ForegroundColor Red; exit 2 } }
  }
}
if (-not $mode) { $mode='status' }

switch ($mode) {
  'help'   { Get-Content $PSCommandPath -TotalCount 23 | Select-Object -Skip 1; break }
  'status' { RunCli @('--status'); break }
  'list'   { RunCli @('--list'); break }
  'usage'  { $x=@('--usage'); if ($Refresh){ $x+='--refresh' }; RunCli $x; break }
  { $_ -in 'switch','rotate' } {
    if ($mode -eq 'switch' -and -not $label) { Write-Host "Usage: --switch <label>" -ForegroundColor Red; exit 1 }
    $wasRunning = @(App-Procs).Count -gt 0
    Quit-App
    $x = if ($mode -eq 'switch') { @('--switch', $label) } else { @('--rotate') }
    if ($AllowShared) { $x += '--allow-vm-shared' }
    RunCli $x
    if ($LASTEXITCODE -ne 0) {
      $code = $LASTEXITCODE
      # Nothing changed, so put the app back the way it was.
      # Ending the app can tear auth.json mid-refresh. Relaunching onto a torn file would hand the app
      # garbage, and restoring an older backup could replay a revoked token, so stop and say so
      # (Grok review 2026-10-30).
      $authOk = $true
      if ($script:AppEnded) { try { $null = Get-Content "$env:USERPROFILE\.codex\auth.json" -Raw | ConvertFrom-Json } catch { $authOk = $false } }
      if (-not $authOk) {
        Write-Host "Switch failed (exit $code), and ~/.codex/auth.json no longer parses after the app was closed. NOT relaunching." -ForegroundColor Red
        Write-Host "Check it by hand; the pre-switch copies are in ~/.codex/.auth-backups/. A plain 'codex login' is the safe fix." -ForegroundColor Red
      }
      elseif ($wasRunning -and -not $NoRelaunch) { Launch-App; Write-Host "Switch failed (exit $code); relaunched the app on its old account." -ForegroundColor Red }
      else { Write-Host "Switch failed (exit $code)." -ForegroundColor Red }
      exit $code
    }
    if (-not $NoRelaunch) { Launch-App; Write-Host "The app will come up on the new account." -ForegroundColor Green }
    else { Write-Host "Left the app closed (--no-relaunch). Reopen it to use the new account." -ForegroundColor Green }
    break
  }
}
