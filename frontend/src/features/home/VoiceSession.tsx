import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import { useLocation } from "react-router-dom";
import {
  getWsAuthProtocols,
  isAuthRequired,
  isDesktopShell,
  subscribeAuthState,
} from "@/api/client";
import { chatApi, voiceApi, type WakeWordStatus } from "@/api/endpoints";
import { useWakeWordStatus } from "@/hooks/queries";
import { useQueryClient } from "@tanstack/react-query";
import {
  getSavedVoiceName,
  hideHandsfreeOverlay,
  setHandsfreeOverlayState,
  showHandsfreeOverlay,
  useVoiceConversation,
} from "@/features/home/voice";

type VoiceSession = ReturnType<typeof useVoiceConversation> & {
  conversationId: number | null;
  wakeWord: WakeWordStatus | null;
  toggleWakeWordPause: () => Promise<void>;
  toggleWakeWordEnabled: () => Promise<void>;
};
const Context = createContext<VoiceSession | null>(null);

const HANDSFREE_ACTIVATE_RE =
  /\b(?:activate|enable|turn\s+on|start|enter|switch\s+to)\s+(?:the\s+)?hands[\s-]?free(?:\s+mode)?\b/i;
const HANDSFREE_RECORDING_TYPES = [
  "audio/webm;codecs=opus",
  "audio/webm",
  "audio/mp4",
  "audio/ogg;codecs=opus",
];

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

function getHandsfreeStreamUrl(taskId: string): string {
  const base = import.meta.env.VITE_API_URL?.replace(/\/+$/, "");
  if (base && base.startsWith("http")) {
    return base.endsWith("/api")
      ? `${base}/voice/handsfree/${taskId}/stream`
      : `${base}/api/voice/handsfree/${taskId}/stream`;
  }
  return `/api/voice/handsfree/${taskId}/stream`;
}

/** Play a single explicit spoken confirmation (activate/deactivate/Class C-D safety only). */
async function speakSingleConfirmation(text: string): Promise<void> {
  const msg = (text || "").trim();
  if (!msg) return;
  try {
    const resp = await voiceApi.speakStream(msg, getSavedVoiceName());
    const rate = Number(resp.headers.get("X-Sample-Rate")) || 24000;
    const ctx = new AudioContext();
    await ctx.resume().catch(() => {});
    const reader = resp.body?.getReader();
    if (!reader) {
      await ctx.close().catch(() => {});
      return;
    }
    let head = ctx.currentTime + 0.05;
    let carry: Uint8Array | null = null;
    try {
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        let bytes = value;
        if (carry) {
          bytes = new Uint8Array(carry.length + value.length);
          bytes.set(carry);
          bytes.set(value, carry.length);
        }
        const even = bytes.length - (bytes.length % 2);
        carry = even < bytes.length ? bytes.slice(even) : null;
        if (!even) continue;
        const pcm = new Int16Array(bytes.slice(0, even).buffer);
        const buf = ctx.createBuffer(1, pcm.length, rate);
        const ch = buf.getChannelData(0);
        for (let i = 0; i < pcm.length; i++) ch[i] = pcm[i] / 32768;
        const src = ctx.createBufferSource();
        src.buffer = buf;
        src.connect(ctx.destination);
        head = Math.max(head, ctx.currentTime + 0.02);
        src.start(head);
        head += buf.duration;
      }
      const waitMs = Math.max(0, (head - ctx.currentTime) * 1000) + 120;
      await new Promise((r) => window.setTimeout(r, waitMs));
    } finally {
      await ctx.close().catch(() => {});
    }
    return;
  } catch {
    // Fallback to whole-clip backend neural TTS if streaming fails
  }
  try {
    const blob = await voiceApi.speak(msg, getSavedVoiceName());
    const url = URL.createObjectURL(blob);
    await new Promise<void>((resolve) => {
      const a = new Audio(url);
      a.onended = a.onerror = () => {
        URL.revokeObjectURL(url);
        resolve();
      };
      a.play().catch(() => {
        URL.revokeObjectURL(url);
        resolve();
      });
    });
  } catch {
    // Do not fall back to robotic speechSynthesis
  }
}

