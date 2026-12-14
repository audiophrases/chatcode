@echo off
setlocal EnableExtensions
title ChatCode Remote setup

:: Sets up chatcode with ChatCode Remote on this PC, or updates it. Run it again at any time to pull the latest
:: code from GitHub and reinstall. It installs Git, Google Chrome and Tailscale with winget when they are missing,
:: gets the chatcode source, signs in to Tailscale, runs install.bat --remote-startup, and checks that the hub
:: answers over Tailscale. Only devices signed in to this PC's Tailscale account can use its Remote.

set "REPO_URL=https://github.com/audiophrases/chatcode.git"
set "SELF=%~f0"
set "HERE=%~dp0"
if "%HERE:~-1%"=="\" set "HERE=%HERE:~0,-1%"
set "DEST="
set "DO_PAUSE=1"
set "COPIED=0"
set "FRESH=0"
set "RESULT=0"

:: PowerShell snippets, run with iex so that cmd never parses them.
set "PS_STATE=try { $s = & $env:TS status --json 2>$null | Out-String | ConvertFrom-Json; if ($s.BackendState) { $s.BackendState } else { 'Unknown' } } catch { 'Unknown' }"
set "PS_INFO=$s = & $env:TS status --json | Out-String | ConvertFrom-Json; $h = ([string]$s.Self.DNSName).TrimEnd([char]46); $u = [string]$s.User.([string]$s.Self.UserID).LoginName; if (-not $h) { $h = '-' }; if (-not $u) { $u = '-' }; '{0} {1} {2} {3}' -f $h, $u, ($h -match '[.]ts[.]net$'), [bool]$s.CertDomains"
set "PS_CHECK=[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; $url = 'https://' + $env:TS_HOST + ':8443/access'; $why = 'no answer'; $end = (Get-Date).AddSeconds(120); while ((Get-Date) -lt $end) { try { if ((Invoke-RestMethod $url -Headers @{ 'X-ChatCode-Remote' = '1' } -TimeoutSec 10).owner) { 'ok'; exit } } catch { $why = $_.Exception.Message }; Start-Sleep -Seconds 3 }; $why -replace '[^A-Za-z0-9 .,:()/-]', ' '"

:parse_args
if "%~1"=="" goto args_done
if /I "%~1"=="--no-pause" (
    set "DO_PAUSE=0"
) else if /I "%~1"=="--copied" (
    set "COPIED=1"
) else if /I "%~1"=="-h" (
    goto show_help
) else if /I "%~1"=="--help" (
    goto show_help
) else (
    set "DEST=%~f1"
)
shift
goto parse_args

:show_help
echo Usage: remotechatcodesetup.bat [folder] [--no-pause]
echo.
echo Sets up chatcode with ChatCode Remote on this PC, or updates it: run it again to pull the
echo latest code from GitHub and reinstall.
echo   folder       Where the chatcode source goes. Default: the checkout this file is in, or
echo                %USERPROFILE%\chatcode when it is not in one.
echo   --no-pause   Exit without waiting for a keypress at the end.
exit /b 0

:args_done
if not defined DEST if exist "%HERE%\.git\" if exist "%HERE%\install.bat" set "DEST=%HERE%"
if not defined DEST set "DEST=%USERPROFILE%\chatcode"
if "%DEST:~-1%"=="\" set "DEST=%DEST:~0,-1%"
set "PASS="
if "%DO_PAUSE%"=="0" set "PASS=--no-pause"

:: git pull may change this very file while cmd is still reading it, so run a copy from the temp folder.
:: It copies SELF, saved at the top: shift in the argument loop moves the script name along too.
if "%COPIED%"=="0" if /I "%HERE%"=="%DEST%" (
    copy /y "%SELF%" "%TEMP%\chatcode-remote-setup.bat" >nul
    call "%TEMP%\chatcode-remote-setup.bat" --copied "%DEST%" %PASS%
    exit /b
)

echo ============================================================
echo   ChatCode Remote - setup and update
echo ============================================================
echo Folder: "%DEST%"

