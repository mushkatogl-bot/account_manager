@echo off
chcp 65001 >nul
title Добавление ключа Макса
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0ADD-MAX-KEY.ps1"
