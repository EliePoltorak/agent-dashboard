<#
app-seat-publish.ps1 -- laptop half of the box's app-seat heartbeat.

The Merge Driver box's rotator (claude-cli-account.ps1 on Linux, Sync-AppSeatFromLaptop) must not
rotate the CLI onto the seat the Claude DESKTOP app is using, but it cannot read this laptop's
%APPDATA%. So every 5 min (task 'Claude app-seat heartbeat', via app-seat-publish-hidden.vbs) and at the
end of every successful claude-app-rotator.ps1 switch, this publishes the app's current seat to ONE open
issue in the heartbeat repo (rotator.local.json, default your-org/claude-config-backup) titled exactly 'app-seat heartbeat (laptop -> box rotator)'.

Body (the box parses line 1 with ^app-seat:\s*([A-Za-z])\s*$ and judges freshness by the issue's
updated_at, stale after 15 min, so 'published:' must differ on every run):
    app-seat: D
    published: <ISO-8601 UTC>
    host: <hostId from rotator.local.json, default my-laptop>
No tokens, emails or uuids go in the body.

SEAT LOOKUP: Get-AppSeatLabel is NOT copied here. It is lifted at run time, by AST, out of
claude-cli-account.ps1 (the file cannot be dot-sourced: it is a script that runs on load), so the
two can never disagree.

PEERS: rotator.local.json "appSeatPeers": ["user@host", ...] (ssh targets, key auth) are other Windows rotators with no GitHub
access of their own (the DELL: its gh token is invalid). The SAME body is written over ssh to
~/.claude-app-seats/.peer-app-seat there; its reader (Get-PeerAppSeatLabel in claude-cli-account.ps1) applies the same parse and
15-minute staleness rule as the box does to the issue (Get-PublishedAppSeat), using the file's mtime. The push happens BEFORE the
GitHub write and independently of it: a GitHub outage must not stop the peer learning the seat.

