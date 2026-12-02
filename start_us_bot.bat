@echo off
chcp 65001 > nul
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
title Minervini US Intraday Monitor (23:20 KST Auto-Start)

cd /d "C:\Users\podor\minervini_bot"
if not exist "paper_logs" mkdir "paper_logs"

set "LOG_FILE=paper_logs\scheduler_run.log"
set "PY_EXE=C:\Users\podor\AppData\Local\Programs\Python\Python312\python.exe"
if not exist "%PY_EXE%" set "PY_EXE=python"

echo ============================================================================ >> "%LOG_FILE%"
echo [START] %DATE% %TIME% - Minervini US Bot Session Boot >> "%LOG_FILE%"
echo [PY_EXE] %PY_EXE% >> "%LOG_FILE%"
echo ============================================================================ >> "%LOG_FILE%"

echo [0/5] 기존 잔여 봇 프로세스 정리 >> "%LOG_FILE%"
powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name LIKE 'python%'\" | Where-Object { $_.CommandLine -match 'minervini_bot.*(main\.py|intraday_monitor\.py)' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" >> "%LOG_FILE%" 2>&1

echo [1/5] 원격 저장소 최신 코드 동기화 (git pull) >> "%LOG_FILE%"
git pull --rebase --autostash origin main >> "%LOG_FILE%" 2>&1

echo [2/5] 가상계좌(MockUSBroker) 잔고 및 보유종목 확인 >> "%LOG_FILE%"
"%PY_EXE%" -u record_trade.py status >> "%LOG_FILE%" 2>&1

echo [3/5] 스크리닝 및 SEPA 청산 감시 엔진 백그라운드 가동 (main.py) >> "%LOG_FILE%"
start /B "" "%PY_EXE%" -u main.py > "paper_logs\main_engine.log" 2>&1
timeout /t 3 /nobreak > nul

echo [4/5] 장중 실시간 돌파 감시 엔진 가동 (intraday_monitor.py) >> "%LOG_FILE%"
"%PY_EXE%" -u intraday_monitor.py > "paper_logs\intraday_monitor.log" 2>&1
set "MON_EXIT=%ERRORLEVEL%"
echo [4/5-END] %DATE% %TIME% intraday_monitor.py 종료 (ExitCode=%MON_EXIT%) >> "%LOG_FILE%"

echo [5/5] 장 마감 일일 복기 및 사후 백테스트 리포트 저장 >> "%LOG_FILE%"
"%PY_EXE%" -u daily_review.py --save >> "%LOG_FILE%" 2>&1
if exist "audit_backtest.py" "%PY_EXE%" -u audit_backtest.py --save >> "%LOG_FILE%" 2>&1

echo [END] %DATE% %TIME% - Minervini US Bot Session Finished (ExitCode=%MON_EXIT%) >> "%LOG_FILE%"
exit /b %MON_EXIT%