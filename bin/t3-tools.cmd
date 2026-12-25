@echo off
setlocal
if not defined T3_TOOLS_CALLER_CWD set "T3_TOOLS_CALLER_CWD=%CD%"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0t3-tools.ps1" %*
exit /b %ERRORLEVEL%
