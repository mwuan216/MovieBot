@echo off
chcp 65001 >nul
title MovieBot - Login Userbot
cd /d "%~dp0"

echo ==================================================
echo   TRINH DANG NHAP TELEGRAM USERBOT - MOVIEBOT
echo ==================================================
echo.

:: Kiem tra quyen Administrator
net session >nul 2>&1
if %errorlevel% neq 0 (
    echo [!] LUU Y: Nen chay file nay bang quyen Administrator (Run as administrator)
    echo     de script co the tu dong tat/bat lai Windows Service MovieBot.
    echo.
)

echo [*] Dang tam dung service MovieBot neu dang chay...
net stop MovieBot
echo.

echo ==================================================
echo   BAT DAU DANG NHAP TELEGRAM
echo ==================================================
echo Huong dan:
echo  1. Nhap so dien thoai kem ma quoc gia (VD: +84912345678)
echo  2. Go 'y' de xac nhan so dien thoai
echo  3. Nhap ma OTP Telegram gui ve app tren dien thoai
echo  4. Nhap mat khau 2FA (neu tai khoan co cai dat)
echo ==================================================
echo.

set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
.\venv\Scripts\python.exe login_user.py

echo.
echo ==================================================
echo   KHOI DONG LAI SERVICE MOVIEBOT
echo ==================================================
net start MovieBot

echo.
echo ==================================================
echo [XONG] Nhan phim bat ky de dong cua so...
echo ==================================================
pause >nul
