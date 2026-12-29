# TabbyTray.ps1
# Windows PowerShell 5.1 / Windows 10-11.
# Controls only the TabbyAPI Python process started by this tray controller.
# Runs TabbyAPI headlessly; a tray-owned live log viewer shows/hides output.
# Does not modify TabbyAPI configuration.
param([switch]$OpenGui)

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

$ErrorActionPreference = 'Stop'
trap {
    [System.Windows.Forms.MessageBox]::Show($_.Exception.Message, 'TabbyGUI startup') | Out-Null
    exit 1
}
$script:RootFile = Join-Path (Join-Path $env:LOCALAPPDATA 'TabbyGUI') 'tabbyapi-root.txt'
function Test-TabbyRoot([string]$Path, [ref]$Venv) {
    if ([string]::IsNullOrWhiteSpace($Path)) { return $false }
    try { $candidate = [IO.Path]::GetFullPath($Path.Trim()) } catch { return $false }
    if (-not (Test-Path -LiteralPath (Join-Path $candidate 'main.py') -PathType Leaf) -or
        -not (Test-Path -LiteralPath (Join-Path $candidate 'config.yml') -PathType Leaf)) { return $false }
    foreach ($name in @('venv', '.venv')) {
        $envDir = Join-Path $candidate $name
        if ((Test-Path -LiteralPath (Join-Path $envDir 'Scripts\python.exe') -PathType Leaf) -and
            (Test-Path -LiteralPath (Join-Path $envDir 'Scripts\pythonw.exe') -PathType Leaf)) {
            $Venv.Value = $envDir
            $script:Root = $candidate
            return $true
        }
    }
    return $false
}
$chosenVenv = $null
$candidateRoot = $env:TABBYAPI_ROOT
if (-not (Test-TabbyRoot $candidateRoot ([ref]$chosenVenv)) -and (Test-Path -LiteralPath $script:RootFile)) {
    $candidateRoot = [IO.File]::ReadAllText($script:RootFile, [Text.Encoding]::UTF8).Trim()
}
if (-not (Test-TabbyRoot $candidateRoot ([ref]$chosenVenv))) {
    $candidateRoot = Join-Path (Split-Path -Parent $PSScriptRoot) 'tabbyAPI'
    if (-not (Test-TabbyRoot $candidateRoot ([ref]$chosenVenv))) {
        $candidateRoot = Join-Path (Split-Path -Parent $PSScriptRoot) 'TabbyAPI'
    }
}
while (-not (Test-TabbyRoot $candidateRoot ([ref]$chosenVenv))) {
    $dialog = New-Object System.Windows.Forms.FolderBrowserDialog
    $dialog.Description = 'Select the TabbyAPI folder containing main.py and config.yml'
    if ($dialog.ShowDialog() -ne [System.Windows.Forms.DialogResult]::OK) { exit }
    $candidateRoot = $dialog.SelectedPath
    $chosenVenv = $null
    if (-not (Test-TabbyRoot $candidateRoot ([ref]$chosenVenv))) {
        [System.Windows.Forms.MessageBox]::Show('Select a complete TabbyAPI folder with venv or .venv Python.', 'TabbyTray') | Out-Null
    }
}
[void][IO.Directory]::CreateDirectory((Split-Path -Parent $script:RootFile))
[IO.File]::WriteAllText($script:RootFile, $script:Root, (New-Object Text.UTF8Encoding($false)))
$env:TABBYAPI_ROOT = $script:Root
$env:TABBYAPI_VENV = $chosenVenv
$script:Venv = $chosenVenv
$script:Python = Join-Path $script:Venv 'Scripts\python.exe'
$script:Main = Join-Path $script:Root 'main.py'
$script:StdoutLog = $null
$script:StderrLog = $null
$script:LogViewer = $null
$script:LogText = $null
$script:LogTimer = $null
$script:LogDir = Join-Path $PSScriptRoot 'logs'
$script:PidFile = Join-Path $PSScriptRoot 'tabby.pid'
$readPort = @'
import os, pathlib, yaml
path = pathlib.Path(os.environ['TABBYAPI_ROOT']) / 'config.yml'
config = yaml.safe_load(path.read_text(encoding='utf-8-sig')) or {}
print(int((config.get('network') or {}).get('port') or 5000))
'@
$script:Port = [int](& $script:Python -I -c $readPort 2>$null)
if ($LASTEXITCODE -ne 0 -or $script:Port -lt 1 -or $script:Port -gt 65535) {
    throw 'Check network.port in config.yml and make sure PyYAML is installed in the TabbyAPI environment.'
}

