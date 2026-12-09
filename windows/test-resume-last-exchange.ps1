<#
test-resume-last-exchange.ps1 — self-check for Test-StoppedByLimit in claude-resume-sessions.ps1.

  pwsh -NoProfile -File test-resume-last-exchange.ps1      (from the rotator folder)

Loads the script's real Get-LastExchange and Test-StoppedByLimit (via the parser, so the
script's top-level code does not run) against transcript tails shaped like the two
2026-12-03 matar stalls.
#>
$ErrorActionPreference = 'Stop'
$fail = 0
function Check([string]$name, [bool]$ok, [string]$detail = '') {
  if ($ok) { Write-Host "  PASS  $name" -ForegroundColor Green }
  else { $script:fail++; Write-Host "  FAIL  $name  $detail" -ForegroundColor Red }
}

$src = Join-Path $PSScriptRoot 'claude-resume-sessions.ps1'
$ast = [System.Management.Automation.Language.Parser]::ParseFile($src, [ref]$null, [ref]$null)
foreach ($n in 'Get-LastExchange', 'Test-StoppedByLimit') {
  $f = $ast.Find({ param($x) $x -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $x.Name -eq $n }, $true)
  if (-not $f) { throw "function $n not found in $src" }
  . ([scriptblock]::Create($f.Extent.Text))
}

