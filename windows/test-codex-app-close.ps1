<#
test-codex-app-close.ps1 — how codex-app-rotator.ps1 and codex-resume-sessions.ps1 close the Codex desktop app.

Never touches the real app or login: the scripts run as copies in a temp folder whose process list is replaced by one stand-in
window started here, whose login switch only writes a marker, and whose relaunch line only writes a marker.

  pwsh -NoProfile -File windows/test-codex-app-close.ps1
#>
$ErrorActionPreference = 'Stop'
(Get-Process -Id $PID).PriorityClass = 'Idle'
if (-not $IsWindows) { Write-Host 'Skipping: Windows only'; exit 0 }
$root = [IO.Directory]::CreateTempSubdirectory('codex-close-test-').FullName

# The stand-in: a plain close hides it (as the app does with its tray icon); $Mode says what the log-off messages do.
# quits: ends at once. slow: ends 17 s later. refuses: answers no. stays: answers yes and keeps running.
# It ends itself once the file "<Log>.stop" exists, and after 3 minutes in any case.
@'
param([string]$Mode, [string]$Log)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
$refs = [System.Windows.Forms.Form], [System.Windows.Forms.Message], [System.ComponentModel.Component], [System.Drawing.Size], [object], [System.IO.File], [System.ComponentModel.IComponent] | ForEach-Object { $_.Assembly.Location } | Select-Object -Unique
Add-Type -ReferencedAssemblies ($refs + 'System.Threading.Thread.dll') @"
using System.Windows.Forms;
public class StandIn : Form {
  public string Mode, Log;
  int ticks, endAt = 900;
  Timer t = new Timer { Interval = 200 };
  protected override bool ShowWithoutActivation { get { return true; } }
  protected override void OnShown(System.EventArgs e) {
    base.OnShown(e);
    t.Tick += (s, a) => { if (++ticks >= endAt || System.IO.File.Exists(Log + ".stop")) System.Environment.Exit(0); };
    t.Start(); System.IO.File.WriteAllText(Log + ".ready", "1");
  }
  protected override void WndProc(ref Message m) {
    if (m.Msg == 0x10 || m.Msg == 0x11 || m.Msg == 0x16) System.IO.File.AppendAllText(Log, m.Msg.ToString("x") + " ");
    if (m.Msg == 0x10) { Hide(); return; }
    if (m.Msg == 0x11) { m.Result = (System.IntPtr)(Mode == "refuses" ? 0 : 1); return; }
    if (m.Msg == 0x16) {
      if (m.WParam != System.IntPtr.Zero && Mode == "quits") System.Environment.Exit(0);
      if (m.WParam != System.IntPtr.Zero && Mode == "slow") endAt = ticks + 85;
      return;
    }
    base.WndProc(ref m);
  }
}
"@
$f = [StandIn]::new(); $f.Mode = $Mode; $f.Log = $Log; $f.Text = 'close test'; $f.ShowInTaskbar = $false
$f.StartPosition = 'Manual'; $f.Location = [System.Drawing.Point]::new(-3000, -3000)
[System.Windows.Forms.Application]::Run($f)
'@ | Set-Content (Join-Path $root 'standin.ps1')

