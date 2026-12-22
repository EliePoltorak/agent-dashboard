(Get-Process -Id $PID).PriorityClass = 'Idle'   # first statement: a test run must not freeze the desktop (children inherit it)
<#
  test-usage-app-install.ps1 -- the pure helpers of usage-app-install.ps1, run without installing anything.
  The installer itself changes the machine (tasks, processes, a shortcut), so its helpers are cut out of the script by name (PowerShell's own parser) and defined here:
    Quote-Arg, Test-ServerCommandLine, Read-TaskArguments, Get-ServerPid, Get-ResponsePid.
  Test-ServerCommandLine: a server's command line on its own port matches; another port, a port that only starts with the same digits, --selftest, --sample, --make-icons, a script of another name do not.
  Read-TaskArguments: --port and --state-dir out of a task's argument string (quoted paths, a doubled trailing backslash undone, nothing there -> $null), the round trip with Quote-Arg included.
  Get-ServerPid: the pid of a record file; missing, garbled, empty, another port's record, a non-numeric or zero pid -> $null, never an error.
  Get-ResponsePid: the X-Server-Pid header (a string, or the string array PowerShell 7 gives); missing, garbled, zero, no headers at all -> $null.
  Exit 1 on failure.
    pwsh -NoProfile -File test-usage-app-install.ps1 [<path to usage-app-install.ps1>]
#>
$Script = if ($args[0]) { [string]$args[0] } else { Join-Path $PSScriptRoot 'usage-app-install.ps1' }
$ErrorActionPreference = 'Stop'

$tokens = $null; $errs = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Script, [ref]$tokens, [ref]$errs)
if ($errs) { Write-Host "FAIL  $Script does not parse: $($errs[0].Message)"; exit 1 }
$want = 'Quote-Arg', 'Test-ServerCommandLine', 'Read-TaskArguments', 'Get-ServerPid', 'Get-ResponsePid', 'Set-ShortcutAppId'
$defs = $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -in $want }, $true)
if ($defs.Count -ne $want.Count) { Write-Host "FAIL  expected $($want.Count) helpers in $Script, found $($defs.Count): $($defs.Name -join ', ')"; exit 1 }
foreach ($d in $defs) { . ([scriptblock]::Create($d.Extent.Text)) }

$fail = 0
function check($name, $ok) {
    if ($ok) { Write-Host "  ok    $name" } else { Write-Host "  FAIL  $name"; $script:fail++ }
}

# ---- Test-ServerCommandLine
$srv = 'pythonw.exe "C:\x\usage-history.py" --serve --port 8787 --state-dir "C:\s"'
check 'a server command line on its port matches' (Test-ServerCommandLine $srv 8787)
check 'the same with --port 8788 does not match port 8787' (-not (Test-ServerCommandLine ($srv -replace '8787', '8788') 8787))
check '... and matches 8788' (Test-ServerCommandLine ($srv -replace '8787', '8788') 8788)
check 'a port that only starts with the same digits does not match' (-not (Test-ServerCommandLine ($srv -replace '8787', '87870') 8787))
check 'a port that merely ends with the same digits does not match' (-not (Test-ServerCommandLine ($srv -replace '8787', '18787') 8787))
check '--selftest does not match' (-not (Test-ServerCommandLine 'python.exe C:\x\usage-history.py --selftest' 8787))
check '--sample does not match' (-not (Test-ServerCommandLine 'python.exe C:\x\usage-history.py --sample' 8787))
check '--make-icons does not match' (-not (Test-ServerCommandLine 'python.exe C:\x\usage-history.py --make-icons' 8787))
check '--serve with no --port does not match' (-not (Test-ServerCommandLine 'pythonw.exe C:\x\usage-history.py --serve' 8787))
check '--port with no --serve does not match (a selftest on the port)' (-not (Test-ServerCommandLine 'python.exe C:\x\usage-history.py --port 8787 --selftest' 8787))
check '--serve-x (another flag that starts with --serve) does not match' (-not (Test-ServerCommandLine 'python.exe C:\x\usage-history.py --serve-x --port 8787' 8787))
check 'another script on that port does not match' (-not (Test-ServerCommandLine 'pythonw.exe "C:\x\other.py" --serve --port 8787' 8787))
check 'a quoted port and --port=N both match' ((Test-ServerCommandLine 'pythonw.exe "C:\x\usage-history.py" --serve --port "8787"' 8787) -and (Test-ServerCommandLine 'pythonw.exe C:\x\usage-history.py --serve --port=8787' 8787))
check 'the replacement a restart starts (--wait-port, --ready-file after the port) matches' (Test-ServerCommandLine 'C:\Python\pythonw.exe C:\x\usage-history.py --serve --port 8787 --state-dir "C:\s" --wait-port 40 --ready-file "C:\s\.server-ready-9"' 8787)
check 'the flags in another order match' (Test-ServerCommandLine 'pythonw.exe C:\x\usage-history.py --state-dir C:\s --port 8787 --serve' 8787)
check 'no command line, no match, no error' ((-not (Test-ServerCommandLine $null 8787)) -and (-not (Test-ServerCommandLine '' 8787)))