/** Capture one utterance from an already-open mic stream using ~650ms VAD silence segmentation. */
function captureHandsfreeUtterance(
  stream: MediaStream,
  analyser: AnalyserNode,
  isActive: () => boolean,
  isMuted: () => boolean,
  onSpeakingChange?: (speaking: boolean) => void,
): Promise<Blob | null> {
  return new Promise<Blob | null>((resolve) => {
    const mimeType = HANDSFREE_RECORDING_TYPES.find((t) => MediaRecorder.isTypeSupported?.(t));
    const rec = new MediaRecorder(stream, mimeType ? { mimeType } : undefined);
    const chunks: Blob[] = [];
    const samples = new Float32Array(analyser.fftSize);
    const started = performance.now();
    let floor = 0.012;
    let voiceLevel = 0;
    let loudFrames = 0;
    let spoke = false;
    let notifiedSpeaking = false;
    let lastVoice = started;
    let settled = false;

    const finish = (blob: Blob | null) => {
      if (settled) return;
      settled = true;
      window.clearInterval(timer);
      if (notifiedSpeaking) {
        notifiedSpeaking = false;
        onSpeakingChange?.(false);
      }
      resolve(blob);
    };

    const stopRec = () => {
      if (rec.state !== "inactive") rec.stop();
    };

    rec.ondataavailable = (e) => {
      if (e.data.size) chunks.push(e.data);
    };
    rec.onstop = () => {
      finish(spoke && chunks.length ? new Blob(chunks, { type: rec.mimeType || mimeType || "audio/webm" }) : null);
    };

    const timer = window.setInterval(() => {
      if (!isActive()) {
        spoke = false;
        stopRec();
        return;
      }
      if (isMuted()) return;
      analyser.getFloatTimeDomainData(samples);
      let sum = 0;
      for (let i = 0; i < samples.length; i++) sum += samples[i] * samples[i];
      const rms = Math.sqrt(sum / samples.length);
      const now = performance.now();
      if (now - started < 200) {
        floor = Math.min(Math.max(floor, rms), 0.05);
        return;
      }
      const speechThreshold = Math.max(0.018, floor * 2.5);
      const silenceThreshold = spoke ? Math.max(floor * 1.5, voiceLevel * 0.28) : speechThreshold;
      if (rms > (spoke ? silenceThreshold : speechThreshold)) {
        lastVoice = now;
        voiceLevel = voiceLevel ? voiceLevel * 0.9 + rms * 0.1 : rms;
        if (++loudFrames >= 2) {
          spoke = true;
          if (!notifiedSpeaking) {
            notifiedSpeaking = true;
            onSpeakingChange?.(true);
          }
        }
      } else {
        if (!spoke) loudFrames = 0;
        floor = floor * 0.97 + rms * 0.03;
      }
      // ~650ms end-of-speech silence cutoff
      if (spoke && now - lastVoice > 650) stopRec();
      else if (!spoke && now - started > 10_000) stopRec();
      else if (now - started > 25_000) stopRec();
    }, 50);

    rec.start(150);
  });
}

