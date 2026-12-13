@echo off
setlocal
cd /d "%~dp0"
title Media to Telegram Cloud Bridge v6
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0launch.ps1"
exit /b %ERRORLEVEL%
