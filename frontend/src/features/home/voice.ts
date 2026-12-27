import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, getWsAuthProtocols } from "@/api/client";
import { voiceApi, type VoiceStatus } from "@/api/endpoints";
import { launchPhoneApp } from "@/lib/appLauncher";
import { playMicReady, playQuotaNotice, playToolPulse } from "@/features/home/earcons";

/**
 * Hands-free voice conversation: listen → transcribe → ask IRIS → speak → listen.
 *
 * Speech goes through the backend's configured models (AI_STT_* / AI_TTS_*).
 * When those are off, rate-limited or failing, it falls back to the phone's
 * own speech recognition and voice so a conversation never just stops.
 */

export type VoicePhase = "off" | "starting" | "listening" | "paused" | "transcribing" | "thinking" | "speaking";

export type VoiceStatusKind = "rate_limited" | "quota_exhausted" | "tpm_warning";

export interface VoiceNotice {
  status: VoiceStatusKind;
  message: string;
  retryAfterS?: number | null;
}

export interface LiveToolEvent {
  callId: string;
  tool: string;
  status: "start" | "done";
  ok?: boolean;
  summary?: string;
}

export type HandsfreeOverlayState = "listening" | "speaking" | "executing" | "approval";

export function showHandsfreeOverlay(): void {
  try {
    window.irisDesktop?.showHandsfreeOverlay?.();
  } catch {
    /* no-op outside Electron */
  }
}

export function setHandsfreeOverlayState(state: HandsfreeOverlayState): void {
  try {
    window.irisDesktop?.setHandsfreeOverlayState?.(state);
  } catch {
    /* no-op outside Electron */
  }
}

export function hideHandsfreeOverlay(): void {
  try {
    window.irisDesktop?.hideHandsfreeOverlay?.();
  } catch {
    /* no-op outside Electron */
  }
}

export type VoiceEngineMode = "IDLE" | "LIVE" | "STREAM_TTS" | "LOCAL_KOKORO" | "BROWSER";

export const VOICE_ENGINE_LABELS: Record<VoiceEngineMode, string> = {
  IDLE: "",
  LIVE: "Live Audio",
  STREAM_TTS: "Neural TTS",
  LOCAL_KOKORO: "Offline Neural",
  BROWSER: "Browser Fallback",
};

export const VOICE_NAME_STORAGE_KEY = "iris_voice_name";

export function getSavedVoiceName(): string | undefined {
  try {
    const v = localStorage.getItem(VOICE_NAME_STORAGE_KEY)?.trim();
    return v || undefined;
  } catch {
    return undefined;
  }
}

export function setSavedVoiceName(name: string): void {
  try {
    if (name.trim()) localStorage.setItem(VOICE_NAME_STORAGE_KEY, name.trim());
    else localStorage.removeItem(VOICE_NAME_STORAGE_KEY);
  } catch {
    /* ignore storage errors */
  }
}

const LIVE_INPUT_SAMPLE_RATE = 16000;
/** AudioWorklet processor source: downsamples mic frames to 16 kHz mono Int16 PCM (~32 ms chunks). */
const PCM16_WORKLET_CODE = `
class IrisPcm16CaptureProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    this.targetRate = (options && options.processorOptions && options.processorOptions.targetRate) || 16000;
    this.chunkSamples = (options && options.processorOptions && options.processorOptions.chunkSamples) || 512;
    this.buffer = new Int16Array(this.chunkSamples);
    this.offset = 0;
  }
  process(inputs) {
    const input = inputs && inputs[0] && inputs[0][0];
    if (!input || input.length === 0) return true;
    let sumSq = 0;
    for (let i = 0; i < input.length; i++) sumSq += input[i] * input[i];
    const rms = Math.sqrt(sumSq / input.length);
    const ratio = sampleRate / this.targetRate;
    const outLen = Math.max(1, Math.round(input.length / ratio));
    for (let o = 0; o < outLen; o++) {
      const start = Math.floor(o * ratio);
      const end = Math.min(input.length, Math.max(start + 1, Math.floor((o + 1) * ratio)));
      let acc = 0;
      for (let j = start; j < end; j++) acc += input[j];
      const s = Math.max(-1, Math.min(1, acc / (end - start)));
      this.buffer[this.offset++] = s < 0 ? s * 0x8000 : s * 0x7fff;
      if (this.offset >= this.chunkSamples) {
        const out = this.buffer.slice(0, this.offset);
        this.port.postMessage({ pcm: out.buffer, rms, chunkMs: (this.offset / this.targetRate) * 1000 }, [out.buffer]);
        this.offset = 0;
      }
    }
    return true;
  }
}
registerProcessor("iris-pcm16-capture", IrisPcm16CaptureProcessor);
`;

/** The phone's fallback recognizer: Hindi also picks up English words. */
const FALLBACK_LANG = "hi-IN";
/** A pause this long ends what the user is saying. */
const SILENCE_MS = 1000;
/** Stop listening if nothing is said for this long. */
const NO_SPEECH_MS = 9000;
const MAX_UTTERANCE_MS = 30_000;
/** After a provider rate limit, use the phone's voice for this long. */
const TTS_COOLDOWN_MS = 60_000;
/** Wait long enough for cloud neural TTS or cold local Kokoro before falling back to browser speechSynthesis. */
const TTS_WAIT_MS = 15_000;
/** Talking over IRIS for this long interrupts it. */
const BARGE_IN_MS = 450;
/** Ignore the start of IRIS's reply, when its own voice is loudest in the mic. */
const BARGE_IN_GRACE_MS = 700;

const RECORDING_TYPES = ["audio/webm;codecs=opus", "audio/webm", "audio/mp4", "audio/ogg;codecs=opus"];

// The Web Speech API isn't in TypeScript's DOM types.
// eslint-disable-next-line @typescript-eslint/no-explicit-any
type Recognizer = any;
function recognizerClass(): (new () => Recognizer) | null {
  const w = window as unknown as Record<string, unknown>;
  return (w.SpeechRecognition ?? w.webkitSpeechRecognition ?? null) as (new () => Recognizer) | null;
}
const canRecord = () => typeof MediaRecorder !== "undefined" && !!navigator.mediaDevices?.getUserMedia;

function getVoiceLiveWsUrl(inputRate = LIVE_INPUT_SAMPLE_RATE, conversationId?: number | null): string {
  const params = new URLSearchParams({ input_rate: String(inputRate) });
  const savedVoice = getSavedVoiceName();
  if (savedVoice) params.set("voice", savedVoice);
  if (conversationId && conversationId > 0) params.set("conversation_id", String(conversationId));
  const qs = params.toString();

  const base = import.meta.env.VITE_API_URL?.replace(/\/+$/, "");
  if (base && base.startsWith("http")) {
    const wsBase = base.replace(/^http/, "ws");
    const root = wsBase.endsWith("/api") ? `${wsBase}/voice/live` : `${wsBase}/api/voice/live`;
    return `${root}?${qs}`;
  }
  if (
    typeof window !== "undefined" &&
    (window.location.protocol.startsWith("iris") ||
      window.location.protocol === "file:" ||
      !window.location.host ||
      window.location.host === "app")
  ) {
    return `ws://127.0.0.1:8000/api/voice/live?${qs}`;
  }
  const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
  const apiPath = base ? (base.endsWith("/api") ? base : `${base}/api`) : "/api";
  return `${proto}//${window.location.host}${apiPath}/voice/live?${qs}`;
}

