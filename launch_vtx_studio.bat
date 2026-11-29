@echo off
setlocal

cd /d "%~dp0"

REM Pure Native Raster Qt6 -- Zero WebGL / OpenGL
set "QT_OPENGL=software"
set "QT_QUICK_BACKEND=software"

set "VENV_PYW=%~dp0.venv\Scripts\pythonw.exe"
set "VENV_PY=%~dp0.venv\Scripts\python.exe"
set "UV_EXE=%USERPROFILE%\.local\bin\uv.exe"

if not exist "%UV_EXE%" (
    for /f "delims=" %%I in ('where uv 2^>nul') do (
        set "UV_EXE=%%I"
        goto :uv_found
    )
)
:uv_found

if not exist "%VENV_PY%" (
    if exist "%UV_EXE%" (
        echo Setting up VTX Producer Studio Python 3.12 environment...
        "%UV_EXE%" sync --python 3.12
        if errorlevel 1 (
            echo Failed to sync Python environment with uv.
            pause
            exit /b 1
        )
    ) else (
        echo ERROR: Neither .venv nor uv was found. Install uv or run: uv sync --python 3.12
        pause
        exit /b 1
    )
)

set "USE_CONSOLE=0"
set "FORWARD_ARGS="

:parse_args
if "%~1"=="" goto :args_done
if /i "%~1"=="--console" (
    set "USE_CONSOLE=1"
    shift
    goto :parse_args
)
if /i "%~1"=="--smoke-screenshot" set "USE_CONSOLE=1"
if /i "%~1"=="--help" set "USE_CONSOLE=1"
if /i "%~1"=="-h" set "USE_CONSOLE=1"
if defined FORWARD_ARGS (
    set FORWARD_ARGS=%FORWARD_ARGS% %1
) else (
    set FORWARD_ARGS=%1
)
shift
goto :parse_args

:args_done
if "%USE_CONSOLE%"=="1" (
    "%VENV_PY%" -m vtx_studio %FORWARD_ARGS%
    exit /b %errorlevel%
)

if exist "%VENV_PYW%" (
    start "" "%VENV_PYW%" -m vtx_studio %FORWARD_ARGS%
    exit /b 0
) else (
    "%VENV_PY%" -m vtx_studio %FORWARD_ARGS%
    exit /b %errorlevel%
)
