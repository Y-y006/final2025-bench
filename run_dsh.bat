@echo off
setlocal
set "PATH=D:\node;D:\npm-global;%PATH%"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUNBUFFERED=1"
set "PY=D:\dev\python\python3.13.13\python.exe"
if not exist "%PY%" set "PY=C:\Users\HUAWEI\miniconda3\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" -X utf8 -W ignore "%~dp0hb_bat_forward.py" %*
set "RC=%ERRORLEVEL%"
exit /b %RC%
