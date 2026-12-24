@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
cd /d "%~dp0"

set "BG_WORKER=0"
if /i "%~1"=="--bg-worker" set "BG_WORKER=1"

set "PYTHON_EXE=.venv\Scripts\python.exe"

if not exist "%PYTHON_EXE%" (
    echo [ERROR] Virtual environment not found: %PYTHON_EXE%
    echo         Run: python -m venv .venv ^&^& .venv\Scripts\pip install -r requirements.txt
    if "%BG_WORKER%"=="0" pause
    exit /b 1
)

if not exist ".env" (
    echo [ERROR] .env file not found. Copy .env.example to .env and fill in required values.
    if "%BG_WORKER%"=="0" pause
    exit /b 1
)

if "%BG_WORKER%"=="0" (
    "%PYTHON_EXE%" -c "from dotenv import dotenv_values; v=str(dotenv_values('.env').get('RUN_IN_BACKGROUND','false')).strip().lower(); raise SystemExit(0 if v in {'1','true','yes','on','y'} else 1)" >nul 2>&1
    if not errorlevel 1 (
        echo [vibe-bot] RUN_IN_BACKGROUND=true detected. Starting hidden background process...
        wscript.exe //nologo "%~dp0start_bot_hidden.vbs"
        echo [vibe-bot] Launched in background. Check logs\vibe-bot.log or run stop_bot.bat to stop.
        exit /b 0
    )
)

if not exist "logs" mkdir "logs"
set "LAUNCHER_LOG=logs\launcher.log"
set "VIBE_BOT_RESTARTED=0"

:loop
echo [%date% %time%] Starting vibe-bot [restarted=%VIBE_BOT_RESTARTED%, bg=%BG_WORKER%]...
>>"%LAUNCHER_LOG%" echo [%date% %time%] Starting vibe-bot [restarted=%VIBE_BOT_RESTARTED%, bg=%BG_WORKER%]
"%PYTHON_EXE%" bot.py
set "EXIT_CODE=%ERRORLEVEL%"

if "%EXIT_CODE%"=="0" (
    echo [%date% %time%] vibe-bot stopped normally [exit=0].
    >>"%LAUNCHER_LOG%" echo [%date% %time%] vibe-bot stopped normally [exit=0].
    goto :eof
)

if "%EXIT_CODE%"=="2" (
    echo [%date% %time%] Another vibe-bot instance is already running [exit=2]. Exiting.
    >>"%LAUNCHER_LOG%" echo [%date% %time%] Duplicate instance detected [exit=2]. Exiting.
    goto :eof
)

if exist "vibe-bot.stop" (
    del /q "vibe-bot.stop" >nul 2>&1
    echo [%date% %time%] Stop signal detected after exit [exit=%EXIT_CODE%]. Stopping launcher.
    >>"%LAUNCHER_LOG%" echo [%date% %time%] Stop signal detected after exit [exit=%EXIT_CODE%]. Stopping launcher.
    goto :eof
)

if "%EXIT_CODE%"=="3" (
    echo [%date% %time%] vibe-bot requested restart [exit=3]. Restarting in 1 second...
    >>"%LAUNCHER_LOG%" echo [%date% %time%] vibe-bot requested restart [exit=3]. Restarting in 1s...
    set "VIBE_BOT_RESTARTED=1"
    ping -n 2 127.0.0.1 >nul
    goto :loop
)

echo [%date% %time%] vibe-bot exited abnormally [exit=%EXIT_CODE%]. Restarting in 5 seconds...
>>"%LAUNCHER_LOG%" echo [%date% %time%] vibe-bot exited abnormally [exit=%EXIT_CODE%]. Restarting in 5s...
set "VIBE_BOT_RESTARTED=1"
ping -n 6 127.0.0.1 >nul
goto :loop
