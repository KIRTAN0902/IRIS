# IRIS Voice Latency Telemetry Report & Near-Zero-Latency Optimization Plan

**Date:** 2026-12-02  
**Environment:** Windows 11 laptop (`C:\kirtan\IRIS`), Gemini AI Studio Free Tier, local Supabase Postgres (`:6543`, `QueuePool`), `gemini-3.8-live` (`Aoede`) + `gemini-3.8-flash-lite-tts` + lazy `LocalKokoroTTS` (`kokoro-v1.0.int8.onnx`).

---

## 1. Instrumentation Added (`[VOICE_TRACE]`)

Measurement-only telemetry was added across the full voice pipeline with zero behavioral changes:

- **[backend/app/api/routes/voice.py](../backend/app/api/routes/voice.py)**
  - `transcribe()`: logs `stt_ms`, provider, and model.
  - `speak()` & `speak_stream()`: logs `tts_ttfa_ms`, engine (`STREAM_TTS` / `LOCAL_KOKORO`), model, and returns `X-TTS-TTFA-Ms` header.
  - `voice_live_websocket()`: logs `context_load_ms`, `gemini_connect_ms`, `ws_connect_ms`, `audio_end_to_first_chunk_ms`, `first_chunk_to_turn_complete_ms`, `tool_call_ms`, `pcm_bytes_out`, close/error reasons, and emits `{"type": "latency_metrics", ...}` to the client on every `turn_complete`.
- **[backend/app/ai/voice.py](../backend/app/ai/voice.py)**
  - Logs `[VOICE_TRACE] mode=TTS_FALLBACK` on Gemini TTS model failover and `LocalKokoroTTS` failover with exact `fallback_reason`.
- **[backend/app/ai/voice_bridge.py](../backend/app/ai/voice_bridge.py)**
  - Logs `[VOICE_TRACE] mode=LIVE_WS event=bridge_tool` with per-tool `tool_call_ms` in `dispatch_tool_call()`.
- **[frontend/src/features/home/voice.ts](../frontend/src/features/home/voice.ts)**
  - Tracks `active_path` (`LIVE_WS` / `STREAM_TTS` / `LOCAL_KOKORO` / `BROWSER_SPEECH_SYNTHESIS`), `mic_chunk_ms`, `vad_silence_wait_ms`, `stt_ms`, `llm_ms`, `speech_end_to_first_audio_rx_ms`, `rx_to_speaker_play_ms`, `total_perceived_latency_ms`, `fallback_reason`, and merges backend `latency_metrics`.
  - Emits `console.table([trace])` in DevTools Console at the end of every voice turn.

---

## 2. Root Cause of Earlier Slow / Robotic Tests

1. **Silent fallback to `window.speechSynthesis` (Historical)**:
   - Previously, `AI_LIVE_ENABLED=false` and `AI_TTS_MODEL` included `gemini-3.8-live` on unary REST TTS (not valid for REST), combined with a `7s` `TTS_WAIT_MS` timeout and `NullPool` hitting Supabase `:6543` (2–13 s/query).
   - As a result, `speak()` in `frontend/src/features/home/voice.ts` timed out and fell back to Chrome's robotic `window.speechSynthesis`.
2. **Remaining Live Speech-End Stall (Active Today)**:
   - Even with `WS /api/voice/live` connected cleanly (`gemini-3.8-live`, `Aoede`), `handleFrame()` in `frontend/src/features/home/voice.ts` (`L742-L770`) **streams silent PCM frames continuously after speech stops and never sends `{"type": "audio_stream_end"}`**.
   - Simultaneously, `_build_live_connect_config()` in `backend/app/api/routes/voice.py` (`L253-L299`) sets **no `realtime_input_config` / `AutomaticActivityDetection`**, forcing Gemini Live to wait out its full default server-side silence window before starting inference.

---

## 3. Measured Stage-by-Stage Latency (Live 2-Turn Probe)

### A. Gemini Live WebSocket (`WS /api/voice/live?input_rate=16000`, `gemini-3.8-live`, `Aoede`)

| Stage | Measured (ms) | % Share | Notes |
|---|---:|---:|---|
| **Session Handshake (Cold First Connect)** | **3,808.8 ms** | **100.0%** | Client `ws.open` -> `ready` |
| ├─ Client WS open + overhead | 553.3 ms | 14.5% | Localhost TCP/WS upgrade + JSON parse |
| ├─ `_load_live_voice_context()` (Supabase DB) | 568.4 ms | 14.9% | Cached for 60 s after first connect |
| ├─ Cold lazy imports (`UnifiedVoiceBridge`, `genai` client) | **850.5 ms** | **22.3%** | Gap between `context_load_ms` & `gemini_connect_ms` (`routes/voice.py:379-405`) |
| └─ `client.aio.live.connect()` (TLS + Live setup) | **1,836.6 ms** | **48.2%** | Network RTT + Gemini Live session init |
| **Per-Turn Response (Explicit Turn End)** | **1,068.2 ms** | **100.0% TTFA** | `send(turn_complete)` -> first 24 kHz PCM byte |
| ├─ Backend `audio_end_to_first_chunk_ms` | **1,066.5 ms** | **99.8%** | Gemini Live inference -> first audio chunk |
| ├─ Local WS relay overhead | 1.7 ms | 0.2% | FastAPI -> client |
| ├─ Client `rx_to_speaker_play_ms` | ~20–50 ms | — | `playHead = Math.max(playHead, ctx.currentTime + 0.02)` (`voice.ts:694`) |
| └─ `first_chunk_to_turn_complete_ms` (67,200 B PCM) | 1,045.8 ms | — | Stream duration for `"Hello, my friend."` (`tool_call_ms=0.0`) |

