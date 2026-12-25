# Scheduled runs only. -NoWait skips a busy lock just like -Quiet but keeps the
# two workspace diagnostics. Consume them in memory; never log paths or sessions.
$ErrorActionPreference = 'Stop'
$result = 0
& (Join-Path $PSScriptRoot 'sync-app-history.ps1') -NoWait | ForEach-Object {
  if ($_ -like 'no transcripts for *') { $result = 2 }
  if ($_ -match '^no (readable )?app record on any seat has workspace ') { $result = 3 }
}
# A throw has already failed pwsh. Preserve an explicit failure from the sync as well.
if ($LASTEXITCODE) { exit $LASTEXITCODE }
exit $result
