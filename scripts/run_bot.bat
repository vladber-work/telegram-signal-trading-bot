@echo off
REM Windows helper: runs the bot from the repository root and restarts it 5 seconds
REM after a crash (e.g. a network drop). Close this window to stop the bot completely;
REM Ctrl+C alone only triggers a restart.
chcp 65001 >nul
cd /d "%~dp0\.."

:loop
call venv\Scripts\activate
python main.py
if %errorlevel% equ 2 (
    echo Fix the configuration in .env and start the bot again.
    pause
    exit /b 2
)
echo.
echo [%date% %time%] The bot stopped. Restarting in 5 seconds...
timeout /t 5 /nobreak
goto loop
