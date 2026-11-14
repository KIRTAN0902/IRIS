import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import { useLocation } from "react-router-dom";
import { chatApi, voiceApi, type WakeWordStatus } from "@/api/endpoints";
import { useQueryClient } from "@tanstack/react-query";
import { useVoiceConversation } from "@/features/home/voice";

type VoiceSession = ReturnType<typeof useVoiceConversation> & {
  conversationId: number | null;
  wakeWord: WakeWordStatus | null;
  toggleWakeWordPause: () => Promise<void>;
  toggleWakeWordEnabled: () => Promise<void>;
};
const Context = createContext<VoiceSession | null>(null);

function getWakeWordEventsWsUrl(): string {
  const base = import.meta.env.VITE_API_URL?.replace(/\/+$/, "");
  if (base && base.startsWith("http")) {
    const wsBase = base.replace(/^http/, "ws");
    return wsBase.endsWith("/api") ? `${wsBase}/voice/wake-word/events` : `${wsBase}/api/voice/wake-word/events`;
  }
  if (
    typeof window !== "undefined" &&
    (window.location.protocol.startsWith("iris") ||
      window.location.protocol === "file:" ||
      !window.location.host ||
      window.location.host === "app")
  ) {
    return "ws://127.0.0.1:8000/api/voice/wake-word/events";
  }
  const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
  const apiPath = base ? (base.endsWith("/api") ? base : `${base}/api`) : "/api";
  return `${proto}//${window.location.host}${apiPath}/voice/wake-word/events`;
}

/** Keep one voice session mounted at the application shell so route changes do not stop it. */
export function VoiceSessionProvider({ children }: { children: ReactNode }) {
  const location = useLocation();
  const queryClient = useQueryClient();
  const idRef = useRef<number | null>(null);
  const [conversationId, setConversationId] = useState<number | null>(null);
  const [wakeWord, setWakeWord] = useState<WakeWordStatus | null>(null);
  const locationRef = useRef(location);
  locationRef.current = location;
  const onUtteranceHandler = async (text: string) => {
    let id = idRef.current;
    if (locationRef.current.pathname === "/") {
      const fromUrl = Number(new URLSearchParams(locationRef.current.search).get("c"));
      if (fromUrl) id = fromUrl;
    }
    try {
      if (!id) id = (await chatApi.createConversation(text.slice(0, 60))).id;
      idRef.current = id;
      setConversationId(id);
      const response = await chatApi.sendMessage(id, { content: text, voice: true, defer_memory: true });
      void chatApi.remember(response.id).catch(() => undefined);
      void queryClient.invalidateQueries({ queryKey: ["chat-conversations"] });
      void queryClient.invalidateQueries({ queryKey: ["chat-conversation", id] });
      return response.content;
    } catch {
      return null;
    }
  };
  const onUtteranceRef = useRef(onUtteranceHandler);
  onUtteranceRef.current = onUtteranceHandler;
  const voice = useVoiceConversation((text) => onUtteranceRef.current(text));

  const voiceStartRef = useRef(voice.start);
  voiceStartRef.current = voice.start;
  const voicePhaseRef = useRef(voice.phase);
  voicePhaseRef.current = voice.phase;

  // Subscribe to offline local "HEY IRIS" wake-word state & detections
  useEffect(() => {
    let active = true;
    let ws: WebSocket | null = null;
    let retryTimer: ReturnType<typeof setTimeout> | null = null;
    let lastWakeTs = "";

    const refreshStatus = async () => {
      try {
        const st = await voiceApi.wakeWordStatus();
        if (active) setWakeWord(st);
      } catch {
        // Remote/serverless backend may not run local wake-word worker
      }
    };

    const handleWakeDetected = (msg: { timestamp?: string; command_text?: string | null }) => {
      const ts = msg.timestamp || String(Date.now());
      if (ts === lastWakeTs) return;
      lastWakeTs = ts;
      void refreshStatus();
      const cmd = (msg.command_text || "").trim();
      if (cmd) {
        void onUtteranceRef.current(cmd).finally(() => {
          void voiceApi.setWakeWordState("standby", "wake_command_completed").catch(() => undefined);
        });
      } else if (voicePhaseRef.current === "off") {
        void voiceStartRef.current();
      }
    };

    const connectWs = () => {
      if (!active || typeof WebSocket === "undefined") return;
      try {
        ws = new WebSocket(getWakeWordEventsWsUrl());
        ws.onmessage = (ev) => {
          try {
            const msg = JSON.parse(String(ev.data)) as { type?: string; status?: WakeWordStatus; state?: string; command_text?: string | null; timestamp?: string };
            if (msg.type === "snapshot" && msg.status) {
              setWakeWord(msg.status);
            } else if (msg.type === "wake_detected") {
              handleWakeDetected(msg);
            } else if (msg.type === "state_changed" && msg.state) {
              void refreshStatus();
            }
          } catch {
            // Ignore malformed wake events
          }
        };
        ws.onclose = () => {
          if (active) {
            retryTimer = setTimeout(connectWs, 5000);
          }
        };
      } catch {
        // Ignore websocket setup failure in test environments
      }
    };

    void refreshStatus();
    connectWs();

    const desktopApi = (window as unknown as { irisDesktop?: { onWakeWordDetected?: (cb: (d: unknown) => void) => () => void } }).irisDesktop;
    const unsubDesktopWake = desktopApi?.onWakeWordDetected?.((data) => {
      handleWakeDetected((data || {}) as { timestamp?: string; command_text?: string | null });
    });

    return () => {
      active = false;
      if (retryTimer) clearTimeout(retryTimer);
      unsubDesktopWake?.();
      try {
        ws?.close();
      } catch {
        // Ignore close errors
      }
    };
  }, []);

  // Keep backend wake-word state aligned with frontend voice lifecycle
  useEffect(() => {
    if (!wakeWord?.enabled || wakeWord?.paused) return;
    const mapped =
      voice.phase === "off"
        ? "standby"
        : voice.phase === "starting" || voice.phase === "listening" || voice.phase === "transcribing"
        ? "listening"
        : voice.phase === "thinking"
        ? "thinking"
        : voice.phase === "speaking"
        ? "speaking"
        : "paused";
    void voiceApi.setWakeWordState(mapped, "ui_voice_phase").catch(() => undefined);
  }, [voice.phase, wakeWord?.enabled, wakeWord?.paused]);

  const toggleWakeWordPause = useCallback(async () => {
    if (!wakeWord) return;
    const updated = await voiceApi.configureWakeWord({ paused: !wakeWord.paused });
    setWakeWord(updated);
  }, [wakeWord]);

  const toggleWakeWordEnabled = useCallback(async () => {
    if (!wakeWord) return;
    const updated = await voiceApi.configureWakeWord({ enabled: !wakeWord.enabled });
    setWakeWord(updated);
  }, [wakeWord]);

  useEffect(() => {
    if (location.pathname === "/") {
      const fromUrl = Number(new URLSearchParams(location.search).get("c"));
      idRef.current = fromUrl || null;
      setConversationId(fromUrl || null);
    }
  }, [location.pathname, location.search]);

  return (
    <Context.Provider
      value={{
        ...voice,
        conversationId,
        wakeWord,
        toggleWakeWordPause,
        toggleWakeWordEnabled,
      }}
    >
      {children}
    </Context.Provider>
  );
}

export function useVoiceSession() {
  const value = useContext(Context);
  if (!value) throw new Error("useVoiceSession must be used inside VoiceSessionProvider");
  return value;
}
