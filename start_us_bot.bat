@echo off
chcp 65001 > nul
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
cd /d "C:\Users\podor\minervini_bot"
if not exist "paper_logs" mkdir "paper_logs"
set "LOG_FILE=paper_logs\scheduler_run.log"
set "PY_EXE=C:\Users\podor\AppData\Local\Programs\Python\Python312\python.exe"
if not exist "%PY_EXE%" set "PY_EXE=python"

echo ============================================================
echo [START] %DATE% %TIME% Minervini US Bot Boot
echo ============================================================ >> "%LOG_FILE%"
echo [START] %DATE% %TIME% Minervini US Bot Boot >> "%LOG_FILE%"
echo [PY_EXE] %PY_EXE% >> "%LOG_FILE%"

powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -match 'minervini_bot' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }" >> "%LOG_FILE%" 2>&1

echo [1/5] 무충돌 Git 동기화 중 (로컬 paper_logs 실전 원장 우선 보존)...
echo [1/5] git sync (preserve local paper_logs) >> "%LOG_FILE%"
powershell -NoProfile -Command "$bak = Join-Path $env:TEMP 'minervini_logs_bak'; if (Test-Path $bak) { Remove-Item $bak -Recurse -Force }; New-Item -ItemType Directory -Path $bak | Out-Null; Copy-Item 'paper_logs\*.json','paper_logs\*.csv' $bak -ErrorAction SilentlyContinue" >> "%LOG_FILE%" 2>&1
git rebase --abort > nul 2>&1
git merge --abort > nul 2>&1
git checkout -- paper_logs/ > nul 2>&1
git pull --rebase --autostash origin main >> "%LOG_FILE%" 2>&1
if errorlevel 1 (
    echo [WARN] git pull 충돌 감지 - rebase 중단 후 로컬 코드 유지 >> "%LOG_FILE%"
    git rebase --abort > nul 2>&1
)
powershell -NoProfile -Command "$bak = Join-Path $env:TEMP 'minervini_logs_bak'; if (Test-Path $bak) { Copy-Item \"$bak\*\" 'paper_logs\' -Force -ErrorAction SilentlyContinue }" >> "%LOG_FILE%" 2>&1

echo [2/5] 계좌 및 보유 포지션 상태 확인...
echo [2/5] account status >> "%LOG_FILE%"
"%PY_EXE%" -u record_trade.py status | powershell -NoProfile -Command "[Console]::InputEncoding=[System.Text.Encoding]::UTF8; [Console]::OutputEncoding=[System.Text.Encoding]::UTF8; $input | Tee-Object -FilePath '%LOG_FILE%' -Append"

echo [3/5] 메인 스크리닝 및 주문 엔진(main.py) 백그라운드 기동...
echo [3/5] start main.py >> "%LOG_FILE%"
start /B "" "%PY_EXE%" -u main.py > "paper_logs\main_engine.log" 2>&1
timeout /t 8 /nobreak > nul
powershell -NoProfile -Command "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; if (Test-Path 'paper_logs\main_engine.log') { Get-Content 'paper_logs\main_engine.log' -Tail 35 -Encoding UTF8 }"

echo.
echo [4/5] 실시간 장중 피벗 및 손절 감시 로그 시작 (중단: Ctrl+C)...
echo [4/5] start intraday_monitor.py >> "%LOG_FILE%"
"%PY_EXE%" -u intraday_monitor.py 2>&1 | powershell -NoProfile -Command "[Console]::InputEncoding=[System.Text.Encoding]::UTF8; [Console]::OutputEncoding=[System.Text.Encoding]::UTF8; $input | Tee-Object -FilePath 'paper_logs\intraday_monitor.log'"
set "MON_EXIT=%ERRORLEVEL%"
echo [4/5-END] %DATE% %TIME% exit=%MON_EXIT% >> "%LOG_FILE%"

echo [5/5] 장 마감 일일 복기 및 정산 실행...
echo [5/5] daily_review and audit_backtest >> "%LOG_FILE%"
"%PY_EXE%" -u daily_review.py --save | powershell -NoProfile -Command "[Console]::InputEncoding=[System.Text.Encoding]::UTF8; [Console]::OutputEncoding=[System.Text.Encoding]::UTF8; $input | Tee-Object -FilePath '%LOG_FILE%' -Append"
if exist "audit_backtest.py" "%PY_EXE%" -u audit_backtest.py --save >> "%LOG_FILE%" 2>&1
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -match 'minervini_bot.*main\.py' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }" >> "%LOG_FILE%" 2>&1
echo [END] %DATE% %TIME% Finished exit=%MON_EXIT% >> "%LOG_FILE%"
exit /b %MON_EXIT%