@echo off
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
cd /d "C:\Users\podor\minervini_bot"
if not exist "paper_logs" mkdir "paper_logs"
set "LOG_FILE=paper_logs\scheduler_run.log"
set "PY_EXE=C:\Users\podor\AppData\Local\Programs\Python\Python312\python.exe"
if not exist "%PY_EXE%" set "PY_EXE=python"
echo ============================================================ >> "%LOG_FILE%"
echo [START] %DATE% %TIME% Minervini US Bot Boot >> "%LOG_FILE%"
echo [PY_EXE] %PY_EXE% >> "%LOG_FILE%"
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -match 'minervini_bot' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }" >> "%LOG_FILE%" 2>&1
echo [1/5] git pull >> "%LOG_FILE%"
git pull --rebase --autostash origin main >> "%LOG_FILE%" 2>&1
echo [2/5] account status >> "%LOG_FILE%"
"%PY_EXE%" -u record_trade.py status >> "%LOG_FILE%" 2>&1
echo [3/5] start main.py >> "%LOG_FILE%"
start /B "" "%PY_EXE%" -u main.py > "paper_logs\main_engine.log" 2>&1
timeout /t 3 /nobreak > nul
echo [4/5] start intraday_monitor.py >> "%LOG_FILE%"
"%PY_EXE%" -u intraday_monitor.py > "paper_logs\intraday_monitor.log" 2>&1
set "MON_EXIT=%ERRORLEVEL%"
echo [4/5-END] %DATE% %TIME% exit=%MON_EXIT% >> "%LOG_FILE%"
echo [5/5] daily_review and audit_backtest >> "%LOG_FILE%"
"%PY_EXE%" -u daily_review.py --save >> "%LOG_FILE%" 2>&1
if exist "audit_backtest.py" "%PY_EXE%" -u audit_backtest.py --save >> "%LOG_FILE%" 2>&1
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -match 'minervini_bot.*main\.py' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }" >> "%LOG_FILE%" 2>&1
echo [END] %DATE% %TIME% Finished exit=%MON_EXIT% >> "%LOG_FILE%"
exit /b %MON_EXIT%