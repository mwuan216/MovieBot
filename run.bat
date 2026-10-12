@echo off
chcp 65001 >nul
title MovieBot - Running

if not exist "venv\Scripts\python.exe" (
    echo [X] Chua cai dat! Vui long chay file setup.bat truoc!
    pause
    exit /b 1
)

echo [*] Dang khoi dong MovieBot...
call .\venv\Scripts\python.exe main.py
pause

