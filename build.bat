@echo off
setlocal
cd /d "%~dp0"

echo [1/3] Installing packages...
python -m pip install --upgrade customtkinter pystray pillow keyboard requests psutil pyinstaller
if errorlevel 1 goto :fail

echo [2/3] Building exe...
python -m PyInstaller --noconfirm --onefile --noconsole --name LoLAutoAccept --icon icon.ico --add-data "icon.ico;." --collect-all customtkinter lol_auto_accept.py
if errorlevel 1 goto :fail

echo [3/3] Done!  ->  dist\LoLAutoAccept.exe
echo Run it once. It will register itself to start with Windows and wait in the tray.
pause
exit /b 0

:fail
echo Build failed. Check the messages above.
pause
exit /b 1