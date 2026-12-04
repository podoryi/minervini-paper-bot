@echo off
cd /d "C:\Users\podor\minervini_bot"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
"C:\Users\podor\AppData\Local\Programs\Python\Python312\python.exe" -u run_us_bot.py
exit /b %ERRORLEVEL%
