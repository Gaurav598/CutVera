@echo off
setlocal EnableExtensions DisableDelayedExpansion

rem Resolve this script's directory safely (supports spaces in path).
set "APP_DIR=%~dp0"
set "VENV_PY=%APP_DIR%.venv\Scripts\python.exe"
set "CONFIG_FILE=%APP_DIR%config.toml"

pushd "%APP_DIR%" >nul 2>&1
if errorlevel 1 (
    echo [CutVera] ERROR: Could not change directory to "%APP_DIR%".
    pause
    exit /b 1
)

if not exist "%VENV_PY%" (
    echo [CutVera] ERROR: Virtual environment not found at ".venv\Scripts\python.exe".
    echo Create it with: python -m venv .venv
    echo Then install:   .venv\Scripts\python.exe -m pip install -r requirements-dev.txt
    popd >nul
    pause
    exit /b 1
)

if not exist "%CONFIG_FILE%" (
    echo [CutVera] ERROR: Configuration file "config.toml" was not found.
    echo Copy "config.example.toml" to "config.toml" and set your FFmpeg binary paths.
    popd >nul
    pause
    exit /b 2
)

"%VENV_PY%" -m app.launcher --config "%CONFIG_FILE%" %*
set "EXIT_CODE=%ERRORLEVEL%"

popd >nul
if not "%EXIT_CODE%"=="0" (
    echo.
    echo [CutVera] Exited with error code %EXIT_CODE%.
    pause
)
exit /b %EXIT_CODE%
