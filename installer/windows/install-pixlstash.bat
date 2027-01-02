@echo off
setlocal EnableDelayedExpansion

set "APP_DIR=%~1"
if "%APP_DIR%"=="" (
    echo Error: App directory must be provided as the first argument.
    exit /b 1
)

:: ---- Locate Python -------------------------------------------------------
:: The first candidate that runs Python 3.11 (pyproject.toml's requires-python)
:: to 3.14 wins. pip refuses the wheel on 3.10. onnxruntime has no wheel for 3.15,
:: and pip then fails without naming Python; raise the limit here and in
:: PixlStash.iss once it has one.
set "PY_VERSION_CHECK=import sys; sys.exit(not (3, 11) <= sys.version_info < (3, 15))"
set "PYTHON_CMD="
for %%C in ("py -3.12" "py -3.11" "py -3.13" "py -3.14" "py -3" "python") do (
    if not defined PYTHON_CMD (
        %%~C -c "%PY_VERSION_CHECK%" >nul 2>&1
        if not errorlevel 1 set "PYTHON_CMD=%%~C"
    )
)

if not defined PYTHON_CMD (
    echo Error: PixlStash needs Python 3.11, 3.12, 3.13 or 3.14, but none was found.
    echo Python 3.15 does not work yet.
    python --version 2>nul
    echo Please install Python 3.13 from https://www.python.org/downloads/windows/
    echo and run the installer again. A newer Python can stay installed.
    exit /b 1
)

echo Using Python: %PYTHON_CMD%

:: ---- Create virtual environment ------------------------------------------
:: A venv on an unsupported Python (or whose base Python is gone) cannot take the
:: wheel, so rebuild it. The library lives elsewhere; packages built for the old
:: Python, plugin dependencies included, could not load on the new one anyway.
set "VENV_DIR=%APP_DIR%\venv"
if exist "%VENV_DIR%\" (
    "%VENV_DIR%\Scripts\python.exe" -c "%PY_VERSION_CHECK%" >nul 2>&1
    if errorlevel 1 (
        echo Existing virtual environment does not run a supported Python; recreating it.
        rmdir /s /q "%VENV_DIR%"
        if exist "%VENV_DIR%\" (
            echo Error: Could not remove %VENV_DIR%. Close PixlStash and try again.
            exit /b 1
        )
    )
)
if not exist "%VENV_DIR%\" (
    echo Creating virtual environment in %VENV_DIR%
    %PYTHON_CMD% -m venv "%VENV_DIR%"
    if errorlevel 1 (
        echo Error: Failed to create virtual environment.
        exit /b 1
    )
)

set "PIP_EXE=%VENV_DIR%\Scripts\pip.exe"
if not exist "%PIP_EXE%" (
    echo Error: pip not found in virtual environment: %PIP_EXE%
    exit /b 1
)

:: ---- Find the wheel to install -------------------------------------------
set "WHEEL_DIR=%APP_DIR%\dist"
set "WHEEL_FILE="
for /f "delims=" %%F in ('dir /b /o-d "%WHEEL_DIR%\pixlstash-*.whl" 2^>nul') do (
    if not defined WHEEL_FILE set "WHEEL_FILE=%%F"
)

if not defined WHEEL_FILE (
    echo Error: No pixlstash wheel found in %WHEEL_DIR%
    exit /b 1
)

echo Installing wheel: %WHEEL_DIR%\%WHEEL_FILE%
"%VENV_DIR%\Scripts\python.exe" -m pip install --upgrade pip setuptools wheel
if errorlevel 1 exit /b 1

"%PIP_EXE%" install --upgrade "%WHEEL_DIR%\%WHEEL_FILE%"
if errorlevel 1 (
    echo Error: pip install failed.
    exit /b 1
)

echo.
echo PixlStash installation completed successfully.
exit /b 0
