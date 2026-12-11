(Get-Process -Id $PID).PriorityClass = 'Idle'   # first statement: children inherit it
<#
  test-sync-app-history-slim.ps1 -- sync-app-history.ps1 reads session records without the values of their two big fields
  (remoteMcpServersConfig, promptAppendSnapshot), and must still write exactly what the whole-record reader wrote.
  Builds one sandbox whose records carry big values (non-ASCII, <>&' characters, nesting) and odd records (empty, BOM, a
  lone surrogate, deep nesting, a fabricated-shape record with [] and its twin with a big config), with a run that writes
  through every path: a flag write (pin on one seat), a pass 1.5 reconcile (stale lastAssistantUuid), a retitle (date
  title, customTitle in the transcript), and clones (sessions only seat A has). The same sandbox is copied and synced once
  by the reference and once by the script under test; every file must come out byte-identical (new records' random ids, and
  backup folders' time stamps, normalised). The default reference is the script under test with its slim reader replaced by
  one that always throws, so every record goes through the whole-file parse (no git, so it runs on CI and after merge too);
  a reference script given as the second argument (main's, say) runs as it is. It then loads the reader itself and checks
  that it nulls the big values, keeps small ones and empty lists, and refuses (so the record is read whole) a big value
  holding what ConvertFrom-Json rejects; and that Read-FullRecord throws on a record that is no longer a JSON object.
  Exit 1 on failure.
    pwsh -File test-sync-app-history-slim.ps1 [<script under test>] [<reference script>]
#>
$ErrorActionPreference = 'Stop'
$Script = if ($args[0]) { [string]$args[0] } else { Join-Path $PSScriptRoot 'sync-app-history.ps1' }
$root = Join-Path ([IO.Path]::GetTempPath()) "sync-slim-test-$([guid]::NewGuid())"
$Ref = if ($args[1]) { [string]$args[1] } else { $null }   # $null: the script under test, whole-file parse only
$fail = 0
function check($name, $ok) { if ($ok) { "PASS $name" } else { "FAIL $name"; $script:fail++ } }

$sb = Join-Path $root 'base'
$workspace = 'C:\sync-slim-fixture\workspace-café'
$proj = "$sb\home\.claude\projects\$($workspace -creplace '[^A-Za-z0-9]', '-')"
$ccs = "$sb\app\Claude\claude-code-sessions"
New-Item -ItemType Directory $proj, "$sb\home\.claude-app-seats" -Force | Out-Null
Set-Content -LiteralPath "$sb\home\.claude\history-sync-workspace.txt" "$workspace\"
$tu = 1..7 | ForEach-Object { '00000000-0000-0000-0000-00000000000' + $_ }
function transcript($cli, [string]$extra) {
  $lines = @('{"type":"user","message":{"role":"user","content":"please help me with the slim reader test"}}') +
    ($tu | ForEach-Object { '{"parentUuid":null,"type":"assistant","uuid":"' + $_ + '","message":{"role":"assistant","stop_reason":"end_turn","content":[{"type":"text","text":"ok"}]}}' })
  if ($extra) { $lines += $extra }
  Set-Content -LiteralPath "$proj\$cli.jsonl" $lines
  (Get-Item -LiteralPath "$proj\$cli.jsonl").LastWriteTime = (Get-Date).AddMinutes(-30)   # past pass 1.5's 10-minute window
}
$bigCfg = @(1..40 | ForEach-Object { @{ name = "server-$_ <&> 'quoted' שלום café 🙂"; args = @('--flag', "value $_", @{ nested = @{ deeper = @(1, 2.5, $true, $null, "x\y") } }) } })
$bigPrompt = ("Prompt snapshot with <tags>, & ampersands, 'quotes', `"escapes`" \ backslash, tabs`t, Hebrew שלום, emoji 🙂 " * 40)
function rec($folder, $cli, [hashtable]$extra = @{}) {
  $id = "local_$([guid]::NewGuid())"
  $h = [ordered]@{ sessionId = $id; cliSessionId = $cli; cwd = $workspace; originCwd = $workspace; title = 'Slim test session'; isArchived = $false
                   remoteMcpServersConfig = $bigCfg; model = 'claude-opus'; promptAppendSnapshot = $bigPrompt; completedTurns = 3 }
  foreach ($k in $extra.Keys) { $h[$k] = $extra[$k] }
  $dir = Join-Path $ccs $folder; New-Item -ItemType Directory $dir -Force | Out-Null
  Set-Content -LiteralPath (Join-Path $dir "$id.json") ($h | ConvertTo-Json -Compress -Depth 100) -NoNewline
  Join-Path $dir "$id.json"
}
# X: on every seat; A pinned (flag write to B and C), A at the last turn and B, C stale (reconcile), a date title (retitle)
$X = [guid]::NewGuid().ToString(); transcript $X '{"type":"custom-title","customTitle":"Retitled <&> ''café'' 🙂"}'
rec 'A\ws' $X @{ isStarred = $true; lastAssistantUuid = $tu[6]; title = 'Session 2026-12-01 10:00' } | Out-Null
rec 'B\ws' $X @{ lastAssistantUuid = $tu[2]; title = 'Session 2026-12-01 10:00' } | Out-Null
rec 'C\ws' $X @{ lastAssistantUuid = $tu[2]; title = 'Session 2026-12-01 10:00' } | Out-Null
# W: only seat A has it -> cloned to B and C from the path pass 1 kept
$W = [guid]::NewGuid().ToString(); transcript $W ''
rec 'A\ws' $W @{ title = 'Only on A' } | Out-Null
foreach ($s in 'B', 'C') { rec "$s\ws" ([guid]::NewGuid().ToString()) @{ title = 'Seat filler' } | Out-Null }   # every seat has the workspace folder
# Y: exactly Write-Record's shape with remoteMcpServersConfig [] (a record the sync fabricated); Z: the same with a big config (the app's)
$fab = @{ lastFocusedAt = 1764583200000; createdAt = 1764583200000; lastActivityAt = 1764583200000; effort = 'xhigh'; titleSource = 'auto'
          permissionMode = 'default'; chromePermissionMode = 'skip_all_permission_checks'; completedTurns = 1; bridgeSessionIds = @()
          alwaysAllowedReasons = @(); sessionPermissionUpdates = @(); classifierSummaryEnabled = $true; spawnSeed = @{} }
$Y = [guid]::NewGuid().ToString(); transcript $Y ''
$fy = $fab.Clone(); $fy.remoteMcpServersConfig = @(); $fy.title = 'Fabricated Y'
$yf = rec 'A\ws' $Y $fy; $yj = Get-Content -LiteralPath $yf -Raw | ConvertFrom-Json; $yj.PSObject.Properties.Remove('promptAppendSnapshot')
Set-Content -LiteralPath $yf ($yj | ConvertTo-Json -Compress -Depth 100) -NoNewline
$Z = [guid]::NewGuid().ToString(); transcript $Z ''
$fz = $fab.Clone(); $fz.title = 'App Z'
$zf = rec 'A\ws' $Z $fz; $zj = Get-Content -LiteralPath $zf -Raw | ConvertFrom-Json; $zj.PSObject.Properties.Remove('promptAppendSnapshot')
Set-Content -LiteralPath $zf ($zj | ConvertTo-Json -Compress -Depth 100) -NoNewline
# odd records: empty, BOM-prefixed (pinned, so it is written), a lone surrogate in a big field, nesting deeper than 64
$dirA = Join-Path $ccs 'A\ws'
Set-Content -LiteralPath (Join-Path $dirA 'local_empty.json') '' -NoNewline
$B1 = [guid]::NewGuid().ToString(); transcript $B1 ''
$bf = rec 'A\ws' $B1 @{ isStarred = $true; title = 'BOM record' }
[IO.File]::WriteAllBytes($bf, [byte[]](0xEF, 0xBB, 0xBF) + [IO.File]::ReadAllBytes($bf))
rec 'B\ws' $B1 @{ title = 'BOM record' } | Out-Null
$S1 = [guid]::NewGuid().ToString(); transcript $S1 ''
$sf = rec 'A\ws' $S1 @{ isStarred = $true; title = 'Lone surrogate' }
Set-Content -LiteralPath $sf ((Get-Content -LiteralPath $sf -Raw).Replace('"promptAppendSnapshot":"', '"promptAppendSnapshot":"\ud800 ')) -NoNewline
rec 'B\ws' $S1 @{ title = 'Lone surrogate' } | Out-Null
# a lone surrogate in the title, pinned: the helper refuses it, so a record that is WRITTEN (the pin, to B) goes through the fallback
$S2 = [guid]::NewGuid().ToString(); transcript $S2 ''
$tf = rec 'A\ws' $S2 @{ isStarred = $true; title = 'Surrogate title' }
Set-Content -LiteralPath $tf ((Get-Content -LiteralPath $tf -Raw).Replace('"title":"Surrogate title"', '"title":"Surrogate \ud800 title"')) -NoNewline
rec 'B\ws' $S2 @{ title = 'Surrogate title' } | Out-Null
$D1 = [guid]::NewGuid().ToString(); transcript $D1 ''
$df = rec 'A\ws' $D1 @{ isStarred = $true; title = 'Deep' }
Set-Content -LiteralPath $df ((Get-Content -LiteralPath $df -Raw).Replace('"remoteMcpServersConfig":[', '"remoteMcpServersConfig":[' + ('[' * 80) + ('1' + (']' * 80)) + ',')) -NoNewline
rec 'B\ws' $D1 @{ title = 'Deep' } | Out-Null
$baseBig = @{}; foreach ($f in Get-ChildItem -LiteralPath $ccs -Recurse -File -Filter *.json) { $baseBig[$f.FullName.Substring($sb.Length)] = [IO.File]::ReadAllText($f.FullName) }

$runSync = @'
$env:APPDATA, $env:USERPROFILE, $scriptPath, $whole = $args
# the script uses a type named SyncSlimRecordWholeParseOnly when one is defined: this one always throws, so every record takes the whole-file parse
if ($whole -eq '1') { Add-Type -TypeDefinition 'public static class SyncSlimRecordWholeParseOnly { public static string Read(string p) { throw new System.InvalidOperationException("reference run: whole-file parse only"); } }' }
& $scriptPath -AssumeAppClosed *>&1
'@
function sync($dir, $script, $whole = '0') {
  Copy-Item -LiteralPath $sb -Destination $dir -Recurse
  $o = @(pwsh -NoProfile -CommandWithArgs $runSync "$dir\app" "$dir\home" $script $whole 2>&1 | ForEach-Object { "$_" })
  [pscustomobject]@{ rc = $LASTEXITCODE; out = $o }
}
$refRun = if ($Ref) { sync "$root\ref" $Ref } else { sync "$root\ref" $Script '1' }
$newRun = sync "$root\new" $Script
"reference: $($refRun.out -join ' | ')"
"under test: $($newRun.out -join ' | ')"
check 'both runs exit 0' ($refRun.rc -eq 0 -and $newRun.rc -eq 0)
check 'same output' ((($refRun.out -join "`n") -replace '\d{8}-\d{6}', 'STAMP') -ceq (($newRun.out -join "`n") -replace '\d{8}-\d{6}', 'STAMP'))
# the run under test really read through the slim reader: its timing line counts fewer whole-parse fallbacks than the reference's
function fallbacks($dir) { $l = Get-Content -LiteralPath "$dir\home\.claude-app-seats\.sync-timing.log" -ErrorAction SilentlyContinue | Select-Object -Last 1; if ("$l" -match 'slim fallbacks (\d+)') { [int]$Matches[1] } else { $null } }
$fbNew = fallbacks "$root\new"; $fbRef = fallbacks "$root\ref"
check "the run under test read through the slim reader (fallbacks: $fbNew, reference $fbRef)" ($null -ne $fbNew -and ($Ref -or ($null -ne $fbRef -and $fbNew -lt $fbRef)))

# normalise: a record either run created gets a stable name from its folder and session; backup folders lose their stamp
function canon($v) {   # JSON with every object's keys sorted
  if ($v -is [System.Collections.IDictionary]) { '{' + ((@($v.Keys) | Sort-Object { [string]$_ } | ForEach-Object { (ConvertTo-Json -InputObject ([string]$_) -Compress) + ':' + (canon $v[$_]) }) -join ',') + '}' }
  elseif ($v -is [System.Collections.IList]) { '[' + ((@($v) | ForEach-Object { canon $_ }) -join ',') + ']' }
  else { ConvertTo-Json -InputObject $v -Compress }
}
function tree($dir) {
  $ids = @{}
  foreach ($f in Get-ChildItem -LiteralPath "$dir\app" -Recurse -File -Filter 'local_*.json') {
    $rel = $f.FullName.Substring($dir.Length)
    if (-not $baseBig.ContainsKey($rel)) { $j = Get-Content -LiteralPath $f.FullName -Raw | ConvertFrom-Json; $ids[[string]$j.sessionId] = "NEW[$((Split-Path $rel) -replace '\\', '/')|$($j.cliSessionId)]" }   # no backslash: it goes into JSON text
  }
  $t = [ordered]@{}
  foreach ($f in Get-ChildItem -LiteralPath $dir -Recurse -File | Sort-Object FullName) {
    $rel = $f.FullName.Substring($dir.Length)
    if ($rel -like '*\.sync-timing.log' -or $rel -like '*\.sync-record-cache.bin') { continue }   # timings differ from run to run; only the run under test keeps a cache
    $text = [IO.File]::ReadAllText($f.FullName)
    $text = $text.Replace($dir.Replace('\', '\\'), 'ROOT').Replace($dir, 'ROOT')   # the classify cache keys by full path
    foreach ($k in $ids.Keys) { $rel = $rel.Replace($k, $ids[$k]); $text = $text.Replace($k, $ids[$k]) }
    if ($rel -like '\home\*.json') { $text = canon (ConvertFrom-Json -AsHashtable $text) }   # state files: key order follows the random ids
    $t[($rel -replace '\\\d{8}-\d{6}\\', '\STAMP\')] = $text
  }
  $t
}
$tr = tree "$root\ref"; $tn = tree "$root\new"
$onlyRef = @($tr.Keys | Where-Object { -not $tn.Contains($_) }); $onlyNew = @($tn.Keys | Where-Object { -not $tr.Contains($_) })
$differ = @($tr.Keys | Where-Object { $tn.Contains($_) -and $tr[$_] -cne $tn[$_] })
check "same files ($($tr.Count))" ($onlyRef.Count -eq 0 -and $onlyNew.Count -eq 0)
$onlyRef + $onlyNew | ForEach-Object { "    only one side: $_" }
check 'every file byte-identical' ($differ.Count -eq 0)
$differ | ForEach-Object { "    differs: $_" }

# the run really wrote through every path, and kept the big values
$recsNew = @(Get-ChildItem -LiteralPath "$root\new\app" -Recurse -File -Filter 'local_*.json' | ForEach-Object { try { [pscustomobject]@{ f = $_.FullName; rel = $_.FullName.Substring("$root\new".Length); raw = [IO.File]::ReadAllText($_.FullName); j = (Get-Content -LiteralPath $_.FullName -Raw | ConvertFrom-Json) } } catch { } })
$xs = @($recsNew | Where-Object { $_.j.cliSessionId -eq $X })
check 'flag write: X pinned on every seat' ($xs.Count -eq 3 -and -not ($xs | Where-Object { $_.j.isStarred -ne $true }))
check 'reconcile: X at the last turn on every seat' (-not ($xs | Where-Object { $_.j.lastAssistantUuid -ne $tu[6] }))
check 'retitle: X carries the transcript title' (-not ($xs | Where-Object { $_.j.title -ne "Retitled <&> 'café' 🙂" }))
check 'clone: W on every seat' (@($recsNew | Where-Object { $_.j.cliSessionId -eq $W }).Count -eq 3)
check 'Z (big config) is the app''s: cloned to every seat' (@($recsNew | Where-Object { $_.j.cliSessionId -eq $Z }).Count -eq 3)
check 'Y (fabricated shape) is not the app''s: not copied' (@($recsNew | Where-Object { $_.j.cliSessionId -eq $Y }).Count -eq 1)
$cfgJson = ($bigCfg | ConvertTo-Json -Compress -Depth 100)
$lost = @($recsNew | Where-Object { $_.j.cliSessionId -in $X, $W -and -not ($_.raw.Contains('"promptAppendSnapshot":"Prompt snapshot') -and ($_.j.remoteMcpServersConfig | ConvertTo-Json -Compress -Depth 100) -ceq $cfgJson) })
check 'written and cloned records keep both big values' ($lost.Count -eq 0)
$lost | ForEach-Object { "    lost a big value: $($_.rel)" }

# a second run of each on its own output: the run under test now reads its records from the cache it saved, so a cache entry
# answered for a record that changed would show as a write the reference does not make, or a different file
$ref2 = @(pwsh -NoProfile -CommandWithArgs $runSync "$root\ref\app" "$root\ref\home" $(if ($Ref) { $Ref } else { $Script }) $(if ($Ref) { '0' } else { '1' }) 2>&1 | ForEach-Object { "$_" })
$new2 = @(pwsh -NoProfile -CommandWithArgs $runSync "$root\new\app" "$root\new\home" $Script '0' 2>&1 | ForEach-Object { "$_" })
check 'second run: same output' ((($ref2 -join "`n") -replace '\d{8}-\d{6}', 'STAMP') -ceq (($new2 -join "`n") -replace '\d{8}-\d{6}', 'STAMP'))
$tr2 = tree "$root\ref"; $tn2 = tree "$root\new"
$differ2 = @($tr2.Keys | Where-Object { -not $tn2.Contains($_) -or $tr2[$_] -cne $tn2[$_] }) + @($tn2.Keys | Where-Object { -not $tr2.Contains($_) })
check 'second run: every file byte-identical' ($differ2.Count -eq 0)
$differ2 | ForEach-Object { "    differs: $_" }
$tl = "$(Get-Content -LiteralPath "$root\new\home\.claude-app-seats\.sync-timing.log" | Select-Object -Last 1)"
check "second run answered most records from the cache ($($tl -replace '^.*MB; ', ''))" ($tl -match 'records from cache (\d+), read (\d+)' -and [int]$Matches[1] -gt [int]$Matches[2])

# the slim reader itself is in use (a helper that always fell back to the whole parse would pass every check above)
$src = Get-Content -LiteralPath $Script -Raw
$a = $src.IndexOf("`$slimCs = @'"); $b = $src.IndexOf('function Read-FullRecord')
check 'the script under test has the slim reader' ($a -ge 0 -and $b -gt $a)
if ($a -ge 0 -and $b -gt $a) {
  Invoke-Expression $src.Substring($a, $b - $a)
  check 'the slim reader compiles, under a name carrying its source hash' ($null -ne $slimType -and $slimType.Name -match '^SyncSlimRecord_[0-9A-F]{12}$')
  $xf = @(Get-ChildItem -LiteralPath "$sb\app" -Recurse -File -Filter 'local_*.json' | Where-Object { (Get-Content -LiteralPath $_.FullName -Raw) -match [regex]::Escape($X) -and (Get-Content -LiteralPath $_.FullName -Raw) -match 'isStarred' })[0].FullName
  $slimX = $slimType::Read($xf) | ConvertFrom-Json
  check 'the helper nulls the big values and keeps their keys' ($null -ne $slimX.PSObject.Properties['remoteMcpServersConfig'] -and $null -eq $slimX.remoteMcpServersConfig -and $null -ne $slimX.PSObject.Properties['promptAppendSnapshot'] -and $null -eq $slimX.promptAppendSnapshot -and $slimX.title -ceq 'Session 2026-12-01 10:00')
  $slimY = $slimType::Read($yf) | ConvertFrom-Json
  check 'the helper keeps a small value ([] on the fabricated shape)' ($slimY.remoteMcpServersConfig -is [array] -and $slimY.remoteMcpServersConfig.Count -eq 0)
  $odd = 0; foreach ($p in "$dirA\local_empty.json", $sf, $df) { try { $null = $slimType::Read($p) } catch { $odd++ } }
  "    (the helper refused $odd of the 3 odd records; Read-Record reads those through the whole parse)"
  $tRefused = $false; try { $null = $slimType::Read($tf) } catch { $tRefused = $true }
  check 'the helper refuses a lone surrogate in the title, so the pinned record is read whole and still written' ($tRefused -and @($recsNew | Where-Object { $_.j.cliSessionId -eq $S2 -and $_.rel -like '*\B\ws\*' -and $_.j.isStarred -eq $true }).Count -eq 1)
  # a big value the whole parse would reject is never nulled (the helper throws, so Read-Record parses it whole and fails as before); an empty list stays []
  $ud = Join-Path $root 'unit'; New-Item -ItemType Directory $ud -Force | Out-Null
  $pad = 'x' * 400
  $cases = [ordered]@{
    'case-colliding keys' = ('{"a":1,"remoteMcpServersConfig":{"Auth":"' + $pad + '","auth":1}}')
    'an empty key' = ('{"a":1,"promptAppendSnapshot":{"":"' + $pad + '"}}')
    'case-colliding keys nested in a list' = ('{"a":1,"remoteMcpServersConfig":[{"q":{"Z":1,"z":"' + $pad + '"}}]}')
    'a key PowerShell reserves' = ('{"a":1,"remoteMcpServersConfig":[{"q":{"PSBase":1,"p":"' + $pad + '"}}]}')
    'a 381-digit integer' = ('{"a":1,"remoteMcpServersConfig":{"n":' + ('9' * 381) + ',"p":"' + $pad + '"}}')
  }
  foreach ($k in $cases.Keys) {
    $up = Join-Path $ud "c$([array]::IndexOf(@($cases.Keys), $k)).json"; [IO.File]::WriteAllText($up, $cases[$k])
    $thrown = $false; try { $null = $slimType::Read($up) } catch { $thrown = $true }
    $wholeFails = $false; try { $null = $cases[$k] | ConvertFrom-Json -DateKind String } catch { $wholeFails = $true }
    check "the helper refuses a big value with $k (the whole parse rejects it: $wholeFails)" ($thrown -and $wholeFails)
  }
  # the record cache: a damaged file is ignored, a saved one answers from memory with the same text, a changed record is read again
  $junk = Join-Path $ud 'junk-cache.bin'; [IO.File]::WriteAllText($junk, 'not a cache')
  $ok = $true; try { $slimType::LoadCache($junk); $first = $slimType::Read($xf) } catch { $ok = $false }
  check 'a damaged cache file is ignored, the record read from disk' ($ok -and $slimType::Misses -eq 1 -and $slimType::Hits -eq 0)
  $slimType::SaveCache($junk); $slimType::LoadCache($junk); $again = $slimType::Read($xf)
  check 'a saved cache answers the same record from memory, the same text' ($slimType::Hits -eq 1 -and $slimType::Misses -eq 0 -and $again -ceq $first)
  $xc = Join-Path $ud 'x-copy.json'; Copy-Item -LiteralPath $xf -Destination $xc; $null = $slimType::Read($xc)
  [IO.File]::AppendAllText($xc, ' ')
  $null = $slimType::Read($xc)
  check 'a record whose size changed is read from disk again' ($slimType::Misses -eq 2)
  # same size, new content and a later write time (the common case: lastAssistantUuid, lastActivityAt): read again, the new text
  (Get-Item -LiteralPath $xc).LastWriteTimeUtc = [datetime]::UtcNow.AddMinutes(-2)
  $slimType::LoadCache($junk); $null = $slimType::Read($xc); $slimType::SaveCache($junk); $slimType::LoadCache($junk); $null = $slimType::Read($xc)
  check 'a run that read every record from the cache leaves the cache file as it is' ($slimType::Hits -eq 1 -and -not $slimType::Changed)
  $xt = [IO.File]::ReadAllText($xc); $pos = $xt.IndexOf('Session 2026-12-01 10:00'); $len = (Get-Item -LiteralPath $xc).Length
  [IO.File]::WriteAllText($xc, $xt.Remove($pos, 24).Insert($pos, 'Session 2026-12-01 11:00')); (Get-Item -LiteralPath $xc).LastWriteTimeUtc = [datetime]::UtcNow.AddMinutes(-1)
  $t2 = $slimType::Read($xc) | ConvertFrom-Json
  check 'a record rewritten at the same size with a later write time is read again, with its new text' ($pos -ge 0 -and $len -eq (Get-Item -LiteralPath $xc).Length -and $slimType::Hits -eq 1 -and $slimType::Misses -eq 1 -and $t2.title -ceq 'Session 2026-12-01 11:00')
  # a record written in the last 2 s is not kept (a second write in the same clock tick would share its key)
  [IO.File]::AppendAllText($xc, ' '); $slimType::SaveCache($junk); $slimType::LoadCache($junk); $null = $slimType::Read($xc); $null = $slimType::Read($xc)
  check 'a record written in the last 2 seconds is read from disk every time, never kept' ($slimType::Hits -eq 0 -and $slimType::Misses -eq 2)
  $slimType::SaveCache($junk)
  $tagged = [IO.File]::ReadAllBytes($junk); $tagged[1] = $tagged[1] -bxor 1; [IO.File]::WriteAllBytes($junk, $tagged); $slimType::LoadCache($junk); $null = $slimType::Read($xf)
  check 'a cache saved by another reader (its tag differs) is ignored' ($slimType::Hits -eq 0 -and $slimType::Misses -eq 1)
  $up = Join-Path $ud 'padded.json'; [IO.File]::WriteAllText($up, '{"a":1,"remoteMcpServersConfig":[' + (' ' * 400) + ']}')
  $pj = $slimType::Read($up) | ConvertFrom-Json
  check 'the helper keeps an empty list padded past 256 characters' ($pj.remoteMcpServersConfig -is [array] -and $pj.remoteMcpServersConfig.Count -eq 0)
  # a write re-reads the file; one that is no longer a JSON object (emptied, "null", [] since pass 1) throws, so nothing is written over it
  $fm = [regex]::Match($src, '(?ms)^function Read-FullRecord\(\$r\) \{.*?^\}')
  check 'the script under test has Read-FullRecord' $fm.Success
  if ($fm.Success) {
    Invoke-Expression $fm.Value
    foreach ($body in '', 'null', '[]', '  ') {
      $up = Join-Path $ud 'gone.json'; [IO.File]::WriteAllText($up, $body)
      $thrown = $false; try { $null = Read-FullRecord @{ file = (Get-Item -LiteralPath $up) } } catch { $thrown = $true }
      check "Read-FullRecord throws on a record that became '$body'" $thrown
    }
  }
}

if ($fail) { "$fail check(s) FAILED; sandbox kept: $root"; exit 1 }
Remove-Item -LiteralPath $root -Recurse -Force
'all slim-reader checks passed'