PULL (agent-dashboard #99): the same ssh reaches the other way. The laptop's sshd is off, so a peer cannot send its seat here; instead each
run asks every peer for ITS desktop-app seat (Get-AppSeatLabel, the same lifted text, run by pwsh 7 on the peer, since 5.1 lacks
ConvertFrom-Json -AsHashtable and would fall back to the drifting .active) and writes it, in the same body format, to this machine's
~/.claude-app-seats/.peer-app-seat, which the unchanged reader Get-PeerAppSeatLabel judges. Peer unreachable or answering nothing: the file
is left alone, so it ages past 15 min and the last known seat stays excluded (logged once by the reader). Independent of our own seat and of GitHub.

If no seat can be determined (or the label is not a single letter the box can parse) nothing is
published: it logs and exits, so the box keeps excluding the last seat it knew.
#>
param()

$ErrorActionPreference = 'Stop'
$Local  = try { Get-Content (Join-Path $PSScriptRoot 'rotator.local.json') -Raw -ErrorAction Stop | ConvertFrom-Json } catch { $null }
$Repo   = if ($Local -and $Local.heartbeatRepo) { [string]$Local.heartbeatRepo } else { 'your-org/claude-config-backup' }
$Title  = 'app-seat heartbeat (laptop -> box rotator)'
$HostId = if ($Local -and $Local.hostId) { [string]$Local.hostId } else { 'my-laptop' }
$Log    = Join-Path $PSScriptRoot 'app-seat-publish.log'

function Log([string]$m) {
  $line = "{0}  {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $m
  try {
    if ((Test-Path $Log) -and (Get-Item $Log).Length -gt 256KB) {
      Get-Content $Log -Tail 200 | Set-Content "$Log.tmp" -Encoding UTF8; Move-Item "$Log.tmp" $Log -Force
    }
    Add-Content -Path $Log -Value $line -Encoding UTF8
  } catch {}
  Write-Host $line
}

try {
  # --- seat: reuse the real Get-AppSeatLabel (no copy) ---
  $src = Join-Path $PSScriptRoot 'claude-cli-account.ps1'
  $ast = [System.Management.Automation.Language.Parser]::ParseFile($src, [ref]$null, [ref]$null)
  $fn  = $ast.Find({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Get-AppSeatLabel' }, $true)
  if (-not $fn) { Log "SKIP: Get-AppSeatLabel not found in $src"; exit 1 }
  . ([scriptblock]::Create($fn.Extent.Text))

  # --- pull the peers' own app seats (see PULL above): best effort, before and independent of everything below ---
  # shortcut: one .peer-app-seat file, so with several peers the last answer wins; make it a file per peer when a third machine is added.
  $pullCmd = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes('$f = [Console]::In.ReadToEnd(); . ([scriptblock]::Create($f)); [Console]::Out.Write([string](Get-AppSeatLabel))'))
  foreach ($peer in @($Local.appSeatPeers | Where-Object { $_ })) {
    $p = $null
    try {
      $psi = [Diagnostics.ProcessStartInfo]::new('ssh')
      foreach ($a in @('-o','BatchMode=yes','-o','ConnectTimeout=8','-o','ServerAliveInterval=5','-o','ServerAliveCountMax=2',[string]$peer,"pwsh -NoProfile -NonInteractive -EncodedCommand $pullCmd")) { $psi.ArgumentList.Add($a) }
      $psi.RedirectStandardInput = $true; $psi.RedirectStandardOutput = $true; $psi.RedirectStandardError = $true; $psi.UseShellExecute = $false; $psi.CreateNoWindow = $true
      $p = [Diagnostics.Process]::Start($psi)
      $p.StandardInput.Write($fn.Extent.Text); $p.StandardInput.Close()
      $outTask = $p.StandardOutput.ReadToEndAsync(); $errTask = $p.StandardError.ReadToEndAsync()
      if (-not $p.WaitForExit(20000)) { $p.Kill($true); Log "WARN: peer seat pull from $peer timed out after 20 s (killed pid $($p.Id))"; continue }
      $peerSeat = ([string]$outTask.GetAwaiter().GetResult()).Trim()
      if ($p.ExitCode -ne 0 -or $peerSeat -notmatch '^[A-Za-z]$') { Log "WARN: peer seat pull from $peer gave no seat (exit $($p.ExitCode), got '$peerSeat', stderr '$((([string]$errTask.GetAwaiter().GetResult()).Trim() -replace '\s+',' ') | ForEach-Object { $_.Substring(0, [Math]::Min(160, $_.Length)) })'); .peer-app-seat left to age"; continue }
      $dir = Join-Path $env:USERPROFILE '.claude-app-seats'; New-Item -ItemType Directory -Force $dir | Out-Null
      $tmp = Join-Path $dir '.peer-app-seat.tmp'
      Set-Content -LiteralPath $tmp -Value ("app-seat: {0}`npublished: {1}`nhost: {2}" -f $peerSeat.ToUpper(), (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ'), $peer) -Encoding ASCII -NoNewline
      Move-Item -LiteralPath $tmp -Destination (Join-Path $dir '.peer-app-seat') -Force
      Log "pulled peer app seat=$($peerSeat.ToUpper()) from $peer"
    } catch { Log "WARN: peer seat pull from $peer failed: $($_.Exception.Message)"; if ($p -and -not $p.HasExited) { try { $p.Kill($true) } catch {} } }
  }
  $seat = [string](Get-AppSeatLabel)
  $seat = $seat.Trim()
  if (-not $seat) { Log 'SKIP: app seat could not be determined; nothing published'; exit 0 }
  if ($seat -notmatch '^[A-Za-z]$') { Log "SKIP: seat label '$seat' is not a single letter the box can parse; nothing published"; exit 0 }

  $stamp = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
  $body  = "app-seat: $seat`npublished: $stamp`nhost: $HostId"

  # --- peers (see PEERS above): best effort, never blocks the GitHub write ---
  $remote = '$d = Join-Path $env:USERPROFILE ''.claude-app-seats''; New-Item -ItemType Directory -Force $d | Out-Null; $b = [Console]::In.ReadToEnd(); if ($b -notmatch ''(?m)^app-seat:\s*[A-Za-z]\s*$'') { exit 3 }; $t = Join-Path $d ''.peer-app-seat.tmp''; Set-Content -LiteralPath $t -Value $b -Encoding ASCII -NoNewline; Move-Item -LiteralPath $t -Destination (Join-Path $d ''.peer-app-seat'') -Force'
  $enc = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($remote))
  foreach ($peer in @($Local.appSeatPeers | Where-Object { $_ })) {
    # Bounded: a powered-off or stalled peer must not hold the heartbeat (or claude-app-rotator, which runs this inline) for more than ~20 s.
    $p = $null
    try {
      $psi = [Diagnostics.ProcessStartInfo]::new('ssh')
      foreach ($a in @('-o','BatchMode=yes','-o','ConnectTimeout=8','-o','ServerAliveInterval=5','-o','ServerAliveCountMax=2',[string]$peer,"powershell -NoProfile -NonInteractive -EncodedCommand $enc")) { $psi.ArgumentList.Add($a) }
      $psi.RedirectStandardInput = $true; $psi.RedirectStandardOutput = $true; $psi.RedirectStandardError = $true; $psi.UseShellExecute = $false; $psi.CreateNoWindow = $true
      $p = [Diagnostics.Process]::Start($psi)
      $p.StandardInput.Write($body); $p.StandardInput.Close()
      if ($p.WaitForExit(20000)) { if ($p.ExitCode -eq 0) { Log "pushed seat=$seat to peer $peer" } else { Log "WARN: peer push to $peer failed (exit $($p.ExitCode))" } }
      else { $p.Kill($true); Log "WARN: peer push to $peer timed out after 20 s (killed pid $($p.Id))" }
    } catch { Log "WARN: peer push to $peer failed: $($_.Exception.Message)"; if ($p -and -not $p.HasExited) { try { $p.Kill($true) } catch {} } }
  }

  # --- find the one open heartbeat issue, or create it ---
  $env:GH_PROMPT_DISABLED = '1'
  $list = gh issue list -R $Repo --state open --limit 100 --json number,title 2>&1
  if ($LASTEXITCODE -ne 0) { Log "FAIL: gh issue list: $list"; exit 1 }
  $hit = @(($list | ConvertFrom-Json) | Where-Object { $_.title -ceq $Title }) | Sort-Object number | Select-Object -First 1

  if (-not $hit) {
    $out = gh issue create -R $Repo --title $Title --body $body 2>&1
    if ($LASTEXITCODE -ne 0) { Log "FAIL: gh issue create: $out"; exit 1 }
    Log "published seat=$seat (created issue: $out)"
    exit 0
  }

  $json = @{ body = $body } | ConvertTo-Json -Compress
  $out  = $json | gh api -X PATCH "repos/$Repo/issues/$($hit.number)" --input - --jq '.updated_at' 2>&1
  if ($LASTEXITCODE -ne 0) { Log "FAIL: gh api PATCH #$($hit.number): $out"; exit 1 }
  Log "published seat=$seat issue=#$($hit.number) updated_at=$out"
} catch {
  Log "FAIL: $($_.Exception.Message)"
  exit 1
}
