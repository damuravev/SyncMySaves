Option Explicit
Dim fso, shell, root
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
root = fso.GetParentFolderName(fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName)))
shell.Run "wscript.exe //nologo " & Chr(34) & fso.BuildPath(root, "run_ui.vbs") & Chr(34), 0, False
