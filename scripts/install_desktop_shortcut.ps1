$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PythonExe = (Get-Command python).Source
$IconScript = Join-Path $RepoRoot "launch_marda.py"
$IconPath = Join-Path $RepoRoot "frontend\assets\marda.ico"

# Generate icon cleanly via launch_marda.ensure_icon()
& $PythonExe -c "from launch_marda import ensure_icon; ensure_icon()"

$WshShell = New-Object -ComObject WScript.Shell
$DesktopDir = [Environment]::GetFolderPath("Desktop")
$StartMenuDir = Join-Path ([Environment]::GetFolderPath("Programs")) "MARDA"
New-Item -ItemType Directory -Force -Path $StartMenuDir | Out-Null

foreach ($LnkPath in @((Join-Path $DesktopDir "MARDA.lnk"), (Join-Path $StartMenuDir "MARDA.lnk"))) {
    $Shortcut = $WshShell.CreateShortcut($LnkPath)
    $Shortcut.TargetPath = Join-Path $RepoRoot "start_marda.bat"
    $Shortcut.WorkingDirectory = $RepoRoot
    $Shortcut.Description = "Launch MARDA Personal AI Workspace"
    if (Test-Path $IconPath) {
        $Shortcut.IconLocation = "$IconPath,0"
    }
    $Shortcut.Save()
    Write-Output "Created shortcut: $LnkPath"
}
