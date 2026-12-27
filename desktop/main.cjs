const { app, BrowserWindow, Menu, globalShortcut, ipcMain, shell, Notification, protocol, net, dialog, screen } = require('electron');
const path = require('path');
const os = require('os');
const http = require('http');
const { spawn, execFileSync } = require('child_process');
const fs = require('fs');
const url = require('url');
const {
  isTrustedAppUrl,
  normalizeExternalUrl,
  resolveFrontendAssetPath,
  isWithinDirectory,
} = require('./security.cjs');

// 1. Register custom standard scheme for native offline app execution
protocol.registerSchemesAsPrivileged([
  {
    scheme: 'iris',
    privileges: {
      standard: true,
      secure: true,
      supportFetchAPI: true,
      corsEnabled: true,
      stream: true,
    },
  },
]);

const REPO_ROOT = 'C:\\kirtan\\IRIS';
const logFile = path.join(REPO_ROOT, 'desktop', 'iris-desktop.log');
function log(msg) {
  try {
    fs.appendFileSync(logFile, `[${new Date().toISOString()}] ${msg}\n`);
  } catch (e) {}
}

log('=== main.cjs loaded (Native Desktop Mode) ===');
app.name = 'IRIS';
try {
  app.setPath('userData', path.join(app.getPath('appData'), 'IRIS-Desktop'));
} catch (e) {
  log('Failed to set userData path: ' + e);
}

let mainWindow = null;
let overlayWindow = null;
let overlayState = 'listening';
let tray = null;
let isQuitting = false;
let distWatcher = null;
let backendProc = null;
let backendLogFd = null;
let rendererRecoveryCount = 0;
let rendererRecoveryResetTimer = null;
const BACKEND_PID_FILE = path.join(REPO_ROOT, 'desktop', 'backend.pid');

const BACKEND_URL = 'http://127.0.0.1:8000/health';
const APP_URL = 'iris://app/index.html';

const ICON_PATH = path.join(__dirname, 'assets', 'icon.ico');
const PNG_ICON_PATH = path.join(__dirname, 'assets', 'icon.png');
const LOADING_HTML = path.join(__dirname, 'loading.html');
const HORIZON_OVERLAY_HTML = path.join(__dirname, 'horizon-overlay.html');
const VALID_OVERLAY_STATES = new Set(['listening', 'speaking', 'executing', 'approval']);

// Locate local distribution directory (prioritize live workspace build)
const candidateDistDirs = [
  path.join(REPO_ROOT, 'frontend', 'dist'),
  path.join(__dirname, '..', '..', '..', 'frontend', 'dist'),
  path.join(__dirname, '..', 'frontend', 'dist'),
  path.join(__dirname, 'dist-frontend'),
  path.join(__dirname, 'dist'),
];
const DIST_DIR = candidateDistDirs.find((d) => fs.existsSync(path.join(d, 'index.html'))) || path.join(REPO_ROOT, 'frontend', 'dist');
log('Using frontend distribution from: ' + DIST_DIR);

// Live Auto-Reload: Automatically reloads the desktop app the instant a frontend build completes
if (fs.existsSync(DIST_DIR)) {
  let reloadTimer = null;
  try {
    distWatcher = fs.watch(DIST_DIR, { recursive: true }, (eventType, filename) => {
      if (filename && (filename.endsWith('.html') || filename.endsWith('.js') || filename.endsWith('.css'))) {
        clearTimeout(reloadTimer);
        reloadTimer = setTimeout(() => {
          if (mainWindow && !mainWindow.isDestroyed()) {
            log('Detected frontend build update; auto-reloading desktop window...');
            mainWindow.reload();
          }
        }, 600);
      }
    });
    log('Watching ' + DIST_DIR + ' for live auto-updates.');
  } catch (err) {
    log('Failed to watch DIST_DIR: ' + err);
  }
}

// Ensure single instance
const gotTheLock = app.requestSingleInstanceLock();
log('requestSingleInstanceLock: ' + gotTheLock);
if (!gotTheLock) {
  log('Another instance is running. Exiting...');
  app.quit();
  process.exit(0);
}

app.on('second-instance', () => {
  if (mainWindow && !mainWindow.isDestroyed()) {
    if (mainWindow.isMinimized()) mainWindow.restore();
    if (!mainWindow.isVisible()) mainWindow.show();
    mainWindow.focus();
  } else {
    createWindow();
  }
  ensureServices().catch(() => {});
});

