@echo off
setlocal
set "PYTHONSAFEPATH=1"
if not defined OPENBLAS_NUM_THREADS set "OPENBLAS_NUM_THREADS=1"
set "PYTHONPATH=%~dp0;%PYTHONPATH%"
if not defined WXARCH_PYTHON set "WXARCH_PYTHON=python"
"%WXARCH_PYTHON%" -B -X utf8 -m wxarch %*
exit /b %errorlevel%
