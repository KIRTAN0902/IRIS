@echo off
setlocal
echo ============================================================
echo   IRIS // CORTEX — 3D Spatial Brain Observatory (Port 5179)
echo ============================================================
echo.

powershell -NoProfile -Command "try { $r = Invoke-WebRequest -Uri 'http://127.0.0.1:8000/api/brain/health' -UseBasicParsing -TimeoutSec 2; if ($r.StatusCode -eq 200) { exit 0 } else { exit 1 } } catch { exit 1 }"
if errorlevel 1 (
    echo [INFO] Local IRIS backend is not currently reachable at http://127.0.0.1:8000.
    echo [HINT] Start IRIS Desktop or run in another terminal:
    echo        cd /d C:\kirtan\IRIS\backend ^&^& .\.venv\Scripts\uvicorn.exe app.main:app --host 127.0.0.1 --port 8000
    echo.
) else (
    echo [OK] Local IRIS Brain backend detected at http://127.0.0.1:8000.
    echo.
)

cd /d C:\kirtan\IRIS\brain-ui
if not exist node_modules (
    echo [SETUP] Installing brain-ui dependencies...
    call npm install
)

start "" http://127.0.0.1:5179
call npm run dev
endlocal
