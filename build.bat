@echo off
chcp 65001 >nul
setlocal

cd /d "%~dp0"

echo [1/3] Stopping running QueueAccepter.exe if active...
taskkill /F /IM QueueAccepter.exe /T >nul 2>&1

echo [2/3] Cleaning old build artifacts...
if exist "build" rmdir /s /q "build"
if exist "dist" rmdir /s /q "dist"
if exist "QueueAccepter.spec" del /f /q "QueueAccepter.spec"

echo [3/3] Building QueueAccepter.exe...
pyinstaller --noconsole --onefile --clean --name "QueueAccepter" --icon "icon.ico" --add-data "icon.ico;." lol_auto_accept.py
if errorlevel 1 (
    echo.
    echo [ERROR] Build failed! Check the log above.
    pause
    exit /b 1
)

echo.
echo [DONE] Built successfully: "%~dp0dist\QueueAccepter.exe"
pause