function checkUrl(targetUrl, timeoutMs = 4000) {
  return new Promise((resolve) => {
    try {
      const parsed = new URL(targetUrl);
      const req = http.request(
        {
          host: parsed.hostname,
          port: parsed.port,
          path: parsed.pathname,
          method: 'GET',
          timeout: timeoutMs,
        },
        (res) => {
          res.resume();
          resolve(res.statusCode >= 200 && res.statusCode < 400);
        }
      );
      req.on('error', () => resolve(false));
      req.on('timeout', () => {
        req.destroy();
        resolve(false);
      });
      req.end();
    } catch {
      resolve(false);
    }
  });
}

let backendStopSwept = false;

function stopBackend() {
  const proc = backendProc;
  backendProc = null;
  let targetPid = proc?.pid || null;
  if (!targetPid && fs.existsSync(BACKEND_PID_FILE)) {
    try {
      const parsed = Number(fs.readFileSync(BACKEND_PID_FILE, 'utf8').trim());
      if (Number.isInteger(parsed) && parsed > 0) targetPid = parsed;
    } catch {}
  }

  if (targetPid) {
    try {
      if (process.platform === 'win32') {
        execFileSync('taskkill', ['/F', '/T', '/PID', String(targetPid)], {
          stdio: 'ignore',
          windowsHide: true,
        });
        log(`Terminated managed backend process tree PID=${targetPid}`);
      } else if (proc) {
        proc.kill('SIGTERM');
      } else {
        process.kill(targetPid, 'SIGTERM');
      }
    } catch (err) {
      log(`Backend stop note (PID=${targetPid}): ${err?.message || err}`);
    }
  }

  // Final Windows sweep: guarantee zero orphaned IRIS uvicorn/daemon or SpeechRecognitionEngine listeners survive
  if (process.platform === 'win32' && !backendStopSwept) {
    backendStopSwept = true;
    try {
      const sweepScript = [
        "$me = $PID;",
        "Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {",
        "  $_.ProcessId -ne $me -and (",
        "    ($_.Name -match '^pythonw?\\.exe$' -and $_.CommandLine -match 'IRIS' -and $_.CommandLine -match 'uvicorn|run_daemon') -or",
        "    ($_.Name -match '^powershell\\.exe$' -and $_.CommandLine -match 'SpeechRecognitionEngine')",
        "  )",
        "} | ForEach-Object { & taskkill /F /T /PID $_.ProcessId 2>$null | Out-Null }",
      ].join(' ');
      execFileSync(
        'powershell.exe',
        ['-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-Command', sweepScript],
        { stdio: 'ignore', windowsHide: true, timeout: 5000 },
      );
      log('Completed Windows orphan process sweep (backend + wake-word).');
    } catch (err) {
      log(`Windows orphan sweep note: ${err?.message || err}`);
    }
  }

  try {
    if (fs.existsSync(BACKEND_PID_FILE)) fs.unlinkSync(BACKEND_PID_FILE);
  } catch {}

  if (backendLogFd !== null) {
    try { fs.closeSync(backendLogFd); } catch {}
    backendLogFd = null;
  }
}

async function ensureServices() {
  if (isQuitting) return;
  // Ensure local IRIS intelligence backend is running as a single foreground-owned child process
  const backendUp = await checkUrl(BACKEND_URL);
  if (backendUp) {
    return;
  }
  if (backendProc && !backendProc.killed && backendProc.exitCode === null) {
    return;
  }

  log('Backend offline; spawning foreground-owned IRIS backend process.');
  const backendDir = path.join(REPO_ROOT, 'backend');
  const pythonExe = path.join(backendDir, '.venv', 'Scripts', 'python.exe');
  if (fs.existsSync(pythonExe)) {
    try {
      if (backendLogFd !== null) {
        try { fs.closeSync(backendLogFd); } catch {}
      }
      backendLogFd = fs.openSync(path.join(backendDir, 'uvicorn.log'), 'a');
      const child = spawn(
        pythonExe,
        ['-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', '8000', '--log-level', 'info'],
        {
          cwd: backendDir,
          detached: false,
          stdio: ['ignore', backendLogFd, backendLogFd],
          windowsHide: true,
          env: {
            ...process.env,
            IRIS_EPHEMERAL_MODE: '1',
            WAKE_WORD_ENABLED: 'false',
          },
        },
      );
      backendProc = child;
      backendStopSwept = false;
      if (child.pid) {
        try { fs.writeFileSync(BACKEND_PID_FILE, String(child.pid), 'utf8'); } catch {}
      }
      child.once('error', (err) => {
        log(`Managed backend start failed: ${err.message}`);
        if (backendProc === child) backendProc = null;
      });
      child.once('exit', (code, signal) => {
        log(`Managed backend exited (code=${code}, signal=${signal})`);
        if (backendProc === child) backendProc = null;
      });
      log(`Spawned foreground-owned backend PID=${child.pid}`);
    } catch (err) {
      log(`Managed backend start failed: ${err.message}`);
    }
  } else {
    log('Backend Python executable is unavailable: ' + pythonExe);
  }
}

