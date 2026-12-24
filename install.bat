@echo off
setlocal EnableExtensions

:: Resolve project root without trailing backslash (prevents quote-escaping issues)
set "PROJ_DIR=%~dp0"
if "%PROJ_DIR:~-1%"=="\" set "PROJ_DIR=%PROJ_DIR:~0,-1%"
set "DATA_DIR=%LOCALAPPDATA%\win-gemini-cli"

set "DO_PAUSE=1"
set "GLOBAL_INSTALL=1"
set "DO_GIT_PULL=0"
set "DO_UPGRADE=0"
set "USE_EDITABLE=0"
set "DO_UNINSTALL=0"
set "REMOTE_ACTION=refresh"
set "REMOTE_WARNING=0"

:parse_args
if "%~1"=="" goto args_done
if /I "%~1"=="--no-pause" set "DO_PAUSE=0"
if /I "%~1"=="--local-only" set "GLOBAL_INSTALL=0"
if /I "%~1"=="--update" (
    set "DO_GIT_PULL=1"
    set "DO_UPGRADE=1"
)
if /I "%~1"=="--pull" set "DO_GIT_PULL=1"
if /I "%~1"=="--upgrade" set "DO_UPGRADE=1"
if /I "%~1"=="--editable" set "USE_EDITABLE=1"
if /I "%~1"=="--remote-startup" set "REMOTE_ACTION=enable"
if /I "%~1"=="--uninstall" set "DO_UNINSTALL=1"
if /I "%~1"=="-h" goto show_help
if /I "%~1"=="--help" goto show_help
shift
goto parse_args

:show_help
echo Usage: install.bat [options]
echo.
echo   (default)      Install the chatcode command and sync .venv.
echo   --update       Run 'git pull --ff-only' (if repo has remote), upgrade deps, and reinstall.
echo   --pull         Run 'git pull --ff-only' before reinstalling.
echo   --upgrade      Allow dependency upgrades during sync/install.
echo   --editable     Install global tool in editable mode pointing to this folder.
echo   --local-only   Only sync local .venv ^(skip global PATH tool install^).
echo   --remote-startup  Start ChatCode Remote at Windows sign-in using your Tailscale account.
echo   --uninstall    Remove the global chatcode command.
echo   --no-pause     Exit without waiting for a keypress at the end.
exit /b 0

:args_done
echo ============================================================
echo   chatcode - Installer / Updater
echo ============================================================
echo Project directory: "%PROJ_DIR%"
echo.

:: 1. Locate or install uv (also provisions Python 3.13+ automatically)
set "UV_EXE="
for /f "delims=" %%I in ('where uv 2^>nul') do (
    if not defined UV_EXE set "UV_EXE=%%I"
)
if not defined UV_EXE if exist "%USERPROFILE%\.local\bin\uv.exe" set "UV_EXE=%USERPROFILE%\.local\bin\uv.exe"
if not defined UV_EXE if exist "%LOCALAPPDATA%\uv\bin\uv.exe" set "UV_EXE=%LOCALAPPDATA%\uv\bin\uv.exe"

if defined UV_EXE goto uv_ready

echo [Step] Installing uv package manager ^(also installs Python 3.13 if missing^)...
powershell -NoLogo -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex"
if errorlevel 1 (
    echo ERROR: Failed to install uv automatically.
    echo Install manually from https://docs.astral.sh/uv/getting-started/installation/
    goto fail
)
set "PATH=%USERPROFILE%\.local\bin;%LOCALAPPDATA%\uv\bin;%PATH%"
for /f "delims=" %%I in ('where uv 2^>nul') do (
    if not defined UV_EXE set "UV_EXE=%%I"
)
if not defined UV_EXE if exist "%USERPROFILE%\.local\bin\uv.exe" set "UV_EXE=%USERPROFILE%\.local\bin\uv.exe"
if not defined UV_EXE (
    echo ERROR: uv installed, but uv.exe was not found. Open a new terminal and re-run install.bat.
    goto fail
)

