@echo off
py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>&1
if not errorlevel 1 goto :use_py
python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>&1
if not errorlevel 1 goto :use_python
python3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>&1
if not errorlevel 1 goto :use_python3
echo [trine-launcher] Error: Python 3.9+ not found. Install from https://python.org or: winget install Python.Python.3.12 1>&2
exit /b 9009
:use_py
py -3 "%~dp0trine-launcher" %*
exit /b %errorlevel%
:use_python
python "%~dp0trine-launcher" %*
exit /b %errorlevel%
:use_python3
python3 "%~dp0trine-launcher" %*
exit /b %errorlevel%
