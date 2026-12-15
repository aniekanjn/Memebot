@echo off
setlocal
cd /d "%~dp0"
title Meme coin bot

rem ---- Find Python (no extra packages needed) ----
set "PY="
py -3 --version >nul 2>&1
if not errorlevel 1 set "PY=py -3"
if not defined PY (
    python --version >nul 2>&1
    if not errorlevel 1 set "PY=python"
)
if not defined PY (
    echo Python is not installed. Installing it now, please wait...
    winget install -e --id Python.Python.3.12 --accept-source-agreements --accept-package-agreements
    if errorlevel 1 (
        echo.
        echo Could not install Python automatically.
        echo Opening the download page. Install it, tick "Add Python to PATH",
        echo then double-click start.bat again.
        start https://www.python.org/downloads/
        pause
        exit /b 1
    )
    echo.
    echo Python is installed. Close this window and double-click start.bat again.
    pause
    exit /b 0
)

if not exist ".env" copy ".env.example" ".env" >nul

:menu
cls
echo ==========================================
echo   MEME COIN BOT  (paper trading - fake money)
echo ==========================================
echo.
echo   1. Start the bot and open the app
echo   2. Open the app (if the bot is already running)
echo   3. Show my results here
echo   4. Quit
echo.
set "choice="
set /p "choice=Type a number and press Enter: "
if "%choice%"=="1" goto run
if "%choice%"=="2" goto openapp
if "%choice%"=="3" goto results
if /i "%choice%"=="s" goto settings
if "%choice%"=="4" exit /b 0
goto menu

:run
cls
echo The bot is running. The app opens in your browser in a few seconds.
echo If it doesn't, open this address in your browser:  http://127.0.0.1:8080
echo Leave this window open. To stop the bot, press Ctrl+C, then type Y and press Enter.
echo.
start "" /b cmd /c "timeout /t 4 /nobreak >nul & start http://127.0.0.1:8080"
%PY% bot.py
pause
goto menu

:openapp
start http://127.0.0.1:8080
goto menu

:results
cls
%PY% report.py
echo.
pause
goto menu

:settings
start "" notepad ".env"
goto menu