function createWindow() {
  mainWindow = new BrowserWindow({
    width: 1320,
    height: 860,
    minWidth: 900,
    minHeight: 620,
    title: 'IRIS',
    icon: ICON_PATH,
    backgroundColor: '#f8fafb',
    autoHideMenuBar: true,
    show: false,
    webPreferences: {
      preload: path.join(__dirname, 'preload.cjs'),
      nodeIntegration: false,
      contextIsolation: true,
      spellcheck: true,
      backgroundThrottling: false,
    },
  });

  Menu.setApplicationMenu(null);

  mainWindow.once('ready-to-show', () => {
    mainWindow.show();
    mainWindow.focus();
  });

  mainWindow.webContents.on('render-process-gone', (_event, details) => {
    log(`Renderer process exited: reason=${details.reason} exitCode=${details.exitCode}`);
    if (isQuitting || rendererRecoveryCount >= 3) {
      log('Renderer recovery limit reached; leaving the window stopped for user action.');
      return;
    }
    rendererRecoveryCount += 1;
    clearTimeout(rendererRecoveryResetTimer);
    rendererRecoveryResetTimer = setTimeout(() => { rendererRecoveryCount = 0; }, 60000);
    setTimeout(() => {
      if (mainWindow && !mainWindow.isDestroyed() && !isQuitting) {
        log(`Reloading renderer after crash (attempt ${rendererRecoveryCount}/3).`);
        mainWindow.loadURL(APP_URL).catch((err) => log(`Renderer recovery load failed: ${err.name}`));
      }
    }, 800);
  });

  // Safety fallback: ensure window is displayed within 500ms
  setTimeout(() => {
    if (mainWindow && !mainWindow.isDestroyed() && !mainWindow.isVisible()) {
      mainWindow.show();
      mainWindow.focus();
    }
  }, 500);

  // True quit on close: no minimize-to-tray persistence
  mainWindow.on('closed', () => {
    destroyHandsfreeOverlay();
    mainWindow = null;
  });

  mainWindow.webContents.setWindowOpenHandler(({ url: openUrl }) => {
    if (isTrustedAppUrl(openUrl)) {
      return { action: 'allow' };
    }
    const safeUrl = normalizeExternalUrl(openUrl);
    if (safeUrl) shell.openExternal(safeUrl).catch((err) => log(`External link open failed: ${err.name}`));
    return { action: 'deny' };
  });

  mainWindow.webContents.on('will-navigate', (event, navigationUrl) => {
    if (!isTrustedAppUrl(navigationUrl)) {
      event.preventDefault();
      log('Blocked renderer navigation outside the IRIS app origin.');
    }
  });

  loadApp();
}

function loadApp() {
  mainWindow.loadURL(APP_URL);
  ensureServices().catch(() => {});
}

function getSecureSentinelDir() {
  const localAppData = process.env.LOCALAPPDATA;
  const baseDir = (localAppData && process.platform === 'win32')
    ? path.join(localAppData, 'IRIS')
    : path.join(os.homedir(), '.iris');
  if (!fs.existsSync(baseDir)) {
    try {
      fs.mkdirSync(baseDir, { recursive: true, mode: 0o700 });
    } catch (e) {}
  }
  return baseDir;
}

function writeSecureSentinel(source = 'electron_global') {
  try {
    const sentinelDir = getSecureSentinelDir();
    const signalFile = path.join(sentinelDir, 'iris_emergency_stop.signal');
    const tmpFile = path.join(sentinelDir, `emergency_${Date.now()}_${process.pid}.tmp`);

    // Guard against symlink attacks: do not follow, remove link directly if present
    if (fs.existsSync(signalFile)) {
      try {
        const stats = fs.lstatSync(signalFile);
        if (stats.isSymbolicLink()) {
          log('Warning: Sentinel signal file is a symlink; unlinking untrusted link before write.');
          fs.unlinkSync(signalFile);
        }
      } catch (e) {}
    }

    const payload = JSON.stringify({
      signal: 'EMERGENCY_STOP',
      source: String(source).slice(0, 100),
      timestamp: Date.now() / 1000,
      nonce: Math.random().toString(36).slice(2),
      pid: process.pid,
    });

    fs.writeFileSync(tmpFile, payload, 'utf-8');
    fs.renameSync(tmpFile, signalFile);
    log(`Out-of-band secure sentinel signal written atomically to: ${signalFile}`);
    return true;
  } catch (err) {
    log(`Warning: Failed to write emergency signal file: ${err.message}`);
    return false;
  }
}

