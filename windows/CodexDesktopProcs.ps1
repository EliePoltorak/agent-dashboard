<#
CodexDesktopProcs.ps1 — dot-source to load Get-CodexDesktopProcs, the one detector for the packaged Codex
desktop app, shared by codex-app-rotator.ps1, codex-cli-account.ps1 and codex-resume-sessions.ps1.
#>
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