:uv_ready
echo [1/5] Found uv: "%UV_EXE%"
for /f "delims=" %%I in ('"%UV_EXE%" tool dir') do set "TOOL_DIR=%%I\win-gemini-cli"
set "REMOTE_PY=%TOOL_DIR%\Scripts\python.exe"

:: Optional uninstall branch
if not "%DO_UNINSTALL%"=="1" goto step_git_pull
if exist "%REMOTE_PY%" call :remove_remote
if errorlevel 1 goto fail
goto uninstall_tool

:remove_remote
"%REMOTE_PY%" -I -c "import importlib.util,sys; sys.exit(importlib.util.find_spec('win_gemini_cli.remote_tray') is None)"
if errorlevel 1 exit /b 0
"%REMOTE_PY%" -I -m win_gemini_cli --remote-startup remove
if errorlevel 1 exit /b %errorlevel%
"%REMOTE_PY%" -I -m win_gemini_cli --uninstall-context-menu
exit /b %errorlevel%

:uninstall_tool
echo [Uninstall] Removing the global chatcode command...
"%UV_EXE%" tool uninstall win-gemini-cli
if errorlevel 1 goto fail
echo Uninstalled successfully.
if "%DO_PAUSE%"=="1" pause
exit /b 0

:: Refresh existing Explorer integration without enabling it for users who did not install it.
:refresh_context_menu
reg query "HKCU\Software\Classes\Directory\shell\chatcode" >nul 2>nul
if not errorlevel 1 goto context_menu_registered
reg query "HKCU\Software\Classes\Directory\Background\shell\chatcode" >nul 2>nul
if not errorlevel 1 goto context_menu_registered
exit /b 0

:context_menu_registered
"%REMOTE_PY%" -I -m win_gemini_cli --install-context-menu
exit /b %errorlevel%

:: 2. Optional Git pull when --update or --pull is requested
:step_git_pull
echo.
if not "%DO_GIT_PULL%"=="1" (
    echo [2/5] Using local project files ^(pass --update to pull from Git remote first^).
    goto step_sync
)

echo [2/5] Checking Git repository for updates...
where git >nul 2>nul
if errorlevel 1 (
    echo   git not found on PATH; skipping git pull.
    goto step_sync
)
if not exist "%PROJ_DIR%\.git" (
    echo   Not a Git checkout; skipping git pull and reinstalling local source.
    goto step_sync
)
git -C "%PROJ_DIR%" remote | findstr /r "." >nul 2>nul
if errorlevel 1 (
    echo   No Git remote configured; skipping git pull and reinstalling local source.
    goto step_sync
)
git -C "%PROJ_DIR%" pull --ff-only
if errorlevel 1 (
    echo ERROR: git pull --ff-only failed ^(commit or stash local changes first^).
    goto fail
)

:: 3. Sync local virtual environment
:step_sync
echo.
echo [3/5] Syncing local environment ^(--no-dev^)...
set "SYNC_FLAGS=--no-dev"
if "%DO_UPGRADE%"=="1" set "SYNC_FLAGS=--no-dev --upgrade"
"%UV_EXE%" sync --project "%PROJ_DIR%" %SYNC_FLAGS%
if errorlevel 1 (
    echo ERROR: uv sync failed.
    goto fail
)

:: 4. Install or refresh the global chatcode command on the user PATH (this also removes the old
::    web-ai-cli, gemini-cli and win-gemini commands)
:step_global
echo.
if not "%GLOBAL_INSTALL%"=="1" (
    echo [4/5] Skipped global install ^(--local-only^).
    goto step_verify
)

