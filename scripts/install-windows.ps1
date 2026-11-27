# Windows one-click installer for Antigravity Sync (agy-sync v4.0, zero external dependencies)
# Works both when run from a cloned repository (`.\scripts\install-windows.ps1`)
# and when run directly inside `%USERPROFILE%\.antigravity-sync\`.
$ErrorActionPreference = "Stop"

$SyncDir = Join-Path $env:USERPROFILE ".antigravity-sync"
if (-not (Test-Path $SyncDir)) {
    New-Item -ItemType Directory -Path $SyncDir -Force | Out-Null
}

Write-Host "=== Antigravity Sync (v4.0) Windows Installer ===" -ForegroundColor Cyan

# 0. Locate source directory (repo layout vs flat ~/.antigravity-sync layout)
$ScriptDir = $PSScriptRoot
$ParentDir = Split-Path $ScriptDir -Parent
if (Test-Path (Join-Path $ParentDir "agy_sync.py")) {
    $RootDir = $ParentDir
    $ScriptsSrc = Join-Path $RootDir "scripts"
    $AssetsSrc = Join-Path $RootDir "assets"
} elseif (Test-Path (Join-Path $ScriptDir "agy_sync.py")) {
    $RootDir = $ScriptDir
    $ScriptsSrc = $ScriptDir
    $AssetsSrc = $ScriptDir
} else {
    throw "Cannot locate agy_sync.py relative to $ScriptDir"
}

function Copy-IfDifferent($Src, $Dst) {
    if (-not (Test-Path $Src)) { return }
    $srcFull = (Resolve-Path $Src).Path
    $dstFull = [System.IO.Path]::GetFullPath($Dst)
    if ($srcFull -ine $dstFull) {
        Copy-Item -Path $srcFull -Destination $dstFull -Force
    }
}

# Copy runtime files (never overwrite existing config.json or local_projects.json!)
Copy-IfDifferent (Join-Path $RootDir "agy_sync.py") (Join-Path $SyncDir "agy_sync.py")
Copy-IfDifferent (Join-Path $RootDir "agy_sync_ui.py") (Join-Path $SyncDir "agy_sync_ui.py")
Copy-IfDifferent (Join-Path $RootDir "README.md") (Join-Path $SyncDir "README.md")
Copy-IfDifferent (Join-Path $ScriptsSrc "install-windows.ps1") (Join-Path $SyncDir "install-windows.ps1")
Copy-IfDifferent (Join-Path $ScriptsSrc "install-mac.sh") (Join-Path $SyncDir "install-mac.sh")
Copy-IfDifferent (Join-Path $ScriptsSrc "agy-sync.bat") (Join-Path $SyncDir "agy-sync.bat")
Copy-IfDifferent (Join-Path $ScriptsSrc "Antigravity-Sync-Win.vbs") (Join-Path $SyncDir "Antigravity-Sync-Win.vbs")
Copy-IfDifferent (Join-Path $ScriptsSrc "Antigravity-Sync-Mac.command") (Join-Path $SyncDir "Antigravity-Sync-Mac.command")
Copy-IfDifferent (Join-Path $AssetsSrc "agy-sync.ico") (Join-Path $SyncDir "agy-sync.ico")
Copy-IfDifferent (Join-Path $AssetsSrc "AppIcon.icns") (Join-Path $SyncDir "AppIcon.icns")

# 1. Check Python 3
$hasPython = (Get-Command py -ErrorAction SilentlyContinue) -or (Get-Command python -ErrorAction SilentlyContinue)
if (-not $hasPython) {
    Write-Host "[Info] Python 3 not detected; attempting installation via winget..." -ForegroundColor Yellow
    winget install --id Python.Python.3.12 -e --source winget
}

# 2. Check built-in OpenSSH client (needed for SSH backend)
if (-not (Get-Command ssh -ErrorAction SilentlyContinue)) {
    Write-Host "[Notice] ssh command not found. If you plan to use the SSH backend, enable OpenSSH Client in Windows Settings -> Optional Features." -ForegroundColor Yellow
}

# 3. Add %USERPROFILE%\.antigravity-sync to User PATH
$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if (-not $userPath) { $userPath = "" }
$parts = $userPath -split ";" | Where-Object { $_ -ne "" }
if ($parts -notcontains $SyncDir) {
    $newPath = ($parts + $SyncDir) -join ";"
    [Environment]::SetEnvironmentVariable("Path", $newPath, "User")
    $env:Path = "$env:Path;$SyncDir"
    Write-Host "[OK] Added $SyncDir to User PATH." -ForegroundColor Green
} else {
    Write-Host "[Skip] $SyncDir is already in User PATH." -ForegroundColor Gray
}

# 4. Create Start Menu & Desktop silent shortcuts (custom icon, no black console window)
function New-AgyShortcut($ShortcutPath, $VbsPath, $IconPath) {
    $WshShell = New-Object -ComObject WScript.Shell
    $Shortcut = $WshShell.CreateShortcut($ShortcutPath)
    $Shortcut.TargetPath = "wscript.exe"
    $Shortcut.Arguments = "`"$VbsPath`""
    $Shortcut.WorkingDirectory = $SyncDir
    $Shortcut.Description = "Antigravity Sync Cross-Device Panel"
    if (Test-Path $IconPath) {
        $Shortcut.IconLocation = "$IconPath,0"
    }
    $Shortcut.Save()
}

$VbsPath = Join-Path $SyncDir "Antigravity-Sync-Win.vbs"
$IconPath = Join-Path $SyncDir "agy-sync.ico"

if (Test-Path $VbsPath) {
    try {
        $StartMenuDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"
        New-AgyShortcut (Join-Path $StartMenuDir "Antigravity Sync.lnk") $VbsPath $IconPath
        Write-Host "[OK] Created Start Menu shortcut: Antigravity Sync" -ForegroundColor Green
    } catch {
        Write-Host "[Warn] Skipped Start Menu shortcut: $_" -ForegroundColor Yellow
    }
    try {
        $DesktopDir = [Environment]::GetFolderPath("Desktop")
        New-AgyShortcut (Join-Path $DesktopDir "Antigravity Sync.lnk") $VbsPath $IconPath
        Write-Host "[OK] Created Desktop shortcut: Antigravity Sync" -ForegroundColor Green
    } catch {
        Write-Host "[Warn] Skipped Desktop shortcut: $_" -ForegroundColor Yellow
    }
}

Write-Host ""
Write-Host "=== Installation complete! Double-click 'Antigravity Sync' on your Desktop or run 'agy-sync ui' ===" -ForegroundColor Green
