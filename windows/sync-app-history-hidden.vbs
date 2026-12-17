' Hidden launcher for the optional "Claude app-history sync" task. Keep this
' process alive so Task Scheduler sees the sync result, not just a successful launch.
Option Explicit
Dim shell, fs, env, rc
Set shell = CreateObject("WScript.Shell")
Set fs = CreateObject("Scripting.FileSystemObject")
Set env = shell.Environment("PROCESS")
' Run expands %variables%. Pass the path through one, not as command text.
env("APP_HISTORY_TASK_SCRIPT") = fs.BuildPath(fs.GetParentFolderName(WScript.ScriptFullName), "sync-app-history-task.ps1")
On Error Resume Next   ' A launch failure must not open a modal WScript error in the hidden task.
rc = shell.Run("pwsh.exe -NoProfile -NonInteractive -File ""%APP_HISTORY_TASK_SCRIPT%""", 0, True)
If Err.Number <> 0 Then WScript.Quit 1
On Error GoTo 0
WScript.Quit rc
