@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "PYTHON_EXE=.venv\Scripts\python.exe"

if not exist "%PYTHON_EXE%" (
    echo [ERROR] 가상환경이 없습니다. 먼저 아래 명령을 실행하세요:
    echo   python -m venv .venv
    echo   .venv\Scripts\pip install -r requirements.txt
    pause
    exit /b 1
)

if not exist ".env" (
    echo [ERROR] .env 파일이 없습니다. .env.example을 .env로 복사하고 설정값을 입력하세요.
    pause
    exit /b 1
)

:loop
echo [%date% %time%] vibe-bot 시작 중...
"%PYTHON_EXE%" bot.py
set "EXIT_CODE=%ERRORLEVEL%"

if "%EXIT_CODE%"=="0" (
    echo [%date% %time%] vibe-bot이 정상 종료되었습니다.
    goto :eof
)

if "%EXIT_CODE%"=="2" (
    echo [%date% %time%] vibe-bot이 이미 실행 중입니다. 중복 실행을 종료합니다.
    goto :eof
)

echo [%date% %time%] vibe-bot이 비정상 종료되었습니다 (exit=%EXIT_CODE%). 5초 후 재시작합니다...
timeout /t 5 /nobreak >nul
goto :loop
