@echo off
if exist "%~dp0.venv\Scripts\python.exe" exit /b 0

echo Первичная настройка окружения (.venv)...
set "PY_CMD="
py -3.12 --version >nul 2>&1 && set "PY_CMD=py -3.12"
if not defined PY_CMD py -3.13 --version >nul 2>&1 && set "PY_CMD=py -3.13"
if not defined PY_CMD py -3.11 --version >nul 2>&1 && set "PY_CMD=py -3.11"
if not defined PY_CMD py -3 --version >nul 2>&1 && set "PY_CMD=py -3"
if not defined PY_CMD python -c "import sys" >nul 2>&1 && set "PY_CMD=python"

if not defined PY_CMD (
    echo [Ошибка] Python 3.11+ не найден. Установите Python с https://www.python.org/downloads/ и повторите запуск.
    exit /b 1
)

echo Используется: %PY_CMD%
%PY_CMD% -m venv "%~dp0.venv"
if errorlevel 1 exit /b 1

echo Установка библиотек из requirements.txt...
"%~dp0.venv\Scripts\python.exe" -m pip install --upgrade pip
"%~dp0.venv\Scripts\python.exe" -m pip install -r "%~dp0requirements.txt"
if errorlevel 1 exit /b 1

echo Настройка завершена!
echo.
exit /b 0