/** Keep one voice session mounted at the application shell so route changes do not stop it. */
export function VoiceSessionProvider({ children }: { children: ReactNode }) {
  const location = useLocation();
  const queryClient = useQueryClient();
  const idRef = useRef<number | null>(null);
  const [conversationId, setConversationId] = useState<number | null>(null);
  const [wakeWord, setWakeWord] = useState<WakeWordStatus | null>(null);
  const [wakeAuthReady, setWakeAuthReady] = useState(() => !isAuthRequired() || isDesktopShell());

  useEffect(() => {
    const sync = () => setWakeAuthReady(!isAuthRequired() || isDesktopShell());
    sync();
    return subscribeAuthState(sync);
  }, []);

  const wakeWordQuery = useWakeWordStatus(wakeAuthReady);
  const wakeWordEnabled = Boolean(wakeWordQuery.data?.enabled);

  useEffect(() => {
    if (wakeWordQuery.data) {
      setWakeWord(wakeWordQuery.data);
    }
  }, [wakeWordQuery.data]);
  const locationRef = useRef(location);
  locationRef.current = location;

  // --- Strictly Headless Handsfree Runtime State (ZERO UI elements) ----------
  const handsfreeActiveRef = useRef(false);
  const handsfreeMutedRef = useRef(false);
  const handsfreeLoopRunningRef = useRef(false);
  const handsfreeSessionIdRef = useRef(`hf_${Date.now().toString(36)}`);
  const handsfreeEsRef = useRef<EventSource | null>(null);
  const handsfreeBusyTaskRef = useRef<string | null>(null);
  const handsfreeAwaitingApprovalRef = useRef(false);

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

  const watchHandsfreeTask = useCallback((taskId: string) => {
    if (handsfreeEsRef.current) {
      handsfreeEsRef.current.close();
      handsfreeEsRef.current = null;
    }
    handsfreeBusyTaskRef.current = taskId;
    handsfreeAwaitingApprovalRef.current = false;
    setHandsfreeOverlayState("executing");
    const es = new EventSource(getHandsfreeStreamUrl(taskId));
    handsfreeEsRef.current = es;
    es.onmessage = (ev) => {
      try {
        const data = JSON.parse(ev.data) as { stage?: string; speak?: string };
        if (data.stage === "waiting_approval") {
          handsfreeAwaitingApprovalRef.current = true;
          setHandsfreeOverlayState("approval");
          if (data.speak) {
            // Mandatory Class C/D safety confirmation spoken once while mic is muted
            handsfreeMutedRef.current = true;
            void speakSingleConfirmation(data.speak).finally(() => {
              handsfreeMutedRef.current = false;
            });
          }
        } else if (data.stage === "completed" || data.stage === "aborted" || data.stage === "error") {
          handsfreeBusyTaskRef.current = null;
          handsfreeAwaitingApprovalRef.current = false;
          if (handsfreeActiveRef.current) setHandsfreeOverlayState("listening");
          es.close();
          if (handsfreeEsRef.current === es) handsfreeEsRef.current = null;
        }
      } catch {
        /* ignore malformed SSE */
      }
    };
    es.onerror = () => {
      handsfreeBusyTaskRef.current = null;
      handsfreeAwaitingApprovalRef.current = false;
      if (handsfreeActiveRef.current) setHandsfreeOverlayState("listening");
      es.close();
      if (handsfreeEsRef.current === es) handsfreeEsRef.current = null;
    };
  }, []);

  const runHandsfreeLoop = useCallback(async () => {
    if (handsfreeLoopRunningRef.current) return;
    handsfreeLoopRunningRef.current = true;
    handsfreeActiveRef.current = true;
    showHandsfreeOverlay();
    setHandsfreeOverlayState("listening");

    let stream: MediaStream | null = null;
    let ctx: AudioContext | null = null;
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
      ctx = new AudioContext();
      await ctx.resume().catch(() => {});
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 1024;
      ctx.createMediaStreamSource(stream).connect(analyser);

      console.info("[IRIS Handsfree] Headless continuous VAD loop active.");

      while (handsfreeActiveRef.current) {
        // Pause capture while a non-approval task is actively executing unless awaiting Class C/D confirmation
        if (handsfreeBusyTaskRef.current && !handsfreeAwaitingApprovalRef.current) {
          await new Promise((r) => window.setTimeout(r, 250));
          continue;
        }
        const blob = await captureHandsfreeUtterance(
          stream,
          analyser,
          () => handsfreeActiveRef.current,
          () => handsfreeMutedRef.current,
          (isSpeaking) => {
            if (!handsfreeActiveRef.current) return;
            if (handsfreeAwaitingApprovalRef.current) {
              setHandsfreeOverlayState(isSpeaking ? "speaking" : "approval");
            } else if (!handsfreeBusyTaskRef.current) {
              setHandsfreeOverlayState(isSpeaking ? "speaking" : "listening");
            }
          },
        );
        if (!handsfreeActiveRef.current) break;
        if (!blob) continue;

        try {
          if (!handsfreeAwaitingApprovalRef.current) {
            setHandsfreeOverlayState("executing");
          }
          const res = await voiceApi.handsfreeCommandAudio(blob, handsfreeSessionIdRef.current);
          if (!res.handsfree) {
            handsfreeActiveRef.current = false;
            handsfreeBusyTaskRef.current = null;
            handsfreeAwaitingApprovalRef.current = false;
            hideHandsfreeOverlay();
            if (handsfreeEsRef.current) {
              handsfreeEsRef.current.close();
              handsfreeEsRef.current = null;
            }
            if (res.speak) {
              handsfreeMutedRef.current = true;
              await speakSingleConfirmation(res.speak);
              handsfreeMutedRef.current = false;
            }
            console.info("[IRIS Handsfree] Deactivated via voice.");
            break;
          }
          if (res.approval_resolved) {
            handsfreeAwaitingApprovalRef.current = false;
            setHandsfreeOverlayState("executing");
          } else if (res.task_id) {
            watchHandsfreeTask(res.task_id);
          } else if (handsfreeActiveRef.current) {
            setHandsfreeOverlayState("listening");
          }
          // Zero spoken output for normal tasks (res.speak is null)
        } catch (err) {
          console.warn("[IRIS Handsfree] Command dispatch error:", err);
          if (handsfreeActiveRef.current && !handsfreeBusyTaskRef.current) {
            setHandsfreeOverlayState("listening");
          }
        }
      }
    } catch (err) {
      console.warn("[IRIS Handsfree] Mic loop failed:", err);
      handsfreeActiveRef.current = false;
    } finally {
      handsfreeLoopRunningRef.current = false;
      handsfreeBusyTaskRef.current = null;
      handsfreeAwaitingApprovalRef.current = false;
      if (handsfreeEsRef.current) {
        handsfreeEsRef.current.close();
        handsfreeEsRef.current = null;
      }
      stream?.getTracks().forEach((t) => t.stop());
      ctx?.close().catch(() => {});
      hideHandsfreeOverlay();
      void voiceApi.setWakeWordState("standby", "handsfree_ended").catch(() => undefined);
    }
  }, [queryClient, wakeWordEnabled, watchHandsfreeTask]);

  const enterHandsfreeFromLive = useCallback(() => {
    handsfreeSessionIdRef.current = `hf_${Date.now().toString(36)}`;
    void runHandsfreeLoop();
  }, [runHandsfreeLoop]);

  const handleVoiceConversationId = useCallback(
    (cid: number) => {
      if (!cid || cid <= 0) return;
      idRef.current = cid;
      setConversationId(cid);
      void queryClient.invalidateQueries({ queryKey: ["chat-conversations"] });
      void queryClient.invalidateQueries({ queryKey: ["chat-conversation", cid] });
    },
    [queryClient],
  );

  const handleVoiceTurnComplete = useCallback(
    (cid: number | null) => {
      const targetId = cid && cid > 0 ? cid : idRef.current;
      void queryClient.invalidateQueries({ queryKey: ["chat-conversations"] });
      if (targetId && targetId > 0) {
        void queryClient.invalidateQueries({ queryKey: ["chat-conversation", targetId] });
        window.setTimeout(() => {
          void queryClient.invalidateQueries({ queryKey: ["chat-conversation", targetId] });
        }, 450);
      }
    },
    [queryClient],
  );

  const voice = useVoiceConversation((text) => onUtteranceRef.current(text), {
    onHandsfreeActivated: enterHandsfreeFromLive,
    conversationId,
    onConversationId: handleVoiceConversationId,
    onTurnComplete: handleVoiceTurnComplete,
  });

  const voiceStartRef = useRef(voice.start);
  voiceStartRef.current = voice.start;
  const voiceEndRef = useRef(voice.end);
  voiceEndRef.current = voice.end;
  const voiceTapRef = useRef(voice.tap);
  voiceTapRef.current = voice.tap;
  const voicePhaseRef = useRef(voice.phase);
  voicePhaseRef.current = voice.phase;

  const activateHandsfreeFromWake = useCallback(
    async (cmd: string) => {
      voiceEndRef.current();
      handsfreeSessionIdRef.current = `hf_${Date.now().toString(36)}`;
      try {
        const res = await voiceApi.handsfreeCommandText(cmd, handsfreeSessionIdRef.current);
        if (res.handsfree) {
          if (res.speak) {
            // Speak exact one-time activation confirmation with mic muted
            handsfreeMutedRef.current = true;
            await speakSingleConfirmation(res.speak);
            handsfreeMutedRef.current = false;
          }
          void runHandsfreeLoop();
        }
      } catch (err) {
        console.warn("[IRIS Handsfree] Wake activation failed:", err);
      }
    },
    [runHandsfreeLoop],
  );
  const activateHandsfreeFromWakeRef = useRef(activateHandsfreeFromWake);
  activateHandsfreeFromWakeRef.current = activateHandsfreeFromWake;

  // Cleanup headless Handsfree loop on unmount and on tab/window close
  useEffect(() => {
    const abortHandsfreeOnUnload = () => {
      const wasActive = handsfreeActiveRef.current || Boolean(handsfreeBusyTaskRef.current);
      handsfreeActiveRef.current = false;
      handsfreeBusyTaskRef.current = null;
      hideHandsfreeOverlay();
      if (handsfreeEsRef.current) {
        handsfreeEsRef.current.close();
        handsfreeEsRef.current = null;
      }
      if (wasActive && typeof navigator !== "undefined" && typeof navigator.sendBeacon === "function") {
        try {
          navigator.sendBeacon("/api/voice/handsfree/cancel");
        } catch {
          /* ignore unload beacon errors */
        }
      }
    };
    window.addEventListener("pagehide", abortHandsfreeOnUnload);
    window.addEventListener("beforeunload", abortHandsfreeOnUnload);
    return () => {
      window.removeEventListener("pagehide", abortHandsfreeOnUnload);
      window.removeEventListener("beforeunload", abortHandsfreeOnUnload);
      abortHandsfreeOnUnload();
    };
  }, []);

  // Subscribe to offline local "HEY IRIS" wake-word state & detections
  useEffect(() => {
    let active = true;
    let ws: WebSocket | null = null;
    let retryTimer: ReturnType<typeof setTimeout> | null = null;
    let lastWakeTs = "";

    const refreshStatus = async () => {
      await queryClient.invalidateQueries({ queryKey: ["voice", "wake-word-status"] });
    };

    const handleWakeDetected = (msg: { timestamp?: string; command_text?: string | null }) => {
      const ts = msg.timestamp || String(Date.now());
      if (ts === lastWakeTs) return;
      lastWakeTs = ts;
      void refreshStatus();
      const cmd = (msg.command_text || "").trim();

      if (handsfreeActiveRef.current) {
        if (cmd) {
          void voiceApi
            .handsfreeCommandText(cmd, handsfreeSessionIdRef.current)
            .then(async (res) => {
              if (!res.handsfree) {
                handsfreeActiveRef.current = false;
                if (res.speak) {
                  handsfreeMutedRef.current = true;
                  await speakSingleConfirmation(res.speak);
                  handsfreeMutedRef.current = false;
                }
              } else if (res.task_id) {
                watchHandsfreeTask(res.task_id);
              }
            })
            .catch(() => undefined);
        }
        return;
      }

      if (cmd && HANDSFREE_ACTIVATE_RE.test(cmd)) {
        void activateHandsfreeFromWakeRef.current(cmd);
        return;
      }

      if (cmd) {
        void voiceStartRef.current(cmd);
      } else if (voicePhaseRef.current === "off") {
        void voiceStartRef.current();
      }
    };

    const connectWs = async () => {
      if (!active || typeof WebSocket === "undefined") return;
      try {
        const authProtocols = await getWsAuthProtocols();
        if (!active) return;
        ws = authProtocols
          ? new WebSocket(getWakeWordEventsWsUrl(), authProtocols)
          : new WebSocket(getWakeWordEventsWsUrl());
        ws.onmessage = (ev) => {
          try {
            const msg = JSON.parse(String(ev.data)) as {
              type?: string;
              status?: WakeWordStatus;
              state?: string;
              command_text?: string | null;
              timestamp?: string;
            };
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
          if (!active) return;
          retryTimer = setTimeout(connectWs, 3500);
        };
        ws.onerror = () => {
          try {
            ws?.close();
          } catch {
            // Ignore close errors
          }
        };
      } catch {
        if (active) retryTimer = setTimeout(connectWs, 5000);
      }
    };

    if (wakeWordEnabled) {
      void connectWs();
    }

    const irisDesktop = (
      window as unknown as {
        irisDesktop?: {
          onWakeDetected?: (cb: (payload: { timestamp?: string; command_text?: string | null }) => void) => () => void;
        };
      }
    ).irisDesktop;
    const unsubDesktopWake = irisDesktop?.onWakeDetected?.((payload) => {
      handleWakeDetected(payload || {});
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
  }, [queryClient, wakeWordEnabled, watchHandsfreeTask]);

  // Electron desktop IPC: Alt+V global voice toggle & tray Morning Briefing trigger (safe no-op in browser)
  useEffect(() => {
    const desktop = window.irisDesktop;
    if (!desktop) return;

    const unsubToggle = desktop.onVoiceToggle?.(() => {
      if (voicePhaseRef.current === "off") {
        void voiceStartRef.current();
      } else {
        voiceEndRef.current();
      }
    });

    const unsubBriefing = desktop.onMorningBriefing?.(() => {
      void voiceStartRef.current("Give me my morning briefing.");
    });

    return () => {
      unsubToggle?.();
      unsubBriefing?.();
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
