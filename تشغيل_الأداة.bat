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
where python >nul 2>nul && set "PY=python"
if "%PY%"=="" (
    where py >nul 2>nul && set "PY=py"
)
if "%PY%"=="" (
    echo [Error] Python 3.9+ was not found in PATH.
    pause
    exit /b 1
)

for /f "delims=" %%P in ('%PY% -c "import sys; sys.path.insert(0, 'scripts'); import engine; print(engine.public_port())" 2^>nul') do set "PORT=%%P"
if "%PORT%"=="" set "PORT=8080"

%PY% scripts\engine.py status >nul 2>nul
if errorlevel 1 (
    echo جاري تشغيل محرك أداة خرائط جوجل...
    %PY% scripts\engine.py start
    if errorlevel 1 (
        echo.
        echo تعذر تشغيل المحرك. راجع الرسالة أعلاه.
        pause
        exit /b 1
    )
) else (
    echo المحرك يعمل بالفعل على المنفذ %PORT%.
)

echo جاري فتح الموقع في المتصفح: http://localhost:%PORT%
start "" "http://localhost:%PORT%"
ping -n 3 127.0.0.1 >nul
exit /b 0
