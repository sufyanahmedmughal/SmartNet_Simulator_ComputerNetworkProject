@echo off
echo ============================================================
echo   SmartNet Manager API - Starting...
echo ============================================================
echo.
echo Installing Python dependencies...
pip install flask flask-cors docker pyyaml
echo.
echo Starting Manager API on port 3001...
echo Press CTRL+C to stop.
echo.
python manager_api.py
pause
