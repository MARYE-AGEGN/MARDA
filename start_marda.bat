@echo off
cd /d "%~dp0"
where pythonw >nul 2>&1
if %errorlevel%==0 (
  start "" /b pythonw launch_marda.py --tray
) else (
  start "" /b python launch_marda.py --tray
)
