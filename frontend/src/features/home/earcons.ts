/**
 * Subtle Zero-Token JARVIS Web Audio Earcons.
 *
 * Purely synthesized via Web Audio API oscillators and smooth exponential
 * gain envelopes (< 80 ms, low volume ~0.04-0.06, zero network/file fetches,
 * zero Gemini tokens). Fails silently if AudioContext is suspended/unavailable.
 */

export const EARCONS_STORAGE_KEY = "iris.voice.earcons";

const TOOL_PULSE_DEBOUNCE_MS = 600;
let lastToolPulseAt = 0;
let fallbackCtx: AudioContext | null = null;

export function isEarconsEnabled(): boolean {
  try {
    const raw = localStorage.getItem(EARCONS_STORAGE_KEY);
    if (raw === null) return true;
    return raw !== "false" && raw !== "0";
  } catch {
    return true;
  }
}

export function setEarconsEnabled(enabled: boolean): void {
  try {
    localStorage.setItem(EARCONS_STORAGE_KEY, enabled ? "true" : "false");
  } catch {
    /* ignore storage errors */
  }
}

function resolveContext(preferred?: AudioContext | null): AudioContext | null {
  if (preferred && preferred.state !== "closed") {
    if (preferred.state === "suspended") {
      void preferred.resume().catch(() => {});
    }
    return preferred;
  }
  if (typeof AudioContext === "undefined") return null;
  try {
    if (!fallbackCtx || fallbackCtx.state === "closed") {
      fallbackCtx = new AudioContext();
    }
    if (fallbackCtx.state === "suspended") {
      void fallbackCtx.resume().catch(() => {});
    }
    return fallbackCtx;
  } catch {
    return null;
  }
}

function scheduleTone(
  ctx: AudioContext,
  startTime: number,
  durationSec: number,
  freqStart: number,
  freqEnd: number,
  peakGain: number,
): void {
  const osc = ctx.createOscillator();
  const gain = ctx.createGain();
  osc.type = "sine";
  osc.frequency.setValueAtTime(freqStart, startTime);
  if (freqEnd !== freqStart) {
    osc.frequency.exponentialRampToValueAtTime(freqEnd, startTime + durationSec);
  }

  const attack = Math.min(0.008, durationSec * 0.25);
  gain.gain.setValueAtTime(0.0001, startTime);
  gain.gain.exponentialRampToValueAtTime(peakGain, startTime + attack);
  gain.gain.exponentialRampToValueAtTime(0.0001, startTime + durationSec);

  osc.connect(gain);
  gain.connect(ctx.destination);
  osc.start(startTime);
  osc.stop(startTime + durationSec + 0.005);
}

/**
 * Short soft rising sine fifth (~520 Hz -> 780 Hz, 55 ms)
 * played when the Gemini Live WS connects and the mic opens.
 */
export function playMicReady(ctx?: AudioContext | null): void {
  if (!isEarconsEnabled()) return;
  try {
    const audioCtx = resolveContext(ctx);
    if (!audioCtx || audioCtx.state === "closed") return;
    const now = audioCtx.currentTime + 0.005;
    scheduleTone(audioCtx, now, 0.055, 520, 780, 0.05);
  } catch {
    /* fail silently */
  }
}

/**
 * Single subtle muted low-mid ping (~440 Hz, 45 ms)
 * played when interaction_status transitions to IN_PROGRESS (debounced).
 */
export function playToolPulse(ctx?: AudioContext | null): void {
  if (!isEarconsEnabled()) return;
  const nowMs = typeof performance !== "undefined" ? performance.now() : Date.now();
  if (nowMs - lastToolPulseAt < TOOL_PULSE_DEBOUNCE_MS) return;
  lastToolPulseAt = nowMs;
  try {
    const audioCtx = resolveContext(ctx);
    if (!audioCtx || audioCtx.state === "closed") return;
    const now = audioCtx.currentTime + 0.004;
    scheduleTone(audioCtx, now, 0.045, 440, 440, 0.04);
  } catch {
    /* fail silently */
  }
}

/**
 * Soft descending muted two-note chime (~480 Hz -> 360 Hz, 75 ms total)
 * played once when voice_status hits quota_exhausted or rate_limited.
 */
export function playQuotaNotice(ctx?: AudioContext | null): void {
  if (!isEarconsEnabled()) return;
  try {
    const audioCtx = resolveContext(ctx);
    if (!audioCtx || audioCtx.state === "closed") return;
    const now = audioCtx.currentTime + 0.005;
    scheduleTone(audioCtx, now, 0.036, 480, 480, 0.05);
    scheduleTone(audioCtx, now + 0.036, 0.039, 360, 360, 0.045);
  } catch {
    /* fail silently */
  }
}
