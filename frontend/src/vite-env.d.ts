/// <reference types="vite/client" />

interface IrisDesktopBridge {
  isDesktop: boolean;
  platform: string;
  minimize: () => void;
  maximize: () => void;
  close: () => void;
  openExternal: (url: string) => void;
  selectProjectDirectory?: () => Promise<string | null>;
  onOpenAgyDrawer?: (callback: () => void) => () => void;
  onVoiceToggle?: (callback: () => void) => () => void;
  onMorningBriefing?: (callback: () => void) => () => void;
  showHandsfreeOverlay?: () => void;
  setHandsfreeOverlayState?: (state: "listening" | "speaking" | "executing" | "approval") => void;
  hideHandsfreeOverlay?: () => void;
}

interface Window {
  irisDesktop?: IrisDesktopBridge;
}