:: Release the tray interpreter before uv replaces its environment.
"%PROJ_DIR%\.venv\Scripts\python.exe" -I -m win_gemini_cli --remote-startup pause
if errorlevel 1 goto fail
echo [4/5] Installing/updating the global chatcode command...
set "TOOL_FLAGS=--force --reinstall-package win-gemini-cli"
if "%DO_UPGRADE%"=="1" set "TOOL_FLAGS=--force --upgrade"
if "%USE_EDITABLE%"=="1" set "TOOL_FLAGS=%TOOL_FLAGS% --editable"
"%UV_EXE%" tool install %TOOL_FLAGS% "%PROJ_DIR%"
if errorlevel 1 (
    if exist "%REMOTE_PY%" "%REMOTE_PY%" -I -m win_gemini_cli --remote-startup refresh
    echo ERROR: Global tool install failed.
    echo If chatcode ^(or an older web-ai-cli or gemini-cli^) is running in another terminal, press [q] there and retry.
    goto fail
)
"%UV_EXE%" tool update-shell >nul 2>nul
"%REMOTE_PY%" -I -m win_gemini_cli --remote-startup %REMOTE_ACTION%
if errorlevel 1 (
    if /I not "%REMOTE_ACTION%"=="refresh" goto fail
    set "REMOTE_WARNING=1"
    echo WARNING: ChatCode was installed, but Remote startup could not be refreshed.
    echo Run chatcode --remote-startup refresh from an administrator terminal to retry.
)
call :refresh_context_menu
if errorlevel 1 goto fail

:: Record source folder so `chatcode --update` works from anywhere later
if not exist "%DATA_DIR%" mkdir "%DATA_DIR%" >nul 2>nul
echo %PROJ_DIR%> "%DATA_DIR%\source_dir.txt"

:: 5. Verify installation
:step_verify
echo.
echo [5/5] Verifying installation...
"%UV_EXE%" run --no-dev --project "%PROJ_DIR%" chatcode --version
if errorlevel 1 (
    echo ERROR: Verification failed.
    goto fail
)

echo.
echo ============================================================
echo   Installation / Update Complete!
echo ============================================================
if "%REMOTE_WARNING%"=="1" echo WARNING: Remote startup refresh is still pending. See the administrator instructions above.
if "%GLOBAL_INSTALL%"=="1" (
    echo - Run from ANY folder/repo ^(new terminal if first install^):
    echo     chatcode
    echo - Open source control in your browser from a Git repository:
    echo     chatcode --ui
    echo - Add or remove 'Open with chatcode' in Windows Explorer right-click menu:
    echo     chatcode --install-context-menu
    echo     chatcode --uninstall-context-menu
    echo - Future one-command update from anywhere:
    echo     chatcode --update
    echo - Or double-click anytime:
    echo     "%PROJ_DIR%\install.bat"
) else (
    echo - Launch directly from folder:
    echo     "%PROJ_DIR%\chatcode.bat"
)

:: Chrome extension: Chrome does not let scripts install extensions, so guide the one-time manual step.
set "EXT_DIR=%PROJ_DIR%\chrome-extension"
if not exist "%EXT_DIR%\manifest.json" goto extension_done
echo.
echo ------------------------------------------------------------
echo   Chrome extension ^(chatcode bridge^)
echo ------------------------------------------------------------
if "%DO_GIT_PULL%"=="1" goto extension_update
if "%DO_UPGRADE%"=="1" goto extension_update
echo One-time manual step per machine/Chrome profile ^(skip if already loaded^):
echo   1. In Chrome open chrome://extensions and turn on Developer mode ^(top right^).
echo   2. Click "Load unpacked" and select this folder ^(path copied to clipboard^):
echo        %EXT_DIR%
echo   3. Keep this folder in place: Chrome loads the extension from it.
echo   4. Reload any open gemini.google.com tab.
echo Already loaded? Click its reload icon in chrome://extensions, then reload your Gemini tabs.
<nul set /p "=%EXT_DIR%" | clip
start "" explorer "%EXT_DIR%"
goto extension_done

:extension_update
echo If the extension changed, click its reload icon in chrome://extensions ^(or restart Chrome^),
echo then reload your gemini.google.com tabs.
echo   Folder: %EXT_DIR%

:extension_done
echo.
if "%DO_PAUSE%"=="1" pause
exit /b 0

:fail
echo.
echo Installation did not complete.
if "%DO_PAUSE%"=="1" pause
exit /b 1
