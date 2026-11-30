@echo off
title Et Ratzon - automatic tasks setup
rem One-time setup of the automatic tasks on the DEVELOPER computer (not the school bell PC):
rem   1. Registers four Windows scheduled tasks: nightly Git + GitHub backup, site extension twice a week,
rem      daily site check with an e-mail, weekly backup of the control center data.
rem   2. Asks once for the PythonAnywhere, control center and Gmail passwords (saved encrypted on this
rem      computer only) and runs each task once now.
rem   3. Runs a first backup now.
rem Run again any time to re-register or to change the saved password.
set "APP_DIR=%~dp0"
if "%APP_DIR:~-1%"=="\" set "APP_DIR=%APP_DIR:~0,-1%"
cd /d "%APP_DIR%"
call "%APP_DIR%\find_python.bat"
if not defined PY (
    echo ERROR: Python was not found.
    pause
    exit /b 1
)
echo.
echo === 1/3  Registering the scheduled tasks ===
"%PY%" "%APP_DIR%\tools\auto_tasks.py" install
if errorlevel 1 (
    echo Registration failed - see logs\auto_tasks.log
    pause
    exit /b 1
)
echo.
echo === 2/3  Sign-in details: PythonAnywhere, control center, Gmail ===
"%PY%" "%APP_DIR%\tools\auto_tasks.py" setup --no-pause
echo.
echo === 3/3  First backup ===
"%PY%" "%APP_DIR%\tools\auto_tasks.py" backup --no-pause
echo.
echo Done. Tasks: "EtRatzon Backup" (every evening 22:30), "EtRatzon Site Extend" (Sun + Wed 10:00),
echo "EtRatzon Daily Check" (every morning 07:40, e-mail) and "EtRatzon CC Backup" (Thursday 21:30).
echo If the computer was off at that time, the task runs when it is turned on.
echo History: logs\auto_tasks.log
pause
