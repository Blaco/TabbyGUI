$Startup = [Environment]::GetFolderPath('Startup')
$Shortcut = Join-Path $Startup 'TabbyTray.lnk'
if (Test-Path $Shortcut) {
    Remove-Item $Shortcut
    Write-Host "Removed: $Shortcut"
} else {
    Write-Host 'No TabbyTray startup shortcut found.'
}
