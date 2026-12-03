<#
test-app-relaunch.ps1 — mocked tests for claude-app-rotator.ps1 --switch <label> --relaunch.

Nothing real is closed, switched or launched: the profile folders are a temp dir, the process list is
injected (Get-AppProcs is shadowed), Stop-Process and Start-Process are shadowed to record calls, and
the arg-parse cases run in a child pwsh that exits before any action.

  pwsh -NoProfile -File windows/test-app-relaunch.ps1
#>
$ErrorActionPreference = 'Stop'
(Get-Process -Id $PID).PriorityClass = 'Idle'      # first: every child below (the arg-parse pwsh) inherits Idle
$fail = 0
function Check([string]$name, [bool]$ok, [string]$detail = '') {
  if ($ok) { Write-Host "  PASS  $name" -ForegroundColor Green }
  else { $script:fail++; Write-Host "  FAIL  $name  $detail" -ForegroundColor Red }
}

$script_ = Join-Path $PSScriptRoot 'claude-app-rotator.ps1'
$root = Join-Path ([IO.Path]::GetTempPath()) ("app-relaunch-" + [guid]::NewGuid().ToString('N'))
# The whole environment is restored in finally, so a run in an existing shell (or one that throws part-way) leaves it as it was.
# Hidden per-drive names such as =C: are skipped: nothing here changes them, and they cannot be set by name.
$envSnap = @{}; Get-ChildItem Env: | Where-Object { -not $_.Name.StartsWith('=') } | ForEach-Object { $envSnap[$_.Name] = $_.Value }
try {
  Remove-Item Env:\CLAUDE_ROTATE_PROXY_PORT -ErrorAction SilentlyContinue   # every proxy URL below assumes the default port
  New-Item -ItemType Directory -Path $root -Force | Out-Null
  $env:USERPROFILE = $root
  $env:APPDATA = Join-Path $root 'AppData'
  $env:LOCALAPPDATA = Join-Path $root 'Local'
  New-Item -ItemType Directory -Path $env:APPDATA, $env:LOCALAPPDATA -Force | Out-Null
  # --- arg parse, in a child process (exits before touching anything) ---
  $out = & pwsh -NoProfile -File $script_ --status --relaunch 2>&1 | Out-String
  Check '--relaunch without --switch exits 2' ($LASTEXITCODE -eq 2 -and $out -match 'with --switch') "rc=$LASTEXITCODE out=$out"
  $out = & pwsh -NoProfile -File $script_ --relaunch 2>&1 | Out-String
  Check '--relaunch alone exits 2' ($LASTEXITCODE -eq 2) "rc=$LASTEXITCODE"

  . $script_          # functions only (the dot-source guard returns before any mode runs)
  Check 'dot-source parsed no --relaunch' (-not $Relaunch)

  # --- injected processes ---
  $script:closed = @(); $script:killed = @(); $script:started = @()
  function New-FakeProc([int]$id, [bool]$win) {
    $o = [pscustomobject]@{ Id = $id; MainWindowHandle = $(if ($win) { [IntPtr]1 } else { [IntPtr]::Zero }) }
    $o | Add-Member -MemberType ScriptMethod -Name CloseMainWindow -Value { $script:closed += $this.Id; $true }
    $o
  }
  function Stop-Process { $script:killed += 1 }
  function Start-Process { param($FilePath, $ArgumentList) $script:started += , @($FilePath, @($ArgumentList)) }
  $script:CloseWaitSec = 1

  # an app that ignores the close request: abort, never force-kill
  $script:procs = @((New-FakeProc 101 $true), (New-FakeProc 102 $false))
  function Get-AppProcs { $script:procs }
  $t0 = Get-Date
  $r = Close-AppGracefully
  Check 'stuck app: Close-AppGracefully returns $false' ($r -eq $false)
  Check 'stuck app: CloseMainWindow only on the windowed PID' (($script:closed -join ',') -eq '101') "closed=$($script:closed -join ',')"
  Check 'stuck app: nothing force-killed' ($script:killed.Count -eq 0)
  Check 'stuck app: waited about CloseWaitSec' (((Get-Date) - $t0).TotalSeconds -ge 0.9)

  # the whole --relaunch path with a stuck app, in a child pwsh: ABORTED, exit 1, nothing switched, nothing launched
  $seat = Join-Path $root '.claude-app-seats\B'
  New-Item -ItemType Directory -Path $seat -Force | Out-Null
  '{"lastKnownAccountUuid":"u-b"}' | Set-Content (Join-Path $seat 'config.json')
  $child = @"
. '$script_'
`$script:CloseWaitSec = 1
function Get-AppProcs { `$o = [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]1 }; `$o | Add-Member ScriptMethod CloseMainWindow { `$true }; `$o }
function Stop-Process { Write-Host 'KILLED' }
function Start-Process { Write-Host 'LAUNCHED' }
function Invoke-Switch { Write-Host 'SWITCHED' }
Invoke-SwitchRelaunch B
"@
  $out = & pwsh -NoProfile -Command $child 2>&1 | Out-String
  Check 'stuck app: --relaunch aborts with exit 1' ($LASTEXITCODE -eq 1 -and $out -match 'ABORTED') "rc=$LASTEXITCODE out=$out"
  Check 'stuck app: no switch, no kill, no launch' ($out -cnotmatch 'SWITCHED|KILLED|LAUNCHED') $out
  Check 'stuck app: the abort says to quit it from the tray and retry' ($out -match 'system tray' -and $out -match 'tray icon') $out

  # an app that closes: returns $true
  $script:closed = @()
  $script:procs = @((New-FakeProc 201 $true))
  function Get-AppProcs { $p = $script:procs; $script:procs = @(); $p }     # gone after the first look
  Check 'closing app: returns $true' ((Close-AppGracefully) -eq $true)
  Check 'not running: returns $true, nothing closed' ((Close-AppGracefully) -eq $true -and $script:closed.Count -eq 1)

  # success and failure relaunch, in a child pwsh with Invoke-Switch replaced
  foreach ($case in @(@{ name = 'switch ok'; body = "`$script:SwitchDone = `$true"; want = 'Relaunched the Claude app on seat B'; rc = 0 },
                      @{ name = 'switch refused'; body = 'exit 1'; want = 'Switch failed; relaunched the Claude app on its old login'; rc = 1 })) {
    $child = @"
. '$script_'
`$script:n = 0
function Get-AppProcs { `$script:n++; if (`$script:n -eq 1) { `$o = [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]1 }; `$o | Add-Member ScriptMethod CloseMainWindow { `$true }; `$o } }
function Start-Process { param(`$FilePath) Write-Host "LAUNCHED `$FilePath" }
function Find-AppLauncher { @{ file = 'fake-claude.exe'; args = @() } }
function Invoke-Switch { $($case.body) }
Invoke-SwitchRelaunch B
"@
    $out = & pwsh -NoProfile -Command $child 2>&1 | Out-String
    Check "$($case.name): exit $($case.rc), relaunched" ($LASTEXITCODE -eq $case.rc -and $out -match 'LAUNCHED fake-claude.exe' -and $out -match [regex]::Escape($case.want)) "rc=$LASTEXITCODE out=$out"
  }

  # switch ok but the app cannot be reopened (no launcher found): exit 3 and a line that says the switch stood, not a plain success
  $child = @"
. '$script_'
`$script:n = 0
function Get-AppProcs { `$script:n++; if (`$script:n -eq 1) { `$o = [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]1 }; `$o | Add-Member ScriptMethod CloseMainWindow { `$true }; `$o } }
function Start-Process { param(`$FilePath) Write-Host "LAUNCHED `$FilePath" }
function Find-AppLauncher { `$null }
function Invoke-Switch { `$script:SwitchDone = `$true }
Invoke-SwitchRelaunch B
"@
  $out = & pwsh -NoProfile -Command $child 2>&1 | Out-String
  Check 'switch ok, relaunch failed: exit 3, says the switch stood' ($LASTEXITCODE -eq 3 -and $out -match 'Switched to seat B, but the Claude app could not be reopened' -and $out -notmatch 'LAUNCHED') "rc=$LASTEXITCODE out=$out"

  # switch refused AND the app cannot be reopened: the refusal's exit code, and a last line that still says the switch failed
  $child = @"
. '$script_'
`$script:n = 0
function Get-AppProcs { `$script:n++; if (`$script:n -eq 1) { `$o = [pscustomobject]@{ Id = 7; MainWindowHandle = [IntPtr]1 }; `$o | Add-Member ScriptMethod CloseMainWindow { `$true }; `$o } }
function Find-AppLauncher { `$null }
function Invoke-Switch { Write-Host 'REFUSED: seat B'; exit 1 }
Invoke-SwitchRelaunch B
"@
  $out = & pwsh -NoProfile -Command $child 2>&1 | Out-String
  $last = @($out -split "`r?`n" | Where-Object { $_ -and $_ -notmatch '^\s' })[-1]
  Check 'switch refused, reopen failed: exit 1, last line says the switch failed' ($LASTEXITCODE -eq 1 -and $last -match '^Switch failed') "rc=$LASTEXITCODE last=$last"

  # launcher: Squirrel stub first, then Update.exe --processStart, else none
  $sq = Join-Path $env:LOCALAPPDATA 'AnthropicClaude'
  New-Item -ItemType Directory -Path $sq -Force | Out-Null
  function Get-AppxPackage { $null }
  Check 'no install: no launcher' ($null -eq (Find-AppLauncher))
  'x' | Set-Content (Join-Path $sq 'Update.exe')
  $l = Find-AppLauncher
  Check 'Update.exe --processStart claude.exe' ($l.file -eq (Join-Path $sq 'Update.exe') -and ($l.args -join ' ') -eq '--processStart claude.exe')
  'x' | Set-Content (Join-Path $sq 'claude.exe')
  $l = Find-AppLauncher
  Check 'Squirrel stub preferred' ($l.file -eq (Join-Path $sq 'claude.exe') -and $l.args.Count -eq 0)
  $script:started = @()
  Check 'Start-ClaudeApp launches the stub' ((Start-ClaudeApp) -and $script:started.Count -eq 1 -and $script:started[0][0] -eq (Join-Path $sq 'claude.exe'))

  # the app must not be started at this shell's Idle class: Normal while Start-Process runs, the old class restored after (even when it throws)
  function Start-Process { param($FilePath, $ArgumentList) $script:classAtStart = "$((Get-Process -Id $PID).PriorityClass)" }
  Check 'test shell is Idle' ("$((Get-Process -Id $PID).PriorityClass)" -eq 'Idle')
  $script:classAtStart = $null
  Check 'Start-ClaudeApp from an Idle shell: Start-Process runs at Normal' ((Start-ClaudeApp) -and $script:classAtStart -eq 'Normal') "class=$($script:classAtStart)"
  Check 'Start-ClaudeApp restores Idle afterwards' ("$((Get-Process -Id $PID).PriorityClass)" -eq 'Idle')
  function Start-Process { param($FilePath, $ArgumentList) throw 'no such launcher' }
  Check 'a failed launch returns $false and still restores Idle' ((-not (Start-ClaudeApp 6>$null)) -and "$((Get-Process -Id $PID).PriorityClass)" -eq 'Idle')
  # the app must not inherit a Claude session's environment: each session name gets what a Start-menu launch would
  # (user scope, else machine scope, else nothing) while Start-Process runs, and this process's values come back after
  # (even when it throws). The scope reads are mocked: UV = user scope, MV = machine scope.
  $script:UV = @{ CLAUDE_CODE_GIT_BASH_PATH = 'user-gb'; CLAUDE_CODE_OAUTH_TOKEN = 'user-tok'; CLAUDE_CODE_ENTRYPOINT = 'cli'
                  CLAUDE_CODE_ONLY_AT_USER = 'user-only' }
  $script:MV = @{ CLAUDE_CODE_GIT_BASH_PATH = 'machine-gb'; CLAUDE_CODE_USE_BEDROCK = 'machine-1' }
  function Get-ScopeEnv([string]$name) { if ($script:UV[$name]) { $script:UV[$name] } elseif ($script:MV[$name]) { $script:MV[$name] } else { $null } }
  function Get-ScopeEnvNames { @($script:UV.Keys) + @($script:MV.Keys) }
  $gone = [ordered]@{ CLAUDECODE = '1'; AI_AGENT = 'x'; CLAUDE_PID = '9'; CLAUDE_EFFORT = 'high'; TRACEPARENT = 't'; TRACESTATE = 'ts'
    CLAUDE_PLUGIN_DATA = 'p'; CLAUDE_CONFIG_DIR = 'd'; PR_REVIEW_CHILD = '1'; ORCHESTRATOR_SESSION = '1'; SHELL = '/usr/bin/bash'
    GIT_EDITOR = 'true'; TMPDIR = 'tmp'; TMPPREFIX = 'tp'
    MERGE_PR_SESSION = '1'; MERGE_PR_LOCK = 'l'; CODEX_COMPANION_SESSION = 'c'; ANTHROPIC_BASE_URL = 'http://127.0.0.1:18484' }
  foreach ($n in 'ENTRYPOINT', 'SESSION_ID', 'CHILD_SESSION', 'SSE_PORT', 'EXECPATH', 'USE_POWERSHELL_TOOL', 'DISABLE_AUTO_MEMORY',
                 'SESSION_ATTENDED', 'LAUNCHED_BY_SESSION_IDS', 'CHILD_NOTES_DIR', 'MESSAGING_SOCKET', 'MESSAGING_TOKEN',
                 'STARTER_MAY_HOLD_CONNECTOR_FILE', 'BRIDGE_SESSION_ID', 'BRIDGE_CHILD_HELD_TO_AUTO', 'HOST_WORKTREE',
                 'HOST_WORKTREE_FENCE') { $gone["CLAUDE_CODE_$n"] = "v-$n" }
  # session value -> the value the launch must see
  $swapped = [ordered]@{ CLAUDE_CODE_GIT_BASH_PATH = @('session-gb', 'user-gb'); CLAUDE_CODE_OAUTH_TOKEN = @('session-tok', 'user-tok')
                         CLAUDE_CODE_USE_BEDROCK = @('session-0', 'machine-1') }
  $added = [ordered]@{ CLAUDE_CODE_ONLY_AT_USER = 'user-only' }      # not set in this process: set for the launch, removed after
  $kept = [ordered]@{ KEEP_ME = 'k'; ANTHROPIC_DEFAULT_HAIKU_MODEL = 'h' }
  $all = @($gone.Keys) + @($swapped.Keys) + @($added.Keys) + @($kept.Keys)
  function Set-All { foreach ($k in $gone.Keys) { Set-Item "Env:\$k" $gone[$k] }; foreach ($k in $swapped.Keys) { Set-Item "Env:\$k" $swapped[$k][0] }
                     foreach ($k in $kept.Keys) { Set-Item "Env:\$k" $kept[$k] }; foreach ($k in $added.Keys) { Remove-Item "Env:\$k" -ErrorAction SilentlyContinue } }
  function Get-Wrong {   # names whose current value is not this process's own
    @($all | Where-Object { $want = if ($gone.Contains($_)) { $gone[$_] } elseif ($swapped.Contains($_)) { $swapped[$_][0] }
                                    elseif ($kept.Contains($_)) { $kept[$_] } else { $null }
                            [Environment]::GetEnvironmentVariable($_) -ne $want }) }
  Set-All
  function Start-Process { param($FilePath, $ArgumentList)
    $script:envAtStart = @{}; foreach ($k in $all) { $script:envAtStart[$k] = [Environment]::GetEnvironmentVariable($k) } }
  $script:envAtStart = $null
  $ok = Start-ClaudeApp
  $leaked = @($gone.Keys | Where-Object { $null -ne $script:envAtStart[$_] })
  $notScope = @($swapped.Keys | Where-Object { $script:envAtStart[$_] -ne $swapped[$_][1] })
  $notAdded = @($added.Keys | Where-Object { $script:envAtStart[$_] -ne $added[$_] })
  $lost = @($kept.Keys | Where-Object { $script:envAtStart[$_] -ne $kept[$_] })
  Check 'Start-ClaudeApp: no session-only variables while Start-Process runs (the entrypoint even with a user-scope value)' ($ok -and -not $leaked.Count) "leaked=$($leaked -join ',')"
  Check 'Start-ClaudeApp: a session name launches with its user-scope, else machine-scope, value' (-not $notScope.Count) "wrong=$($notScope -join ',')"
  Check 'Start-ClaudeApp: a user-scope name this process lacks is set for the launch' (-not $notAdded.Count) "wrong=$($notAdded -join ',')"
  Check 'Start-ClaudeApp: other settings pass through' (-not $lost.Count) "lost=$($lost -join ',')"
  $wrong = Get-Wrong
  Check 'Start-ClaudeApp restores this process''s values afterwards' (-not $wrong.Count) "wrong=$($wrong -join ',')"
  $env:ANTHROPIC_BASE_URL = 'https://gateway.example'
  Start-ClaudeApp | Out-Null
  Check 'an ANTHROPIC_BASE_URL that is not the rotate proxy passes through' ($script:envAtStart['ANTHROPIC_BASE_URL'] -eq 'https://gateway.example')
  $proxyYes = @('http://127.0.0.1:18484', 'http://localhost:18484/v1', 'http://[::1]:18484/', 'HTTP://LOCALHOST:18484',
                'http://u:p@127.0.0.1:18484/x', 'http://a@b@127.0.0.1:18484', '//127.0.0.1:18484', 'http://127.0.0.1:18484?x', ' http://127.0.0.1:18484 ', "http://127.0.0.1:18484/`nfoo", "http://127.0.0.1`t:18484")
  $proxyNo = @('https://gateway.example', 'http://127.0.0.1:8080', 'http://127.0.0.1', 'http://127.0.0.1:18484.evil.example', 'not a url', '',
               '127.0.0.1:18484', 'http://127.1:18484', 'http://2130706433:18484', 'http://[0:0:0:0:0:0:0:1]:18484', 'http://127.0.0.1:18484@evil.example/', "`u{212A}ttp://localhost:18484")
  $bad = @($proxyYes | Where-Object { -not (Test-RotateProxyUrl $_) }) + @($proxyNo | Where-Object { Test-RotateProxyUrl $_ })
  Check 'Test-RotateProxyUrl follows via_proxy()''s URL rule: loopback host at the proxy port, any path' (-not $bad.Count) "wrong=$($bad -join ', ')"
  $env:CLAUDE_ROTATE_PROXY_PORT = '19000'
  Check 'Test-RotateProxyUrl honours CLAUDE_ROTATE_PROXY_PORT, and still knows the 18484 URL the rotator writes' ((Test-RotateProxyUrl 'http://127.0.0.1:19000') -and (Test-RotateProxyUrl 'http://127.0.0.1:18484') -and -not (Test-RotateProxyUrl 'http://127.0.0.1:19001'))
  Remove-Item Env:\CLAUDE_ROTATE_PROXY_PORT
  $script:UV['CLAUDE_ROTATE_PROXY_PORT'] = '19500'
  Check 'Test-RotateProxyUrl also honours a CLAUDE_ROTATE_PROXY_PORT persisted at user scope' (Test-RotateProxyUrl 'http://127.0.0.1:19500')
  $script:UV.Remove('CLAUDE_ROTATE_PROXY_PORT')
  Remove-Item Env:\ANTHROPIC_BASE_URL; $script:UV['ANTHROPIC_BASE_URL'] = 'http://127.0.0.1:18484'
  Start-ClaudeApp | Out-Null
  Check 'a proxy ANTHROPIC_BASE_URL set only at user scope is given to the app' ($script:envAtStart['ANTHROPIC_BASE_URL'] -eq 'http://127.0.0.1:18484')
  Check '... and removed again after' ($null -eq $env:ANTHROPIC_BASE_URL)
  $env:ANTHROPIC_BASE_URL = 'https://gateway.example'
  Start-ClaudeApp | Out-Null
  Check 'a process gateway URL gives way to a user-scope proxy URL, as on a Start-menu launch' ($script:envAtStart['ANTHROPIC_BASE_URL'] -eq 'http://127.0.0.1:18484')
  Check '... and the gateway URL comes back after' ($env:ANTHROPIC_BASE_URL -eq 'https://gateway.example')
  $script:UV.Remove('ANTHROPIC_BASE_URL')
  Set-All
  function Start-Process { param($FilePath, $ArgumentList) throw 'no such launcher' }
  $failed = -not (Start-ClaudeApp 6>$null); $wrong = Get-Wrong
  Check 'a failed launch still restores this process''s values' ($failed -and -not $wrong.Count) "wrong=$($wrong -join ',')"
  Remove-Item Function:\Get-ScopeEnv, Function:\Get-ScopeEnvNames; . $script_   # back to the real ones
  Check 'the real Get-ScopeEnv returns $null for an unset name' ($null -eq (Get-ScopeEnv 'APP_RELAUNCH_TEST_NO_SUCH_VAR'))
  $threw = $false; try { $sn = @(Get-ScopeEnvNames) } catch { $threw = $true }
  Check 'the real Get-ScopeEnvNames returns a list without throwing' (-not $threw -and $sn -is [array])
  if ($env:OS -eq 'Windows_NT') {   # off Windows .NET has no user or machine scope, so the list is empty there
    Check 'the real Get-ScopeEnvNames finds Path at machine scope' ($sn -contains 'Path')
  }
  foreach ($k in $all) { Remove-Item "Env:\$k" -ErrorAction SilentlyContinue }
  # (a real launched child is not started here: it would run at Normal, and every test process stays at Idle. The mocked Start-Process above
  # already proves Start-Process runs while this shell is at Normal, which is the class a child inherits.)
} finally {
  try {
    # One variable that will not restore must not stop the rest, but it is reported and fails the run.
    $unrestored = @()
    foreach ($k in @(Get-ChildItem Env: | ForEach-Object Name)) {
      if (-not $k.StartsWith('=') -and -not $envSnap.ContainsKey($k)) {
        try { Remove-Item -LiteralPath "Env:\$k" -ErrorAction Stop } catch { $unrestored += $k }
      }
    }
    foreach ($k in $envSnap.Keys) {
      try { Set-Item -LiteralPath "Env:\$k" -Value $envSnap[$k] -ErrorAction Stop } catch { $unrestored += $k }
    }
    if ($unrestored.Count) { $fail++; Write-Host "  FAIL  environment not restored: $($unrestored -join ', ')" -ForegroundColor Red }
  } finally {
    Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
  }
}
if ($fail) { Write-Host "$fail FAILED" -ForegroundColor Red; exit 1 }
Write-Host 'test-app-relaunch: all passed' -ForegroundColor Green