$script:OwnedPid = $null
$script:Busy = $false

New-Item -Path $script:LogDir -ItemType Directory -Force | Out-Null

function Show-Info([string]$Message, [string]$Title = 'TabbyTray') {
    [System.Windows.Forms.MessageBox]::Show(
        $Message, $Title, [System.Windows.Forms.MessageBoxButtons]::OK,
        [System.Windows.Forms.MessageBoxIcon]::Information
    ) | Out-Null
}
function Show-Error([string]$Message) {
    [System.Windows.Forms.MessageBox]::Show(
        $Message, 'TabbyTray', [System.Windows.Forms.MessageBoxButtons]::OK,
        [System.Windows.Forms.MessageBoxIcon]::Error
    ) | Out-Null
}
function Test-Server {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $result = $client.BeginConnect('127.0.0.1', $script:Port, $null, $null)
        if (-not $result.AsyncWaitHandle.WaitOne(180)) { return $false }
        $client.EndConnect($result)
        return $true
    } catch { return $false }
    finally { $client.Close() }
}
function Test-OurPid([int]$Id) {
    # PID reuse protection: verify both the Python executable and the working
    # script path before claiming or terminating any process.
    if ($Id -le 0) { return $false }
    $proc = Get-CimInstance Win32_Process -Filter "ProcessId = $Id" -ErrorAction SilentlyContinue
    if (-not $proc) { return $false }
    if (-not $proc.ExecutablePath -or -not $proc.CommandLine) { return $false }
    $expectedExe = [IO.Path]::GetFullPath($script:Python)
    $actualExe = [IO.Path]::GetFullPath($proc.ExecutablePath)
    if (-not [string]::Equals($expectedExe, $actualExe, [StringComparison]::OrdinalIgnoreCase)) {
        return $false
    }
    # Require the full TabbyAPI entry-point path; never touch another Python process.
    return $proc.CommandLine.IndexOf(
        $script:Main, [StringComparison]::OrdinalIgnoreCase
    ) -ge 0
}
function Get-OwnedPid {
    if ($script:OwnedPid -and (Test-OurPid $script:OwnedPid)) {
        return [int]$script:OwnedPid
    }
    $script:OwnedPid = $null
    if (Test-Path $script:PidFile) {
        $number = 0
        $raw = (Get-Content $script:PidFile -Raw -ErrorAction SilentlyContinue).Trim()
        if ([int]::TryParse($raw, [ref]$number) -and (Test-OurPid $number)) {
            $script:OwnedPid = $number
            return $number
        }
        Remove-Item $script:PidFile -ErrorAction SilentlyContinue
    }
    return $null
}
function Start-Tabby([switch]$ServerOnly) {
    if ($script:Busy) { return }
    $script:Busy = $true
    try {
        if (Get-OwnedPid) {
            Show-Info 'TabbyAPI was already started by TabbyTray.'
            return
        }
        if (Test-Server) {
            Show-Info ('Port {0} is already in use. TabbyTray will not start a second instance or take ownership of the existing one.' -f $script:Port)
            return
        }
        if (-not (Test-Path $script:Python)) {
            throw "Python not found: $script:Python`nSet TABBYAPI_ROOT or place the TabbyAPI folder beside the TabbyTray folder."
        }
        if (-not (Test-Path $script:Main)) {
            throw "TabbyAPI main.py not found: $script:Main"
        }
        $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
        $script:StdoutLog = Join-Path $script:LogDir "tabby-$stamp.out.log"
        $script:StderrLog = Join-Path $script:LogDir "tabby-$stamp.err.log"
        # No native console is created. The tray provides a hideable log viewer.
        $serverArgs = '-u "{0}"' -f $script:Main
        if ($ServerOnly) { $serverArgs += ' --model-name= --embedding-model-name=' }
        $proc = Start-Process -FilePath $script:Python `
            -ArgumentList $serverArgs `
            -WorkingDirectory $script:Root `
            -WindowStyle Hidden `
            -RedirectStandardOutput $script:StdoutLog `
            -RedirectStandardError $script:StderrLog `
            -PassThru
        $script:OwnedPid = [int]$proc.Id
        [IO.File]::WriteAllText($script:PidFile, [string]$proc.Id)
        $script:Icon.BalloonTipTitle = 'TabbyTray'
        $script:Icon.BalloonTipText = "TabbyAPI launched (PID $($proc.Id)). Use Show TabbyAPI Output for logs."
        $script:Icon.ShowBalloonTip(2500)
    } catch {
        Show-Error $_.Exception.Message
    } finally {
        $script:Busy = $false
        Update-Status
    }
}
function Stop-Tabby {
    if ($script:Busy) { return }
    $script:Busy = $true
    try {
        $pidToStop = Get-OwnedPid
        if (-not $pidToStop) {
            Show-Info 'No TabbyAPI process owned by TabbyTray was found. An independently launched instance will not be stopped.'
            return
        }
        # A hidden Python console process has no usable Ctrl+C signal here.
        # Stop-Process is forceful; do not use during a generation you need to keep.
        Stop-Process -Id $pidToStop -Force -ErrorAction Stop
        $script:OwnedPid = $null
        Remove-Item $script:PidFile -ErrorAction SilentlyContinue
    } catch {
        Show-Error $_.Exception.Message
    } finally {
        $script:Busy = $false
        Update-Status
    }
}
function Read-LogTail([string]$Path, [int]$MaxChars = 75000) {
    if (-not $Path -or -not (Test-Path -LiteralPath $Path)) { return '' }
    $stream = $null
    $reader = $null
    try {
        $stream = New-Object System.IO.FileStream(
            $Path, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read,
            [System.IO.FileShare]::ReadWrite
        )
        $reader = New-Object System.IO.StreamReader($stream, [System.Text.Encoding]::UTF8, $true)
        $text = $reader.ReadToEnd()
        if ($text.Length -gt $MaxChars) { return $text.Substring($text.Length - $MaxChars) }
        return $text
    } catch { return '' }
    finally {
        if ($reader) { $reader.Dispose() }
        elseif ($stream) { $stream.Dispose() }
    }
}
function Refresh-Output {
    if (-not $script:LogViewer -or -not $script:LogViewer.Visible) { return }
    $out = Read-LogTail $script:StdoutLog
    $err = Read-LogTail $script:StderrLog
    $text = "STDOUT ($($script:StdoutLog))`r`n$out`r`n`r`nSTDERR ($($script:StderrLog))`r`n$err"
    if ($script:LogText.Text -ne $text) {
        $script:LogText.Text = $text
        $script:LogText.SelectionStart = $script:LogText.TextLength
        $script:LogText.ScrollToCaret()
    }
}
function Show-Output {
    if (-not $script:LogViewer) { return }
    $script:LogViewer.Show()
    $script:LogViewer.WindowState = [System.Windows.Forms.FormWindowState]::Normal
    $script:LogViewer.Activate()
    Refresh-Output
    Update-Status
}
function Hide-Output {
    if ($script:LogViewer) { $script:LogViewer.Hide() }
    Update-Status
}
function Toggle-Output {
    if ($script:LogViewer.Visible) { Hide-Output } else { Show-Output }
}
function Update-Status {
    $ours = Get-OwnedPid
    $script:ConsoleItem.Text = if ($script:LogViewer.Visible) { 'Hide TabbyAPI Output' } else { 'Show TabbyAPI Output' }
    $script:ConsoleItem.Enabled = $true
    $online = Test-Server
    if ($ours -and $online) {
        $script:Icon.Text = 'TabbyTray - TabbyAPI online (owned)'
        $script:StatusItem.Text = "Status: Online (PID $ours)"
    } elseif ($ours) {
        $script:Icon.Text = 'TabbyTray - TabbyAPI starting'
        $script:StatusItem.Text = "Status: Starting (PID $ours)"
    } elseif ($online) {
        $script:Icon.Text = "TabbyTray - External server on port $($script:Port)"
        $script:StatusItem.Text = "Status: Port $($script:Port) in use (external)"
    } else {
        $script:Icon.Text = 'TabbyTray - TabbyAPI stopped'
        $script:StatusItem.Text = 'Status: Stopped'
    }
}
function Open-Logs {
    Start-Process explorer.exe -ArgumentList ('"{0}"' -f $script:LogDir) | Out-Null
}
function New-MenuItem([string]$Label, [scriptblock]$Action) {
    $item = New-Object System.Windows.Forms.ToolStripMenuItem($Label)
    $item.Add_Click($Action)
    return $item
}

