@echo off
title Canva Telegram Bot
cd /d "%~dp0"
echo ===================================================
echo     DANG KHOI DONG CANVA TELEGRAM BOT...
echo ===================================================

if exist "..\.venv\Scripts\python.exe" (
    ..\.venv\Scripts\python.exe bot.py
) else (
    python bot.py
)

pause

