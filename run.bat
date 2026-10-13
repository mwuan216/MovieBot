@echo off
chcp 65001 >nul
title MovieBot - Running

if not exist "venv\Scripts\python.exe" (
    echo [X] Chua cai dat! Vui long chay file setup.bat truoc!
    pause
    exit /b 1
)

echo [*] Dang khoi dong MovieBot...
:loop
call .\venv\Scripts\python.exe main.py
echo [*] MovieBot da dung. Tu dong khoi dong lai sau 2 giay...
timeout /t 2 /nobreak >nul
goto loop

