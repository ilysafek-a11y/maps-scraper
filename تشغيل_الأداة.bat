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
    echo [تنبيه] لم يتم العثور على Python 3.9+ على هذا الجهاز.
    echo جاري تحميل وتثبيت Python 3.12 تلقائياً، يرجى الانتظار قليلاً...
    call :install_py
    call :find_py
)

if "%PY%"=="" (
    echo.
    echo [خطأ] تعذر تثبيت Python 3.9+ تلقائياً.
    echo يرجى تثبيته يدوياً من: https://www.python.org/downloads/
    echo مع تفعيل خيار Add Python to PATH ثم إعادة تشغيل الأداة.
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

:install_py
where winget >nul 2>nul && (
    echo جاري المحاولة عبر winget...
    winget install --id Python.Python.3.12 -e --source winget --accept-package-agreements --accept-source-agreements
    if not errorlevel 1 (
        call :find_py
        if not "%PY%"=="" exit /b 0
    )
)
echo جاري تحميل مثبت Python 3.12.10 الرسمي من python.org...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$u = if ([Environment]::Is64BitOperatingSystem) {'https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe'} else {'https://www.python.org/ftp/python/3.12.10/python-3.12.10.exe'}; $f = Join-Path $env:TEMP 'python-3.12.10-setup.exe'; [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; Invoke-WebRequest -UseBasicParsing -Uri $u -OutFile $f; $p = Start-Process -FilePath $f -ArgumentList '/quiet','InstallAllUsers=0','PrependPath=1','Include_test=0' -Wait -PassThru; Remove-Item $f -Force -ErrorAction SilentlyContinue; exit $p.ExitCode"
exit /b %errorlevel%
