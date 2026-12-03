@echo off
title Daksh Intelligence + EduPrep Launcher
cd /d "%~dp0"

echo ================================================================
echo   DAKSH INTELLIGENCE + EDUPREP WITH DAKSH
echo ================================================================
echo.

if exist "C:\Users\Admin\Downloads\pep\eduprep_app\app\main.py" (
    echo [1/2] Starting EduPrep With Daksh on http://127.0.0.1:8001 ...
    start "EduPrep With Daksh (Port 8001)" /MIN cmd /c "cd /d C:\Users\Admin\Downloads\pep\eduprep_app && python -m uvicorn app.main:app --host 127.0.0.1 --port 8001"
) else (
    echo [1/2] EduPrep folder not found at C:\Users\Admin\Downloads\pep\eduprep_app
)

echo [2/2] Starting Daksh Intelligence on http://localhost:3000 ...
echo.
python server.py
pause
