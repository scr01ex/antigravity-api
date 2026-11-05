@echo off
setlocal
cd /d "%~dp0"

REM Read HOST and PORT from .env if present
set HOST=127.0.0.1
set PORT=8000
if exist "%~dp0.env" (
    for /f "tokens=1,2 delims==" %%a in ('findstr /r "^HOST= ^PORT=" "%~dp0.env" 2^>nul') do (
        if "%%a"=="HOST" set HOST=%%b
        if "%%a"=="PORT" set PORT=%%b
    )
)
REM Trim any whitespace or quotes
set HOST=%HOST:"=%
set PORT=%PORT:"=%
set HOST=%HOST: =%
set PORT=%PORT: =%

set VENV_DIR=%~dp0.venv
set VENV_PY=%VENV_DIR%\Scripts\python.exe

if "%1"=="start" goto do_start
if "%1"=="--daemon" goto do_start
if "%1"=="-d" goto do_start
if "%1"=="stop" goto do_stop
if "%1"=="restart" goto do_restart
if "%1"=="status" goto do_status
if "%1"=="logs" goto do_logs
if "%1"=="cleanup" goto do_cleanup
if "%1"=="dev" goto do_dev
if "%1"=="run" goto do_dev
if "%1"=="foreground" goto do_dev
if "%1"=="help" goto do_help
if "%1"=="--help" goto do_help
if "%1"=="-h" goto do_help

:do_dev
call :ensure_venv
echo [INFO] Starting Antigravity API in foreground mode on http://%HOST%:%PORT% (Ctrl+C to stop)...
echo [TIP]  To run in the background and close this terminal, use: run.bat start
"%VENV_PY%" -m uvicorn app.main:app --host %HOST% --port %PORT% --reload
exit /b %ERRORLEVEL%

:ensure_venv
if not exist "%VENV_PY%" (
    echo [INFO] Virtual environment not found. Initializing .venv...
    where python >nul 2>&1
    if %ERRORLEVEL% neq 0 (
        echo [ERROR] Python not found in PATH. Please install Python 3.10+ from python.org
        exit /b 1
    )
    python -m venv "%VENV_DIR%"
    "%VENV_PY%" -m pip install --upgrade pip
    "%VENV_PY%" -m pip install -r "%~dp0requirements.txt"
    echo [OK] Dependencies installed in .venv.
)
exit /b 0

:do_start
call :ensure_venv
powershell -NoProfile -ExecutionPolicy Bypass -Command "& { $conn = Get-NetTCPConnection -LocalPort %PORT% -ErrorAction SilentlyContinue; if ($conn) { $p = ($conn.OwningProcess | Select-Object -Unique -First 1); Write-Host \"[WARN] Antigravity API is already running on port %PORT% (PID $p).\"; exit 0 } exit 1 }"
if %ERRORLEVEL% equ 0 exit /b 0

echo [INFO] Starting Antigravity API bridge in background...
set PY_EXE=%VENV_PY%
set PYW_EXE=%VENV_DIR%\Scripts\pythonw.exe
if exist "%PYW_EXE%" set PY_EXE=%PYW_EXE%

powershell -NoProfile -ExecutionPolicy Bypass -Command "& { $dir = '%~dp0'.TrimEnd('\'); $res = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = '%PY_EXE% -m uvicorn app.main:app --host %HOST% --port %PORT%'; CurrentDirectory = $dir }; if ($res.ReturnValue -eq 0) { Set-Content -Path (Join-Path $dir '.api.pid') -Value $res.ProcessId } }"

powershell -NoProfile -ExecutionPolicy Bypass -Command "& { Start-Sleep -Seconds 2; $conn = Get-NetTCPConnection -LocalPort %PORT% -ErrorAction SilentlyContinue; if ($conn) { $p = ($conn.OwningProcess | Select-Object -Unique -First 1); Write-Host \"[OK] Antigravity API started in background (PID $p).\"; Write-Host '     URL:     http://%HOST%:%PORT%'; Write-Host '     Swagger: http://%HOST%:%PORT%/docs'; Write-Host '     Logs:    api.log'; Write-Host '     You can safely close this terminal window now.'; exit 0 } else { Write-Host '[ERROR] Antigravity API failed to start. Check api.log for details.'; Remove-Item -Path '%~dp0.api.pid' -ErrorAction SilentlyContinue; exit 1 } }"
exit /b %ERRORLEVEL%

:do_stop
powershell -NoProfile -ExecutionPolicy Bypass -Command "& { $pidFile = '%~dp0.api.pid'; if (Test-Path $pidFile) { $procId = (Get-Content $pidFile -ErrorAction SilentlyContinue | Select-Object -First 1); if ($procId) { Write-Host \"[INFO] Stopping background Antigravity API (PID $procId)...\"; Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue }; Remove-Item $pidFile -Force -ErrorAction SilentlyContinue }; $conns = Get-NetTCPConnection -LocalPort %PORT% -ErrorAction SilentlyContinue; if ($conns) { $conns.OwningProcess | Select-Object -Unique | ForEach-Object { Write-Host \"[INFO] Terminating listening process on port %PORT% (PID $_)...\"; Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue } } }"
echo [OK] Antigravity API stopped and port %PORT% freed.
exit /b 0