> **Real Mic-Turn Note**: The `1,068.2 ms` above used an explicit `turn_complete=True`. On a live microphone turn today, Gemini Live adds **~700–1,500 ms** of default server VAD silence wait on top of `1,068 ms` (total **~1,800–2,600 ms** perceived latency) because the client never signals `audio_stream_end` and `AutomaticActivityDetection` is unconfigured.

### B. Cascade Fallback (`POST /api/voice/speak/stream`, `gemini-3.8-flash-lite-tts`, `Aoede`)

| Stage | Measured (ms) | % Share | Notes |
|---|---:|---:|---|
| **Total Client TTFA** | **3,094.5 ms** | **100.0%** | Request start -> first 24 kHz PCM byte (`111,360 B` total) |
| ├─ Auth/DB `Depends(get_current_user)` + FastAPI entry | **877.5 ms** | **28.4%** | `client_ttfa_ms (3094.5)` - `backend_tts_ttfa_ms (2217.0)` |
| ├─ Gemini REST SSE TTS (`gemini-3.8-flash-lite-tts`) | **2,217.0 ms** | **71.6%** | Includes a fresh `httpx.AsyncClient` TLS handshake every call |
| └─ Remaining stream tail | 200.1 ms | — | Total `3,294.6 ms` (`X-Voice-Engine: STREAM_TTS`) |

---

## 4. Ranked Optimization Plan (Target: ~400–800 ms Perceived Latency)

All items are **Gemini AI Studio free-tier compatible** (strictly avoiding Vertex-only `SessionResumptionConfig(transparent=True)` and `explicit_vad_signal=True`).

| Rank | Optimization | Exact File & Lines | Expected Saving | Free-Tier Quota Impact | Trade-Offs |
|---:|---|---|---:|---|---|
| **1** | **Hybrid VAD: Client `audio_stream_end` on pause + Tuned `AutomaticActivityDetection`** | `frontend/src/features/home/voice.ts:742-770`, `backend/app/api/routes/voice.py:253-299` | **500–1,200 ms / turn** | Neutral (cuts wasted silent audio tokens) | Configure `AutomaticActivityDetection(end_of_speech_sensitivity=END_SENSITIVITY_HIGH, silence_duration_ms=350, prefix_padding_ms=100)` on server AND send `{"type": "audio_stream_end"}` from client after `350–450 ms` of post-speech silence (stop streaming dead silence while idle). Slight risk of clipping long mid-sentence pauses if tuned below `350 ms`. |
| **2** | **Non-Blocking Live Tool Calls + Concurrent Dispatch** | `backend/app/api/routes/voice.py:501-526`, `backend/app/ai/voice_bridge.py:428-440` | **300–2,000 ms** on tool turns | Neutral | Mark slow tools (`dispatch_autonomous_task`, `execute_iris_command`, `manage_daily_tasks`, `inspect_current_screen`) with `behavior=types.Behavior.NON_BLOCKING` and run `dispatch_tool_call()` via `asyncio.create_task()` so `session.receive()` never stalls audio playback. |
| **3** | **Disable/Minimize Live Thinking Budget (`thinking_budget=0`)** | `backend/app/api/routes/voice.py:253-299` | **200–450 ms / turn** | Lower token usage | Verify via 1-turn probe whether `gemini-3.8-live` accepts `ThinkingConfig(thinking_budget=0)` on AI Studio; removes hidden pre-audio reasoning delay. Slightly less deliberative on complex verbal logic (which tools handle). |
| **4** | **Pre-Warm Live Bridge Imports & Voice Context on Backend Startup** | `backend/app/api/routes/voice.py:379-405`, `backend/app/main.py` | **~1,400 ms** off first connect (`3,808 ms -> ~2,350 ms`) | Zero | Pre-import `UnifiedVoiceBridge`, `get_genai_client()`, and warm `_load_live_voice_context()` in FastAPI lifespan background task. Adds ~15 MB RAM at startup. |
| **5** | **Shared Keep-Alive `httpx.AsyncClient` + Cached Auth for `/speak/stream`** | `backend/app/ai/voice.py:66-74,299-320`, `backend/app/api/routes/voice.py:199-215` | **~900–1,100 ms** off cascade TTS (`3,094 ms -> ~1,900 ms`) | Zero | Reuse a persistent pooled `httpx.AsyncClient` (no per-call TLS handshake) and avoid uncached Supabase round-trip in `speak_stream`. |
| **6** | **Optional Local-First Kokoro-82M for Cascade Fallback** | `backend/app/ai/voice.py:244-294` | **~1,800 ms** on cascade (`2,217 ms -> ~300 ms`) | Saves 100% of Gemini TTS quota | Only triggers when Live WS is unavailable/rate-limited; uses ~180–250 MB RAM once loaded (0 MB while Live WS is active). |
| **7** | **Tighten Audio Output Scheduling Headroom (`50–80 ms -> 10 ms`)** | `frontend/src/features/home/voice.ts:406,694` | **10–70 ms / turn** | Zero | Reduce initial `playHead` offset from `0.05s`/`0.08s` to `0.01s` for chunk 1. Minimal glitch risk on local Web Audio clock. |

---

## 5. How to Run a Live Mic Test & Inspect Your Numbers

1. Start/open **IRIS Desktop** (or press `Alt+I`) and open DevTools (`Ctrl+Shift+I` -> **Console** tab).
2. Start a normal voice chat and speak 1–2 short sentences.
3. At the end of each turn, inspect the `[VOICE_TRACE]` log + `console.table` row (`active_path`, `speech_end_to_first_audio_rx_ms`, `audio_end_to_first_chunk_ms`, `rx_to_speaker_play_ms`, `total_perceived_latency_ms`, `fallback_reason`).
4. Backend `[VOICE_TRACE]` logs are written to `backend/uvicorn_trace.log`.