function getLocalDeviceKey() {
  try {
    const keyFile = path.join(getSecureSentinelDir(), 'device.key');
    if (fs.existsSync(keyFile)) {
      return fs.readFileSync(keyFile, 'utf-8').trim();
    }
  } catch (e) {}
  return process.env.IRIS_COMPANION_SECRET || '';
}

function postLocalBackendJson(apiPath, bodyObj = {}) {
  try {
    const postData = JSON.stringify(bodyObj);
    const headers = {
      'Content-Type': 'application/json',
      'Content-Length': Buffer.byteLength(postData),
    };
    const devKey = getLocalDeviceKey();
    if (devKey) headers['X-Computer-Auth-Token'] = devKey;

    const req = http.request(
      {
        hostname: '127.0.0.1',
        port: 8000,
        path: apiPath,
        method: 'POST',
        headers,
        timeout: 3000,
      },
      (res) => {
        res.resume();
        log(`POST ${apiPath} -> status ${res.statusCode}`);
      }
    );
    req.on('error', (err) => log(`POST ${apiPath} error: ${err.message}`));
    req.write(postData);
    req.end();
  } catch (err) {
    log(`postLocalBackendJson(${apiPath}) failed: ${err}`);
  }
}

let wakeWordPausedByUser = false;
let wakeStreamReq = null;
let wakeStreamRetryTimer = null;

function scheduleWakeWordStreamRetry(delayMs) {
  if (isQuitting) return;
  if (wakeStreamRetryTimer) {
    clearTimeout(wakeStreamRetryTimer);
    wakeStreamRetryTimer = null;
  }
  wakeStreamRetryTimer = setTimeout(() => {
    wakeStreamRetryTimer = null;
    startWakeWordEventStream();
  }, delayMs);
}

function startWakeWordEventStream() {
  if (isQuitting) return;
  if (wakeStreamRetryTimer) {
    clearTimeout(wakeStreamRetryTimer);
    wakeStreamRetryTimer = null;
  }
  try {
    if (wakeStreamReq) {
      try { wakeStreamReq.destroy(); } catch {}
      wakeStreamReq = null;
    }
    const req = http.get(
      {
        hostname: '127.0.0.1',
        port: 8000,
        path: '/api/voice/wake-word/stream',
        headers: { Accept: 'text/event-stream' },
      },
      (res) => {
        if (res.statusCode !== 200) {
          res.resume();
          scheduleWakeWordStreamRetry(4000);
          return;
        }
        let buf = '';
        res.setEncoding('utf8');
        res.on('data', (chunk) => {
          buf += chunk;
          const lines = buf.split('\n');
          buf = lines.pop() || '';
          for (const rawLine of lines) {
            const line = rawLine.trim();
            if (!line.startsWith('data:')) continue;
            try {
              const evt = JSON.parse(line.slice(5).trim());
              if (evt && evt.type === 'wake_detected') {
                log(`Wake-word detected by companion stream (command="${evt.command_text || ''}")`);
                showWindow();
                if (mainWindow && !mainWindow.isDestroyed()) {
                  mainWindow.webContents.send('wake-word-detected', evt);
                }
              }
            } catch {}
          }
        });
        res.on('end', () => {
          scheduleWakeWordStreamRetry(3000);
        });
      }
    );
    req.on('error', () => {
      scheduleWakeWordStreamRetry(4000);
    });
    wakeStreamReq = req;
  } catch {
    scheduleWakeWordStreamRetry(4000);
  }
}

function resetEmergencyKillSwitch() {
  log('[EMERGENCY KILL SWITCH] Resetting kill switch...');
  // 1. Remove sentinel file safely
  try {
    const sentinelDir = getSecureSentinelDir();
    const signalFile = path.join(sentinelDir, 'iris_emergency_stop.signal');
    if (fs.existsSync(signalFile)) {
      fs.unlinkSync(signalFile);
      log(`Removed sentinel signal file: ${signalFile}`);
    }
  } catch (err) {
    log(`Warning: Failed to remove emergency signal file: ${err.message}`);
  }

  // 2. HTTP dispatch to backend with local device key token
  postLocalBackendJson('/api/computer/kill-switch/reset', {});
}

