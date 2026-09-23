Option Explicit
Dim fso, shell, root, pythonw, uiScript
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
root = fso.GetParentFolderName(WScript.ScriptFullName)
pythonw = fso.BuildPath(root, "app\.venv\Scripts\pythonw.exe")
If Not fso.FileExists(pythonw) Then pythonw = fso.BuildPath(root, ".venv\Scripts\pythonw.exe")
If Not fso.FileExists(pythonw) Then
    MsgBox "Run install.bat in the main folder first.", 16, "SaveSync"
    WScript.Quit 1
End If
uiScript = fso.BuildPath(root, "app\gamemode_ui.py")
shell.CurrentDirectory = root
shell.Run Chr(34) & pythonw & Chr(34) & " " & Chr(34) & uiScript & Chr(34), 0, False
