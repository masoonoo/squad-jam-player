@echo off
setlocal
cd /d "%~dp0"

if exist "venv\Scripts\python.exe" (
    set "PY=venv\Scripts\python.exe"
) else (
    set "PY=python"
)

echo Building standalone SquadJamPlayer.exe...
"%PY%" -m PyInstaller ^
    --noconfirm ^
    --clean ^
    --onefile ^
    --noconsole ^
    --name "SquadJamPlayer" ^
    --icon=assets/icon.ico ^
    --add-data "assets;assets" ^
    --add-data "index.html;." ^
    --add-data "mom.html;." ^
    --add-data ".env;." ^
    --hidden-import main ^
    --hidden-import config ^
    --hidden-import auth ^
    --hidden-import cache_manager ^
    --hidden-import database ^
    --hidden-import jam ^
    --hidden-import lyrics ^
    --hidden-import mom ^
    --hidden-import providers ^
    --hidden-import wave ^
    --hidden-import pystray ^
    --hidden-import PIL ^
    --hidden-import mutagen ^
    --hidden-import pypresence ^
    --collect-data ytmusicapi ^
    --collect-submodules ytmusicapi ^
    --collect-submodules yt_dlp ^
    --collect-submodules uvicorn ^
    --collect-submodules mutagen ^
    desktop.py

if %ERRORLEVEL% NEQ 0 (
    echo.
    echo Build failed!
    pause
    exit /b %ERRORLEVEL%
)

echo.
echo Build complete! Output: dist\SquadJamPlayer.exe
pause
