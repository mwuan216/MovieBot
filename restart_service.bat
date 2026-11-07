@echo off
chcp 65001 >nul
cd /d "%~dp0"
title MovieBot - Khoi dong lai NSSM Service
echo ========================================================
echo   KHOI DONG LAI WINDOWS SERVICE: MovieBot (NSSM)
echo ========================================================
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0restart_service.ps1"
pause
