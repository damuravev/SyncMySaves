Set WshShell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
launcher = fso.BuildPath(fso.GetParentFolderName(WScript.ScriptFullName), "run.bat")
WshShell.Run Chr(34) & launcher & Chr(34), 0
Set WshShell = Nothing