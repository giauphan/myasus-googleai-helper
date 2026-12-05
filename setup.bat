@echo off
setlocal EnableExtensions
title Redeem Console - Environment Setup

cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1" %*
set "EXIT_CODE=%ERRORLEVEL%"

echo.
if not "%EXIT_CODE%"=="0" (
    echo [ERROR] Setup failed with exit code %EXIT_CODE%.
)
if "%CI%"=="" if "%NOPAUSE%"=="" pause
exit /b %EXIT_CODE%
