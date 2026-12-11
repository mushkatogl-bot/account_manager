@echo off
chcp 65001 >nul
title AdsPower Setup
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0MAX-SETUP.ps1"
