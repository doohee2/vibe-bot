@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
cd /d "%~dp0"

set "PYTHON_EXE=.venv\Scripts\python.exe"

if not exist "%PYTHON_EXE%" (
    echo [ERROR] Virtual environment not found: %PYTHON_EXE%
    echo         Run: python -m venv .venv ^&^& .venv\Scripts\pip install -r requirements.txt
    pause
    exit /b 1
)

if not exist ".env" (
    echo [ERROR] .env file not found. Copy .env.example to .env and fill in required values.
    pause
    exit /b 1
)

:loop
echo [%date% %time%] Starting vibe-bot...
"%PYTHON_EXE%" bot.py
set "EXIT_CODE=%ERRORLEVEL%"

if "%EXIT_CODE%"=="0" (
    echo [%date% %time%] vibe-bot stopped normally.
    goto :eof
)

if "%EXIT_CODE%"=="2" (
    echo [%date% %time%] Another vibe-bot instance is already running. Exiting.
    goto :eof
)

echo [%date% %time%] vibe-bot exited abnormally (exit=%EXIT_CODE%). Restarting in 5 seconds...
timeout /t 5 /nobreak >nul
goto :loop
