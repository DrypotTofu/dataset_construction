@echo off
setlocal
title datacollection Web Platform
pushd "%~dp0" || exit /b 1
set "PYTHONPATH=%~dp0src"
set "PYTHONUTF8=1"

set "WEB_PYTHON=%DATACOLLECTION_PYTHON%"
if not defined WEB_PYTHON if /i "%CONDA_DEFAULT_ENV%"=="SurgDataColl" if exist "%CONDA_PREFIX%\python.exe" set "WEB_PYTHON=%CONDA_PREFIX%\python.exe"
if not defined WEB_PYTHON if exist "D:\ProgramFiles\miniconda3\envs\SurgDataColl\python.exe" set "WEB_PYTHON=D:\ProgramFiles\miniconda3\envs\SurgDataColl\python.exe"
if not defined WEB_PYTHON if exist "%USERPROFILE%\miniconda3\envs\SurgDataColl\python.exe" set "WEB_PYTHON=%USERPROFILE%\miniconda3\envs\SurgDataColl\python.exe"
if not defined WEB_PYTHON set "WEB_PYTHON=python"

set "WEB_RESTARTS=0"
set "WEB_BROWSER_ARGS="
:run_web
"%WEB_PYTHON%" -m interfaces.web.launcher %* %WEB_BROWSER_ARGS%
set "WEB_EXIT=%ERRORLEVEL%"
if "%WEB_EXIT%"=="0" goto web_done
if %WEB_RESTARTS% GEQ 3 goto web_failed
set /a "WEB_RESTARTS+=1"
set "WEB_BROWSER_ARGS=--no-browser"
echo.
echo Web service exited unexpectedly (code %WEB_EXIT%). Restart %WEB_RESTARTS%/3 in 2 seconds...
%SystemRoot%\System32\ping.exe -n 3 127.0.0.1 >nul
goto run_web

:web_failed
echo.
echo Web startup failed after 3 restarts. Check the error above and var/logs/web.
pause

:web_done
popd
exit /b %WEB_EXIT%
