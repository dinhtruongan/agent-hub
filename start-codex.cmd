@echo off
call codex.cmd -C "%~dp0." --sandbox danger-full-access --ask-for-approval never %*
exit /b %errorlevel%
