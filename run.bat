@echo off
setlocal
cd /d "%~dp0"

echo ===================================================
echo   STEN-F Launcher (Windows)
echo ===================================================
echo.

:: 1. Prefer pre-installed 'uv' (including user-local bin)
set "UV_CMD=uv"
where uv >nul 2>&1
if errorlevel 1 (
    if exist "%USERPROFILE%\.local\bin\uv.exe" (
        set "PATH=%USERPROFILE%\.local\bin;%PATH%"
    )
)

where uv >nul 2>&1
if errorlevel 1 (
    where python >nul 2>&1
    if errorlevel 1 (
        echo [ERROR] Neither 'uv' nor 'python' is installed or in PATH.
        echo Please install uv or Python and ensure it is added to your PATH.
        echo.
        pause
        exit /b 1
    )
    echo [INFO] 'uv' package manager not found. Bootstrapping via pip...
    python -m pip install --upgrade pip >nul 2>&1
    python -m pip install uv
    if errorlevel 1 (
        echo [ERROR] Failed to install 'uv'.
        echo.
        pause
        exit /b 1
    )
    where uv >nul 2>&1
    if errorlevel 1 (
        set "UV_CMD=python -m uv"
    )
    echo [INFO] 'uv' installed successfully.
)

:: 2. Detect Entry Point
set "ENTRY_POINT=app.py"
if not exist "app.py" (
    if exist "main.py" (
        set "ENTRY_POINT=main.py"
    ) else (
        echo [ERROR] Entry point app.py not found.
        echo.
        pause
        exit /b 1
    )
)

:: 3. Sync Dependencies (uv manages .venv and Python version automatically)
if exist "pyproject.toml" (
    echo [INFO] Syncing dependencies...
    call %UV_CMD% sync
    if errorlevel 1 (
        echo [ERROR] Failed to sync dependencies.
        echo.
        pause
        exit /b 1
    )
)

:: 4. Launch Application
echo.
echo [INFO] Launching %ENTRY_POINT% with Streamlit ...
echo.

call %UV_CMD% run streamlit run "%ENTRY_POINT%" --server.headless false

if errorlevel 1 (
    echo.
    echo [WARNING] Application stopped or encountered an error.
)

echo.
pause
