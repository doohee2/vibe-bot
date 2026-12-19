Option Explicit
Dim fso, scriptDir, shell, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
Set shell = CreateObject("WScript.Shell")
shell.CurrentDirectory = scriptDir
cmd = "cmd.exe /c """"" & scriptDir & "\start_bot.bat"" --bg-worker"""
shell.Run cmd, 0, False
