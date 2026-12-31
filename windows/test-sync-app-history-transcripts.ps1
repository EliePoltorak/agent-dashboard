#Requires -Version 7.5
# Offline regression for #35. Exercise the real classifier and title paths without starting a
# Windows session sync, inspecting any process except this test, or reading a real user's history.
$ErrorActionPreference = 'Stop'
$originalProfile = $env:USERPROFILE
$root = [IO.Directory]::CreateTempSubdirectory('sync-transcripts-').FullName
try {
  $env:USERPROFILE = $root
  $cachePath = Join-Path $root 'cache.json'
  $transcripts = @()
  $KeepResumable = $true; $MinAssistant = 6   # the whole-file answers first; the default run, which stops early, is further down
  $src = [IO.File]::ReadAllText((Join-Path $PSScriptRoot 'sync-app-history.ps1'))
  $start = $src.IndexOf('$AutoSignature = ', [StringComparison]::Ordinal)
  $end = $src.IndexOf('function Get-ModelFor(', [StringComparison]::Ordinal)
  if ($start -lt 0 -or $end -le $start) { throw 'Transcript helper block not found' }
  . ([scriptblock]::Create($src.Substring($start, $end - $start)))

  function Check($name, $ok) { if (-not $ok) { throw "FAILED: $name" } }
  function Fixture([string]$id, [string]$data) {
    $path = Join-Path $root "$id.jsonl"
    [IO.File]::WriteAllText($path, $data, [Text.UTF8Encoding]::new($true))
    $tFile[$id] = Get-Item -LiteralPath $path
    Get-Class $tFile[$id]
  }

  $c = Fixture 'empty' ''
  Check 'empty file' ($c.clean -and $c.asst -eq 0 -and -not $c.sig -and (Get-TitleFor 'empty') -ceq '')
  $cmd = '{"type":"user","message":{"content":"<command-name>merge-pr</command-name><command-args> 42 </command-args>"}}'
  $endTurn = '{"type":"assistant","message":{"stop_reason":"end_turn"}}'
  $tool = '{"type":"assistant","message":{"content":[{"type":"tool_use"}]}}'
  $meta = '{"type":"user","isMeta":true}'
  $wrapper = '{"type":"user","message":{"content":"<reminder>"}}'
  $bad = '{"type":"user",'
  $c = Fixture 'command' ((@($bad, $wrapper, $cmd, $endTurn, $tool, $meta, $wrapper, $bad)) -join "`r`n")
  Check 'command wrapper and interrupted tool despite trailing noise' ($c.sig -and $c.mpr -and -not $c.clean -and -not $c.merged -and $c.asst -eq 2)
  Check 'slash command title' ((Get-TitleFor 'command') -ceq '/merge-pr 42')
  $c = Fixture 'markers' ((@($cmd, '{"merged" : true}', '{"type":"assistant","nested":{"type":"assistant"}}', $endTurn)) -join "`n")
  Check 'literal assistant count and merge marker' ($c.merged -and $c.clean -and $c.asst -eq 3)
  $c = Fixture 'sentence' ((@('{"text":"Merged Pull Request"}', '{"type": "assistant","message":{"stop_reason":"max_tokens"}}')) -join "`n")
  Check 'case-insensitive merge and non-minified interrupted tail' ($c.merged -and -not $c.clean -and $c.asst -eq 0)
  foreach ($n in 40, 41, 200, 201) {
    $c = Fixture "row$n" (("`n" * ($n - 1)) + $cmd)
    Check "signature cutoff at row $n" ($c.sig -eq ($n -le 40))
    Check "title cutoff at row $n" (((Get-TitleFor "row$n") -ceq '/merge-pr 42') -eq ($n -le 200))
  }
  $prompt = '{"type":"user","message":{"content":[{"type":"text","text":"fix   this\nplease"}]}}'
  $summary = '{"type":"summary","summary":"first \"summary\""}'
  $second = '{"type":"summary","summary":"second"}'
  $c = Fixture 'prompt' $prompt
  Check 'text array and whitespace' (-not $c.clean -and (Get-TitleFor 'prompt') -ceq 'fix this please')
  $null = Fixture 'summary' ((@($prompt, $summary, $second)) -join "`n")
  Check 'first summary precedes instruction' ((Get-TitleFor 'summary') -ceq 'first "summary"')
  $histTitle['typed'] = 'typed'
  $null = Fixture 'typed' ((@($summary, '{"aiTitle":"bad\q"}')) -join "`n")
  Check 'bad final title falls back to typed history' ((Get-TitleFor 'typed') -ceq 'typed')
  $histTitle['rename'] = 'typed'
  $null = Fixture 'rename' ((@('{"customTitle":"old"}', $summary, '{"customTitle":"older","aiTitle":"Résumé \u263A"}')) -join "`n")
  Check 'last title precedes history, even on same line' ((Get-TitleFor 'rename') -ceq 'Résumé ☺')
  $null = Fixture 'truncate' ('{"customTitle":"' + ('x' * 80) + '"}')
  Check 'title limited to 60 characters' ((Get-TitleFor 'truncate') -ceq ('x' * 60))

  # A batch of wrappers/metadata must not hide the last real, interrupted turn.
  $noise = '{"type":"assistant","isMeta":true,"padding":"' + ('n' * 4096) + '"}'
  $c = Fixture 'batch' ($tool + "`n" + (($noise + "`n") * 140) + $wrapper)
  Check 'interrupted across multiple batches' (-not $c.clean)
  [IO.File]::AppendAllText($tFile['batch'].FullName, "`n" + $endTurn)
  $tFile['batch'].Refresh()
  Check 'changed file invalidates cached result' ((Get-Class $tFile['batch']).clean)

  # Build a 128 MiB ASCII transcript on disk, not in a PowerShell array. A single ReadToEnd()
  # would require a 256 MiB string plus the reader's growing buffer, before splitting or parsing.
  $big = Join-Path $root 'large.jsonl'
  $row = '{"type":"assistant","message":{"stop_reason":"end_turn","content":"' + ('z' * 8192) + '"}}'
  $w = [IO.StreamWriter]::new($big)
  try {
    $w.WriteLine($prompt)
    for ($i = 0; $i -lt 16384; $i++) { $w.WriteLine($row) }
    $w.WriteLine('{"customTitle":"last rename"}')
    $w.Write($tool)
  } finally { $w.Dispose() }
  $tFile['large'] = Get-Item -LiteralPath $big
  $proc = [Diagnostics.Process]::GetCurrentProcess()
  $before = $proc.PeakWorkingSet64
  $c = Get-Class $tFile['large']
  Check 'all turns including final line without newline' ($c.asst -eq 16385 -and -not $c.clean)
  Check 'rename near EOF' ((Get-TitleFor 'large') -ceq 'last rename')
  $proc.Refresh()
  $growth = $proc.PeakWorkingSet64 - $before
  "128 MiB transcript: peak working set grew $([math]::Round($growth / 1MB)) MiB"
  Check 'bounded peak working set for classification and title lookup' ($growth -lt 256MB)
  [IO.File]::Delete($big)
  Check 'warm hit needs no file read' (((Get-Class $tFile['large']).asst -eq 16385) -and (Get-TitleFor 'large') -ceq 'last rename')

  # A default run stops at the first instruction and $MinAssistant turns, however long the conversation is. Everything past
  # the first 64 KB is locked, so a reader that goes on fails instead of only being slow.
  $KeepResumable = $false
  $long = Join-Path $root 'long.jsonl'
  [IO.File]::WriteAllText($long, $prompt + "`n" + (($endTurn + "`n") * 20) + (('{"pad":"' + ('p' * 4096) + '"}' + "`n") * 64) + '{"merged":true}' + "`n" + $tool)
  $tFile['long'] = Get-Item -LiteralPath $long
  $held = [IO.FileStream]::new($long, 'Open', 'ReadWrite', 'ReadWrite')
  try {
    $held.Lock(64KB, $held.Length - 64KB)
    $c = $null; try { $c = Get-Class $tFile['long'] } catch { }
    Check 'a default run reads only the start of a long transcript' ($c -and $c.asst -ge 6 -and -not $c.sig)
    Check 'its cached answer serves the next default run' ([object]::ReferenceEquals((Get-Class $tFile['long']), $c))
  } finally { $held.Dispose() }
  $MinAssistant = 20
  Check 'a higher -MinAssistant reads on' ((Get-Class $tFile['long']).asst -eq 20)
  $KeepResumable = $true
  $c = Get-Class $tFile['long']
  Check '-KeepResumable reads to the end' ($c.asst -eq 21 -and $c.merged -and -not $c.clean)
  $KeepResumable = $false; $MinAssistant = 6
  Check 'a default run uses a whole-file answer, saved by an earlier version too' ([object]::ReferenceEquals((Get-Class $tFile['long']), $c))
  $c = Fixture 'late' ((($endTurn + "`n") * 39) + $cmd + "`n" + $endTurn)
  Check 'enough turns do not hide an automated instruction at row 40' ($c.sig -and $c.mpr)
  $c = Fixture 'short' ((@($prompt, $endTurn, $endTurn, $tool)) -join "`n")
  Check 'too few turns: read to the end' ($c.asst -eq 3 -and -not $c.clean)
  'sync-app-history transcript tests: ok'
} finally {
  $env:USERPROFILE = $originalProfile
  [IO.Directory]::Delete($root, $true)
}
