@echo off
setlocal
set "PYTHONUTF8=1"
set "SCRIPT=%USERPROFILE%\.antigravity-sync\agy_sync.py"

where py >nul 2>nul
if %errorlevel%==0 (
    py -3 "%SCRIPT%" %*
    exit /b %errorlevel%
)

where python >nul 2>nul
if %errorlevel%==0 (
    python "%SCRIPT%" %*
    exit /b %errorlevel%
)

where python3 >nul 2>nul
if %errorlevel%==0 (
    python3 "%SCRIPT%" %*
    exit /b %errorlevel%
)

echo [Error] Python 3 not found. Please install Python 3 (e.g. winget install Python.Python.3.12)
exit /b 1