:do_restart
call "%~f0" stop
powershell -NoProfile -Command "Start-Sleep -Seconds 1" >nul 2>&1
call "%~f0" start
exit /b 0

:do_status
echo ================================================================================
echo                      ANTIGRAVITY API STATUS CHECK                              
echo ================================================================================
powershell -NoProfile -ExecutionPolicy Bypass -Command "& { $pidFile = '%~dp0.api.pid'; $conn = Get-NetTCPConnection -LocalPort %PORT% -ErrorAction SilentlyContinue; if (Test-Path $pidFile) { $procId = (Get-Content $pidFile -ErrorAction SilentlyContinue | Select-Object -First 1); if ($procId -and (Get-Process -Id $procId -ErrorAction SilentlyContinue)) { Write-Host \"[PROCESS] Status:   RUNNING (PID $procId)\" } elseif ($conn) { $p = ($conn.OwningProcess | Select-Object -Unique -First 1); Write-Host \"[PROCESS] Status:   RUNNING on port %PORT% (PID $p)\" } else { Write-Host '[PROCESS] Status:   STOPPED' } } elseif ($conn) { $p = ($conn.OwningProcess | Select-Object -Unique -First 1); Write-Host \"[PROCESS] Status:   RUNNING on port %PORT% (PID $p)\" } else { Write-Host '[PROCESS] Status:   STOPPED' }; if ($conn) { Write-Host '     URL:     http://%HOST%:%PORT%'; Write-Host '     Swagger: http://%HOST%:%PORT%/docs'; try { $h = Invoke-RestMethod -Uri 'http://%HOST%:%PORT%/health' -TimeoutSec 2; Write-Host ('[HEALTH]  ' + ($h | ConvertTo-Json -Compress)) } catch { Write-Host '[HEALTH]  [WARN] /health not responding' }; try { $r = Invoke-RestMethod -Uri 'http://%HOST%:%PORT%/v1/rotator/status' -TimeoutSec 2; Write-Host ('[ROTATOR] ' + ($r | ConvertTo-Json -Compress)) } catch {} } }"
echo ================================================================================
exit /b 0

:do_logs
if not exist "%~dp0api.log" (
    echo [INFO] No log file found yet: api.log
    exit /b 0
)
echo [INFO] Streaming logs from api.log (Ctrl+C to stop)...
powershell -NoProfile -Command "Get-Content -Path '%~dp0api.log' -Wait -Tail 30"
exit /b 0

:do_cleanup
echo [INFO] Triggering Garbage Collection to clean API temporary sessions...
call :ensure_venv
powershell -NoProfile -ExecutionPolicy Bypass -Command "& { try { $h = Invoke-RestMethod -Uri 'http://%HOST%:%PORT%/health' -TimeoutSec 2 -ErrorAction Stop; $res = Invoke-RestMethod -Method Post -Uri 'http://%HOST%:%PORT%/v1/cleanup' -ContentType 'application/json' -Body '{\"only_api\": true}'; Write-Host ('[OK] Deleted ' + $res.deleted_count + ' temporary API sessions.'); $res.deleted_conversations | ForEach-Object { Write-Host ('  - ' + $_.id + ': ' + $_.title) } } catch { Write-Host '[INFO] API server is offline. Performing direct cleanup via Python...'; & '%VENV_PYTHON%' -c \"import asyncio, json; from app.bridge import bridge; res = asyncio.run(bridge.cleanup_conversations(only_api=True)); print(f'[OK] Deleted {res[\"\"deleted_count\"\"]} temporary API sessions.'); [print(f'  - {c[\"\"id\"\"]}: {c[\"\"title\"\"]}') for c in res[\"\"deleted_conversations\"\"]]\" } }"
exit /b %ERRORLEVEL%

:do_help
echo ================================================================================
echo                    Antigravity API Windows Launcher                            
echo ================================================================================
echo Usage: run.bat {start^|stop^|restart^|status^|logs^|dev^|cleanup}
echo.
echo Commands:
echo   start    - Start API as a background daemon (PowerShell Win32_Process, saves PID)
echo   stop     - Stop background API process and free port %PORT%
echo   restart  - Restart the background API daemon
echo   status   - Check process state, health, and rotator connectivity
echo   logs     - Follow live server logs in real time
echo   dev      - Run in foreground mode with auto-reload (for development)
echo   cleanup  - Clean all temporary [API] conversations from history
echo ================================================================================
exit /b 0
