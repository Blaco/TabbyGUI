Option Explicit
Dim sh, fso, folder, exe, cmd
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
folder = fso.GetParentFolderName(WScript.ScriptFullName)
exe = sh.ExpandEnvironmentStrings("%SystemRoot%") & "\System32\WindowsPowerShell\v1.0\powershell.exe"
cmd = """" & exe & """ -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -STA -File """ & folder & "\TabbyTray.ps1"""
sh.Run cmd & " -OpenGui", 0, False
