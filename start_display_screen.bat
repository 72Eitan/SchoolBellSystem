@echo off
set "APP_DIR=%~dp0"
if "%APP_DIR:~-1%"=="\" set "APP_DIR=%APP_DIR:~0,-1%"
cd /d "%APP_DIR%"
rem Opens the display board full screen (kiosk mode). Close it with Alt+F4.
rem Optional: another address, e.g.  start_display_screen.bat "http://192.168.1.20:8510/?screen=Floor2"
set "URL=http://localhost:8510/"
if not "%~1"=="" set "URL=%~1"
set "BROWSER="
for %%B in ("%ProgramFiles%\Google\Chrome\Application\chrome.exe" "%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe" "%LocalAppData%\Google\Chrome\Application\chrome.exe" "%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe" "%ProgramFiles%\Microsoft\Edge\Application\msedge.exe") do (
    if not defined BROWSER if exist "%%~B" set "BROWSER=%%~B"
)
if defined BROWSER (
    start "" "%BROWSER%" --kiosk "%URL%" --user-data-dir="%APP_DIR%\.display_window" --no-first-run --no-default-browser-check --autoplay-policy=no-user-gesture-required --disable-session-crashed-bubble --lang=he
) else (
    echo Chrome / Edge not found - opening in the default browser. Press F11 for full screen.
    start "" "%URL%"
)
