@echo off
rem reset_nedbg -- nEDBG (Curiosity Nano) reset without Java (calls pymcuprog through nedbg_cli.py)
if "%NEDBG_PYTHON%"=="" set "NEDBG_PYTHON=%PKOB4_PYTHON%"
if "%NEDBG_PYTHON%"=="" set "NEDBG_PYTHON=python"
"%NEDBG_PYTHON%" -u "%~dp0nedbg_cli.py" reset %*
exit /b %ERRORLEVEL%
