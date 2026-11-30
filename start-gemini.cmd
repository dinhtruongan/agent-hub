@echo off
set ENV_FILE=%~dp0.env.gemini
if not exist "%ENV_FILE%" set ENV_FILE=%~dp0.env
"%~dp0.venv\Scripts\python.exe" -m agenthub_local.cli --env "%ENV_FILE%" runner %*
exit /b %errorlevel%
