@echo off
setlocal
title wechat2md
cd /d "%~dp0"

set "PY=python"
%PY% --version >nul 2>nul
if errorlevel 1 set "PY=py -3"
%PY% --version >nul 2>nul
if errorlevel 1 goto nopython

%PY% "%~dp0wechat2md.py" %*
echo.
pause
exit /b 0

:nopython
echo.
echo   Python not found. Install Python 3.9+ and make sure it is in PATH.
echo   https://www.python.org/downloads/
echo.
pause
exit /b 1