function triggerEmergencyKillSwitch(source = 'electron_global') {
  log(`[EMERGENCY KILL SWITCH] Triggered from: ${source}`);

  // 1. Direct local out-of-band sentinel signal (guaranteed <1ms, independent of HTTP/network)
  writeSecureSentinel(source);

  // 2. HTTP secondary dispatch to local backend (authenticated with local device key when present)
  try {
    const postData = JSON.stringify({ source });
    const headers = {
      'Content-Type': 'application/json',
      'Content-Length': Buffer.byteLength(postData),
    };
    const devKey = getLocalDeviceKey();
    if (devKey) headers['X-Computer-Auth-Token'] = devKey;

    const req = http.request(
      {
        hostname: '127.0.0.1',
        port: 8000,
        path: '/api/computer/kill-switch',
        method: 'POST',
        headers,
        timeout: 2000,
      },
      (res) => {
        res.resume();
        log(`Kill switch HTTP response: status ${res.statusCode}`);
      }
    );
    req.on('error', (err) => {
      log(`Kill switch HTTP request error: ${err.message}`);
    });
    req.write(postData);
    req.end();
  } catch (err) {
    log(`Kill switch invocation error: ${err}`);
  }

  if (Notification.isSupported()) {
    try {
      new Notification({
        title: '🚨 IRIS Computer Control STOPPED',
        body: 'Emergency Kill-Switch triggered. All active desktop operations aborted.',
        icon: PNG_ICON_PATH,
      }).show();
    } catch {}
  }

  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send('computer-kill-switch-engaged', { source });
  }
}

function createTray() {
  try {
    tray = new Tray(ICON_PATH);
  } catch (err) {
    try {
      tray = new Tray(PNG_ICON_PATH);
    } catch {
      return;
    }
  }

  const contextMenu = Menu.buildFromTemplate([
    {
      label: 'Open IRIS',
      type: 'normal',
      click: () => showWindow(),
    },
    {
      label: 'Hide to Tray',
      type: 'normal',
      click: () => {
        if (mainWindow) mainWindow.hide();
      },
    },
    {
      label: 'Morning Briefing (Voice)',
      type: 'normal',
      click: () => {
        showWindow();
        if (mainWindow && !mainWindow.isDestroyed()) {
          mainWindow.webContents.send('iris:voice-morning-briefing');
        }
        log('Tray: triggered Morning Briefing (Voice)');
      },
    },
    { type: 'separator' },
    {
      label: '🚨 EMERGENCY KILL-SWITCH (Ctrl+Alt+K)',
      type: 'normal',
      click: () => triggerEmergencyKillSwitch('tray_menu'),
    },
    {
      label: 'Pause / Resume "Hey IRIS" Wake-Word',
      type: 'checkbox',
      checked: !wakeWordPausedByUser,
      click: (menuItem) => {
        wakeWordPausedByUser = !menuItem.checked;
        postLocalBackendJson('/api/voice/wake-word/configure', { paused: wakeWordPausedByUser });
        if (mainWindow && !mainWindow.isDestroyed()) {
          mainWindow.webContents.send('wake-word-toggled', { paused: wakeWordPausedByUser });
        }
      },
    },
    {
      label: 'Start IRIS at Windows Login',
      type: 'checkbox',
      checked: Boolean(app.getLoginItemSettings().openAtLogin),
      click: (menuItem) => {
        const enable = Boolean(menuItem.checked);
        app.setLoginItemSettings({
          openAtLogin: enable,
          path: process.execPath,
          args: [REPO_ROOT],
        });
        log(`Updated Windows auto-start login item: ${enable}`);
      },
    },
    { type: 'separator' },
    {
      label: 'Open Antigravity Terminal (Alt+G)',
      type: 'normal',
      click: () => {
        showWindow();
        if (mainWindow) mainWindow.webContents.send('open-agy-drawer');
      },
    },
    { type: 'separator' },
    {
      label: 'Reload App (Ctrl+R)',
      click: () => {
        if (mainWindow) mainWindow.reload();
      },
    },
    {
      label: 'Toggle Developer Tools',
      click: () => {
        if (mainWindow) mainWindow.webContents.toggleDevTools();
      },
    },
    { type: 'separator' },
    {
      label: 'Check Backend Status',
      click: async () => {
        const ok = await checkUrl(BACKEND_URL);
        if (Notification.isSupported()) {
          try {
            new Notification({
              title: 'IRIS Backend Status',
              body: ok ? 'Local IRIS AI Engine is OPERATIONAL.' : 'Local IRIS AI Engine is starting...',
              icon: PNG_ICON_PATH,
            }).show();
          } catch {}
        }
      },
    },
    { type: 'separator' },
    {
      label: 'Quit IRIS',
      click: () => {
        isQuitting = true;
        app.quit();
      },
    },
  ]);

  tray.setToolTip('IRIS - Intelligent Responsive Information System');
  tray.setContextMenu(contextMenu);

  tray.on('click', () => {
    toggleWindow();
  });

  tray.on('double-click', () => {
    showWindow();
  });
}