$LimitErrors = @('rate_limit', 'billing_error')
$ProjectsDir = Join-Path ([IO.Path]::GetTempPath()) ("resume-test-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path (Join-Path $ProjectsDir 'proj') | Out-Null
$script:sessionId = $null
function Get-SessionFile([int]$p) { [pscustomobject]@{ sessionId = $script:sessionId; status = 'idle' } }

$limit = '{"type":"assistant","isSidechain":false,"isApiErrorMessage":true,"error":"rate_limit","timestamp":"2026-12-03T07:33:32.004Z","message":{"role":"assistant","content":[{"type":"text","text":"You''ve hit your org''s monthly spend limit"}]}}'
$prompt = '{"type":"user","isSidechain":false,"timestamp":"2026-12-03T07:33:00.000Z","message":{"role":"user","content":"go on"}}'
$sys = '{"type":"system","timestamp":"2026-12-03T07:33:32.009Z"}'
$qop = '{"type":"queue-operation","operation":"enqueue","timestamp":"2026-12-03T07:33:37.158Z","content":"<task-notification>\n<task-id>x</task-id>\n</task-notification>"}'
$notif = '{"type":"user","isSidechain":false,"origin":{"kind":"task-notification","producer":"session-task","runId":"0mx6ailfb-95d32f89"},"timestamp":"2026-12-03T07:33:37.202Z","message":{"role":"user","content":"<task-notification>\n<task-id>a4210f123e08c2576</task-id>\n<status>completed</status>\n</task-notification>"}}'
$stamped = '{"type":"user","isSidechain":false,"origin":{"kind":"task-notification"},"timestamp":"2026-12-03T07:33:38.000Z","message":{"role":"user","content":"<system-reminder>x</system-reminder>\n<task-notification></task-notification>"}}'
$typedTag = '{"type":"user","isSidechain":false,"origin":{"kind":"human"},"timestamp":"2026-12-03T07:34:00.000Z","message":{"role":"user","content":"<task-notification> pasted by hand"}}'
$legacy = '{"type":"user","isSidechain":false,"timestamp":"2026-12-03T07:33:37.202Z","message":{"role":"user","content":"<task-notification>\n<status>completed</status>\n</task-notification>"}}'
$resub = '{"type":"user","isSidechain":false,"origin":{"kind":"plugin","name":"cache-keeper","asUser":true},"timestamp":"2026-12-03T07:33:39.000Z","message":{"role":"user","content":"<task-notification>\n<status>completed</status>\n</task-notification>"}}'
$peerTag = '{"type":"user","isSidechain":false,"origin":{"kind":"peer"},"timestamp":"2026-12-03T07:34:00.000Z","message":{"role":"user","content":"<task-notification> quoted by a peer"}}'
$compact = '{"type":"user","isSidechain":false,"origin":{"kind":"plugin","name":"compact-early"},"timestamp":"2026-12-03T07:33:40.000Z","message":{"role":"user","content":"<command-name>/compact</command-name>\n            <command-message>compact</command-message>\n            <command-args></command-args>"}}'
$rawCompact = '{"type":"user","isSidechain":false,"origin":{"kind":"plugin","name":"cache-keeper"},"timestamp":"2026-12-03T07:33:41.000Z","message":{"role":"user","content":"/compact"}}'
$skill = '{"type":"user","isSidechain":false,"origin":{"kind":"plugin","name":"compact-early"},"timestamp":"2026-12-03T07:33:42.000Z","message":{"role":"user","content":"<command-message>orch-pass</command-message>\n<command-name>/orch-pass</command-name>"}}'
$summary = '{"type":"user","isSidechain":false,"isCompactSummary":true,"isVisibleInTranscriptOnly":true,"timestamp":"2026-12-09T07:33:43.000Z","message":{"role":"user","content":"This session is being continued from a previous conversation that ran out of context."}}'
$caveat = '{"type":"user","isSidechain":false,"isMeta":true,"timestamp":"2026-12-09T07:33:43.100Z","message":{"role":"user","content":"<local-command-caveat>Caveat</local-command-caveat>"}}'
$stdout = '{"type":"user","isSidechain":false,"timestamp":"2026-12-09T07:33:43.200Z","message":{"role":"user","content":"<local-command-stdout>Compacted</local-command-stdout>"}}'
$snap = '{"type":"file-history-snapshot"}'
$real = '{"type":"user","isSidechain":false,"timestamp":"2026-12-03T07:40:00.000Z","message":{"role":"user","content":"please continue"}}'
$answer = '{"type":"assistant","isSidechain":false,"timestamp":"2026-12-03T07:41:00.000Z","message":{"role":"assistant","content":[{"type":"text","text":"done"}]}}'

function Verdict([string[]]$lines) {
  $script:sessionId = [guid]::NewGuid().ToString()
  Set-Content -Path (Join-Path $ProjectsDir "proj/$($script:sessionId).jsonl") -Value $lines -Encoding utf8
  (Test-StoppedByLimit 1)[0]
}

try {
  Check '05:29 shape: limit then queue-operations -> yes' ((Verdict @($prompt, $limit, $qop, $snap, $qop)) -eq 'yes')
  Check '07:33 shape: limit then a task-notification user entry -> yes' ((Verdict @($prompt, $limit, $sys, $sys, $qop, $qop, $notif, $snap)) -eq 'yes')
  Check 'a real user message after the limit still counts -> no' ((Verdict @($prompt, $limit, $notif, $real)) -eq 'no')
  Check 'a notification after a normal finished turn -> no' ((Verdict @($prompt, $answer, $notif)) -eq 'no')
  Check 'a stamped notification with leading text after the limit -> yes' ((Verdict @($prompt, $limit, $stamped)) -eq 'yes')
  Check 'a human-stamped line that opens with the tag -> no' ((Verdict @($prompt, $limit, $typedTag)) -eq 'no')
  Check 'an unstamped (older CLI) notification after the limit -> yes' ((Verdict @($prompt, $limit, $legacy)) -eq 'yes')
  Check 'a cache-keeper resubmitted notification after the limit -> yes' ((Verdict @($prompt, $limit, $resub)) -eq 'yes')
  Check 'another kind (peer) that opens with the tag -> no' ((Verdict @($prompt, $limit, $peerTag)) -eq 'no')
  Check 'a plugin-run /compact echo after the limit -> yes' ((Verdict @($prompt, $limit, $compact)) -eq 'yes')
  Check 'a plugin-written raw /compact after the limit -> yes' ((Verdict @($prompt, $limit, $rawCompact)) -eq 'yes')
  Check 'CLI 2.1.335+ shape: limit, compact summary, caveat, /compact echo, stdout -> yes' ((Verdict @($prompt, $limit, $summary, $caveat, $compact, $stdout)) -eq 'yes')
  Check 'a real user message after that compact still counts -> no' ((Verdict @($prompt, $limit, $summary, $caveat, $compact, $stdout, $real)) -eq 'no')
  Check 'a plugin-run skill invocation still starts a turn -> no' ((Verdict @($prompt, $limit, $skill)) -eq 'no')
} finally {
  Remove-Item -LiteralPath $ProjectsDir -Recurse -Force
}

if ($fail) { Write-Host "$fail check(s) failed" -ForegroundColor Red; exit 1 }
Write-Host 'all checks passed' -ForegroundColor Green
