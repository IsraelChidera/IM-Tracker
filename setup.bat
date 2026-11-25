@echo off
rem First-time setup on a new laptop: creates app\.venv and installs the packages. Safe to run again.
setlocal
cd /d "%~dp0"
echo Creating the Python environment ...
py -3.13 -m venv app\.venv
if errorlevel 1 goto nopython
"app\.venv\Scripts\python.exe" -m pip install -r app\requirements.txt
if errorlevel 1 goto failed
echo.
echo Setup finished. Use run_app.bat to start the app, or build_app.bat to make ImmigrationTracker.exe.
pause
exit /b 0
:nopython
echo Python 3.13 (64-bit) was not found. Install it from python.org, then run this again.
pause
exit /b 1
:failed
echo The packages could not be installed. Check the internet connection and run this again.
pause
exit /b 1
