Option Explicit
Dim fso, shell, root, pythonw, uiScript
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
root = fso.GetParentFolderName(WScript.ScriptFullName)
pythonw = fso.BuildPath(root, "app\.venv\Scripts\pythonw.exe")
If Not fso.FileExists(pythonw) Then
    shell.Run "powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File " & Chr(34) & fso.BuildPath(root, "app\launchers\console.ps1") & Chr(34) & " -Action ui_runtime_missing", 0, True
    WScript.Quit 1
End If
uiScript = fso.BuildPath(root, "app\gamemode_ui.py")
shell.CurrentDirectory = root
shell.Run Chr(34) & pythonw & Chr(34) & " " & Chr(34) & uiScript & Chr(34), 0, False
