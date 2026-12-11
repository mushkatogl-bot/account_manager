@echo off
chcp 65001 >nul
title AdsPower Setup
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0MAX-SETUP.ps1"
if errorlevel 1 (
  echo.
  echo ================================================
  echo  Скрипт завершился с ошибкой.
  echo  Попробуйте запустить вручную из PowerShell:
  echo    powershell -ExecutionPolicy Bypass -File "%~dp0MAX-SETUP.ps1"
  echo ================================================
)
echo.
pause
