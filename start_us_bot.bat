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
echo  [1/5] 원격 저장소 최신 코드 및 레짐 동기화 (git pull)
echo ============================================================================
git pull --rebase --autostash origin main

echo.
echo ============================================================================
echo  [2/5] 현재 가상계좌(MockUSBroker) 잔고 및 보유종목 확인
echo ============================================================================
python record_trade.py status

echo.
echo ============================================================================
echo  [3/5] 스크리닝 및 VCP -5.5%% 손절 감시 엔진 새 창 가동 (main.py)
echo ============================================================================
start "Minervini-Main-Engine" cmd /c "chcp 65001 > nul && set PYTHONUTF8=1 && cd /d C:\Users\podor\minervini_bot && python main.py"

timeout /t 3 /nobreak > nul

echo.
echo ============================================================================
echo  [4/5] 장중 실시간 돌파 감시 엔진 가동 (intraday_monitor.py)
echo ============================================================================
python intraday_monitor.py

echo.
echo ============================================================================
echo  [5/5] 장 마감 일일 복기 리포트 자동 생성 및 저장 (daily_review.py)
echo ============================================================================
python daily_review.py --save
if exist "audit_backtest.py" python audit_backtest.py --save

echo.
echo [완료] %DATE% %TIME% - Minervini US Bot 세션 정상 종료
exit /b 0