function showWindow() {
  if (!mainWindow) {
    createWindow();
    return;
  }
  if (mainWindow.isMinimized()) mainWindow.restore();
  if (!mainWindow.isVisible()) mainWindow.show();
  mainWindow.focus();
}

function toggleWindow() {
  if (!mainWindow) {
    createWindow();
    return;
  }
  if (mainWindow.isVisible() && mainWindow.isFocused()) {
    mainWindow.hide();
  } else {
    showWindow();
  }
}

function isTrustedIpcSender(event) {
  return Boolean(
    mainWindow &&
    !mainWindow.isDestroyed() &&
    event.sender === mainWindow.webContents &&
    isTrustedAppUrl(event.senderFrame?.url || '')
  );
}

function applyOverlayState(state) {
  const safeState = VALID_OVERLAY_STATES.has(state) ? state : 'listening';
  overlayState = safeState;
  if (overlayWindow && !overlayWindow.isDestroyed() && overlayWindow.webContents && !overlayWindow.webContents.isDestroyed()) {
    overlayWindow.webContents
      .executeJavaScript(`window.__setHorizonState && window.__setHorizonState(${JSON.stringify(safeState)});`, true)
      .catch(() => {});
  }
}

function showHandsfreeOverlay() {
  if (isQuitting) return;
  if (overlayWindow && !overlayWindow.isDestroyed()) {
    applyOverlayState(overlayState);
    if (!overlayWindow.isVisible()) overlayWindow.showInactive();
    return;
  }
  const { bounds } = screen.getPrimaryDisplay();
  overlayWindow = new BrowserWindow({
    x: bounds.x,
    y: bounds.y,
    width: bounds.width,
    height: 32,
    frame: false,
    transparent: true,
    focusable: false,
    skipTaskbar: true,
    hasShadow: false,
    resizable: false,
    movable: false,
    show: false,
    webPreferences: {
      nodeIntegration: false,
      contextIsolation: true,
      sandbox: true,
    },
  });
  overlayWindow.setAlwaysOnTop(true, 'screen-saver');
  overlayWindow.setIgnoreMouseEvents(true);
  overlayWindow.setContentProtection(true);
  overlayWindow.on('closed', () => {
    overlayWindow = null;
  });
  overlayWindow.webContents.once('did-finish-load', () => {
    applyOverlayState(overlayState);
    if (overlayWindow && !overlayWindow.isDestroyed()) {
      overlayWindow.showInactive();
    }
  });
  overlayWindow.loadFile(HORIZON_OVERLAY_HTML).catch((err) => {
    log(`Failed to load horizon overlay: ${err?.message || err}`);
    destroyHandsfreeOverlay();
  });
}

function destroyHandsfreeOverlay() {
  if (overlayWindow) {
    try {
      if (!overlayWindow.isDestroyed()) {
        overlayWindow.destroy();
      }
    } catch {}
    overlayWindow = null;
  }
  overlayState = 'listening';
}

ipcMain.on('iris:handsfree-overlay-show', (event) => {
  if (isTrustedIpcSender(event)) showHandsfreeOverlay();
});

ipcMain.on('iris:handsfree-overlay-state', (event, state) => {
  if (isTrustedIpcSender(event)) {
    const nextState = typeof state === 'string' && VALID_OVERLAY_STATES.has(state) ? state : 'listening';
    if (!overlayWindow || overlayWindow.isDestroyed()) {
      overlayState = nextState;
      return;
    }
    applyOverlayState(nextState);
  }
});

ipcMain.on('iris:handsfree-overlay-hide', (event) => {
  if (isTrustedIpcSender(event)) destroyHandsfreeOverlay();
});

ipcMain.on('window-minimize', (event) => {
  if (isTrustedIpcSender(event)) mainWindow.minimize();
});

ipcMain.on('window-maximize', (event) => {
  if (isTrustedIpcSender(event)) {
    if (mainWindow.isMaximized()) mainWindow.unmaximize();
    else mainWindow.maximize();
  }
});

