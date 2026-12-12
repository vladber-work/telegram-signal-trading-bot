@echo off
REM Windows helper: exports the Bybit Closed P&L statistics to statistics.xlsx.
REM Can run while the bot is running. Examples:
REM     scripts\report.bat --since "2026-10-06 21:25"
REM     scripts\report.bat --watch 15
chcp 65001 >nul
cd /d "%~dp0\.."
call venv\Scripts\activate
python report.py %*
echo.
pause
