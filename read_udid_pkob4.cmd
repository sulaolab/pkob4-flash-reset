@echo off
rem read_udid_pkob4 -- Java-free replacement of the old read_udid_pkob4.exe (calls the Python GEN4 tool)
if "%PKOB4_PYTHON%"=="" (set "PKOB4_PYTHON=python")
"%PKOB4_PYTHON%" -u "%~dp0pkob4_cli.py" udid %*
exit /b %ERRORLEVEL%