ipcMain.on('window-close', (event) => {
  if (isTrustedIpcSender(event)) mainWindow.close();
});

ipcMain.handle('coding-select-directory', async (event) => {
  if (!isTrustedIpcSender(event)) return null;
  if (!mainWindow || mainWindow.isDestroyed()) return null;
  const result = await dialog.showOpenDialog(mainWindow, { properties: ['openDirectory', 'createDirectory'] });
  return result.canceled ? null : result.filePaths[0] || null;
});

ipcMain.handle('open-external', async (event, rawUrl) => {
  if (!isTrustedIpcSender(event)) return false;
  const safeUrl = normalizeExternalUrl(rawUrl);
  if (!safeUrl) return false;
  try {
    await shell.openExternal(safeUrl);
    return true;
  } catch (err) {
    log(`External link open failed: ${err.name}`);
    return false;
  }
});

const BRAIN_OBSERVATORY_ORIGIN = 'http://127.0.0.1:5179';

ipcMain.handle('iris:open-brain-observatory', async (event, rawFocus) => {
  if (!isTrustedIpcSender(event)) return false;
  try {
    const targetUrl = new URL(BRAIN_OBSERVATORY_ORIGIN);
    const cleanFocus = typeof rawFocus === 'string' ? rawFocus.trim().slice(0, 120) : '';
    if (cleanFocus) {
      targetUrl.searchParams.set('focus', cleanFocus);
    }
    if (targetUrl.origin !== BRAIN_OBSERVATORY_ORIGIN) return false;
    await shell.openExternal(targetUrl.toString());
    return true;
  } catch (err) {
    log(`Brain observatory open failed: ${err.name}`);
    return false;
  }
});

ipcMain.handle('iris:focus-window', async (event) => {
  if (!isTrustedIpcSender(event)) return false;
  showWindow();
  return true;
});

ipcMain.handle('iris:open-agy-drawer', async (event) => {
  if (!isTrustedIpcSender(event)) return false;
  showWindow();
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send('open-agy-drawer');
  }
  return true;
});

ipcMain.handle('computer-trigger-kill-switch', async (event, source) => {
  if (!isTrustedIpcSender(event)) return false;
  triggerEmergencyKillSwitch(source || 'renderer_ui');
  return true;
});

ipcMain.handle('computer-reset-kill-switch', async (event) => {
  if (!isTrustedIpcSender(event)) return false;
  resetEmergencyKillSwitch();
  return true;
});

