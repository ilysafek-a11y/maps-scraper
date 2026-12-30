@echo off
chcp 65001 >nul
setlocal

set "KIT=%~dp0"
if "%KIT:~-1%"=="\" set "KIT=%KIT:~0,-1%"
if not exist "%KIT%\scripts\engine.py" set "KIT=C:\Users\TRETEC\.gemini\antigravity\scratch\google-maps-scraper-kit"

if not exist "%KIT%\scripts\engine.py" (
    echo [خطأ] لم يتم العثور على مجلد الأداة: "%KIT%"
    pause
    exit /b 1
)

cd /d "%KIT%"

call :find_py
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

:find_py
set "PY="
python -c "import sys; sys.exit(0 if sys.version_info >= (3,9) else 1)" >nul 2>nul && (set "PY=python" & exit /b 0)
py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3,9) else 1)" >nul 2>nul && (set "PY=py -3" & exit /b 0)
for /d %%D in ("%LocalAppData%\Programs\Python\Python3*" "%ProgramFiles%\Python3*") do (
    if exist "%%~D\python.exe" (
        "%%~D\python.exe" -c "import sys; sys.exit(0 if sys.version_info >= (3,9) else 1)" >nul 2>nul && (
            set "PATH=%%~D;%%~D\Scripts;%PATH%"
            set "PY=python"
            exit /b 0
        )
    )
)
exit /b 1
