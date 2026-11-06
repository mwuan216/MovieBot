@echo off
chcp 65001 >nul
title MovieBot - Login Userbot
cd /d "%~dp0"

echo ==================================================
echo   BƯỚC 1: TẠM DỪNG SERVICE MOVIEBOT
echo ==================================================
net stop MovieBot >nul 2>&1

echo.
echo ==================================================
echo   BƯỚC 2: TIẾN HÀNH ĐĂNG NHẬP TELEGRAM
echo ==================================================
echo Hướng dẫn:
echo  - Nhập số điện thoại kèm mã quốc gia (VD: +84912345678)
echo  - Nhập mã OTP nhận được trong ứng dụng Telegram
echo  - Nhập mật khẩu 2FA (nếu có)
echo.
.\venv\Scripts\python.exe login_user.py

echo.
echo ==================================================
echo   BƯỚC 3: KHỞI ĐỘNG LẠI SERVICE MOVIEBOT
echo ==================================================
net start MovieBot

echo.
echo [XONG] Hoàn tất đăng nhập! Nhấn phím bất kỳ để thoát cửa sổ...
pause >nul
