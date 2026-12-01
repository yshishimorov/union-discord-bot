@echo off
title Discord Auto Role Sync Bot
echo ======================================================
echo   Starting Discord Auto Role Sync Bot...
echo ======================================================
python bot.py
if errorlevel 1 (
    echo.
    echo [ERROR] Bot exited with an error.
)
pause
