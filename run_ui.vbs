Option Explicit

Dim fso, shell, scriptDir, pythonw, uiScript
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
pythonw = fso.BuildPath(scriptDir, ".venv\Scripts\pythonw.exe")
uiScript = fso.BuildPath(scriptDir, "gamemode_ui.py")

If Not fso.FileExists(pythonw) Then
    MsgBox "Virtual environment was not found. Run install.bat first.", 16, "SaveSync"
    WScript.Quit 1
End If

If Not fso.FileExists(fso.BuildPath(scriptDir, "config.yaml")) Then
    MsgBox "config.yaml was not found. Run install.bat first.", 16, "SaveSync"
    WScript.Quit 1
End If

shell.CurrentDirectory = scriptDir
shell.Run Chr(34) & pythonw & Chr(34) & " " & Chr(34) & uiScript & Chr(34), 0, False
