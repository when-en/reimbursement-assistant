@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
title Reimbursement Automation Tool

cd /d "%~dp0"

powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup_and_run.ps1" %*
set "EXIT_CODE=%ERRORLEVEL%"

echo.
if "%EXIT_CODE%"=="0" (
    echo [DONE] The program finished successfully.
) else (
    echo [FAILED] Exit code: %EXIT_CODE%
    echo Review the error above and check Python, dependencies, config paths, and Word.
)
echo Press any key to close this window...
pause >nul

exit /b %EXIT_CODE%