# TabbyGUI desktop integration
function Open-TabbyGUI {
    $pythonw = Join-Path $script:Venv 'Scripts\pythonw.exe'
    $app = Join-Path $PSScriptRoot 'tabbygui.py'
    Start-Process -FilePath $pythonw -ArgumentList ('"{0}"' -f $app) -WorkingDirectory $PSScriptRoot -WindowStyle Normal
}
if ($OpenGui) { Open-TabbyGUI }
$guiMutex = New-Object Threading.Mutex($false, 'Local\TabbyGUI.TrayOwner')
if (-not $guiMutex.WaitOne(0)) { return }
$script:GuiStart = [Threading.EventWaitHandle]::new($false,'AutoReset','Local\TabbyGUI.start-empty')
$script:GuiStop = [Threading.EventWaitHandle]::new($false,'AutoReset','Local\TabbyGUI.stop')
$script:GuiTimer = New-Object System.Windows.Forms.Timer
$script:GuiTimer.Interval = 350
$script:GuiTimer.Add_Tick({
    if ($script:GuiStart.WaitOne(0)) { Start-Tabby -ServerOnly }
    if ($script:GuiStop.WaitOne(0)) { Stop-Tabby }
})
$script:GuiTimer.Start()
$script:Context = New-Object System.Windows.Forms.ApplicationContext
$script:Menu = New-Object System.Windows.Forms.ContextMenuStrip
$script:StatusItem = New-Object System.Windows.Forms.ToolStripMenuItem('Status: checking...')
$script:StatusItem.Enabled = $false
[void]$script:Menu.Items.Add($script:StatusItem)
[void]$script:Menu.Items.Add((New-Object System.Windows.Forms.ToolStripSeparator))
[void]$script:Menu.Items.Add((New-MenuItem 'Start TabbyAPI' { Start-Tabby }))
[void]$script:Menu.Items.Add((New-MenuItem 'Stop TabbyAPI' { Stop-Tabby }))
[void]$script:Menu.Items.Add((New-MenuItem 'Restart TabbyAPI' {
    if (Get-OwnedPid) {
        Stop-Tabby
        if (-not (Get-OwnedPid)) { Start-Tabby }
    } else {
        Start-Tabby
    }
}))
[void]$script:Menu.Items.Insert(0,(New-MenuItem 'Open TabbyGUI' { Open-TabbyGUI }))
$script:ConsoleItem = New-MenuItem 'Show TabbyAPI Output' { Toggle-Output }
[void]$script:Menu.Items.Add($script:ConsoleItem)
[void]$script:Menu.Items.Add((New-Object System.Windows.Forms.ToolStripSeparator))
[void]$script:Menu.Items.Add((New-MenuItem 'Open TabbyAPI UI' {
    Start-Process ("http://127.0.0.1:{0}/ui" -f $script:Port)
}))
[void]$script:Menu.Items.Add((New-MenuItem 'Open Logs Folder' { Open-Logs }))
[void]$script:Menu.Items.Add((New-MenuItem 'Refresh Status' { Update-Status }))
[void]$script:Menu.Items.Add((New-Object System.Windows.Forms.ToolStripSeparator))
[void]$script:Menu.Items.Add((New-MenuItem 'Exit Tray (leave server running)' {
    $script:Context.ExitThread()
}))
[void]$script:Menu.Items.Add((New-MenuItem 'Stop TabbyAPI and Exit' {
    if (Get-OwnedPid) { Stop-Tabby }
    if (-not (Get-OwnedPid)) { $script:Context.ExitThread() }
}))

