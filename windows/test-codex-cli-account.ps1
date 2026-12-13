# Run only against synthetic logins in a temporary profile. Windows file locks
# let the script read a login but deny replacement while it switches.
$ErrorActionPreference = 'Stop'
if (-not $IsWindows) { Write-Host 'Skipping Windows share-delete tests'; exit 0 }
$root = [IO.Directory]::CreateTempSubdirectory('codex-switch-test-').FullName
function New-TestLogin([string]$label, [int]$expiry) {
    $claims = @{ email = "$label@example.invalid"; exp = $expiry } | ConvertTo-Json -Compress
    $token = 'test.' + [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($claims)) + '.fixture'
    @{ tokens = @{ id_token = $token; access_token = $token; refresh_token = "fixture-$expiry" } } | ConvertTo-Json -Compress
}
try {
    $dir = Join-Path $root '.codex'
    $active = Join-Path $dir 'auth.json'
    $pointer = Join-Path $dir '.active-account'
    $leaving = Join-Path $dir 'homes/A/auth.json'
    $target = Join-Path $dir 'homes/B/auth.json'
    $scriptPath = Join-Path $root 'codex-cli-account.ps1'
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'codex-cli-account.ps1') -Destination $scriptPath
    'function Get-CodexDesktopProcs {}' | Set-Content -LiteralPath (Join-Path $root 'CodexDesktopProcs.ps1')
    foreach ($auth in $leaving, $target) { [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($auth)) | Out-Null }
    $fresh = New-TestLogin A 200
    $other = New-TestLogin B 300
    foreach ($locked in $leaving, $active, 'none') {
        [IO.File]::WriteAllText($active, $fresh)
        [IO.File]::WriteAllText($leaving, (New-TestLogin A 100))
        [IO.File]::WriteAllText($target, $other)
        [IO.File]::WriteAllText($pointer, 'A')
        $start = [Diagnostics.ProcessStartInfo]::new((Join-Path $PSHOME 'pwsh.exe'))
        $start.UseShellExecute = $false
        $start.CreateNoWindow = $true
        $start.RedirectStandardOutput = $true
        $start.RedirectStandardError = $true
        $start.Environment['USERPROFILE'] = $root
        $start.Environment['CODEX_HOME'] = $dir
        $start.Environment['CODEX_VM_EMAIL_BLOCK'] = 'off'
        foreach ($arg in '-NoProfile','-File',$scriptPath,'--switch','B') { $start.ArgumentList.Add($arg) }
        $handle = if ($locked -ne 'none') { [IO.File]::Open($locked, 'Open', 'Read', 'Read') }
        try {
            $child = [Diagnostics.Process]::Start($start)
            $stdout = $child.StandardOutput.ReadToEnd()
            $stderr = $child.StandardError.ReadToEnd()
            $child.WaitForExit()
            $code = $child.ExitCode
            $child.Dispose()
        } finally { if ($handle) { $handle.Dispose() } }
        $label = [IO.File]::ReadAllText($pointer).Trim()
        $installed = [IO.File]::ReadAllText($active)
        if ($locked -ne 'none') {
            if ($code -eq 0 -or $stdout -match 'Switched active' -or $label -ne 'A' -or $installed -ne $fresh) {
                throw "Failed to stop on locked $locked (exit $code, pointer $label): $stdout"
            }
            if (Get-ChildItem -LiteralPath $dir -File -Recurse -Filter 'auth.json.tmp-*') { throw 'Abandoned credential temp file' }
        } elseif ($code -ne 0 -or $label -ne 'B' -or $installed -ne $other -or [IO.File]::ReadAllText($leaving) -ne $fresh) {
            throw "Successful switch regression: $stderr $stdout"
        }
    }
    Write-Host 'Codex switch save failure, install failure and success passed.'
} finally {
    if ([IO.Path]::GetDirectoryName($root) -eq [IO.Path]::TrimEndingDirectorySeparator([IO.Path]::GetTempPath()) -and
        [IO.Path]::GetFileName($root).StartsWith('codex-switch-test-')) {
        Remove-Item -LiteralPath $root -Recurse -Force
    }
}
