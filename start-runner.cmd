@echo off
"%~dp0.venv\Scripts\python.exe" -m agenthub_local.cli --env "%~dp0.env" runner %*
exit /b %errorlevel%
