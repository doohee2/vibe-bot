@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
cd /d "%~dp0"

set "PYTHON_EXE=.venv\Scripts\python.exe"
if not exist "%PYTHON_EXE%" (
    echo [ERROR] Virtual environment not found: %PYTHON_EXE%
    exit /b 1
)

echo [vibe-bot] Sending graceful stop signal...
type nul > "vibe-bot.stop"

set /a WAIT_COUNT=0
:wait_loop
"%PYTHON_EXE%" -c "import msvcrt,os,sys; from pathlib import Path; p=Path('vibe-bot.lock'); sys.exit(0) if not p.exists() else None; fd=os.open(str(p),os.O_RDWR); msvcrt.locking(fd,msvcrt.LK_NBLCK,1); os.lseek(fd,0,0); msvcrt.locking(fd,msvcrt.LK_UNLCK,1); os.close(fd)" >nul 2>&1
if not errorlevel 1 (
    if exist "vibe-bot.stop" del /q "vibe-bot.stop"
    echo [vibe-bot] Stopped gracefully.
    exit /b 0
)
set /a WAIT_COUNT+=1
if %WAIT_COUNT% geq 10 (
    echo [vibe-bot] Graceful stop timed out. Forcing termination...
    for /f "usebackq tokens=1" %%P in ("vibe-bot.lock") do (
        echo [vibe-bot] Running taskkill /T /F /PID %%P
        taskkill /T /F /PID %%P
    )
    ping -n 3 127.0.0.1 >nul
    if exist "vibe-bot.stop" del /q "vibe-bot.stop"
    exit /b 0
)
ping -n 2 127.0.0.1 >nul
goto :wait_loop