function readLocalRuntimeAuthToken() {
  if (process.env.IRIS_API_TOKEN && process.env.IRIS_API_TOKEN.trim()) {
    return process.env.IRIS_API_TOKEN.trim();
  }
  const tokenCandidates = [
    path.join(REPO_ROOT, 'backend', '.iris_local_token'),
    path.join(os.homedir(), '.iris', 'local_token'),
  ];
  for (const tokenPath of tokenCandidates) {
    try {
      if (fs.existsSync(tokenPath)) {
        const val = fs.readFileSync(tokenPath, 'utf-8').trim();
        if (val) return val;
      }
    } catch (_err) {
      // ignore unreadable candidate
    }
  }
  const envFile = path.join(REPO_ROOT, 'backend', '.env');
  try {
    if (fs.existsSync(envFile)) {
      const lines = fs.readFileSync(envFile, 'utf-8').split(/\r?\n/);
      for (const line of lines) {
        const trimmed = line.trim();
        if (!trimmed || trimmed.startsWith('#')) continue;
        if (trimmed.startsWith('IRIS_API_TOKEN=')) {
          const val = trimmed.slice('IRIS_API_TOKEN='.length).trim().replace(/^['"]|['"]$/g, '');
          if (val) return val;
        }
      }
    }
  } catch (_err) {
    // ignore
  }
  return '';
}

ipcMain.handle('iris-get-auth-token', async (event) => {
  if (!isTrustedIpcSender(event)) return '';
  return readLocalRuntimeAuthToken();
});

ipcMain.handle('desktop-get-status', async (event) => {
  if (!isTrustedIpcSender(event)) return null;
  const backendUp = await checkUrl(BACKEND_URL);
  return {
    backendUp,
    autoStart: Boolean(app.getLoginItemSettings().openAtLogin),
    wakeWordPaused: wakeWordPausedByUser,
    platform: process.platform,
  };
});

ipcMain.handle('desktop-set-autostart', async (event, enabled) => {
  if (!isTrustedIpcSender(event)) return false;
  const enable = Boolean(enabled);
  app.setLoginItemSettings({
    openAtLogin: enable,
    path: process.execPath,
    args: [REPO_ROOT],
  });
  return Boolean(app.getLoginItemSettings().openAtLogin);
});

app.whenReady().then(() => {
  // Register custom protocol handler for native iris://app execution
  protocol.handle('iris', async (request) => {
    const reqUrl = new URL(request.url);
    if (!isTrustedAppUrl(request.url)) {
      return new Response('Not found', { status: 404 });
    }

    // 1. Transparently proxy /api/ calls directly to local backend daemon
    if (reqUrl.pathname.startsWith('/api/')) {
      const targetUrl = 'http://127.0.0.1:8000' + reqUrl.pathname + reqUrl.search;
      try {
        const proxyHeaders = new Headers(request.headers);
        proxyHeaders.delete('host');
        const fetchOpts = {
          method: request.method,
          headers: proxyHeaders,
        };
        if (request.method !== 'GET' && request.method !== 'HEAD') {
          fetchOpts.body = request.body;
          fetchOpts.duplex = 'half';
        }
        return await net.fetch(targetUrl, fetchOpts);
      } catch (err) {
        log(`API proxy error path=${reqUrl.pathname} error=${err.name}`);
        return new Response(JSON.stringify({ error: {
          code: 'BACKEND_UNAVAILABLE',
          message: 'The IRIS backend is unavailable.',
          category: 'network',
          retryable: true,
        } }), {
          status: 502,
          headers: { 'Content-Type': 'application/json' },
        });
      }
    }

    // 2. Resolve static assets from local build
    let filePath = resolveFrontendAssetPath(DIST_DIR, reqUrl.pathname);
    try {
      if (!filePath || !fs.existsSync(filePath) || fs.statSync(filePath).isDirectory()) {
        filePath = path.join(DIST_DIR, 'index.html');
      } else {
        const realDist = fs.realpathSync(DIST_DIR);
        const realFile = fs.realpathSync(filePath);
        if (!isWithinDirectory(realDist, realFile)) filePath = path.join(DIST_DIR, 'index.html');
      }
    } catch {
      filePath = path.join(DIST_DIR, 'index.html');
    }
    return net.fetch(url.pathToFileURL(filePath).toString());
  });

  createWindow();

  globalShortcut.register('Alt+I', () => {
    toggleWindow();
  });

  globalShortcut.register('CommandOrControl+Alt+I', () => {
    toggleWindow();
  });

  globalShortcut.register('Alt+G', () => {
    showWindow();
    if (mainWindow) mainWindow.webContents.send('open-agy-drawer');
    log('Alt+G: requested Antigravity drawer');
  });

  // Global JARVIS Live Voice toggle (Alt+V)
  try {
    const voiceToggleRegistered = globalShortcut.register('Alt+V', () => {
      if (overlayWindow && !overlayWindow.isDestroyed() && overlayWindow.isVisible()) {
        applyOverlayState('listening');
      } else {
        showWindow();
      }
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.webContents.send('iris:voice-toggle');
      }
      log('Alt+V: toggled live voice');
    });
    if (!voiceToggleRegistered) {
      log('Warning: Alt+V global shortcut could not be registered (already in use).');
    }
  } catch (err) {
    log(`Warning: Alt+V global shortcut registration failed: ${err?.message || err}`);
  }

  // Emergency Kill-Switch global shortcuts (model-independent hard stop)
  globalShortcut.register('CommandOrControl+Alt+K', () => {
    triggerEmergencyKillSwitch('global_shortcut_ctrl_alt_k');
  });

  globalShortcut.register('Pause', () => {
    triggerEmergencyKillSwitch('global_shortcut_pause');
  });

  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow();
    else showWindow();
  });
});

app.on('before-quit', () => {
  isQuitting = true;
  destroyHandsfreeOverlay();
  if (distWatcher) distWatcher.close();
  clearTimeout(rendererRecoveryResetTimer);
  if (tray) {
    try { tray.destroy(); } catch {}
    tray = null;
  }
  stopBackend();
});

app.on('will-quit', () => {
  globalShortcut.unregisterAll();
  stopBackend();
});

app.on('window-all-closed', () => {
  isQuitting = true;
  destroyHandsfreeOverlay();
  if (distWatcher) {
    try { distWatcher.close(); } catch {}
    distWatcher = null;
  }
  if (tray) {
    try { tray.destroy(); } catch {}
    tray = null;
  }
  stopBackend();
  app.exit(0);
});
