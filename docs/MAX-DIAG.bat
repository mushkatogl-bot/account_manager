@echo off
chcp 65001 >nul
title AdsPower Diagnostics
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0MAX-DIAG.ps1"