function New-Login([int]$minutesLeft) {
  $claims = @{ exp = [DateTimeOffset]::UtcNow.AddMinutes($minutesLeft).ToUnixTimeSeconds() } | ConvertTo-Json -Compress
  @{ tokens = @{ access_token = 'x.' + [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($claims)).TrimEnd('=') + '.x' } } | ConvertTo-Json -Compress
}
$good = New-Login 1440
# n: name; mode: the stand-in's; login and age: auth.json and how many seconds ago it was written; opts: extra arguments; then what is
# expected: exit code, switched, relaunched, stand-in still running, asked to quit, and (say) text in the last line
$cases = @(
  @{ n = 'an app that hides on a plain close: closed, switched, reopened'; mode = 'quits'; login = $good; age = 120; rc = 0; switched = $true; relaunched = $true; asked = $true }
  @{ n = 'an app that needs 17 s to end: waited for, then switched'; mode = 'slow'; login = $good; age = 120; rc = 0; switched = $true; relaunched = $true; asked = $true }
  @{ n = 'a login about to expire: the app is not asked, nothing changes'; mode = 'quits'; login = (New-Login 4); age = 120; rc = 3; alive = $true; say = 'renewing its login' }
  @{ n = 'a login written a moment ago: the app is not asked, nothing changes'; mode = 'quits'; login = $good; age = 0; rc = 3; alive = $true; say = 'saved its login a moment ago' }
  @{ n = 'a login that does not parse: the app is not asked, nothing changes'; mode = 'quits'; login = '{"tokens":'; age = 120; rc = 3; alive = $true; say = 'could not be checked' }
  @{ n = 'an app that refuses: left running, nothing changes'; mode = 'refuses'; login = $good; age = 120; rc = 3; alive = $true; asked = $true; say = 'refused to close' }
  @{ n = 'an app that never ends: left running, nothing changes, the last line says what to do'; mode = 'stays'; wait = 3; login = $good; age = 120; rc = 3; alive = $true; asked = $true; say = 'still running after 3 s\. Nothing was changed\. Quit it from its icon in the system tray, then retry\.' }
  @{ n = 'the same with --force: stopped, then switched'; mode = 'stays'; wait = 3; login = $good; age = 120; opts = @('--force'); rc = 0; switched = $true; relaunched = $true; asked = $true }
  @{ n = 'an app started again right after the close is not stopped without --force'; mode = 'quits'; again = $true; login = $good; age = 120; rc = 0; switched = $true; relaunched = $true; asked = $true }
  @{ n = 'signed out: closed and switched'; mode = 'quits'; rc = 0; switched = $true; relaunched = $true; asked = $true }
  @{ n = 'an API key, never renewed: closed and switched'; mode = 'quits'; login = '{"OPENAI_API_KEY":"x"}'; age = 0; rc = 0; switched = $true; relaunched = $true; asked = $true }
  @{ n = 'session resume -RestartApp: closed and reopened'; mode = 'quits'; resume = $true; login = $good; age = 120; rc = 0; relaunched = $true; asked = $true }
  @{ n = 'session resume -RestartApp, app refuses: left running, not reopened'; mode = 'refuses'; resume = $true; login = $good; age = 120; rc = 1; alive = $true; asked = $true; say = 'refused to close' }
)
$i = 0; foreach ($c in $cases) { $c.dir = Join-Path $root "case$((++$i))" }
$results = $cases | ForEach-Object -ThrottleLimit 5 -Parallel {
  $c = $_; $src = $using:PSScriptRoot; $standin = Join-Path $using:root 'standin.ps1'; $d = $c.dir; $ErrorActionPreference = 'Stop'
  function Put([string]$file, [string]$old, [string]$new, [switch]$Optional) {     # a replacement that finds nothing could let the real app be reached: stop
    $p = Join-Path $d $file; $t = Get-Content -LiteralPath $p -Raw
    if (-not $t.Contains($old)) { if ($Optional) { return }; throw "${file}: '$old' not found" }
    Set-Content -LiteralPath $p -Value $t.Replace($old, $new) -NoNewline
  }
  $log = Join-Path $d 'messages'; $started = @()
  try {
    New-Item -ItemType Directory -Path (Join-Path $d '.codex') -Force | Out-Null
    foreach ($f in 'codex-app-rotator.ps1', 'codex-resume-sessions.ps1', 'CodexDesktopProcs.ps1', 'AppEndSession.ps1', 'SessionInput.ps1') { if (Test-Path (Join-Path $src $f)) { Copy-Item (Join-Path $src $f) $d } }
    Put 'codex-app-rotator.ps1' 'Start-Process "shell:AppsFolder\$Aumid"' "Set-Content '$d\relaunched' 1"
    Put 'codex-resume-sessions.ps1' 'Start-Process "shell:AppsFolder\$CodexAumid"' "Set-Content '$d\relaunched' 1"
    Put 'CodexDesktopProcs.ps1' "`$q.Path -like '*\WindowsApps\OpenAI.Codex*'" "`$q.Path -like '*\pwsh.exe'" -Optional     # the stand-in is a pwsh
    if ($c.wait) { Put 'CodexDesktopProcs.ps1' '$script:CodexCloseWaitSec = 60' "`$script:CodexCloseWaitSec = $($c.wait)" -Optional }
    "Set-Content '$d\switched' 1" | Set-Content (Join-Path $d 'codex-cli-account.ps1')
    if ($c.login) { $a = Join-Path $d '.codex\auth.json'; Set-Content -LiteralPath $a $c.login; (Get-Item $a).LastWriteTimeUtc = [DateTime]::UtcNow.AddSeconds(-$c.age) }
    foreach ($m in @($c.mode) + @(if ($c.again) { 'stays' })) {
      $l = if ($started) { "$log.second" } else { $log }
      $w = Start-Process pwsh -ArgumentList '-NoProfile', '-File', "`"$standin`"", $m, "`"$l`"" -PassThru -WindowStyle Hidden; $started += $w
      $t = Get-Date; while (-not (Test-Path "$l.ready") -and -not $w.HasExited -and ((Get-Date) - $t).TotalSeconds -lt 90) { Start-Sleep -Milliseconds 200 }
      if (-not (Test-Path "$l.ready")) { throw 'the stand-in window did not come up' }
    }
    # the process list: the first stand-in while it runs, then none, then (again) a second one
    $second = if ($started.Count -gt 1) { "if (`$script:none) { Get-Process -Id $($started[1].Id) -ErrorAction SilentlyContinue } else { `$script:none = `$true }" } else { '' }
    Add-Content (Join-Path $d 'CodexDesktopProcs.ps1') "`nfunction Get-CodexDesktopProcs { `$x = Get-Process -Id $($started[0].Id) -ErrorAction SilentlyContinue; if (`$x) { `$x } else { $second } }"
    $si = [Diagnostics.ProcessStartInfo]::new((Join-Path $PSHOME 'pwsh.exe')); $si.UseShellExecute = $false; $si.CreateNoWindow = $true; $si.RedirectStandardOutput = $true; $si.RedirectStandardError = $true
    $si.Environment['USERPROFILE'] = $d
    $argv = if ($c.resume) { @((Join-Path $d 'codex-resume-sessions.ps1'), '-AppOnly', '-RestartApp', '-CodexStartupMs', '10') } else { @((Join-Path $d 'codex-app-rotator.ps1'), '--switch', 'B') + @($c.opts | Where-Object { $_ }) }
    foreach ($x in @('-NoProfile', '-File') + $argv) { $si.ArgumentList.Add($x) }
    $run = [Diagnostics.Process]::Start($si); $err = $run.StandardError.ReadToEndAsync(); $out = $run.StandardOutput.ReadToEnd() + $err.Result; $run.WaitForExit()
    $last = @($out -split "`r?`n" | Where-Object { $_.Trim() })[-1]
    $msgs = if (Test-Path $log) { Get-Content $log -Raw } else { '' }
    $got = "exit=$($run.ExitCode) switched=$(Test-Path "$d\switched") relaunched=$(Test-Path "$d\relaunched") alive=$(-not $started[0].HasExited) asked=$($msgs -match '11')"
    $want = "exit=$($c.rc) switched=$([bool]$c.switched) relaunched=$([bool]$c.relaunched) alive=$([bool]$c.alive) asked=$([bool]$c.asked)"
    $ok = $got -eq $want -and (-not $c.say -or $last -match $c.say) -and (-not $c.again -or -not $started[1].HasExited)
    [pscustomobject]@{ n = $c.n; ok = $ok; detail = "want $want | got $got | last line: $last" }
  } catch { [pscustomobject]@{ n = $c.n; ok = $false; detail = "$_" } }
  finally {
    Set-Content "$log.stop" 1; Set-Content "$log.second.stop" 1     # the stand-ins still running end themselves
    foreach ($w in $started) { [void]$w.WaitForExit(15000) }
  }
}
# the dashboard waits longer for a Codex switch than the app may take to close, with time left for the switch itself
$wait = [int][regex]::Match((Get-Content (Join-Path $PSScriptRoot 'CodexDesktopProcs.ps1') -Raw), 'CodexCloseWaitSec = (\d+)').Groups[1].Value
$limit = [int][regex]::Match((Get-Content (Join-Path $PSScriptRoot 'usage-history.py') -Raw), '(?m)^SWITCH_TIMEOUT = (\d+)').Groups[1].Value
$results = @($results) + [pscustomobject]@{ n = 'the dashboard waits longer than the close may take'; ok = $wait -gt 0 -and $limit -ge $wait + 45; detail = "close $wait s, dashboard $limit s" }
foreach ($r in $results) { if ($r.ok) { Write-Host "  PASS  $($r.n)" } else { Write-Host "  FAIL  $($r.n)`n        $($r.detail)" } }
Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
$passed = @($results | Where-Object { $_.ok }).Count
Write-Host "Codex app close: $passed of $($cases.Count + 1) passed."
if ($passed -ne $cases.Count + 1) { exit 1 }