:: ---------------------------------------------------------------------------- 1. Git
echo.
echo [1/6] Git
where git >nul 2>nul
if not errorlevel 1 goto git_ready
if not exist "%ProgramFiles%\Git\cmd\git.exe" if not exist "%LOCALAPPDATA%\Programs\Git\cmd\git.exe" call :winget Git.Git Git
set "PATH=%ProgramFiles%\Git\cmd;%LOCALAPPDATA%\Programs\Git\cmd;%PATH%"
where git >nul 2>nul
if not errorlevel 1 goto git_ready
echo ERROR: Git is not installed. Install it from https://git-scm.com/download/win, then run this again.
goto fail
:git_ready
for /f "delims=" %%V in ('git --version') do echo   %%V

:: ---------------------------------------------------------------------------- 2. Chrome
echo.
echo [2/6] Google Chrome
call :find_chrome
if not defined CHROME call :winget Google.Chrome "Google Chrome"
if not defined CHROME call :find_chrome
if defined CHROME goto chrome_ready
echo ERROR: Google Chrome is not installed. Install it from https://www.google.com/chrome/, then run this again.
goto fail
:chrome_ready
echo   %CHROME%
set "PROGID="
for /f "tokens=3" %%A in ('reg query "HKCU\Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice" /v ProgId 2^>nul') do set "PROGID=%%A"
set "NOT_DEFAULT="
if /I not "%PROGID%"=="ChromeHTML" set "NOT_DEFAULT=1"
if defined NOT_DEFAULT echo   Chrome is not the default browser: see the last step at the end.
if not defined NOT_DEFAULT echo   Chrome is the default browser.

:: ---------------------------------------------------------------------------- 3. chatcode source
echo.
echo [3/6] chatcode source
if exist "%DEST%\.git\" goto pull_code
if not exist "%DEST%\" goto clone_code
dir /b /a "%DEST%" 2>nul | findstr "^" >nul
if errorlevel 1 goto clone_code
echo ERROR: "%DEST%" already holds other files. Name another folder, for example:
echo   remotechatcodesetup.bat "%USERPROFILE%\chatcode-remote"
goto fail

:clone_code
echo   Downloading %REPO_URL%
git clone "%REPO_URL%" "%DEST%"
if errorlevel 1 goto clone_failed
set "FRESH=1"
goto code_ready
:clone_failed
echo ERROR: git clone failed. Check the internet connection, then run this again.
goto fail

:pull_code
echo   Updating from GitHub
git -C "%DEST%" pull --ff-only
if not errorlevel 1 goto code_ready
echo ERROR: git pull failed. Commit or stash the local changes in "%DEST%", then run this again.
goto fail

:code_ready
if exist "%DEST%\install.bat" goto tailscale
echo ERROR: "%DEST%" is not a chatcode checkout.
goto fail

:: ---------------------------------------------------------------------------- 4. Tailscale
:tailscale
echo.
echo [4/6] Tailscale
set "TS=%ProgramFiles%\Tailscale\tailscale.exe"
if not exist "%TS%" call :winget Tailscale.Tailscale Tailscale
if exist "%TS%" goto tailscale_installed
echo ERROR: Tailscale is not installed. Install it from https://tailscale.com/download/windows, then run this again.
goto fail
:tailscale_installed
call :ts_state
if /I "%TS_STATE%"=="Running" goto tailscale_signed_in
echo   Sign in with the same Tailscale account as your phone. If no browser window opens,
echo   open the link below ^(Ctrl+click^).
"%TS%" up
call :ts_state
if /I "%TS_STATE%"=="Running" goto tailscale_signed_in
echo   Tailscale is not connected yet ^(%TS_STATE%^). Sign in from the Tailscale icon in the
echo   taskbar's notification area, then press a key here.
start "" "%ProgramFiles%\Tailscale\tailscale-ipn.exe"
pause >nul
call :ts_state
if /I "%TS_STATE%"=="Running" goto tailscale_signed_in
echo ERROR: Tailscale is still not connected. Sign in, then run this again.
goto fail
:tailscale_signed_in
call :ts_info
echo   Signed in as %TS_USER% on %TS_HOST%
if /I "%TS_DNS%"=="True" goto tailscale_dns
echo ERROR: MagicDNS is off. Turn it on at https://login.tailscale.com/admin/dns, then run this again.
goto fail
:tailscale_dns
if /I "%TS_HTTPS%"=="True" goto install
echo ERROR: HTTPS certificates are off. Turn on HTTPS Certificates at https://login.tailscale.com/admin/dns,
echo then run this again.
goto fail

