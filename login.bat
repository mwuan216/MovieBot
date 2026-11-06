@echo off
chcp 65001 >nul
title MovieBot - Dang nhap lai Userbot

echo ========================================================
echo   DANG NHAP LAI TAI KHOAN TELEGRAM USERBOT (LAPTOP)
echo ========================================================
echo.
echo [*] Dang xoa phien dang nhap Userbot cu (user_laptop.session)...
del /f /q "user_laptop.session*" 2>nul
del /f /q "my_movie_vault.session*" 2>nul

echo [*] Khoi dong quy trinh dang nhap moi...
echo     - Nhap so dien thoai (VD: +849xxxxxxxx)
echo     - Nhap chữ 'y' de xac nhan
echo     - Nhap ma OTP gửi ve Telegram
echo.
call .\venv\Scripts\python.exe main.py
pause
