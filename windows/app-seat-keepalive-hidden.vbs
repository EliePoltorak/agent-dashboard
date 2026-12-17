' Runs claude-app-seat-keepalive.ps1 without flashing a console window.
' Used by the 'Claude app-seat keepalive' scheduled task (every 6 h). Same pattern as check-rotate-hidden.vbs.
Dim here : here = CreateObject("Scripting.FileSystemObject").GetParentFolderName(WScript.ScriptFullName)   ' the rotator folder: this file sits in it
' The scheduler needs the child's actual exit code, not just a successful launch.
Dim shell : Set shell = CreateObject("Wscript.Shell")
Dim rc
On Error Resume Next   ' WScript must not show a modal dialog if pwsh cannot start.
rc = shell.Run("pwsh -NoProfile -ExecutionPolicy Bypass -File """ & here & "\claude-app-seat-keepalive.ps1""", 0, True)
If Err.Number <> 0 Then WScript.Quit 1
On Error GoTo 0
WScript.Quit rc