:: ---------------------------------------------------------------------------- 5. install
:install
echo.
echo [5/6] chatcode and ChatCode Remote
:: A fresh checkout gets install.bat's steps for loading the Chrome extension; an update, its reload reminder.
set "INSTALL_FLAGS=--remote-startup --no-pause"
if "%FRESH%"=="0" set "INSTALL_FLAGS=--pull --remote-startup --no-pause"
call "%DEST%\install.bat" %INSTALL_FLAGS%
if errorlevel 1 goto fail

:: ---------------------------------------------------------------------------- 6. check
echo.
echo [6/6] Checking ChatCode Remote over Tailscale ^(up to two minutes on a new PC^)
set "REMOTE_URL=https://%TS_HOST%:8443"
set "CHECK=no answer"
for /f "delims=" %%R in ('powershell -NoLogo -NoProfile -Command "iex $env:PS_CHECK"') do set "CHECK=%%R"
if "%CHECK%"=="ok" goto hub_ok
set "RESULT=1"
echo   WARNING: the hub did not answer at %REMOTE_URL%: %CHECK%
echo   Click the ChatCode Remote icon in the taskbar's notification area: it says what it waits for.
echo   To see Tailscale Serve's own message, run:
echo     "%TS%" serve --https=8443 http://127.0.0.1:17357
goto summary
:hub_ok
echo   The hub answers at %REMOTE_URL%

:: ---------------------------------------------------------------------------- summary
:summary
if "%FRESH%"=="1" start "" "%CHROME%" chrome://extensions/
echo.
echo ============================================================
echo   ChatCode Remote on %COMPUTERNAME%: %REMOTE_URL%
echo ============================================================
echo On your phone, signed in to Tailscale as %TS_USER%:
echo   - Open %REMOTE_URL% in Chrome and choose Install.
echo     Each PC has its own address, so each one gets its own app.
echo On this PC:
echo   - In each Chrome profile you use, load the chatcode bridge extension once:
echo     chrome://extensions ^> Developer mode ^> Load unpacked ^> "%DEST%\chrome-extension"
echo   - Keep the PC awake and signed in to Windows. ChatCode Remote starts at every sign-in.
if not defined NOT_DEFAULT goto summary_update
echo   - Make Chrome the default browser: a session started from the phone opens there.
start "" ms-settings:defaultapps
:summary_update
echo To update later, run this file again, or run: chatcode --update
echo.
if "%DO_PAUSE%"=="1" pause
exit /b %RESULT%

:fail
echo.
echo Setup did not complete. Fix the problem above, then run this again.
if "%DO_PAUSE%"=="1" pause
exit /b 1

:: ---------------------------------------------------------------------------- helpers
:winget
where winget >nul 2>nul
if not errorlevel 1 goto winget_install
echo   winget is not available on this PC, so %~2 cannot be installed automatically.
exit /b 1
:winget_install
echo   Installing %~2 with winget. Approve the Windows prompt if one appears.
winget install --id %~1 -e --source winget --accept-package-agreements --accept-source-agreements
exit /b 0

:find_chrome
set "CHROME="
if exist "%ProgramFiles%\Google\Chrome\Application\chrome.exe" set "CHROME=%ProgramFiles%\Google\Chrome\Application\chrome.exe"
if not defined CHROME if exist "%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe" set "CHROME=%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"
if not defined CHROME if exist "%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe" set "CHROME=%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"
exit /b 0

:ts_state
set "TS_STATE=Unknown"
for /f "delims=" %%S in ('powershell -NoLogo -NoProfile -Command "iex $env:PS_STATE"') do set "TS_STATE=%%S"
exit /b 0

:ts_info
set "TS_HOST=-"
set "TS_USER=-"
set "TS_DNS=False"
set "TS_HTTPS=False"
for /f "tokens=1-4" %%A in ('powershell -NoLogo -NoProfile -Command "iex $env:PS_INFO"') do (
    set "TS_HOST=%%A"
    set "TS_USER=%%B"
    set "TS_DNS=%%C"
    set "TS_HTTPS=%%D"
)
exit /b 0