# ---- Read-TaskArguments
$t = Read-TaskArguments '"C:\x\usage-history.py" --serve --port 8788 --state-dir "D:\my state\folder"'
check 'port and state folder come out of a task argument string, quoted path with a space included' ($t.Port -eq 8788 -and $t.StateDir -eq 'D:\my state\folder')
$t = Read-TaskArguments ('"C:\x\usage-history.py" --serve --port 8787 --state-dir ' + (Quote-Arg 'D:\'))
check 'a state folder written by Quote-Arg with a trailing backslash (doubled) is read back as it was' ($t.StateDir -eq 'D:\')
$t = Read-TaskArguments ('"C:\x\usage-history.py" --serve --port 8787 --state-dir ' + (Quote-Arg 'C:\a b\c\'))
check '... also for a longer path' ($t.StateDir -eq 'C:\a b\c\')
$t = Read-TaskArguments '"C:\x\usage-history.py" --serve --port 8787'
check 'no --state-dir: StateDir is $null, the port is read' ($t.Port -eq 8787 -and $null -eq $t.StateDir)
$t = Read-TaskArguments '"C:\x\usage-history.py" --serve --state-dir "C:\s"'
check 'no --port: Port is $null' ($null -eq $t.Port -and $t.StateDir -eq 'C:\s')
$t = Read-TaskArguments ''
check 'an empty string gives nothing, no error' ($null -eq $t.Port -and $null -eq $t.StateDir)
$t = Read-TaskArguments $null
check '$null gives nothing, no error' ($null -eq $t.Port -and $null -eq $t.StateDir)
$t = Read-TaskArguments '"C:\x\usage-history.py" --serve --port abc'
check 'a port that is not a number is not taken' ($null -eq $t.Port)
check 'Quote-Arg doubles a trailing backslash only' ((Quote-Arg 'C:\s') -eq '"C:\s"' -and (Quote-Arg 'D:\') -eq '"D:\\"' -and (Quote-Arg 'C:\a\\') -eq '"C:\a\\\\"')

# ---- Get-ServerPid
$tmp = Join-Path ([IO.Path]::GetTempPath()) "usage-app-install-test-$PID"
New-Item -ItemType Directory $tmp -Force | Out-Null
try {
    function put($name, $text) { $p = Join-Path $tmp $name; Set-Content -LiteralPath $p -Value $text -NoNewline; $p }
    check 'a record for the port gives its pid' ((Get-ServerPid (put 'ok' '{"pid": 4321, "started": 1.5, "port": 8787}') 8787) -eq 4321)
    check 'a record for another port gives nothing' ($null -eq (Get-ServerPid (put 'other' '{"pid": 4321, "started": 1.5, "port": 8788}') 8787))
    check 'a missing file gives nothing, no error' ($null -eq (Get-ServerPid (Join-Path $tmp 'nope') 8787))
    check 'garbled content gives nothing, no error' ($null -eq (Get-ServerPid (put 'bad' 'not json {{') 8787))
    check 'an empty file gives nothing, no error' ($null -eq (Get-ServerPid (put 'empty' '') 8787))
    check 'a record with no port gives nothing' ($null -eq (Get-ServerPid (put 'noport' '{"pid": 4321}') 8787))
    check 'a pid that is not a number gives nothing' ($null -eq (Get-ServerPid (put 'str' '{"pid": "abc", "port": 8787}') 8787))
    check 'a zero or negative pid gives nothing' (($null -eq (Get-ServerPid (put 'zero' '{"pid": 0, "port": 8787}') 8787)) -and ($null -eq (Get-ServerPid (put 'neg' '{"pid": -5, "port": 8787}') 8787)))
    check 'a JSON value that is not an object gives nothing' (($null -eq (Get-ServerPid (put 'num' '5') 8787)) -and ($null -eq (Get-ServerPid (put 'arr' '[1,2]') 8787)))
    check 'a pid too big for an integer gives nothing, no error' ($null -eq (Get-ServerPid (put 'huge' '{"pid": 99999999999999999999, "port": 8787}') 8787))
    check 'keys that differ only by case (ConvertFrom-Json refuses them) give nothing, no error' ($null -eq (Get-ServerPid (put 'case' '{"pid": 1, "PID": 2, "port": 8787}') 8787))
    # ---- Set-ShortcutAppId, on a real shortcut in the scratch folder
    $link = Join-Path $tmp 'a.lnk'
    $w = (New-Object -ComObject WScript.Shell).CreateShortcut($link); $w.TargetPath = "$env:WINDIR\System32\cmd.exe"; $w.Arguments = '--app=x'; $w.Save()
    check 'a shortcut gets the identity it was given, read back from the file' ((Set-ShortcutAppId $link 'Chrome.127.0.0.1_/dashboard') -ceq 'Chrome.127.0.0.1_/dashboard')
    $w = (New-Object -ComObject WScript.Shell).CreateShortcut($link)
    check '... and keeps its target and arguments' ($w.TargetPath -like '*\cmd.exe' -and $w.Arguments -ceq '--app=x')
}
finally { Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue }

# ---- Get-ResponsePid
check 'a header given as a string' ((Get-ResponsePid @{ 'X-Server-Pid' = '4321' }) -eq 4321)
check 'a header given as the string array PowerShell 7 returns' ((Get-ResponsePid @{ 'X-Server-Pid' = [string[]]@('4321') }) -eq 4321)
check 'a missing header gives nothing' ($null -eq (Get-ResponsePid @{ 'Content-Type' = 'application/json' }))
check 'no headers at all gives nothing, no error' (($null -eq (Get-ResponsePid $null)) -and ($null -eq (Get-ResponsePid @{})))
check 'a garbled header gives nothing' (($null -eq (Get-ResponsePid @{ 'X-Server-Pid' = 'abc' })) -and ($null -eq (Get-ResponsePid @{ 'X-Server-Pid' = '12 34' })) -and ($null -eq (Get-ResponsePid @{ 'X-Server-Pid' = '' })))
check 'a zero, negative or fractional pid gives nothing' (($null -eq (Get-ResponsePid @{ 'X-Server-Pid' = '0' })) -and ($null -eq (Get-ResponsePid @{ 'X-Server-Pid' = '-3' })) -and ($null -eq (Get-ResponsePid @{ 'X-Server-Pid' = '12.5' })))
check 'a pid too big for an integer gives nothing, no error' ($null -eq (Get-ResponsePid @{ 'X-Server-Pid' = '99999999999999999999' }))
check 'an empty header array gives nothing' ($null -eq (Get-ResponsePid @{ 'X-Server-Pid' = [string[]]@() }))

if ($fail) { Write-Host "$fail check(s) FAILED"; exit 1 }
Write-Host 'usage-app-install helpers: all passed'
