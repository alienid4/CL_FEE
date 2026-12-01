@echo off
rem CL_FEE FE2: download newest version and install/upgrade it on the host (runs clfee_push.ps1 next to this file)
chcp 65001 >nul
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0clfee_push.ps1" %*
set RC=%errorlevel%
echo.
echo Exit code %RC%  (0 = OK)
pause
exit /b %RC%
