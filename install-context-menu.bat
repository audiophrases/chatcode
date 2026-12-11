@echo off
setlocal EnableExtensions

:: Resolve project root without trailing backslash
set "PROJ_DIR=%~dp0"
if "%PROJ_DIR:~-1%"=="\" set "PROJ_DIR=%PROJ_DIR:~0,-1%"

set "DO_PAUSE=1"
set "DO_UNINSTALL=0"

:parse_args
if "%~1"=="" goto args_done
if /I "%~1"=="--no-pause" set "DO_PAUSE=0"
if /I "%~1"=="--uninstall" set "DO_UNINSTALL=1"
if /I "%~1"=="--remove" set "DO_UNINSTALL=1"
shift
goto parse_args

:args_done
echo ============================================================
echo   chatcode - Windows Explorer Context Menu Setup
echo ============================================================
echo.

set "MENU_FLAG=--install-context-menu"
if "%DO_UNINSTALL%"=="1" set "MENU_FLAG=--uninstall-context-menu"

:: 1. Prefer an already-installed global chatcode command
where chatcode >nul 2>nul
if not errorlevel 1 (
    chatcode %MENU_FLAG%
    if errorlevel 1 goto fail
    goto done
)

:: 2. Check standard uv tool bin folder even if PATH has not refreshed yet
if exist "%USERPROFILE%\.local\bin\chatcode.exe" (
    "%USERPROFILE%\.local\bin\chatcode.exe" %MENU_FLAG%
    if errorlevel 1 goto fail
    goto done
)

:: 3. Fall back to the repo's local .venv or uv run
if exist "%PROJ_DIR%\.venv\Scripts\chatcode.exe" (
    "%PROJ_DIR%\.venv\Scripts\chatcode.exe" %MENU_FLAG%
    if errorlevel 1 goto fail
    goto done
)

where uv >nul 2>nul
if not errorlevel 1 (
    uv run --no-dev --project "%PROJ_DIR%" chatcode %MENU_FLAG%
    if errorlevel 1 goto fail
    goto done
)

echo chatcode is not installed on this machine yet.
echo Running install.bat first to install chatcode...
echo.
call "%PROJ_DIR%\install.bat" --no-pause
if errorlevel 1 goto fail

if exist "%USERPROFILE%\.local\bin\chatcode.exe" (
    "%USERPROFILE%\.local\bin\chatcode.exe" %MENU_FLAG%
) else (
    "%PROJ_DIR%\.venv\Scripts\chatcode.exe" %MENU_FLAG%
)
if errorlevel 1 goto fail

:done
echo.
if "%DO_PAUSE%"=="1" pause
exit /b 0

:fail
echo.
echo Context menu setup did not complete.
if "%DO_PAUSE%"=="1" pause
exit /b 1
