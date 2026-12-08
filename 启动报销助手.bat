@echo off
setlocal
pushd "%~dp0" || exit /b 1
set "DESKTOP_PYTHON=%~dp0.venv-desktop\Scripts\python.exe"
if not exist "%DESKTOP_PYTHON%" (
    echo Desktop environment missing. Follow the setup commands in README.md.
    pause
    popd
    exit /b 1
)
"%DESKTOP_PYTHON%" -m app %*
set "DESKTOP_EXIT_CODE=%ERRORLEVEL%"
if not "%DESKTOP_EXIT_CODE%"=="0" pause
popd
exit /b %DESKTOP_EXIT_CODE%
