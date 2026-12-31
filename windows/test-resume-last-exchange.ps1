<#
test-resume-last-exchange.ps1 — self-check for Test-StoppedByLimit in claude-resume-sessions.ps1.

  pwsh -NoProfile -File test-resume-last-exchange.ps1      (from the rotator folder)

Loads the script's real Get-EntryKindText, Get-LocalStdoutKind, Test-NotAnAnswer, Get-LastExchange and Test-StoppedByLimit (via the parser, so the
script's top-level code does not run) against transcript tails shaped like the two
2026-12-03 matar stalls.
#>
$ErrorActionPreference = 'Stop'
try { (Get-Process -Id $PID).PriorityClass = 'Idle' } catch {}      # first: every child below inherits Idle
$fail = 0
function Check([string]$name, [bool]$ok, [string]$detail = '') {
  if ($ok) { Write-Host "  PASS  $name" -ForegroundColor Green }
  else { $script:fail++; Write-Host "  FAIL  $name  $detail" -ForegroundColor Red }
}

$src = Join-Path $PSScriptRoot 'claude-resume-sessions.ps1'
$ast = [System.Management.Automation.Language.Parser]::ParseFile($src, [ref]$null, [ref]$null)
foreach ($n in 'Get-EntryKindText', 'Get-LocalStdoutKind', 'Test-NotAnAnswer', 'Get-LastExchange', 'Test-StoppedByLimit') {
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
$compactBare = '{"type":"user","isSidechain":false,"timestamp":"2026-12-03T07:33:40.500Z","message":{"role":"user","content":"<command-name>/compact</command-name>\n            <command-message>compact</command-message>\n            <command-args></command-args>"}}'
$skill = '{"type":"user","isSidechain":false,"origin":{"kind":"plugin","name":"compact-early"},"timestamp":"2026-12-03T07:33:42.000Z","message":{"role":"user","content":"<command-message>orch-pass</command-message>\n<command-name>/orch-pass</command-name>"}}'
$summary = '{"type":"user","isSidechain":false,"isCompactSummary":true,"isVisibleInTranscriptOnly":true,"timestamp":"2026-12-09T07:33:43.000Z","message":{"role":"user","content":"This session is being continued from a previous conversation that ran out of context."}}'
$caveat = '{"type":"user","isSidechain":false,"isMeta":true,"timestamp":"2026-12-09T07:33:43.100Z","message":{"role":"user","content":"<local-command-caveat>Caveat</local-command-caveat>"}}'
$stdout = '{"type":"user","isSidechain":false,"timestamp":"2026-12-09T07:33:43.200Z","message":{"role":"user","content":"<local-command-stdout>Compacted</local-command-stdout>"}}'
# Shared with test-stopfailure-rotate.py (same names): built with ConvertTo-Json so every shape is exact.
function UserLine($content, $kind = $null, $extra = @{}) {
  $e = [ordered]@{ type = 'user'; message = [ordered]@{ role = 'user'; content = $content } }
  if ($null -ne $kind) { $e.origin = [ordered]@{ kind = $kind } }
  foreach ($k in $extra.Keys) { $e[$k] = $extra[$k] }
  $e | ConvertTo-Json -Compress -Depth 6
}
$noticeXml = "<task-notification>`n<status>completed</status>`n</task-notification>"
$rlEcho = UserLine "<command-name>/rate-limit-options</command-name>`n            <command-message>rate-limit-options</command-message>`n            <command-args></command-args>"
$rlArmed = UserLine '<local-command-stdout>Claude Code will continue automatically at 3:10am. Keep this session open; it may still pause for permission prompts.</local-command-stdout>'
$rlCancelled = UserLine '<local-command-stdout>Automatic continue cancelled. Your session will wait for you instead; /rate-limit-options can arm it again.</local-command-stdout>'
$rlNotice = '{"type":"system","subtype":"informational","level":"notice","isMeta":false,"content":"Automatic continue cancelled \u00b7 /rate-limit-options to wait again"}'
$ghostNotice = UserLine ("<task-notification>`n<status>completed</status>`n<summary>x <local-command-stdout>Claude Code will continue automatically at 3:10am.</summary>`n</task-notification>")
$rlHookDrop = '{"type":"system","subtype":"informational","level":"info","content":"Prompt dropped by a hook: cache-keeper: compacting first"}'
$rlSysArm = '{"type":"system","subtype":"informational","level":"info","content":"Usage limit reached \u00b7 set to continue automatically at 3pm"}'
$snap = '{"type":"file-history-snapshot"}'
$real = '{"type":"user","isSidechain":false,"timestamp":"2026-12-03T07:40:00.000Z","message":{"role":"user","content":"please continue"}}'
$answer = '{"type":"assistant","isSidechain":false,"timestamp":"2026-12-03T07:41:00.000Z","message":{"role":"assistant","content":[{"type":"text","text":"done"}]}}'

function Verdict([string[]]$lines) {
  $script:sessionId = [guid]::NewGuid().ToString()
  Set-Content -Path (Join-Path $ProjectsDir "proj/$($script:sessionId).jsonl") -Value $lines -Encoding utf8
  (Test-StoppedByLimit 1)[0]
}

function Reason([string[]]$lines) {
  $script:sessionId = [guid]::NewGuid().ToString()
  Set-Content -Path (Join-Path $ProjectsDir "proj/$($script:sessionId).jsonl") -Value $lines -Encoding utf8
  (Test-StoppedByLimit 1)[1]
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
  Check 'CLI compact shape: limit, compact summary, caveat, unstamped /compact echo, stdout -> yes' ((Verdict @($prompt, $limit, $summary, $caveat, $compactBare, $stdout)) -eq 'yes')
  Check 'a real user message after that compact still counts -> no' ((Verdict @($prompt, $limit, $summary, $caveat, $compactBare, $stdout, $real)) -eq 'no')
  Check 'a plugin-run skill invocation still starts a turn -> no' ((Verdict @($prompt, $limit, $skill)) -eq 'no')
  Check 'an unstamped /compact echo (the real shape) after the limit -> yes' ((Verdict @($prompt, $limit, $compactBare)) -eq 'yes')
  Check 'an armed /rate-limit-options pair after the limit -> yes' ((Verdict @($prompt, $limit, $rlEcho, $rlArmed)) -eq 'yes')
  Check 'a cancelled /rate-limit-options pair is an answer -> no' ((Verdict @($prompt, $limit, $rlEcho, $rlCancelled)) -eq 'no')
  Check 'an armed pair then an unstamped task-notification -> yes' ((Verdict @($prompt, $limit, $rlEcho, $rlArmed, (UserLine $noticeXml))) -eq 'yes')
  Check 'an app /compact echo stamped human -> yes' ((Verdict @($prompt, $limit, (UserLine "<command-message>compact</command-message>`n<command-name>/compact</command-name>`n<command-args></command-args>" 'human'))) -eq 'yes')
  Check 'a plugin line led by a system-reminder, then a task-notification -> yes' ((Verdict @($prompt, $limit, (UserLine ("<system-reminder>`nx`n</system-reminder>`n`n" + $noticeXml) 'plugin'))) -eq 'yes')
  Check 'a cache-keeper resent task-notification -> yes' ((Verdict @($prompt, $limit, (UserLine ("The cache-keeper plugin sent a message:`n[task-notification message, resent by cache-keeper]`n" + $noticeXml) 'plugin'))) -eq 'yes')
  Check 'a cache-statusband resent task-notification -> yes' ((Verdict @($prompt, $limit, (UserLine ("The cache-statusband plugin sent a message:`n[task-notification message, resent by cache-keeper]`n" + $noticeXml) 'plugin'))) -eq 'yes')
  Check 'a resend signed by cache-statusband -> yes' ((Verdict @($prompt, $limit, (UserLine ("[task-notification message, resent by cache-statusband]`n" + $noticeXml) 'plugin'))) -eq 'yes')
  Check 'a lead from a plugin named with digits and underscores -> yes' ((Verdict @($prompt, $limit, (UserLine ("The claude_mem2 plugin sent a message:`n" + $noticeXml) 'plugin'))) -eq 'yes')
  Check 'an unstamped line with the tag mid-text is an answer -> no' ((Verdict @($prompt, $limit, (UserLine 'please look at <task-notification> above'))) -eq 'no')
  Check 'a plugin line with the tag mid-text is an answer -> no' ((Verdict @($prompt, $limit, (UserLine 'please look at <task-notification> above' 'plugin'))) -eq 'no')
  Check 'array content that opens with the tag -> yes' ((Verdict @($prompt, $limit, (UserLine @(@{ type = 'text'; text = $noticeXml })))) -eq 'yes')
  Check 'array content with a non-object first element is an answer -> no' ((Verdict @($prompt, $limit, (UserLine @('<task-notification>')))) -eq 'no')
  Check 'an unstamped /COMPACT is an answer (case-sensitive) -> no' ((Verdict @($prompt, $limit, (UserLine '/COMPACT'))) -eq 'no')
  Check 'origin.kind Task-Notification (wrong case) with plain text is an answer -> no' ((Verdict @($prompt, $limit, (UserLine 'hello' 'Task-Notification'))) -eq 'no')
  Check "isCompactSummary as the string 'true' is an answer -> no" ((Verdict @($prompt, $limit, (UserLine 'ordinary text' $null @{ isCompactSummary = 'true' }))) -eq 'no')
  Check 'a human-stamped pasted task-notification is an answer -> no' ((Verdict @($prompt, $limit, (UserLine $noticeXml 'human'))) -eq 'no')
  Check 'a non-object message is an answer, not a crash -> no' ((Verdict @($prompt, $limit, '{"type":"user","message":"plain"}')) -eq 'no')
  Check 'a non-string origin.kind is read as unstamped -> yes' ((Verdict @($prompt, $limit, ('{"type":"user","origin":{"kind":5},"message":{"role":"user","content":' + ($noticeXml | ConvertTo-Json -Compress) + '}}'))) -eq 'yes')
  Check 'limit, echo, cancelled, echo, armed -> stopped' ((Verdict @($prompt, $limit, $rlEcho, $rlCancelled, $rlEcho, $rlArmed)) -eq 'yes')
  Check 'limit, echo, armed, echo, cancelled -> answered' ((Verdict @($prompt, $limit, $rlEcho, $rlArmed, $rlEcho, $rlCancelled)) -eq 'no')
  Check 'limit, echo, cancelled, then a cache-keeper /compact and its stdout -> answered' ((Verdict @($prompt, $limit, $rlEcho, $rlCancelled, $rawCompact, (UserLine '<local-command-stdout>Compacted. ctrl+o to see full summary</local-command-stdout>'))) -eq 'no')
  Check 'an unstamped "see <local-command-stdout> above" is an answer' ((Verdict @($prompt, $limit, (UserLine 'see <local-command-stdout> above'))) -eq 'no')
  Check 'an unstamped "please /compact" is an answer' ((Verdict @($prompt, $limit, (UserLine 'please /compact'))) -eq 'no')
  Check 'an unstamped "x <command-name>/rate-limit-options</command-name>" is an answer' ((Verdict @($prompt, $limit, (UserLine 'x <command-name>/rate-limit-options</command-name>'))) -eq 'no')
  Check 'an unstamped "x The cache-keeper plugin sent a message:\n/compact" is an answer' ((Verdict @($prompt, $limit, (UserLine "x The cache-keeper plugin sent a message:`n/compact"))) -eq 'no')
  Check 'an unstamped "/compact The cache-keeper plugin sent a message:" is an answer' ((Verdict @($prompt, $limit, (UserLine '/compact The cache-keeper plugin sent a message:'))) -eq 'no')
  Check 'an unstamped "/compact [task-notification message, resent by cache-keeper]" is an answer' ((Verdict @($prompt, $limit, (UserLine '/compact [task-notification message, resent by cache-keeper]'))) -eq 'no')
  Check 'an unstamped "/compact <system-reminder>x</system-reminder>" is an answer' ((Verdict @($prompt, $limit, (UserLine '/compact <system-reminder>x</system-reminder>'))) -eq 'no')
  $xCancel = UserLine 'x <local-command-stdout>Automatic continue cancelled' 'human'
  Check 'limit, echo, armed, then a human-stamped "x <local-command-stdout>Automatic continue cancelled" is an answer' ((Verdict @($prompt, $limit, $rlEcho, $rlArmed, $xCancel)) -eq 'no')
  Check 'limit, a human-stamped "x <local-command-stdout>Automatic continue cancelled", echo, armed is an answer' ((Verdict @($prompt, $limit, $xCancel, $rlEcho, $rlArmed)) -eq 'no')
  Check 'limit, echo, armed, notice cancel -> answered' ((Verdict @($prompt, $limit, $rlEcho, $rlArmed, $rlNotice)) -eq 'no')
  # A notice decides nothing: entries newer than it are looked past, entries older than it are read plainly (the first user/assistant entry is the answer).
  Check 'limit, echo, armed, notice cancel, /compact -> answered' ((Verdict @($prompt, $limit, $rlEcho, $rlArmed, $rlNotice, (UserLine '/compact'))) -eq 'no')
  Check 'limit, echo, armed, notice cancel, task notice -> answered' ((Verdict @($prompt, $limit, $rlEcho, $rlArmed, $rlNotice, (UserLine $noticeXml))) -eq 'no')
  Check 'a sidechain notice cancel is ignored' ((Verdict @($prompt, $limit, $rlEcho, $rlArmed, ($rlNotice -replace '"isMeta":false', '"isMeta":false,"isSidechain":true'))) -eq 'yes')
  Check 'a meta notice cancel is ignored' ((Verdict @($prompt, $limit, $rlEcho, $rlArmed, ($rlNotice -replace '"isMeta":false', '"isMeta":true'))) -eq 'yes')
  Check 'a system line quoting the cancel mid-text does not end the look-past' ((Verdict @($prompt, $limit, $rlEcho, $rlArmed, ($rlNotice -replace '"content":"Automatic', '"content":"x Automatic'))) -eq 'yes')
  Check 'a lower-case cancel notice does not end the look-past' ((Verdict @($prompt, $limit, $rlEcho, $rlArmed, ($rlNotice -replace '"content":"Automatic', '"content":"automatic'))) -eq 'yes')
  Check 'limit, notice cancel (no armed) -> stopped' ((Verdict @($prompt, $limit, $rlNotice)) -eq 'yes')
  Check 'limit, sys-arm line, notice cancel, nothing after -> stopped' ((Verdict @($prompt, $limit, $rlSysArm, $rlNotice)) -eq 'yes')
  Check "limit, notice cancel, system 'Prompt dropped by a hook: cache-keeper: compacting first' -> stopped" ((Verdict @($prompt, $limit, $rlNotice, $rlHookDrop)) -eq 'yes')
  Check 'limit, cancelled stdout, notice cancel -> answered' ((Verdict @($prompt, $limit, $rlCancelled, $rlNotice)) -eq 'no')
  Check 'limit, sys-arm line, task notice, notice cancel -> answered' ((Verdict @($prompt, $limit, $rlSysArm, (UserLine $noticeXml), $rlNotice)) -eq 'no')
  Check 'limit, sys-arm line, notice cancel, task notice -> stopped' ((Verdict @($prompt, $limit, $rlSysArm, $rlNotice, (UserLine $noticeXml))) -eq 'yes')
  Check 'limit, echo, armed, notice cancel, echo, armed -> answered' ((Verdict @($prompt, $limit, $rlEcho, $rlArmed, $rlNotice, $rlEcho, $rlArmed)) -eq 'no')
  Check 'limit, echo, notice-less cancel stdout, echo, armed, notice cancel -> answered' ((Verdict @($prompt, $limit, $rlEcho, $rlCancelled, $rlEcho, $rlArmed, $rlNotice)) -eq 'no')
  Check 'limit, echo, cancelled stdout, then an unstamped task notice quoting the armed text mid-body -> answered' ((Verdict @($prompt, $limit, $rlEcho, $rlCancelled, $ghostNotice)) -eq 'no')
  # A walk that runs off the tail answers as the old walk did: the newest entry it looked past (here a lone task notice), so the verdict is 'no', not 'unknown'.
  Check 'a tail holding only a task notice -> no' ((Verdict @($notif)) -eq 'no')
  Check 'a tail holding only a task notice gets its own reason' ((Reason @($notif)) -eq 'no turn in the tail (only harness entries)')
  # The raw U+2028 must sit in the JSON line itself (not as a \u2028 escape): a reader that splits lines on it would cut this line in two.
  Check 'an unstamped line holding a raw U+2028 is an answer' ((Verdict @($prompt, $limit, ('{"type":"user","message":{"role":"user","content":"please go on' + [char]0x2028 + 'thanks"}}'))) -eq 'no')
  Check 'a cancelled /rate-limit-options pair gets its own reason' ((Reason @($prompt, $limit, $rlEcho, $rlCancelled)) -eq 'automatic continue was cancelled (/rate-limit-options)')
  Check 'an ordinary user message keeps the generic reason' ((Reason @($prompt, $limit, $real)) -eq 'last entry is a user message (already answered or still working)')
  Check 'a human-stamped system-reminder then hello is an answer' ((Verdict @($prompt, $limit, (UserLine "<system-reminder>`nx`n</system-reminder>`n`nhello" 'human'))) -eq 'no')
  Check 'a human-stamped system-reminder then /compact is skipped' ((Verdict @($prompt, $limit, (UserLine "<system-reminder>`nx`n</system-reminder>`n/compact" 'human'))) -eq 'yes')

  # #75: the third element names what the walk looked past, only when that changed the verdict, and marks limit-held skips.
  function Note([string[]]$lines) {
    $script:sessionId = [guid]::NewGuid().ToString()
    Set-Content -Path (Join-Path $ProjectsDir "proj/$($script:sessionId).jsonl") -Value $lines -Encoding utf8
    (Test-StoppedByLimit 1)[2]
  }
  Check '#75 a limit stop found behind a task notice names it' ((Note @($prompt, $limit, $notif)) -eq 'task-notification')
  Check '#75 unstamped and plugin notices say which' (((Note @($prompt, $limit, $legacy)) -eq 'task-notification (unstamped)') -and ((Note @($prompt, $limit, $resub)) -eq 'task-notification (plugin)'))
  Check '#75 the CLI compact shape names each kind once, newest first' ((Note @($prompt, $limit, $summary, $caveat, $compactBare, $stdout)) -eq 'local-command stdout, /compact echo, compact summary') (Note @($prompt, $limit, $summary, $caveat, $compactBare, $stdout))
  Check '#75 an overridden cancel is named' ((Note @($prompt, $limit, $rlEcho, $rlCancelled, $rlEcho, $rlArmed)) -eq 'local-command stdout, /rate-limit-options echo, cancelled automatic continue, overridden by a newer armed one') (Note @($prompt, $limit, $rlEcho, $rlCancelled, $rlEcho, $rlArmed))
  Check '#75 a limit stop that is the newest entry: nothing looked past, no note' ((Note @($prompt, $limit)) -eq '')
  Check '#75 a skip that did not change the verdict is not noted (finished turn, then a notice)' ([string](Note @($prompt, $answer, $notif)) -eq '')
  Check '#75 nor a real user message behind a notice' ([string](Note @($prompt, $limit, $notif, $real)) -eq '')
  Check '#75 a look-past before a notice cancel that decided the verdict is still noted' ((Note @($prompt, $limit, $rlNotice, $notif)) -eq 'task-notification') (Note @($prompt, $limit, $rlNotice, $notif))
  Check '#75 a cancelled automatic continue is a limit-held skip' ((Note @($prompt, $limit, $rlEcho, $rlCancelled)) -eq 'limit')
  Check '#75 a tail of only harness lines is a limit-held skip' ((Note @($notif)) -eq 'limit')
  Check '#75 an ordinary user message is an idle skip' ([string](Note @($prompt, $limit, $real)) -eq '')
} finally {
  Remove-Item -LiteralPath $ProjectsDir -Recurse -Force
}

# #75: Ping-ActiveSessions (claude-cli-account.ps1) logs what the resume script printed: limit-held skips by pid and reason, counted apart from
# the idle ones, and each looked-past verdict. The real function, run from a temp folder beside a stub claude-resume-sessions.ps1 (never the real one).
$acctAst = [System.Management.Automation.Language.Parser]::ParseFile((Join-Path $PSScriptRoot 'claude-cli-account.ps1'), [ref]$null, [ref]$null)
$Root = Join-Path ([IO.Path]::GetTempPath()) ("ping-test-" + [guid]::NewGuid().ToString('N')); New-Item -ItemType Directory -Path $Root | Out-Null
$stub = Join-Path $Root 'claude-resume-sessions.ps1'; $pingLock = 'Global\claude-rotator-notify-test-' + [guid]::NewGuid().ToString('N')
$script:rlog = @()
function Write-RotateLog([string]$m, [string]$c) { $script:rlog += $m }
try {
  # dot-sourced from a file, so its $PSCommandPath finds the script beside it as in production (a [scriptblock]::Create has none)
  $defs = foreach ($n in 'ConvertTo-SanitizedNote', 'Ping-ActiveSessions') { $acctAst.Find({ param($x) $x -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $x.Name -eq $n }, $true).Extent.Text }
  Set-Content -LiteralPath (Join-Path $Root 'ping.ps1') -Value ($defs -join "`n") -Encoding utf8
  . (Join-Path $Root 'ping.ps1')
  Set-Content -LiteralPath $stub -Encoding utf8 -Value @'
param([switch]$OwnWindowOnly, [string]$Prompt)
Write-Host "args own=$OwnWindowOnly prompt=$Prompt" *> "$PSScriptRoot\args.txt"
Write-Host 'Own-window session pid 11'; Write-Host 'OK injected into PID 11'
Write-Host 'Skipped idle session pid 12: its last turn ended normally (finished, or waiting on a question)'
Write-Host 'Skipped held session pid 13: automatic continue was cancelled (/rate-limit-options)'
Write-Host 'Skipped held session pid 14: no turn in the tail (only harness entries)'
Write-Host 'Limit stop found behind skipped lines, pid 11: task-notification'
'@
  $msg = 'Usage reset: the "session" limit capped - continue where you left off.'
  Ping-ActiveSessions $msg -LockName $pingLock
  Check '#142 the resume script gets -OwnWindowOnly and the whole message' ((Get-Content (Join-Path $Root 'args.txt') -Raw).Trim() -ceq "args own=True prompt=$msg") (Get-Content (Join-Path $Root 'args.txt') -Raw)
  $sum = @($script:rlog | Where-Object { $_ -like '  pinged *' })
  Check '#75 Ping-ActiveSessions counts idle and held skips apart' (($sum.Count -eq 1) -and ($sum[0] -like '*skipped 1 not stopped by a limit, skipped 2 held (not resumed, see above)*') -and ($sum[0] -like '  pinged 1 *')) ($sum -join ' | ')
  Check '#75 each held skip is logged by pid and reason' ((@($script:rlog) -contains '  skipped held session pid 13: automatic continue was cancelled (/rate-limit-options)') -and (@($script:rlog) -contains '  skipped held session pid 14: no turn in the tail (only harness entries)')) ($script:rlog -join ' | ')
  Check '#75 a verdict a looked-past line decided is logged with its kind' (@($script:rlog) -contains '  limit stop found behind skipped lines, pid 11: task-notification') ($script:rlog -join ' | ')

  # #142: it runs outside the check lock, so a failure or a hang must end, be logged, and leave the caller running
  $script:rlog = @()
  Set-Content -LiteralPath $stub -Encoding utf8 -Value 'param([switch]$OwnWindowOnly, [string]$Prompt); throw "boom 17"'
  Ping-ActiveSessions 'msg' -LockName $pingLock
  Check '#142 a notification that fails is logged with its reason' (@($script:rlog | Where-Object { $_ -match 'notification FAILED, exit 1; the switch stands: .*boom 17' }).Count -eq 1) ($script:rlog -join ' | ')

  $script:rlog = @(); $sw = [Diagnostics.Stopwatch]::StartNew()
  Set-Content -LiteralPath $stub -Encoding utf8 -Value 'param([switch]$OwnWindowOnly, [string]$Prompt); Write-Host "Own-window session pid 11"; Write-Host "OK injected into PID 11"; Set-Content "$PSScriptRoot\hang.pid" $PID; Start-Sleep 300'
  Ping-ActiveSessions 'msg' -TimeoutSec 15 -LockName $pingLock
  Check '#142 a notification that hangs is stopped at its limit and logged' ($sw.Elapsed.TotalSeconds -lt 60 -and @($script:rlog | Where-Object { $_ -match 'notification stopped after 15 s; the switch stands' }).Count -eq 1) ("{0:n0}s {1}" -f $sw.Elapsed.TotalSeconds, ($script:rlog -join ' | '))
  Check '#142 ... what it did before that is still counted' (@($script:rlog | Where-Object { $_ -like '  pinged 1 *' }).Count -eq 1) ($script:rlog -join ' | ')
  $hung = "$(Get-Content (Join-Path $Root 'hang.pid') -ErrorAction SilentlyContinue)".Trim()
  if ($hung) { Wait-Process -Id $hung -Timeout 15 -ErrorAction SilentlyContinue }      # a kill returns before the process is gone
  Check '#142 ... and its process is gone' ($hung -and -not (Get-Process -Id $hung -ErrorAction SilentlyContinue)) "pid '$hung'"

  # two at once: the later one starts its script only after the earlier one let go
  Set-Content -LiteralPath $stub -Encoding utf8 -Value 'param([switch]$OwnWindowOnly, [string]$Prompt); Set-Content "$PSScriptRoot\second.txt" ([DateTime]::UtcNow.Ticks)'
  $holder = [powershell]::Create().AddScript({ param($n, $f) $m = [Threading.Mutex]::new($false, $n); $null = $m.WaitOne(); Set-Content $f 'held'; Start-Sleep 4; $t = [DateTime]::UtcNow.Ticks; $m.ReleaseMutex(); $m.Dispose(); $t }).AddArgument($pingLock).AddArgument((Join-Path $Root 'held.txt'))
  $h = $holder.BeginInvoke()
  while (-not (Test-Path (Join-Path $Root 'held.txt')) -and -not $h.IsCompleted) { Start-Sleep -Milliseconds 50 }
  $script:rlog = @()
  Ping-ActiveSessions 'msg' -TimeoutSec 60 -LockName $pingLock
  $released = [int64]$holder.EndInvoke($h)[0]; $holder.Dispose()
  Check '#142 ... and the wait is logged' (@($script:rlog | Where-Object { $_ -match 'another notification is still running: waiting' }).Count -eq 1) ($script:rlog -join ' | ')
  Check '#142 two notifications never run at once: the later one waits, then runs' ([int64](Get-Content (Join-Path $Root 'second.txt')) -ge $released)
} finally { Remove-Item -LiteralPath $Root -Recurse -Force -ErrorAction SilentlyContinue }

# #142: Claude Code's search helpers are not sessions. The script's own filter, over a made-up process list.
foreach ($n in 'Test-SearchHelper') { . ([scriptblock]::Create($ast.Find({ param($x) $x -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $x.Name -eq $n }, $true).Extent.Text)) }
$filter = $ast.Find({ param($x) $x -is [System.Management.Automation.Language.AssignmentStatementAst] -and $x.Left.Extent.Text -eq '$targets' }, $true).Extent.Text
$exe = 'C:\Users\u\.local\bin\claude.exe'
$helpers = 'rg --ant-search-server', 'rg  --ant-search-server --x', "$exe --ant-search-server", '"C:\a b\claude.exe" --ant-search-server'
$real = $exe, "$exe  --model opus --resume 9b97efd4-6c2d-4598-a712-0781012e8bcd", "$exe --model opus `"Leave out rg --ant-search-server helpers (#142)`"",
  "$exe `"--ant-search-server is what the helpers run with`"", "`"C:\a b\claude.exe`" --add-dir C:\x--ant-search-server", "$exe --ant-search-server-notes"
$k = 0; $procs = foreach ($c in @($helpers) + @($real)) { $k++; [pscustomobject]@{ Name = 'claude.exe'; ProcessId = $k; CommandLine = $c } }
. ([scriptblock]::Create($filter))
Check '#142 no search helper is taken for a session' (@($targets | Where-Object { $_.CommandLine -in $helpers }).Count -eq 0) (($targets.CommandLine) -join ' | ')
Check '#142 no real session is left out, not even one that names the switch' (-not (Compare-Object $real @($targets.CommandLine))) (($targets.CommandLine) -join ' | ')
$resSrc = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'claude-resume-sessions.ps1') -Raw
Check '#75 the resume script prints the lines Ping-ActiveSessions reads' (($resSrc -match [regex]::Escape('$what = if ($v.Count -gt 2 -and $v[2] -eq ''limit'') { ''held'' } else { ''idle'' }')) -and ($resSrc -match [regex]::Escape('Write-Host "Skipped $what session pid $($r.Pid): $($v[1])"')) -and ($resSrc -match [regex]::Escape('Write-Host "Limit stop found behind skipped lines, pid $($r.Pid): $($v[2])"'))) 'wording drifted between the two scripts'


if ($fail) { Write-Host "$fail check(s) failed" -ForegroundColor Red; exit 1 }
Write-Host 'all checks passed' -ForegroundColor Green
