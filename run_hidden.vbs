Option Explicit

Dim fso, shell, scriptDir, launcher
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
launcher = fso.BuildPath(scriptDir, "run_ui.vbs")
shell.Run "wscript.exe //nologo " & Chr(34) & launcher & Chr(34), 0, False
