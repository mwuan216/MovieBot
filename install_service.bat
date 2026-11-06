@echo off
chcp 65001 >nul
cd /d "%~dp0"
title MovieBot - Cai dat & Khoi dong NSSM Service
echo ========================================================
echo   CAI DAT VA KHOI DONG WINDOWS SERVICE: MovieBot (NSSM)
echo ========================================================
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_service.ps1"
sc query MovieBot
pause
