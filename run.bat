@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [Ошибка] Виртуальное окружение .venv не найдено.
    echo Запустите: py -3.12 -m venv .venv
    pause
    exit /b 1
)

echo Запуск приложения "Голос в текст"...
echo Закройте это окно, чтобы остановить сервер.
echo.
".venv\Scripts\python.exe" "%~dp0app.py"
pause
