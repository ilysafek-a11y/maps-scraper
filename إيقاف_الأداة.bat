@echo off
chcp 65001 >nul
setlocal

set "KIT=%~dp0"
if "%KIT:~-1%"=="\" set "KIT=%KIT:~0,-1%"
if not exist "%KIT%\scripts\engine.py" set "KIT=C:\Users\TRETEC\.gemini\antigravity\scratch\google-maps-scraper-kit"

if not exist "%KIT%\scripts\engine.py" (
    echo [Error] Kit folder not found: "%KIT%"
    pause
    exit /b 1
)

cd /d "%KIT%"

set "PY="
python -c "import sys; sys.exit(0 if sys.version_info >= (3,9) else 1)" >nul 2>nul && set "PY=python"
if "%PY%"=="" (
    py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3,9) else 1)" >nul 2>nul && set "PY=py -3"
)
if "%PY%"=="" (
    echo [خطأ] لم يتم العثور على Python 3.9+ على هذا الجهاز.
    pause
    exit /b 1
)

echo جاري إيقاف محرك أداة خرائط جوجل...
%PY% scripts\engine.py stop
if errorlevel 1 (
    pause
    exit /b 1
)
ping -n 3 127.0.0.1 >nul
exit /b 0
