@echo off
chcp 65001 >nul
title Добавление ключа Макса
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0ADD-MAX-KEY.ps1"
if errorlevel 1 (
  echo.
  echo ================================================
  echo  Скрипт завершился с ошибкой.
  echo  Попробуйте запустить вручную из PowerShell:
  echo    powershell -ExecutionPolicy Bypass -File "%~dp0ADD-MAX-KEY.ps1"
  echo ================================================
)
echo.
pause
