@echo off
rem flash_nedbg -- nEDBG (Curiosity Nano) flash without Java (calls pymcuprog through nedbg_cli.py)
if "%NEDBG_PYTHON%"=="" set "NEDBG_PYTHON=%PKOB4_PYTHON%"
if "%NEDBG_PYTHON%"=="" set "NEDBG_PYTHON=python"
"%NEDBG_PYTHON%" -u "%~dp0nedbg_cli.py" flash %*
exit /b %ERRORLEVEL%
