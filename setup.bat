@echo off
chcp 65001 >nul
title Setup MovieBot - Windows

echo ========================================================
echo         🚀 SETUP MOVIEBOT TU DONG (WINDOWS)
echo ========================================================
echo.

:: 1. Kiem tra Python
python --version >nul 2>&1
if errorlevel 1 (
    echo [X] Khong tim thay Python! Vui long cai dat Python 3.10 tro len tai https://python.org
    echo     (Nho tich vao o "Add python.exe to PATH" khi cai dat)
    pause
    exit /b 1
)

:: 2. Tao moi truong ao venv
if not exist "venv" (
    echo [*] Dang tao moi truong ao venv...
    python -m venv venv
) else (
    echo [OK] Da co thu muc venv.
)

:: 3. Cai dat thu vien
echo [*] Dang cai dat cac thu vien Python...
call .\venv\Scripts\python.exe -m pip install --upgrade pip --quiet
call .\venv\Scripts\pip.exe install -r requirements.txt --quiet
if errorlevel 1 (
    echo [X] Cai dat thu vien that bai. Vui long kiem tra ket noi mang.
    pause
    exit /b 1
)

:: 4. Cai dat Chromium cho Playwright
echo [*] Dang cai dat trinh duyet Chromium cho Playwright...
call .\venv\Scripts\playwright.exe install chromium

echo.
echo ========================================================
echo           🎉 CAI DAT HOAN TAT THANH CONG!
echo ========================================================
echo.
echo [*] Bot se khoi dong ngay bay gio.
echo [*] Lan dau tien chay, hay nhap Sdt va OTP Telegram de dang nhap.
echo.
pause

call .\venv\Scripts\python.exe main.py
pause