function floatTo16BitPCM(float32Array: Float32Array): Int16Array {
  const pcm16 = new Int16Array(float32Array.length);
  for (let i = 0; i < float32Array.length; i++) {
    const s = Math.max(-1, Math.min(1, float32Array[i]));
    pcm16[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
  }
  return pcm16;
}

function downsampleTo16k(input: Float32Array, inputRate: number): Float32Array {
  if (inputRate === LIVE_INPUT_SAMPLE_RATE) return input;
  const ratio = inputRate / LIVE_INPUT_SAMPLE_RATE;
  const newLength = Math.max(1, Math.round(input.length / ratio));
  const result = new Float32Array(newLength);
  let offsetResult = 0;
  let offsetInput = 0;
  while (offsetResult < result.length) {
    const nextOffsetInput = Math.round((offsetResult + 1) * ratio);
    let accum = 0;
    let count = 0;
    for (let i = offsetInput; i < nextOffsetInput && i < input.length; i++) {
      accum += input[i];
      count++;
    }
    result[offsetResult] = count > 0 ? accum / count : input[offsetInput] || 0;
    offsetResult++;
    offsetInput = nextOffsetInput;
  }
  return result;
}

interface VoiceTurnTrace {
  active_path: "LIVE_WS" | "STREAM_TTS" | "LOCAL_KOKORO" | "BROWSER_SPEECH_SYNTHESIS";
  model?: string | null;
  voice_name?: string | null;
  mic_chunk_ms?: number | null;
  vad_silence_wait_ms?: number | null;
  vad_to_audio_end_ms?: number | null;
  stt_ms?: number | null;
  llm_ms?: number | null;
  ws_connect_ms?: number | null;
  context_load_ms?: number | null;
  gemini_connect_ms?: number | null;
  audio_end_to_first_audio_ms?: number | null;
  audio_end_to_first_chunk_ms?: number | null;
  speech_end_to_first_audio_rx_ms?: number | null;
  rx_to_speaker_play_ms?: number | null;
  first_chunk_to_turn_complete_ms?: number | null;
  tool_call_ms?: number | null;
  pcm_bytes_out?: number | null;
  total_perceived_latency_ms?: number | null;
  fallback_reason?: string | null;
}

function emitVoiceTrace(trace: VoiceTurnTrace): void {
  console.info("[VOICE_TRACE]", trace);
  if (typeof console.table === "function") {
    console.table([trace]);
  }
}

interface Session {
  active: boolean;
  paused: boolean;
  stt: "server" | "browser";
  ttsServer: boolean;
  /** Stream replies as they're generated (falls back to whole clips). */
  ttsStream: boolean;
  ttsBlockedUntil: number;
  live: boolean;
  ws?: WebSocket | null;
  audio: HTMLAudioElement;
  ctx: AudioContext | null;
  analyser: AnalyserNode | null;
  stream: MediaStream | null;
  processor?: AudioNode | null;
  playbackNode?: AudioWorkletNode | null;
  muteGain?: GainNode | null;
  workletUrl?: string | null;
  /** Latest microphone loudness (RMS) while recording. */
  level: number;
  /** The room's background loudness, learned while listening. */
  floor: number;
  /** What IRIS last said, to tell its own echo apart from the user. */
  lastSaid: string;
  /** The user started talking over IRIS's reply. */
  bargedIn: boolean;
  /** True when backend halted Live WS due to free-tier quota or rate limit (never fall back to converse). */
  quotaHalted?: boolean;
  /** Telemetry fields for [VOICE_TRACE] per-turn timing. */
  fallbackReason?: string | null;
  lastVadSilenceWaitMs?: number | null;
  lastSpeechEndTs?: number | null;
  lastSttMs?: number | null;
  lastLlmMs?: number | null;
  /** Finish the current recording now (the user tapped "done"). */
  finish?: () => void;
  /** Cut off the reply being spoken. */
  interrupt?: () => void;
}

export function useVoiceConversation(
  onUtterance: (text: string) => Promise<string | null>,
  options?: {
    onHandsfreeActivated?: () => void;
    conversationId?: number | null;
    onConversationId?: (id: number) => void;
    onTurnComplete?: (conversationId: number | null) => void;
  },
) {
  const [phase, setPhase] = useState<VoicePhase>("off");
  const [engineMode, setEngineMode] = useState<VoiceEngineMode>("IDLE");
  const [lastLatencyMs, setLastLatencyMs] = useState<number | null>(null);
  const [heard, setHeard] = useState("");
  const [notice, setNotice] = useState<string | null>(null);
  const [voiceNotice, setVoiceNotice] = useState<VoiceNotice | null>(null);
  /** What IRIS is saying right now (shown as a caption). */
  const [said, setSaid] = useState("");
  const [liveTools, setLiveTools] = useState<LiveToolEvent[]>([]);
  const session = useRef<Session | null>(null);
  const onUtteranceRef = useRef(onUtterance);
  onUtteranceRef.current = onUtterance;
  const onHandsfreeActivatedRef = useRef(options?.onHandsfreeActivated);
  onHandsfreeActivatedRef.current = options?.onHandsfreeActivated;
  const conversationIdRef = useRef(options?.conversationId ?? null);
  conversationIdRef.current = options?.conversationId ?? null;
  const onConversationIdRef = useRef(options?.onConversationId);
  onConversationIdRef.current = options?.onConversationId;
  const onTurnCompleteRef = useRef(options?.onTurnComplete);
  onTurnCompleteRef.current = options?.onTurnComplete;

  // Countdown timer for transient rate_limited banner
  useEffect(() => {
    if (!voiceNotice || voiceNotice.status !== "rate_limited" || !voiceNotice.retryAfterS || voiceNotice.retryAfterS <= 0) {
      return;
    }
    const timer = window.setInterval(() => {
      setVoiceNotice((prev) => {
        if (!prev || prev.status !== "rate_limited") return prev;
        const next = Math.max(0, (prev.retryAfterS ?? 0) - 1);
        return { ...prev, retryAfterS: next };
      });
    }, 1000);
    return () => window.clearInterval(timer);
  }, [voiceNotice?.status, Boolean(voiceNotice?.retryAfterS && voiceNotice.retryAfterS > 0)]);

  const end = useCallback(() => {
    const s = session.current;
    if (!s) return;
    s.active = false;
    s.audio.pause();
    s.finish?.();
    s.interrupt?.();
    if (s.ws) {
      try {
        s.ws.close();
      } catch {
        /* noop */
      }
      s.ws = null;
    }
    s.processor?.disconnect();
    s.playbackNode?.disconnect();
    s.playbackNode = null;
    s.muteGain?.disconnect();
    if (s.workletUrl) {
      URL.revokeObjectURL(s.workletUrl);
      s.workletUrl = null;
    }
    s.stream?.getTracks().forEach((t) => t.stop());
    s.ctx?.close().catch(() => {});
    session.current = null;
    setPhase("off");
    setEngineMode("IDLE");
    setHeard("");
    setSaid("");
    setLiveTools([]);
  }, []);

  useEffect(() => {
    const handleUnload = () => {
      end();
      // In a standard local browser tab (not Electron iris://), signal ephemeral backend shutdown
      if (
        typeof window !== "undefined" &&
        typeof navigator !== "undefined" &&
        typeof navigator.sendBeacon === "function" &&
        !window.location.protocol.startsWith("iris") &&
        (window.location.hostname === "127.0.0.1" || window.location.hostname === "localhost")
      ) {
        try {
          navigator.sendBeacon("http://127.0.0.1:8000/api/system/shutdown");
        } catch {
          /* ignore unload beacon errors */
        }
      }
    };
    window.addEventListener("pagehide", handleUnload);
    window.addEventListener("beforeunload", handleUnload);
    return () => {
      window.removeEventListener("pagehide", handleUnload);
      window.removeEventListener("beforeunload", handleUnload);
      end();
    };
  }, [end]);

  // --- listening ---------------------------------------------------------------

  /** Record until the user pauses; null if they said nothing. ``talking``: they already started. */
  const record = (s: Session, talking = false) =>
    new Promise<Blob | null>((resolve) => {
      const mimeType = RECORDING_TYPES.find((t) => MediaRecorder.isTypeSupported?.(t));
      const rec = new MediaRecorder(s.stream!, mimeType ? { mimeType } : undefined);
      const chunks: Blob[] = [];
      const samples = new Float32Array(s.analyser!.fftSize);
      const started = performance.now();
      let floor = talking ? s.floor : 0.01; // the room's background level, tracked continuously
      let voiceLevel = 0; // how loud the user speaks
      let loudFrames = talking ? 3 : 0;
      let spoke = talking;
      let lastVoice = started;

      rec.ondataavailable = (e) => e.data.size && chunks.push(e.data);
      rec.onstop = () => {
        clearInterval(timer);
        s.level = 0;
        s.floor = floor;
        s.finish = undefined;
        resolve(spoke && chunks.length ? new Blob(chunks, { type: rec.mimeType || mimeType || "audio/webm" }) : null);
      };
      const stop = () => rec.state !== "inactive" && rec.stop();
      s.finish = () => {
        if (performance.now() - started > 600) spoke = true;
        stop();
      };

      // Voice activity: clearly louder than the room for a few frames = speech.
      // After that, quiet relative to the user's own voice (not an absolute level,
      // which a fan or traffic can stay above) for SILENCE_MS = they're done.
      const timer = setInterval(() => {
        if (s.paused) return;
        s.analyser!.getFloatTimeDomainData(samples);
        let sum = 0;
        for (const v of samples) sum += v * v;
        const rms = Math.sqrt(sum / samples.length);
        s.level = rms;
        const now = performance.now();
        if (!talking && now - started < 250) {
          floor = Math.min(Math.max(floor, rms), 0.05); // first guess at the room
          return;
        }
        const speechThreshold = Math.max(0.015, floor * 2.5);
        const silenceThreshold = spoke ? Math.max(floor * 1.6, voiceLevel * 0.3) : speechThreshold;
        if (rms > (spoke ? silenceThreshold : speechThreshold)) {
          lastVoice = now;
          voiceLevel = voiceLevel ? voiceLevel * 0.9 + rms * 0.1 : rms;
          if (++loudFrames >= 3) spoke = true;
        } else {
          if (!spoke) loudFrames = 0;
          floor = floor * 0.97 + rms * 0.03; // follow the room when nobody is talking
        }
        if (spoke && now - lastVoice > SILENCE_MS) {
          s.lastVadSilenceWaitMs = Math.round(now - lastVoice);
          s.lastSpeechEndTs = lastVoice;
          stop();
        } else if (!spoke && now - started > NO_SPEECH_MS) stop();
        else if (now - started > MAX_UTTERANCE_MS) {
          s.lastVadSilenceWaitMs = Math.round(now - lastVoice);
          s.lastSpeechEndTs = lastVoice;
          stop();
        }
      }, 50);

      rec.start(250);
    });

  /** The phone's own recognizer (fallback). */
  const recognize = (s: Session) =>
    new Promise<string | null>((resolve) => {
      const Ctor = recognizerClass();
      if (!Ctor) return resolve(null);
      const r = new Ctor();
      r.lang = FALLBACK_LANG;
      r.interimResults = true;
      r.continuous = false;
      let text = "";
      r.onresult = (e: { results: ArrayLike<ArrayLike<{ transcript: string }>> }) => {
        text = Array.from(e.results, (res) => res[0].transcript).join(" ");
        setHeard(text);
      };
      r.onerror = () => {};
      r.onend = () => {
        s.finish = undefined;
        resolve(text.trim() || null);
      };
      s.finish = () => r.stop();
      r.start();
    });

  /** What the user said: "" = couldn't make it out, null = said nothing. */
  const listen = async (s: Session, talking = false): Promise<string | null> => {
    if (s.stt === "browser") return recognize(s);
    const clip = await record(s, talking);
    if (!clip || !s.active) return null;
    setPhase("transcribing");
    const sttStart = performance.now();
    try {
      const res = await voiceApi.transcribe(clip);
      s.lastSttMs = Math.round(performance.now() - sttStart);
      return res.text.trim();
    } catch (err) {
      s.lastSttMs = Math.round(performance.now() - sttStart);
      s.fallbackReason = `stt_error:${err instanceof Error ? err.message : String(err)}`;
      if (!recognizerClass()) throw err;
      s.stt = "browser";
      setNotice(
        err instanceof ApiError && err.status === 429
          ? "The voice model hit its limit, so I'm using your phone's speech recognition. Please say that again."
          : "The voice model isn't responding, so I'm using your phone's speech recognition. Please say that again.",
      );
      setPhase("listening");
      return recognize(s);
    }
  };

  // --- speaking ----------------------------------------------------------------

  /** Play raw 16-bit mono PCM while it streams in, scheduled gap-free on the AudioContext. */
  const playPcm = (s: Session, response: Response, rate: number, onFirstSchedule?: (rxToPlayMs: number) => void) =>
    new Promise<void>((resolve) => {
      const ctx = s.ctx!;
      const reader = response.body!.getReader();
      const sources: AudioBufferSourceNode[] = [];
      let head = ctx.currentTime + 0.018;
      let carry: Uint8Array | null = null;
      let stopped = false;
      let settled = false;
      let firstScheduled = false;
      const finish = () => {
        if (settled) return;
        settled = true;
        s.interrupt = undefined;
        resolve();
      };
      s.interrupt = () => {
        stopped = true;
        reader.cancel().catch(() => {});
        sources.forEach((src) => {
          try {
            src.stop();
          } catch {
            /* not started yet */
          }
        });
        finish();
      };

      void (async () => {
        try {
          for (;;) {
            const { value, done } = await reader.read();
            if (done || stopped) break;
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
            const buffer = ctx.createBuffer(1, pcm.length, rate);
            const channel = buffer.getChannelData(0);
            for (let i = 0; i < pcm.length; i++) channel[i] = pcm[i] / 32768;
            const src = ctx.createBufferSource();
            src.buffer = buffer;
            src.connect(ctx.destination);
            head = Math.max(head, ctx.currentTime + 0.02); // a late chunk starts now
            if (!firstScheduled) {
              firstScheduled = true;
              onFirstSchedule?.(Math.round(Math.max(0, (head - ctx.currentTime) * 1000)));
            }
            src.start(head);
            head += buffer.duration;
            sources.push(src);
          }
        } catch {
          /* network hiccup: play what arrived */
        }
        if (!stopped) window.setTimeout(finish, Math.max(0, (head - ctx.currentTime) * 1000) + 60);
      })();
    });

  /** While IRIS talks, listen for the user talking over it. */
  const watchForBargeIn = (s: Session) => {
    if (!s.analyser) return () => {};
    const samples = new Float32Array(s.analyser.fftSize);
    const started = performance.now();
    let loud = 0;
    const timer = window.setInterval(() => {
      if (performance.now() - started < BARGE_IN_GRACE_MS || !s.interrupt) return;
      s.analyser!.getFloatTimeDomainData(samples);
      let sum = 0;
      for (const v of samples) sum += v * v;
      const rms = Math.sqrt(sum / samples.length);
      loud = rms > Math.max(0.08, s.floor * 4) ? loud + 1 : 0;
      if (loud * 50 >= BARGE_IN_MS) {
        window.clearInterval(timer);
        s.bargedIn = true;
        s.interrupt?.();
      }
    }, 50);
    return () => window.clearInterval(timer);
  };

  const play = (s: Session, blob: Blob) =>
    new Promise<void>((resolve) => {
      const url = URL.createObjectURL(blob);
      const a = s.audio;
      const done = () => {
        a.onended = a.onerror = null;
        s.interrupt = undefined;
        URL.revokeObjectURL(url);
        resolve();
      };
      a.onended = a.onerror = done;
      s.interrupt = () => {
        a.pause();
        done();
      };
      a.src = url;
      a.play().catch(done);
    });

  const speakWithPhone = (s: Session, text: string) =>
    new Promise<void>((resolve) => {
      if (!("speechSynthesis" in window)) return resolve();
      const u = new SpeechSynthesisUtterance(text);
      u.lang = /[઀-૿]/.test(text) ? "gu-IN" : /[ऀ-ॿ]/.test(text) ? "hi-IN" : "en-IN";
      const voices = speechSynthesis.getVoices();
      const langMatches = voices.filter((v) => v.lang.replace("_", "-") === u.lang);
      // Prefer male voices matching the Enceladus persona over the OS default female voice
      const maleVoice =
        langMatches.find((v) => /ravi|david|mark|guy|male|james|george|steve|michael/i.test(v.name)) ||
        voices.find((v) => /ravi|david|mark|guy|male|james|george|steve|michael/i.test(v.name));
      const voice = maleVoice || langMatches[0];
      if (voice) u.voice = voice;
      const done = () => {
        s.interrupt = undefined;
        resolve();
      };
      u.onend = u.onerror = done;
      s.interrupt = () => {
        speechSynthesis.cancel();
        done();
      };
      speechSynthesis.speak(u);
    });

  const speak = async (s: Session, text: string) => {
    s.lastSaid = text;
    const rateLimited = (err: unknown) => err instanceof ApiError && err.status === 429;
    const savedVoice = getSavedVoiceName();
    const startedAt = performance.now();
    let localFallbackReason = s.fallbackReason ?? null;

    // 1. Streamed neural TTS (Gemini Flash Lite/Flash TTS -> automatic backend Kokoro-82M fallback).
    if (s.ttsServer && s.ttsStream && s.ctx && Date.now() > s.ttsBlockedUntil) {
      try {
        const response = await withTimeout(voiceApi.speakStream(text, savedVoice), TTS_WAIT_MS);
        const engineHdr = (response.headers.get("X-Voice-Engine") || "").toUpperCase();
        const modelHdr = response.headers.get("X-Voice-Model") || "unknown";
        const mode: VoiceEngineMode = engineHdr === "LOCAL_KOKORO" ? "LOCAL_KOKORO" : "STREAM_TTS";
        setEngineMode(mode);
        const firstAudioRxTs = performance.now();
        const firstAudioMs = Math.round(firstAudioRxTs - startedAt);
        const speechEndToRxMs = s.lastSpeechEndTs ? Math.round(firstAudioRxTs - s.lastSpeechEndTs) : firstAudioMs;
        setLastLatencyMs(firstAudioMs);
        let rxToPlayMs: number | null = null;
        console.info(`[IRIS Voice] speakStream engine=${mode} model=${modelHdr} first_audio_ms=${firstAudioMs}`);
        if (s.active) {
          await playPcm(s, response, Number(response.headers.get("X-Sample-Rate")) || 24000, (ms) => {
            rxToPlayMs = ms;
          });
        }
        emitVoiceTrace({
          active_path: mode === "LOCAL_KOKORO" ? "LOCAL_KOKORO" : "STREAM_TTS",
          model: modelHdr,
          vad_silence_wait_ms: s.lastVadSilenceWaitMs ?? null,
          stt_ms: s.lastSttMs ?? null,
          llm_ms: s.lastLlmMs ?? null,
          audio_end_to_first_chunk_ms: firstAudioMs,
          speech_end_to_first_audio_rx_ms: speechEndToRxMs,
          rx_to_speaker_play_ms: rxToPlayMs,
          total_perceived_latency_ms: speechEndToRxMs + (rxToPlayMs ?? 0),
          fallback_reason: localFallbackReason,
        });
        return;
      } catch (err) {
        localFallbackReason = `stream_tts_failed:${err instanceof Error ? err.message : String(err)}`;
        console.warn("[IRIS Voice] Stream TTS failed:", err);
        if (rateLimited(err)) s.ttsBlockedUntil = Date.now() + TTS_COOLDOWN_MS;
        else if (err instanceof ApiError) s.ttsStream = false; // provider can't stream: use whole clips
      }
    }
    // 2. Whole clip neural TTS.
    if (s.ttsServer && !s.ttsStream && Date.now() > s.ttsBlockedUntil) {
      try {
        const audio = await withTimeout(voiceApi.speak(text, savedVoice), TTS_WAIT_MS);
        setEngineMode("STREAM_TTS");
        const firstAudioRxTs = performance.now();
        const firstAudioMs = Math.round(firstAudioRxTs - startedAt);
        const speechEndToRxMs = s.lastSpeechEndTs ? Math.round(firstAudioRxTs - s.lastSpeechEndTs) : firstAudioMs;
        setLastLatencyMs(firstAudioMs);
        console.info(`[IRIS Voice] speak clip first_audio_ms=${firstAudioMs}`);
        if (s.active) await play(s, audio);
        emitVoiceTrace({
          active_path: "STREAM_TTS",
          vad_silence_wait_ms: s.lastVadSilenceWaitMs ?? null,
          stt_ms: s.lastSttMs ?? null,
          llm_ms: s.lastLlmMs ?? null,
          audio_end_to_first_chunk_ms: firstAudioMs,
          speech_end_to_first_audio_rx_ms: speechEndToRxMs,
          rx_to_speaker_play_ms: 0,
          total_perceived_latency_ms: speechEndToRxMs,
          fallback_reason: localFallbackReason,
        });
        return;
      } catch (err) {
        localFallbackReason = `clip_tts_failed:${err instanceof Error ? err.message : String(err)}`;
        console.warn("[IRIS Voice] Clip TTS failed:", err);
        if (rateLimited(err)) s.ttsBlockedUntil = Date.now() + TTS_COOLDOWN_MS;
        else if (err instanceof ApiError && err.code === "VOICE_UNAVAILABLE") s.ttsServer = false;
      }
    }
    // 3. Last resort: browser speechSynthesis — never silent, always surfaced in UI + logs.
    if (s.active) {
      setEngineMode("BROWSER");
      const speechEndToRxMs = s.lastSpeechEndTs ? Math.round(performance.now() - s.lastSpeechEndTs) : Math.round(performance.now() - startedAt);
      console.warn("[IRIS Voice] Falling back to browser speechSynthesis (backend TTS unavailable).");
      await speakWithPhone(s, text);
      emitVoiceTrace({
        active_path: "BROWSER_SPEECH_SYNTHESIS",
        vad_silence_wait_ms: s.lastVadSilenceWaitMs ?? null,
        stt_ms: s.lastSttMs ?? null,
        llm_ms: s.lastLlmMs ?? null,
        speech_end_to_first_audio_rx_ms: speechEndToRxMs,
        rx_to_speaker_play_ms: 0,
        total_perceived_latency_ms: speechEndToRxMs,
        fallback_reason: localFallbackReason || "backend_tts_unavailable",
      });
    }
  };

  // --- full-duplex live websocket ------------------------------------------------

  const connectLive = async (s: Session): Promise<boolean> => {
    const authProtocols = await getWsAuthProtocols();
    return new Promise<boolean>((resolve) => {
      let resolved = false;
      const wsUrl = getVoiceLiveWsUrl(LIVE_INPUT_SAMPLE_RATE, conversationIdRef.current);
      let ws: WebSocket;
      try {
        ws = authProtocols ? new WebSocket(wsUrl, authProtocols) : new WebSocket(wsUrl);
      } catch {
        return resolve(false);
      }
      ws.binaryType = "arraybuffer";
      s.ws = ws;

      const activeSources: AudioBufferSourceNode[] = [];
      let playbackNode: AudioWorkletNode | null = null;
      let workletPlaying = false;
      let pendingTurnComplete = false;
      let quotaEarconPlayed = false;
      let playHead = s.ctx ? s.ctx.currentTime + 0.018 : 0;
      let pendingBytes: Uint8Array | null = null;
      let completionTimeout: number | null = null;

      const isPlaybackActive = () => workletPlaying || activeSources.length > 0;

      const finishTurnAfterPlayback = () => {
        if (pendingHandsfreeEnter) {
          // Single confirmation finished playing: close Live WS cleanly & hand off to headless Handsfree VAD
          pendingHandsfreeEnter = false;
          end();
          onHandsfreeActivatedRef.current?.();
          return;
        }
        if (s.active) {
          // V-05: Keep UI in thinking phase if background tool/reasoning is still IN_PROGRESS
          if (interactionStatus !== "IDLE") {
            turnCompleteAwaitingIdle = true;
            setPhase("thinking");
          } else {
            turnCompleteAwaitingIdle = false;
            setPhase("listening");
            setHeard("");
            setSaid("");
            setLiveTools([]);
          }
        }
      };

      const stopPlayback = () => {
        if (completionTimeout) {
          window.clearTimeout(completionTimeout);
          completionTimeout = null;
        }
        pendingTurnComplete = false;
        workletPlaying = false;
        if (playbackNode) {
          try {
            playbackNode.port.postMessage({ type: "flush" });
          } catch {
            /* worklet already closed */
          }
        }
        activeSources.forEach((src) => {
          try {
            src.stop();
          } catch {
            /* already stopped */
          }
        });
        activeSources.length = 0;
        pendingBytes = null;
        if (s.ctx) playHead = s.ctx.currentTime + 0.02;
      };

      let lastSpeechActiveTs = 0;
      let awaitingFirstAudio = false;
      let pendingHandsfreeEnter = false;
      let interactionStatus: "IDLE" | "IN_PROGRESS" | "REQUIRES_ACTION" = "IDLE";
      let turnCompleteAwaitingIdle = false;
      let droppingStaleAudio = false;
      let latestMicChunkMs: number | null = null;
      let lastVadCutoffMs: number | null = null;
      let turnFirstAudioRxLatencyMs: number | null = null;
      let turnRxToPlayMs: number | null = null;
      let lastBackendMetrics: Record<string, unknown> | null = null;

      const playChunk = (chunk: ArrayBuffer, rate = 24000) => {
        const ctx = s.ctx;
        if (!ctx || !s.active) return;
        let bytes = new Uint8Array(chunk);
        if (pendingBytes) {
          const combined = new Uint8Array(pendingBytes.length + bytes.length);
          combined.set(pendingBytes);
          combined.set(bytes, pendingBytes.length);
          bytes = combined;
          pendingBytes = null;
        }
        const even = bytes.length - (bytes.length % 2);
        if (even < bytes.length) {
          pendingBytes = bytes.slice(even);
        }
        if (!even) return;

        const pcm = new Int16Array(bytes.slice(0, even).buffer);

        // V-11: Zero-jitter AudioWorklet ring-buffer playback (transferable Int16Array, 0 ms barge-in flush)
        if (playbackNode) {
          if (turnRxToPlayMs === null) {
            turnRxToPlayMs = 0;
          }
          workletPlaying = true;
          try {
            playbackNode.port.postMessage(
              { type: "push", samples: pcm, sampleRate: rate },
              [pcm.buffer],
            );
            return;
          } catch {
            workletPlaying = false;
            playbackNode = null;
            s.playbackNode = null;
          }
        }

        const buffer = ctx.createBuffer(1, pcm.length, rate);
        const channel = buffer.getChannelData(0);
        for (let i = 0; i < pcm.length; i++) channel[i] = pcm[i] / 32768;

        const src = ctx.createBufferSource();
        src.buffer = buffer;
        src.connect(ctx.destination);
        playHead = Math.max(playHead, ctx.currentTime + 0.018);
        if (turnRxToPlayMs === null) {
          turnRxToPlayMs = Math.round(Math.max(0, (playHead - ctx.currentTime) * 1000));
        }
        src.start(playHead);
        playHead += buffer.duration;
        activeSources.push(src);

        src.onended = () => {
          const idx = activeSources.indexOf(src);
          if (idx !== -1) activeSources.splice(idx, 1);
        };
      };

      s.interrupt = () => {
        droppingStaleAudio = true;
        stopPlayback();
        if (ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ type: "interrupt" }));
        }
      };

      s.finish = () => {
        if (ws.readyState === WebSocket.OPEN) {
          lastSpeechActiveTs = performance.now();
          awaitingFirstAudio = true;
          ws.send(JSON.stringify({ type: "end_of_turn" }));
        }
      };

      ws.onopen = () => {
        const ctx = s.ctx;
        if (!ctx || !s.stream) {
          ws.close();
          return;
        }
        void (async () => {
          try {
            const source = ctx.createMediaStreamSource(s.stream!);
            const muteGain = ctx.createGain();
            muteGain.gain.value = 0;
            s.muteGain = muteGain;

            let loudMs = 0;
            let inSpeech = false;
            let silenceMs = 0;
            const PRE_ROLL_MAX_FRAMES = 3; // ~96 ms ring buffer at 32 ms/chunk so onset never clips
            const preRollRing: ArrayBuffer[] = [];
            const HYBRID_VAD_SILENCE_MS = 380;

            const handleFrame = (pcmBuffer: ArrayBuffer, rms: number, chunkMs: number) => {
              latestMicChunkMs = Math.round(chunkMs * 10) / 10;
              if (!s.active || s.paused || ws.readyState !== WebSocket.OPEN) {
                s.level = 0;
                inSpeech = false;
                silenceMs = 0;
                preRollRing.length = 0;
                return;
              }
              s.level = rms;
              const speechGate = Math.max(0.018, s.floor * 2.4);

              // V-09: Continuous AEC-cleaned PCM streaming during playback so Gemini's native
              // START_OF_ACTIVITY_INTERRUPTS fires immediately, paired with a local barge-in flush.
              if (isPlaybackActive()) {
                const echoGate = Math.max(0.035, s.floor * 2.8);
                if (rms > echoGate) {
                  ws.send(pcmBuffer);
                  loudMs += chunkMs;
                  if (loudMs >= 180) {
                    s.bargedIn = true;
                    s.interrupt?.();
                    inSpeech = true;
                    silenceMs = 0;
                    lastSpeechActiveTs = performance.now();
                    awaitingFirstAudio = true;
                    loudMs = 0;
                  }
                } else {
                  loudMs = 0;
                }
              } else {
                loudMs = 0;
                if (rms > speechGate) {
                  if (!inSpeech) {
                    // Flush ~100 ms pre-roll ring buffer so first syllable is preserved
                    for (const buffered of preRollRing) {
                      ws.send(buffered);
                    }
                    preRollRing.length = 0;
                    inSpeech = true;
                  }
                  silenceMs = 0;
                  lastSpeechActiveTs = performance.now();
                  awaitingFirstAudio = true;
                  ws.send(pcmBuffer);
                } else {
                  s.floor = s.floor * 0.98 + rms * 0.02;
                  if (inSpeech) {
                    silenceMs += chunkMs;
                    ws.send(pcmBuffer);
                    if (silenceMs >= HYBRID_VAD_SILENCE_MS) {
                      inSpeech = false;
                      lastVadCutoffMs = Math.round(silenceMs);
                      silenceMs = 0;
                      droppingStaleAudio = false;
                      ws.send(JSON.stringify({ type: "audio_stream_end", vad_to_audio_end_ms: lastVadCutoffMs }));
                    }
                  } else {
                    // Idle silence: do NOT stream dead PCM frames; keep tiny pre-roll ring buffer
                    preRollRing.push(pcmBuffer);
                    if (preRollRing.length > PRE_ROLL_MAX_FRAMES) {
                      preRollRing.shift();
                    }
                  }
                }
              }
            };

            if (ctx.audioWorklet && typeof AudioWorkletNode !== "undefined") {
              // V-11: Initialize zero-jitter PCM ring-buffer playback worklet (clean fallback to AudioBufferSourceNode)
              try {
                await ctx.audioWorklet.addModule("/pcm-playback-worklet.js");
                if (s.active && ws.readyState === WebSocket.OPEN) {
                  const pNode = new AudioWorkletNode(ctx, "iris-pcm-playback", {
                    numberOfInputs: 0,
                    numberOfOutputs: 1,
                    outputChannelCount: [1],
                    processorOptions: { inputSampleRate: 24000, bufferSeconds: 16 },
                  });
                  pNode.port.onmessage = (ev: MessageEvent<{ type?: string }>) => {
                    if (ev.data?.type === "drained") {
                      workletPlaying = false;
                      if (pendingTurnComplete) {
                        pendingTurnComplete = false;
                        if (completionTimeout) {
                          window.clearTimeout(completionTimeout);
                          completionTimeout = null;
                        }
                        finishTurnAfterPlayback();
                      } else if (turnCompleteAwaitingIdle && interactionStatus === "IDLE" && s.active) {
                        turnCompleteAwaitingIdle = false;
                        setPhase("listening");
                        setHeard("");
                        setSaid("");
                        setLiveTools([]);
                      } else if (s.active && interactionStatus !== "IDLE") {
                        setPhase("thinking");
                      }
                    }
                  };
                  pNode.connect(ctx.destination);
                  playbackNode = pNode;
                  s.playbackNode = pNode;
                }
              } catch (playbackErr) {
                console.warn("[IRIS Voice] AudioWorklet playback unavailable; falling back to AudioBufferSourceNode:", playbackErr);
                playbackNode = null;
              }

              const workletBlob = new Blob([PCM16_WORKLET_CODE], { type: "application/javascript" });
              const workletUrl = URL.createObjectURL(workletBlob);
              s.workletUrl = workletUrl;
              await ctx.audioWorklet.addModule(workletUrl);
              if (!s.active || ws.readyState !== WebSocket.OPEN) return;
              const workletNode = new AudioWorkletNode(ctx, "iris-pcm16-capture", {
                numberOfInputs: 1,
                numberOfOutputs: 1,
                channelCount: 1,
                processorOptions: { targetRate: LIVE_INPUT_SAMPLE_RATE, chunkSamples: 512 },
              });
              workletNode.port.onmessage = (ev: MessageEvent<{ pcm: ArrayBuffer; rms: number; chunkMs: number }>) => {
                if (ev.data?.pcm) handleFrame(ev.data.pcm, ev.data.rms, ev.data.chunkMs);
              };
              s.processor = workletNode;
              source.connect(workletNode);
              workletNode.connect(muteGain);
              muteGain.connect(ctx.destination);
            } else {
              // Fallback for environments without AudioWorklet (small 1024-sample buffer ~21ms @ 48kHz)
              const processor = ctx.createScriptProcessor(1024, 1, 1);
              s.processor = processor;
              processor.onaudioprocess = (e) => {
                const input = e.inputBuffer.getChannelData(0);
                const chunkMs = (input.length / (ctx.sampleRate || 48000)) * 1000;
                let sum = 0;
                for (let i = 0; i < input.length; i++) sum += input[i] * input[i];
                const rms = Math.sqrt(sum / input.length);
                const downsampled = downsampleTo16k(input, ctx.sampleRate);
                const pcm16 = floatTo16BitPCM(downsampled);
                handleFrame(pcm16.buffer as ArrayBuffer, rms, chunkMs);
              };
              source.connect(processor);
              processor.connect(muteGain);
              muteGain.connect(ctx.destination);
            }
          } catch (err) {
            console.warn("[IRIS Voice] Live audio capture init failed:", err);
            ws.close();
          }
        })();
      };

      ws.onmessage = (e) => {
        if (e.data instanceof ArrayBuffer) {
          if (droppingStaleAudio) {
            return;
          }
          if (awaitingFirstAudio && lastSpeechActiveTs > 0) {
            const latency = Math.round(performance.now() - lastSpeechActiveTs);
            turnFirstAudioRxLatencyMs = latency;
            awaitingFirstAudio = false;
            setLastLatencyMs(latency);
            console.info(`[IRIS Voice] turn_end_to_first_audio_ms=${latency} engine=LIVE`);
          }
          setPhase("speaking");
          playChunk(e.data, 24000);
          return;
        }
        if (typeof e.data === "string") {
          try {
            const data = JSON.parse(e.data);
            if (data.type === "ready") {
              if (data.conversation_id) {
                const cid = Number(data.conversation_id);
                if (Number.isFinite(cid) && cid > 0) {
                  conversationIdRef.current = cid;
                  onConversationIdRef.current?.(cid);
                }
              }
              if (!resolved) {
                resolved = true;
                s.live = true;
                setEngineMode("LIVE");
                setPhase("listening");
                playMicReady(s.ctx);
                console.info(`[IRIS Voice] Connected to Gemini Live model=${data.model} voice=${data.voice} input_rate=${data.input_rate || LIVE_INPUT_SAMPLE_RATE}`);
                resolve(true);
              }
            } else if (data.type === "handsfree_state") {
              if (data.enabled) {
                // Mute mic during the single "Handsfree mode is activated." confirmation so IRIS never hears itself
                pendingHandsfreeEnter = true;
                s.paused = true;
                showHandsfreeOverlay();
                setHandsfreeOverlayState("listening");
              } else {
                hideHandsfreeOverlay();
              }
            } else if (data.type === "input_transcript" && data.text) {
              setHeard((prev) => (prev ? `${prev} ${data.text}`.trim() : String(data.text)));
            } else if (data.type === "tool_event" && data.tool) {
              const callId = String(data.call_id || `${data.tool}_${Date.now()}`);
              const status: "start" | "done" = data.status === "done" ? "done" : "start";
              const toolName = String(data.tool);
              const ok = typeof data.ok === "boolean" ? data.ok : undefined;
              const summary = typeof data.summary === "string" ? data.summary : undefined;
              setLiveTools((prev) => {
                const idx = prev.findIndex((item) => item.callId === callId);
                const nextItem: LiveToolEvent = { callId, tool: toolName, status, ok, summary };
                if (idx >= 0) {
                  const copy = [...prev];
                  copy[idx] = { ...copy[idx], ...nextItem };
                  return copy;
                }
                return [...prev, nextItem];
              });
            } else if (data.type === "launch_mobile_app" && data.app) {
              void launchPhoneApp(data.app);
            } else if (data.type === "request_screen_capture") {
              void (async () => {
                try {
                  const { captureCurrentScreen } = await import("@/lib/screenCapture");
                  const captured = await captureCurrentScreen();
                  if (captured) {
                    const reader = new FileReader();
                    reader.onload = () => {
                      const b64 = String(reader.result || "");
                      if (ws.readyState === WebSocket.OPEN) {
                        ws.send(JSON.stringify({
                          type: "screen_capture_response",
                          image_base64: b64,
                          mime_type: captured.file.type,
                        }));
                      }
                    };
                    reader.readAsDataURL(captured.file);
                  } else {
                    if (ws.readyState === WebSocket.OPEN) {
                      ws.send(JSON.stringify({ type: "screen_capture_response", image_base64: "" }));
                    }
                  }
                } catch (err) {
                  if (ws.readyState === WebSocket.OPEN) {
                    ws.send(JSON.stringify({ type: "screen_capture_response", image_base64: "", error: String(err) }));
                  }
                }
              })();
            } else if (data.type === "session_meta" && data.conversation_id) {
              const cid = Number(data.conversation_id);
              if (Number.isFinite(cid) && cid > 0) {
                conversationIdRef.current = cid;
                onConversationIdRef.current?.(cid);
              }
            } else if (data.type === "voice_status") {
              const st = String(data.status || "") as VoiceStatusKind;
              const msg = String(data.message || "");
              const retryAfterS = typeof data.retry_after_s === "number" ? data.retry_after_s : null;
              if (st === "quota_exhausted" || st === "rate_limited") {
                s.quotaHalted = true;
                if (!quotaEarconPlayed) {
                  quotaEarconPlayed = true;
                  playQuotaNotice();
                }
                setVoiceNotice({
                  status: st,
                  message:
                    msg ||
                    (st === "quota_exhausted"
                      ? "Free voice quota reached — continue in text chat."
                      : "Voice rate limit hit — cooling down briefly."),
                  retryAfterS,
                });
                stopPlayback();
                if (!resolved) {
                  resolved = true;
                  resolve(false);
                }
                end();
                return;
              }
              if (st === "tpm_warning") {
                setVoiceNotice({
                  status: "tpm_warning",
                  message: msg || "Approaching free voice rate limit (85% TPM).",
                  retryAfterS: null,
                });
              }
            } else if (data.type === "interaction_status") {
              const norm = String(data.status || "IDLE").toUpperCase();
              const prevStatus = interactionStatus;
              if (norm === "IN_PROGRESS" || norm === "REQUIRES_ACTION") {
                interactionStatus = norm;
                if (norm === "IN_PROGRESS" && prevStatus !== "IN_PROGRESS") {
                  playToolPulse(s.ctx);
                }
                if (!isPlaybackActive() && s.active) {
                  setPhase("thinking");
                }
              } else {
                interactionStatus = "IDLE";
                if (turnCompleteAwaitingIdle && !isPlaybackActive() && s.active) {
                  turnCompleteAwaitingIdle = false;
                  setPhase("listening");
                  setHeard("");
                  setSaid("");
                  setLiveTools([]);
                }
              }
            } else if (data.type === "text") {
              setSaid((prev) => (prev ? prev + " " + data.text : data.text));
            } else if (data.type === "latency_metrics") {
              lastBackendMetrics = data;
            } else if (data.type === "turn_complete") {
              droppingStaleAudio = false;
              onTurnCompleteRef.current?.(conversationIdRef.current);
              const bm = lastBackendMetrics || {};
              const rxLatency = turnFirstAudioRxLatencyMs;
              const rxToPlay = turnRxToPlayMs;
              emitVoiceTrace({
                active_path: "LIVE_WS",
                model: (bm.model as string | undefined) ?? null,
                voice_name: (bm.voice_name as string | undefined) ?? null,
                mic_chunk_ms: latestMicChunkMs,
                vad_silence_wait_ms: lastVadCutoffMs,
                vad_to_audio_end_ms: (bm.vad_to_audio_end_ms as number | undefined) ?? lastVadCutoffMs,
                ws_connect_ms: (bm.ws_connect_ms as number | undefined) ?? null,
                context_load_ms: (bm.context_load_ms as number | undefined) ?? null,
                gemini_connect_ms: (bm.gemini_connect_ms as number | undefined) ?? null,
                audio_end_to_first_audio_ms:
                  (bm.audio_end_to_first_audio_ms as number | undefined) ??
                  (bm.audio_end_to_first_chunk_ms as number | undefined) ??
                  null,
                audio_end_to_first_chunk_ms: (bm.audio_end_to_first_chunk_ms as number | undefined) ?? null,
                speech_end_to_first_audio_rx_ms: rxLatency,
                rx_to_speaker_play_ms: rxToPlay,
                first_chunk_to_turn_complete_ms: (bm.first_chunk_to_turn_complete_ms as number | undefined) ?? null,
                tool_call_ms: (bm.tool_call_ms as number | undefined) ?? 0,
                pcm_bytes_out: (bm.pcm_bytes_out as number | undefined) ?? null,
                total_perceived_latency_ms: rxLatency !== null ? rxLatency + (rxToPlay ?? 0) : null,
                fallback_reason: null,
              });
              turnFirstAudioRxLatencyMs = null;
              turnRxToPlayMs = null;
              lastBackendMetrics = null;
              if (playbackNode) {
                if (workletPlaying) {
                  pendingTurnComplete = true;
                  if (completionTimeout) window.clearTimeout(completionTimeout);
                  completionTimeout = window.setTimeout(() => {
                    if (pendingTurnComplete) {
                      pendingTurnComplete = false;
                      workletPlaying = false;
                      finishTurnAfterPlayback();
                    }
                  }, 12_000);
                } else {
                  finishTurnAfterPlayback();
                }
              } else {
                const delay = Math.max(0, (playHead - (s.ctx?.currentTime ?? 0)) * 1000) + 120;
                completionTimeout = window.setTimeout(finishTurnAfterPlayback, delay);
              }
            } else if (data.type === "interrupted") {
              droppingStaleAudio = false;
              turnCompleteAwaitingIdle = false;
              turnFirstAudioRxLatencyMs = null;
              turnRxToPlayMs = null;
              stopPlayback();
              setPhase("listening");
            } else if (data.type === "error") {
              s.fallbackReason = `live_ws_error:${String(data.message || "unknown")}`;
              if (!resolved) {
                resolved = true;
                resolve(false);
              }
            }
          } catch {
            /* ignore malformed json */
          }
        }
      };

      ws.onerror = () => {
        s.fallbackReason = s.fallbackReason || "live_ws_transport_error";
        if (!resolved) {
          resolved = true;
          resolve(false);
        }
      };

      ws.onclose = (ev) => {
        stopPlayback();
        // V-02: Never fall back to converse() / Kokoro / browser TTS on quota exhaustion or rate limit
        if (s.quotaHalted || ev.code === 4402 || ev.code === 4429) {
          s.quotaHalted = true;
          if (!quotaEarconPlayed) {
            quotaEarconPlayed = true;
            playQuotaNotice();
          }
          if (ev.code === 4402) {
            setVoiceNotice((prev) =>
              prev ?? {
                status: "quota_exhausted",
                message: "Free voice quota reached — continue in text chat.",
                retryAfterS: null,
              },
            );
          } else if (ev.code === 4429) {
            setVoiceNotice((prev) =>
              prev ?? {
                status: "rate_limited",
                message: "Voice rate limit hit — cooling down briefly.",
                retryAfterS: 15,
              },
            );
          }
          if (!resolved) {
            resolved = true;
            resolve(false);
          }
          if (s.active) end();
          return;
        }
        if (!resolved) {
          s.fallbackReason = s.fallbackReason || `live_ws_closed_before_ready:code=${ev.code}`;
          resolved = true;
          resolve(false);
        } else if (s.active) {
          s.fallbackReason = `live_ws_closed_mid_session:code=${ev.code}`;
          console.warn(`[IRIS Voice] Gemini Live WS closed unexpectedly (code=${ev.code}); falling back to turn-based voice pipeline.`);
          s.live = false;
          setEngineMode(s.ttsServer ? "STREAM_TTS" : "BROWSER");
          s.processor?.disconnect();
          s.playbackNode?.disconnect();
          s.playbackNode = null;
          s.muteGain?.disconnect();
          s.processor = null;
          s.muteGain = null;
          void converse(s);
        }
      };
    });
  };

  // --- the conversation loop ------------------------------------------------------

  const converse = async (s: Session) => {
    let misses = 0;
    try {
      while (s.active) {
        setPhase("listening");
        setHeard("");
        setSaid("");
        const interrupted = s.bargedIn;
        s.bargedIn = false;
        const text = await listen(s, interrupted);
        if (!s.active) break;
        if (interrupted && text && isEcho(text, s.lastSaid)) continue; // the mic heard IRIS itself
        if (text === null) {
          setNotice("I didn't hear anything, so I stopped listening.");
          break;
        }
        if (!text) {
          if (++misses >= 2) {
            setNotice("I couldn't make that out. Tap the mic to try again.");
            break;
          }
          setNotice("Sorry, I didn't catch that. Please say it again.");
          continue;
        }
        misses = 0;
        setHeard(text);
        setPhase("thinking");
        const llmStart = performance.now();
        const reply = await onUtteranceRef.current(text);
        s.lastLlmMs = Math.round(performance.now() - llmStart);
        if (!s.active) break;
        if (!reply) {
          setNotice("Couldn't reach IRIS.");
          break;
        }
        setNotice(null);
        const spoken = toSpeech(reply);
        setSaid(spoken);
        setPhase("speaking");
        const stopWatching = watchForBargeIn(s);
        await speak(s, spoken);
        stopWatching();
      }
    } catch {
      setNotice("Voice stopped working. Tap the mic to try again.");
    } finally {
      if (session.current === s) end();
    }
  };

  const start = useCallback(async (initialCommand?: string) => {
    const trimmedCmd = (initialCommand || "").trim();
    if (session.current) {
      if (trimmedCmd && session.current.live && session.current.ws?.readyState === WebSocket.OPEN) {
        setHeard(trimmedCmd);
        session.current.ws.send(JSON.stringify({ type: "text", text: trimmedCmd }));
      }
      return;
    }
    // Unlock audio playback while we're still inside the user's tap.
    const audio = new Audio(silentWavUrl());
    audio.play().catch(() => {});
    if ("speechSynthesis" in window) speechSynthesis.speak(new SpeechSynthesisUtterance(""));
    const ctx = typeof AudioContext !== "undefined" ? new AudioContext() : null;
    ctx?.resume().catch(() => {});

    const s: Session = {
      active: true,
      paused: false,
      stt: "browser",
      ttsServer: false,
      ttsStream: true,
      ttsBlockedUntil: 0,
      live: false,
      audio,
      ctx,
      analyser: null,
      stream: null,
      level: 0,
      floor: 0.01,
      lastSaid: "",
      bargedIn: false,
    };
    session.current = s;
    setNotice(null);
    setVoiceNotice(null);
    setHeard(trimmedCmd);
    setPhase("starting");

    statusRequest ??= voiceApi.status().catch(() => {
      statusRequest = null;
      return null;
    });
    const status = await statusRequest;
    s.ttsServer = !!status?.tts.enabled;
    s.stt = status?.stt.enabled && ctx && canRecord() ? "server" : "browser";
    if (s.stt === "browser" && !recognizerClass() && !status?.live?.enabled) {
      setNotice("Voice input isn't supported in this browser.");
      return end();
    }
    const needsStream = !!status?.live?.enabled || s.stt === "server";
    if (needsStream && ctx) {
      try {
        s.stream = await navigator.mediaDevices.getUserMedia({
          audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
        });
        if (!s.active) return s.stream.getTracks().forEach((t) => t.stop());
        s.analyser = ctx.createAnalyser();
        s.analyser.fftSize = 1024;
        ctx.createMediaStreamSource(s.stream).connect(s.analyser);
      } catch {
        if (!status?.live?.enabled && s.stt === "browser") {
          // Allow fallback to browser speech recognition if mic getUserMedia is blocked
        } else {
          setNotice("Microphone access is blocked. Allow it for this site in your browser settings.");
          return end();
        }
      }
    }

    if (s.active && status?.live?.enabled && s.stream && ctx) {
      const liveOk = await connectLive(s);
      if (liveOk) {
        if (trimmedCmd && s.ws && s.ws.readyState === WebSocket.OPEN) {
          setHeard(trimmedCmd);
          s.ws.send(JSON.stringify({ type: "text", text: trimmedCmd }));
        }
        return;
      }
      if (s.quotaHalted) {
        return;
      }
    }

    if (s.active) {
      if (trimmedCmd) {
        setPhase("thinking");
        const reply = await onUtteranceRef.current(trimmedCmd);
        if (s.active && reply) {
          const spoken = toSpeech(reply);
          setSaid(spoken);
          setPhase("speaking");
          await speak(s, spoken);
        }
      }
      if (s.active) void converse(s);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [end]);

  /** Tap pauses/resumes capture while listening, or interrupts a spoken reply. */
  const tap = useCallback(() => {
    const s = session.current;
    if (!s) return;
    if (phase === "listening") {
      s.paused = true;
      s.stream?.getAudioTracks().forEach((track) => { track.enabled = false; });
      if (s.live && s.ws && s.ws.readyState === WebSocket.OPEN) {
        s.ws.send(JSON.stringify({ type: "audio_stream_end" }));
      }
      setPhase("paused");
    } else if (phase === "paused") {
      s.paused = false;
      s.stream?.getAudioTracks().forEach((track) => { track.enabled = true; });
      setPhase("listening");
    } else if (s.interrupt) s.interrupt();
    else s.finish?.();
  }, [phase]);

  /** Mic loudness for visuals, 0..1. */
  const level = useCallback(() => Math.min(1, Math.max(0, ((session.current?.level ?? 0) - 0.01) * 7)), []);

  /** Capture and stream current screen frame to active Live session. */
  const captureScreen = useCallback(async () => {
    const s = session.current;
    if (!s) return;
    try {
      const { captureCurrentScreen } = await import("@/lib/screenCapture");
      const captured = await captureCurrentScreen();
      if (!captured) return;
      const reader = new FileReader();
      reader.onload = () => {
        const b64 = String(reader.result || "");
        if (s.ws && s.ws.readyState === WebSocket.OPEN) {
          s.ws.send(JSON.stringify({
            type: "screen_capture_response",
            image_base64: b64,
            mime_type: captured.file.type,
          }));
          setNotice("Shared screen frame with IRIS");
          setTimeout(() => setNotice(null), 3000);
        }
      };
      reader.readAsDataURL(captured.file);
    } catch (err: any) {
      console.warn("Screen capture failed:", err);
      setNotice(err?.message || "Screen capture could not be completed.");
      setTimeout(() => setNotice(null), 4000);
    }
  }, []);

  const isLiveTurnActive =
    phase !== "off" && Boolean(heard.trim() || said.trim() || liveTools.length > 0);

  return {
    phase,
    engineMode,
    lastLatencyMs,
    heard,
    said,
    liveUserText: heard,
    liveAssistantText: said,
    liveTools,
    isLiveTurnActive,
    notice,
    voiceNotice,
    level,
    start,
    end,
    tap,
    captureScreen,
    dismissNotice: () => setNotice(null),
    dismissVoiceNotice: () => setVoiceNotice(null),
  };
}

/** Plain, speakable text: no markdown, and short enough to read aloud. */
export function toSpeech(markdown: string, max = 600): string {
  const text = markdown
    .replace(/```[\s\S]*?```/g, " ")
    .replace(/`([^`]*)`/g, "$1")
    .replace(/!?\[([^\]]*)\]\([^)]*\)/g, "$1")
    .replace(/^\s*\|.*\|\s*$/gm, " ")
    .replace(/^\s*(#{1,6}|[-*+•]|\d+[.)])\s+/gm, "")
    .replace(/[*_~>#]/g, "")
    .replace(/\s+/g, " ")
    .trim();
  if (text.length <= max) return text;
  const cut = text.slice(0, max);
  const end = Math.max(cut.lastIndexOf(". "), cut.lastIndexOf("? "), cut.lastIndexOf("! "), cut.lastIndexOf("। "));
  return end > max / 3 ? cut.slice(0, end + 1) : `${cut}…`;
}

function withTimeout<T>(promise: Promise<T>, ms: number): Promise<T> {
  return Promise.race([
    promise,
    new Promise<never>((_, reject) => window.setTimeout(() => reject(new Error("timeout")), ms)),
  ]);
}

const words = (text: string) =>
  text
    .toLowerCase()
    .replace(/[^\p{L}\p{N}\s]/gu, " ")
    .split(/\s+/)
    .filter(Boolean);

/** True when what the mic heard is mostly IRIS's own reply (speaker echo). */
export function isEcho(heard: string, said: string): boolean {
  const h = words(heard);
  if (h.length < 2) return false;
  const spoken = new Set(words(said));
  return h.filter((w) => spoken.has(w)).length / h.length >= 0.6;
}

let statusRequest: Promise<VoiceStatus | null> | null = null;

let silentUrl: string | null = null;
/** A tiny silent clip, played on the first tap so later replies may autoplay. */
function silentWavUrl(): string {
  if (silentUrl) return silentUrl;
  const n = 800;
  const view = new DataView(new ArrayBuffer(44 + n * 2));
  const str = (o: number, s: string) => [...s].forEach((c, i) => view.setUint8(o + i, c.charCodeAt(0)));
  str(0, "RIFF");
  view.setUint32(4, 36 + n * 2, true);
  str(8, "WAVE");
  str(12, "fmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, 8000, true);
  view.setUint32(28, 16000, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  str(36, "data");
  view.setUint32(40, n * 2, true);
  silentUrl = URL.createObjectURL(new Blob([view.buffer], { type: "audio/wav" }));
  return silentUrl;
}
