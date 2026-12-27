const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('irisDesktop', {
  isDesktop: true,
  platform: process.platform,
  minimize: () => ipcRenderer.send('window-minimize'),
  maximize: () => ipcRenderer.send('window-maximize'),
  close: () => ipcRenderer.send('window-close'),
  openExternal: (url) => ipcRenderer.invoke('open-external', String(url)),
  openBrainObservatory: (focus) =>
    ipcRenderer.invoke('iris:open-brain-observatory', focus != null ? String(focus) : ''),
  focusWindow: () => ipcRenderer.invoke('iris:focus-window'),
  openAgyDrawer: () => ipcRenderer.invoke('iris:open-agy-drawer'),
  selectProjectDirectory: () => ipcRenderer.invoke('coding-select-directory'),
  triggerKillSwitch: (source) => ipcRenderer.invoke('computer-trigger-kill-switch', source),
  resetKillSwitch: () => ipcRenderer.invoke('computer-reset-kill-switch'),
  getDesktopStatus: () => ipcRenderer.invoke('desktop-get-status'),
  getAuthToken: () => ipcRenderer.invoke('iris-get-auth-token'),
  setAutoStart: (enabled) => ipcRenderer.invoke('desktop-set-autostart', Boolean(enabled)),
  showHandsfreeOverlay: () => ipcRenderer.send('iris:handsfree-overlay-show'),
  setHandsfreeOverlayState: (state) => ipcRenderer.send('iris:handsfree-overlay-state', String(state || 'listening')),
  hideHandsfreeOverlay: () => ipcRenderer.send('iris:handsfree-overlay-hide'),
  onWakeWordToggled: (callback) => {
    const handler = (_event, data) => callback(data);
    ipcRenderer.on('wake-word-toggled', handler);
    return () => ipcRenderer.removeListener('wake-word-toggled', handler);
  },
  onWakeWordDetected: (callback) => {
    const handler = (_event, data) => callback(data);
    ipcRenderer.on('wake-word-detected', handler);
    return () => ipcRenderer.removeListener('wake-word-detected', handler);
  },
  onKillSwitchEngaged: (callback) => {
    const handler = (_event, data) => callback(data);
    ipcRenderer.on('computer-kill-switch-engaged', handler);
    return () => ipcRenderer.removeListener('computer-kill-switch-engaged', handler);
  },
  onOpenAgyDrawer: (callback) => {
    const handler = () => callback();
    ipcRenderer.on('open-agy-drawer', handler);
    return () => ipcRenderer.removeListener('open-agy-drawer', handler);
  },
  onVoiceToggle: (callback) => {
    const handler = () => callback();
    ipcRenderer.on('iris:voice-toggle', handler);
    return () => ipcRenderer.removeListener('iris:voice-toggle', handler);
  },
  onMorningBriefing: (callback) => {
    const handler = () => callback();
    ipcRenderer.on('iris:voice-morning-briefing', handler);
    return () => ipcRenderer.removeListener('iris:voice-morning-briefing', handler);
  },
});
