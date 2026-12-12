@echo off
chcp 65001 >nul
cd /d "%~dp0"

if "%~1"=="" (
    echo Перетащите один или несколько аудио/видеофайлов прямо на этот файл transcribe_to_file.bat,
    echo чтобы сразу расшифровать их в .txt и .docx рядом с исходным файлом.
    echo.
    echo Для работы в удобном интерфейсе запустите run.bat
    pause
    exit /b 0
)

call "%~dp0setup_env.bat"
if errorlevel 1 (
    pause
    exit /b 1
)

"%~dp0.venv\Scripts\python.exe" "%~dp0transcribe.py" %*
echo.
pause
