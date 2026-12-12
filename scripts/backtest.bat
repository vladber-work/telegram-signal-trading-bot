@echo off
REM Windows helper: runs the backtester on data/observe_journal.csv (no API keys needed).
chcp 65001 >nul
cd /d "%~dp0\.."
call venv\Scripts\activate
python backtest.py %*
pause
