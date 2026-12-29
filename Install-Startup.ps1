# One-time optional: install tray auto-start at Windows sign-in.
$ErrorActionPreference = 'Stop'
$Source = Join-Path $PSScriptRoot 'Launch-TabbyTray.vbs'
$Startup = [Environment]::GetFolderPath('Startup')
$Shell = New-Object -ComObject WScript.Shell
$Shortcut = $Shell.CreateShortcut((Join-Path $Startup 'TabbyTray.lnk'))
$Shortcut.TargetPath = "$env:SystemRoot\System32\wscript.exe"
$Shortcut.Arguments = ('"{0}"' -f $Source)
$Shortcut.WorkingDirectory = $PSScriptRoot
$Shortcut.Description = 'TabbyAPI tray controller (does not auto-load model)'
$Shortcut.Save()
Write-Host "Created: $($Shortcut.FullName)"
