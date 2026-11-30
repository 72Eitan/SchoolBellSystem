@echo off
set "APP_DIR=%~dp0"
if "%APP_DIR:~-1%"=="\" set "APP_DIR=%APP_DIR:~0,-1%"
cd /d "%APP_DIR%"
rem Stops only the display board server. The bells keep working.
call "%APP_DIR%\find_python.bat"
if not defined PY exit /b 1
"%PY%" -c "import urllib.request as u;u.urlopen(u.Request('http://127.0.0.1:8510/api/display/shutdown',data=b'{}',method='POST'),timeout=5)" 2>nul
echo Display board server stopped.
timeout /t 2 >nul
