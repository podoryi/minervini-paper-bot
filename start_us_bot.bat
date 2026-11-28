@echo off
chcp 65001 > nul
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
title Minervini US Intraday Monitor (23:20 KST Auto-Start)

cd /d "C:\Users\podor\minervini_bot"

if exist ".venv\Scripts\activate.bat" (
    call ".venv\Scripts\activate.bat"
) else if exist "venv\Scripts\activate.bat" (
    call "venv\Scripts\activate.bat"
)

echo ============================================================================
echo  [1/4] 원격 저장소 최신 코드 및 레짐 동기화 (git pull)
echo ============================================================================
git pull --rebase --autostash origin main

echo.
echo ============================================================================
echo  [2/4] 현재 가상계좌(MockUSBroker) 잔고 및 보유종목 확인
echo ============================================================================
python record_trade.py status

echo.
echo ============================================================================
echo  [3/4] 스크리닝 및 VCP -5.5%% 손절 감시 엔진 새 창 가동 (main.py)
echo ============================================================================
start "Minervini-Main-Engine" cmd /k "chcp 65001 > nul && set PYTHONUTF8=1 && cd /d C:\Users\podor\minervini_bot && python main.py"

timeout /t 3 /nobreak > nul

echo.
echo ============================================================================
echo  [4/4] 장중 실시간 돌파 감시 엔진 가동 (intraday_monitor.py)
echo ============================================================================
python intraday_monitor.py

echo.
echo [안내] intraday_monitor.py 프로세스가 종료되었습니다.
pause