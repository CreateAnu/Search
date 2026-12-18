@echo off
rem Double-click to open the point-and-click page for describe_rename.
rem It uses the virtual environment next to this folder (.venv or venv, here or one folder up) if there is one.
rem To force a particular Python, put its full path (e.g. C:\Users\you\Search\.venv\Scripts\python.exe) alone on the first line of python-path.txt here.
cd /d "%~dp0"
title Photo describer
set "PY="
if exist "%~dp0python-path.txt" set /p PY=<"%~dp0python-path.txt"
if defined PY goto :havepy
call :try ".venv"
call :try "venv"
call :try "..\.venv"
call :try "..\venv"
if defined PY goto :havepy
where python >nul 2>nul
if not errorlevel 1 set "PY=python"
if defined PY goto :havepy
echo Python is not installed yet.
echo Get it from https://www.python.org/downloads/ and tick "Add python.exe to PATH" in the installer,
echo then double-click this file again.
pause
exit /b 1

:try
if defined PY exit /b 0
if exist "%~dp0%~1\Scripts\python.exe" set "PY=%~dp0%~1\Scripts\python.exe"
exit /b 0

:havepy
echo Using Python: %PY%
"%PY%" -c "import loguru" >nul 2>nul
if errorlevel 1 echo First start: installing the small helper packages (one time) ...
if errorlevel 1 "%PY%" -m pip install --quiet loguru pillow tomli
"%PY%" describe_rename.py --ui
echo.
echo The page has stopped. You can close this window.
pause
