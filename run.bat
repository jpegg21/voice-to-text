@echo off
chcp 65001 >nul
cd /d "%~dp0"

call "%~dp0setup_env.bat"
if errorlevel 1 (
    pause
    exit /b 1
)

echo Запуск приложения "Голос в текст"...
echo Закройте это окно, чтобы остановить сервер.
echo.
"%~dp0.venv\Scripts\python.exe" "%~dp0app.py"
pause
