@echo off
set "APP_DIR=%~dp0"
if "%APP_DIR:~-1%"=="\" set "APP_DIR=%APP_DIR:~0,-1%"
cd /d "%APP_DIR%"
title Display Board
rem Starts the display board server (add-on) in the background and opens its management page.
rem Separate from the bell engine: starting or stopping it never touches the bells.
call "%APP_DIR%\find_python.bat"
if not defined PY (
    echo ERROR: Python was not found. Run install.bat first.
    pause
    exit /b 1
)
set "PYW=%PY:python.exe=pythonw.exe%"
if not exist "%PYW%" set "PYW=%PY%"
"%PY%" -c "import socket,sys;sys.exit(0 if socket.socket().connect_ex(('127.0.0.1',8510))==0 else 1)"
if errorlevel 1 (
    echo Starting the display board server...
    start "" "%PYW%" "%APP_DIR%\src\display_server.py"
    "%PY%" -c "import socket,time;any(socket.socket().connect_ex(('127.0.0.1',8510))==0 or time.sleep(1) for _ in range(30))"
) else (
    echo The display board server is already running.
)
echo.
echo   Management:      http://localhost:8510/admin
echo   Screen (TV):     http://localhost:8510/      or run start_display_screen.bat
echo   From another PC: http://THIS-PC-IP:8510/
echo.
start "" "http://localhost:8510/admin"
timeout /t 4 >nul