$script:Icon = New-Object System.Windows.Forms.NotifyIcon
$iconPath = Join-Path $PSScriptRoot 'tabby.ico'
if (Test-Path $iconPath) {
    $script:Icon.Icon = New-Object System.Drawing.Icon($iconPath)
} else {
    $script:Icon.Icon = [System.Drawing.SystemIcons]::Application
}
$script:Icon.ContextMenuStrip = $script:Menu
$script:Icon.Visible = $true
$script:Icon.Add_DoubleClick({ Open-TabbyGUI })
$script:LogViewer = New-Object System.Windows.Forms.Form
$script:LogViewer.Text = 'TabbyAPI - Live Output (non-interactive)'
$script:LogViewer.Width = 980
$script:LogViewer.Height = 660
$script:LogViewer.StartPosition = [System.Windows.Forms.FormStartPosition]::CenterScreen
$script:LogViewer.ShowInTaskbar = $false
$script:LogViewer.Icon = $script:Icon.Icon
$script:LogText = New-Object System.Windows.Forms.RichTextBox
$script:LogText.Dock = [System.Windows.Forms.DockStyle]::Fill
$script:LogText.ReadOnly = $true
$script:LogText.WordWrap = $false
$script:LogText.BackColor = [System.Drawing.Color]::FromArgb(24, 24, 24)
$script:LogText.ForeColor = [System.Drawing.Color]::Gainsboro
$script:LogText.Font = New-Object System.Drawing.Font -ArgumentList 'Consolas', 10
$script:LogViewer.Controls.Add($script:LogText)
$script:LogViewer.Add_FormClosing({
    if ($_.CloseReason -eq [System.Windows.Forms.CloseReason]::UserClosing) {
        $_.Cancel = $true
        $script:LogViewer.Hide()
        Update-Status
    }
})
$script:LogTimer = New-Object System.Windows.Forms.Timer
$script:LogTimer.Interval = 1250
$script:LogTimer.Add_Tick({ Refresh-Output })
$script:LogTimer.Start()
$script:Timer = New-Object System.Windows.Forms.Timer
$script:Timer.Interval = 2500
$script:Timer.Add_Tick({ if (-not $script:Busy) { Update-Status } })
$script:Timer.Start()
Update-Status

try {
    [System.Windows.Forms.Application]::Run($script:Context)
} finally {
    $script:LogTimer.Stop()
    $script:LogTimer.Dispose()
    $script:LogViewer.Dispose()
    $script:Timer.Stop()
    $script:Timer.Dispose()
    $script:Icon.Visible = $false
    $script:Icon.Dispose()
    $script:Menu.Dispose()
    $script:Context.Dispose()
}
