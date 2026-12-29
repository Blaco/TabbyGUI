param([string]$TrayDirectory = $PSScriptRoot)
$ErrorActionPreference = 'Stop'

$components = @(
    'TabbyTray.ps1', 'Launch-TabbyTray.vbs', 'Launch-TabbyGUI.vbs',
    'Start-TabbyAgent.ps1', 'agent.py', 'tabbygui.py', 'engine.py',
    'benchmarks.py', 'preferences.py', 'optimizer.py', 'tabby.ico',
    'Install-Startup.ps1', 'Remove-Startup.ps1'
)
foreach ($name in $components) {
    $source = Join-Path $PSScriptRoot $name
    if (-not (Test-Path -LiteralPath $source -PathType Leaf)) {
        throw "Required TabbyGUI component is missing: $source"
    }
}

$destination = [IO.Path]::GetFullPath($TrayDirectory)
[void][IO.Directory]::CreateDirectory($destination)
$sourceRoot = [IO.Path]::GetFullPath($PSScriptRoot).TrimEnd('\') + '\'
$destRoot = $destination.TrimEnd('\') + '\'
$inPlace = [string]::Equals($sourceRoot, $destRoot, [StringComparison]::OrdinalIgnoreCase)
if (-not $inPlace) {
    foreach ($name in $components) {
        $target = Join-Path $destination $name
        if (Test-Path -LiteralPath $target -PathType Leaf) {
            $backup = "$target.backup-$(Get-Date -Format 'yyyyMMdd-HHmmss-fff')"
            Copy-Item -LiteralPath $target -Destination $backup
        }
        Copy-Item -LiteralPath (Join-Path $PSScriptRoot $name) -Destination $target -Force
    }
}

$launcher = Join-Path $destination 'Launch-TabbyGUI.vbs'
$shell = New-Object -ComObject WScript.Shell
$link = $shell.CreateShortcut((Join-Path ([Environment]::GetFolderPath('Programs')) 'TabbyGUI.lnk'))
$link.TargetPath = "$env:SystemRoot\System32\wscript.exe"
$link.Arguments = ('"{0}"' -f $launcher)
$link.WorkingDirectory = $destination
$link.IconLocation = Join-Path $destination 'tabby.ico'
$link.Save()
Write-Host "TabbyGUI installed at $destination"
