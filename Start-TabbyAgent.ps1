$ErrorActionPreference = 'Stop'
$Host.UI.RawUI.WindowTitle = 'TabbyGUI - Agent optimization'
$start = New-Object System.Diagnostics.ProcessStartInfo
$start.FileName = $env:TABBYGUI_AGENT_EXE
$start.Arguments = $env:TABBYGUI_AGENT_ARGS
$start.WorkingDirectory = $env:TABBYAPI_ROOT
$start.UseShellExecute = $false
Remove-Item Env:TABBYGUI_AGENT_EXE, Env:TABBYGUI_AGENT_ARGS
try {
    $agent = [System.Diagnostics.Process]::Start($start)
    $agent.WaitForExit()
    Write-Host "Agent exited with code $($agent.ExitCode)."
} catch {
    Write-Host $_.Exception.Message
}
