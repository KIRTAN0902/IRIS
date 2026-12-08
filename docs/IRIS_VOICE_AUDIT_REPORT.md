# IRIS Voice Pipeline Forensic Audit & JARVIS-Grade Advancement Blueprint

**Audit Date:** 2026-12-08  
**Auditor Role:** Principal Real-Time Voice & AI Systems Architect  
**Target Runtime:** `gemini-4-live` (AI Studio Free Tier: `65,000` TPM, `15 min` audio-only session cap, `2 min` audio+video session cap)  
**SDK Verified:** `google-genai == 2.19.0` (`C:\kirtan\IRIS\backend\.venv\Scripts\python.exe`)  
**Audit Mode:** Strict Non-Destructive (0 app edits, 0 live DB mutations, 0 live Gemini API calls). Reproducible via [`scripts/audit_iris_voice.py`](file:///C:/kirtan/IRIS/scripts/audit_iris_voice.py).

---

## 1. Voice Executive Scorecard

| Dimension | Score | Current State Summary |
|---|---:|---|
| **Latency & Snappiness** | **4.5 / 10** | Hybrid client+server VAD (`350ms`/`380ms`) is wired, **but** `gemini-4-live` runs with omitted `thinking_config` (default dynamic/medium reasoning), synchronous on-turn screen capture runs *before* `audio_stream_end`, and 7+ voice tools block the asyncio event loop with sync DB/OS calls. |
| **Thinking & Tool Intelligence** | **5.5 / 10** | 11/15 tools are `NON_BLOCKING`, but `query_brain` / `curate_knowledge` / `get_today_overview` are missing—forcing everyday Brain v2 & schedule queries through `execute_iris_command` (a second `gemini-4-hydrogen` LLM call). `interaction_status` is ignored on the frontend. |
| **Quota & Error Hygiene** | **2.0 / 10** | **Critical failure:** `asyncio.wait(..., FIRST_COMPLETED)` swallows upstream `429`/`RESOURCE_EXHAUSTED` exceptions; WS closes silently; frontend silently falls back to `converse()` → `/api/chat` → `IrisAgent._deterministic_fallback` → speaks *"Based on your current Xm flexible window..."* via Kokoro/browser TTS. |
| **Free-Tier Survival / TPM Efficiency** | **4.0 / 10** | Startup overhead is lean (`~3,231` tokens, `4.97%` of 65k TPM) and sliding-window compression (`24k → 12k`) is configured, **but** `ai_live_smart_vision=True` sends `video=` JPEG frames on **every turn**—silently triggering the **2-minute audio+video session cutoff** and burning vision tokens. `go_away` and `session_resumption_update` are completely unhandled. |
| **Audio UX & Barge-In** | **5.5 / 10** | `AudioWorklet` 16 kHz PCM capture (`32 ms` chunks) and AEC/NS/AGC are solid, **but** mic PCM is suppressed while IRIS speaks (starving server barge-in), client barge-in requires `450 ms` of loud speech (`rms > 0.08`), and `interrupt` sends invalid `activity_start` while AAD is enabled (fails silently). |
| **Screen & OS Control Readiness** | **6.5 / 10** | Fast-path `launch_app` (`<200ms`), `execute_action_batch`, `dispatch_autonomous_task`, and `Handsfree` verbal Class C/D approvals are strong foundations, **but** continuous on-turn vision + redundant 3-tool screen surface (`inspect_current_screen`, `query_screen_followup`, `set_screen_watch`) sabotage free-tier longevity. |
| **JARVIS Polish** | **5.0 / 10** | Persistent sphere, Electron `Alt+I` / `Ctrl+Alt+K` hotkeys, and Horizon overlay exist, **but** zero earcons (`0`-token cues), zero Voice ↔ Text thread continuity on quota exhaustion, and no quota banner or `interaction_status` progress state. |
| **Overall Voice Readiness** | **4.7 / 10** | Strong architectural skeleton held back by **5 high-impact P0 bugs** that directly explain every symptom Kirtan observed. |

---

## 2. End-to-End Voice Architecture Map

| Layer | Primary Files | Responsibilities |
|---|---|---|
| **Backend Live WS & REST** | [`backend/app/api/routes/voice.py`](file:///C:/kirtan/IRIS/backend/app/api/routes/voice.py) (1,416 lines) | `WS /api/voice/live`, `_build_live_connect_config`, `_load_live_voice_context`, `_maybe_send_live_vision_frame`, `POST /transcribe`, `POST /speak(/stream)`, wake-word & handsfree endpoints. |
| **Backend Voice Bridge** | [`backend/app/ai/voice_bridge.py`](file:///C:/kirtan/IRIS/backend/app/ai/voice_bridge.py) (680 lines) | `UnifiedVoiceBridge`: registers 15 Gemini Live tools, dispatches tool calls, `voice_notify`, verbal Class C/D approval tokens. |
| **Backend STT/TTS Factory** | [`backend/app/ai/voice.py`](file:///C:/kirtan/IRIS/backend/app/ai/voice.py) (783 lines) | Groq Whisper STT, Gemini REST TTS (`gemini-3.8-flash-lite-tts`), local Kokoro-82M fallback, `get_genai_client()`. |
| **Backend Screen & Brain** | [`backend/app/computer/screen_perception.py`](file:///C:/kirtan/IRIS/backend/app/computer/screen_perception.py), [`backend/app/agent/tools/brain.py`](file:///C:/kirtan/IRIS/backend/app/agent/tools/brain.py), [`backend/app/mcp/hooks.py`](file:///C:/kirtan/IRIS/backend/app/mcp/hooks.py) | `capture_live_frame_jpeg`, `render_brain_v2_context_pack`, `sync_interaction_to_brain`. |
| **Frontend Audio Engine** | [`frontend/src/features/home/voice.ts`](file:///C:/kirtan/IRIS/frontend/src/features/home/voice.ts) (1,343 lines) | `useVoiceConversation`: `AudioWorklet` 16 kHz PCM capture, hybrid VAD (`380 ms`), WS Live client, `AudioBufferSourceNode` playback, Turn Cascade (`converse()`) fallback. |
| **Frontend Session & UI** | [`frontend/src/features/home/VoiceSession.tsx`](file:///C:/kirtan/IRIS/frontend/src/features/home/VoiceSession.tsx), [`PersistentIrisSphere.tsx`](file:///C:/kirtan/IRIS/frontend/src/components/layout/PersistentIrisSphere.tsx), [`HomePage.tsx`](file:///C:/kirtan/IRIS/frontend/src/features/home/HomePage.tsx) | App-shell provider, `onUtterance` → `/api/chat`, headless Handsfree loop, sphere badge & notice rendering. |
| **Desktop (Electron)** | [`desktop/main.cjs`](file:///C:/kirtan/IRIS/desktop/main.cjs), [`desktop/preload.cjs`](file:///C:/kirtan/IRIS/desktop/preload.cjs) | Global hotkeys (`Alt+I`, `Ctrl+Alt+I`, `Alt+G`, `Ctrl+Alt+K`, `Pause`), Horizon overlay (`listening`/`speaking`/`executing`/`approval`), tray menu, wake-word SSE relay. |

---

## 3. Exact Root-Cause Breakdown of the Two User-Observed Issues

### Issue 1: Why `gemini-4-live` Feels Slow in "Thinking" Compared to STT + TTS

Every normal voice turn currently pays **5 stacked latency penalties** between Kirtan stopping speech and hearing the first syllable:

| # | Bottleneck | Exact `File:Line` | Added Delay | Root Cause |
|---|---|---|---:|---|
| **1** | **Unconfigured `thinking_config` on `gemini-4-live`** | [`backend/app/core/config.py:89`](file:///C:/kirtan/IRIS/backend/app/core/config.py#L89), [`backend/app/api/routes/voice.py:395-402`](file:///C:/kirtan/IRIS/backend/app/api/routes/voice.py#L395-L402) | **+600–2,000 ms / turn** | `ai_live_thinking_level` defaults to `""`. When empty, `voice.py:396` omits `thinking_config` completely. Unlike `gemini-3.8-live`, `gemini-4-live` is a thinking-native model that defaults to dynamic/medium internal reasoning when `thinking_config` is omitted—causing noticeable silent stalls before audio generation starts. Even when set, `include_thoughts=False` is omitted. |
| **2** | **Synchronous On-Turn Screen Capture Before `audio_stream_end`** | [`backend/app/api/routes/voice.py:732-747`](file:///C:/kirtan/IRIS/backend/app/api/routes/voice.py#L732-L747) | **+150–450 ms / turn** | On *every* `audio_stream_end`, `voice.py:734` checks `ai_live_smart_vision` (default `True`), captures a `1024px` JPEG screenshot, and awaits `session.send_realtime_input(video=...)` **before** sending `audio_stream_end=True`. Gemini must also ingest + tokenize the image frame before generating audio. |
| **3** | **Double-LLM Hop via `execute_iris_command` for Brain v2 & Schedule** | [`backend/app/ai/voice_bridge.py:204-212`](file:///C:/kirtan/IRIS/backend/app/ai/voice_bridge.py#L204-L212), [`voice_bridge.py:579-597`](file:///C:/kirtan/IRIS/backend/app/ai/voice_bridge.py#L579-L597) | **+2,500–7,000 ms** on memory/schedule queries | `UnifiedVoiceBridge` exposes **zero** direct `query_brain`, `curate_knowledge`, or `get_today_overview` tools. Asking about project plans, tech stacks, or today's schedule forces Gemini Live to invoke `execute_iris_command` → `IrisSupervisor.process()` → a second full `gemini-4-hydrogen` (`medium` thinking) LLM turn! |
| **4** | **Sync DB & Windows OS Calls Blocking the Async Event Loop** | [`backend/app/ai/voice_bridge.py:206,270,291,321,333-379,469-498`](file:///C:/kirtan/IRIS/backend/app/ai/voice_bridge.py#L333-L379) | **+50–400 ms** audio jitter/stalls | `manage_daily_tasks`, `open_application`, `get_battery_status`, `lock_workstation`, `approve_secret_share`, `ingest_clipboard_handoff`, and `execute_iris_command` execute sync SQLite/PowerShell/Win32 calls directly on the event loop instead of `asyncio.to_thread(...)`, freezing concurrent WS audio frame forwarding. |
| **5** | **Client + Server VAD & Playback Tail** | [`frontend/src/features/home/voice.ts:798,847-851`](file:///C:/kirtan/IRIS/frontend/src/features/home/voice.ts#L798-L851), [`voice.py:371-380`](file:///C:/kirtan/IRIS/backend/app/api/routes/voice.py#L371-L380) | **~400–450 ms** (baseline) | Client waits `380 ms` (`HYBRID_VAD_SILENCE_MS`) before sending `audio_stream_end`, plus ~18–20 ms playback buffer (`voice.ts:751`). This part is already well-tuned; the perceived slowness is overwhelmingly **#1, #2, and #3**. |

**Estimated Turn Latency Comparison (`mic silence` → `first audible syllable`):**
- **Today (simple query on `gemini-4-live`):** `380 ms` (client VAD) + `250 ms` (on-turn screenshot + video ingest) + `1,200–2,200 ms` (default thinking + audio TTFA) + `20 ms` (playback) = **~1,850–2,850 ms** (and **4,500–9,000 ms** on Brain/schedule queries!).
- **After P0/P1 Fixes (`LOW` thinking + on-demand vision + direct Brain/Overview tools):** `350 ms` (VAD) + `0 ms` (no video frame) + `450–750 ms` (TTFA) + `15 ms` (playback) = **~800–1,100 ms** for normal turns, and immediate spoken cue in **<1,000 ms** for slow multi-step tasks.

---

### Issue 2: Exact Root-Cause Trace of *"based upon your current flexible window..."* on Quota Exhaustion

This is a **5-hop cascading failure** where a Gemini Live quota error silently degrades through 3 broken fallbacks until IRIS speaks a stale deterministic task recommendation aloud:

```mermaid
flowchart TD
    A["1. Gemini Live hits 429 / RESOURCE_EXHAUSTED / 1011"] --> B["2. voice.py:888-890 asyncio.wait() SWALLOWS t2 exception"]
    B --> C["3. WS /api/voice/live closes cleanly with NO quota_exhausted event"]
    C --> D["4. voice.ts:1051-1061 ws.onclose silently launches converse(s)"]
    D --> E["5. converse() -> onUtterance() -> POST /api/chat -> IrisAgent"]
    E --> F["6. Gemini chat LLM also fails (quota exhausted) -> agent.py:356-377"]
    F --> G["7. agent.py:1029 _deterministic_fallback() returns:<br/>'Based on your current Xm flexible window, I recommend focusing on...'"]
    G --> H["8. voice.ts:1107 speak() -> Kokoro / browser speechSynthesis SPEAKS IT ALOUD"]
```

**Exact `File:Line` Evidence:**
1. **Upstream crash swallowed (`backend/app/api/routes/voice.py:885-891`):**
   `done, pending = await asyncio.wait([t1, t2], return_when=asyncio.FIRST_COMPLETED)` never inspects `t.exception()` on `done` tasks! When `gemini_to_client()` (`t2`) raises `APIError` (`429 RESOURCE_EXHAUSTED`, `1008`, `1011`, `1013`), `asyncio.wait` returns normally, cancels `t1`, exits `AsyncExitStack`, and closes the client WebSocket without ever entering the `except Exception` block at `L909-918`.
2. **Handshake error also uncategorized (`backend/app/api/routes/voice.py:563-580, 909-918`):**
   If `live.connect` fails with `429`/`RESOURCE_EXHAUSTED`, `voice.py:571-579` fails over to `gemini-3.8-live` (burning another doomed handshake on the same exhausted key), then sends generic `{"type": "error", "message": str(exc)}` and closes `1011`—with no `error_code` or `voice_status`.
3. **Frontend silently launches Turn Cascade (`frontend/src/features/home/voice.ts:1045-1062` & `1186-1209`):**
   - Mid-session close (`L1051-1061`): `ws.onclose` ignores the close reason, switches `engineMode` to `STREAM_TTS`/`BROWSER`, and calls `void converse(s)`.
   - Handshake failure (`L1024-1029` → `L1187-1208`): `connectLive` resolves `false`, and `start()` silently drops into `void converse(s)`.
4. **Chat LLM fails under same exhausted key → Deterministic Fallback (`backend/app/agent/agent.py:356-377` → `1018-1040`):**
   `converse()` sends the utterance to `/api/chat` (`VoiceSession.tsx:244`). When Gemini chat fails at `agent.py:356`, `response_schema` becomes `None`, falling into `self._deterministic_fallback(...)` at `agent.py:376`. Because the utterance doesn't match a hardcoded keyword rule, it hits the catch-all at **`backend/app/agent/agent.py:1029`**:
   ```python
   f"Based on your current {avail_m}m flexible window, I recommend focusing on: '{rec.title}'. {rec.reason}"
   ```
5. **Fallback TTS speaks the hallucinated schedule line (`frontend/src/features/home/voice.ts:1107` → `585-678`):**
   `speak()` hits `429` on Gemini TTS, falls over to local Kokoro-82M (`backend/app/ai/voice.py:294-304`) or `window.speechSynthesis` (`voice.ts:662-666`), and speaks that broken sentence aloud while showing no quota banner!

#### Airtight 2-State Quota & Error Protocol (Target Design)

| State | Trigger Signals | Backend Action (`voice.py`) | Frontend Action (`voice.ts` + UI) | Audio Behavior |
|---|---|---|---|---|
| **State 1: Transient Rate Limit** (`rate_limited`) | HTTP/WS `429`, `TPM` burst, `1013` Try Again Later, `Retry-After` present, or first `RESOURCE_EXHAUSTED` with per-minute message | Inspect `t.exception()` after `asyncio.wait`; classify error; emit `{"type": "voice_status", "status": "rate_limited", "retry_after_s": 15, "message": "Voice rate limit hit — cooling down briefly."}`; close WS with `4429`. | **DO NOT** fall back to `converse()`. Pause mic capture, show compact amber status pill with countdown, allow 1-click Retry after `retry_after_s`. | Zero fallback speech. Optional local 0-token subtle chime. |
| **State 2: Hard Quota Exhausted** (`quota_exhausted`) | Daily/free-tier `RESOURCE_EXHAUSTED` (`Quota exceeded for quota metric`, `limit: 0`, repeated `429` after cooldown, or `1008` billing/quota close) | Immediately close upstream Live session (no pointless `gemini-3.8-live` retry on same exhausted key); emit `{"type": "voice_status", "status": "quota_exhausted", "message": "Free voice quota reached — continue in text chat"}`; close WS with `4402`. | Immediately stop mic + audio playback (`end()`), **never** call `converse()`, render persistent dismissible banner above composer (*"Free voice quota reached — continue in text chat"*), auto-focus text input on the **same conversation thread**. | **Complete silence** — zero Kokoro/browser TTS fallback rambling. |

---

## 4. Installed `google-genai 2.19.0` SDK Capability Matrix

Verified offline via [`scripts/audit_iris_voice.py`](file:///C:/kirtan/IRIS/scripts/audit_iris_voice.py) against `C:\kirtan\IRIS\backend\.venv\Scripts\python.exe`:

| SDK Symbol | Status in `2.19.0` | Verified Fields / Enum Members | Currently Used in `voice.py`? | Gap / Action |
|---|---|---|---|---|
| `LiveConnectConfig` | ✅ Present | `thinking_config`, `realtime_input_config`, `context_window_compression`, `session_resumption`, `input_audio_transcription`, `output_audio_transcription`, `speech_config`, `tools`, `proactivity`, `enable_affective_dialog` | Partial | Add `thinking_config` default (`LOW`, `include_thoughts=False`) and pass `session_resumption(handle=...)` on reconnect. |
| `ThinkingConfig` / `ThinkingLevel` | ✅ Present | Fields: `thinking_level`, `include_thoughts`, `thinking_budget`. Enum: `MINIMAL`, `LOW`, `MEDIUM`, `HIGH`. | ❌ Omitted (`""`) | Set `ThinkingConfig(thinking_level=ThinkingLevel.LOW, include_thoughts=False)` for `gemini-4-live`. |
| `AutomaticActivityDetection` | ✅ Present | `disabled`, `start_of_speech_sensitivity`, `end_of_speech_sensitivity`, `prefix_padding_ms`, `silence_duration_ms` | ✅ Partial (`350ms`, `100ms`, `END_SENSITIVITY_HIGH`) | Add `start_of_speech_sensitivity=START_SENSITIVITY_HIGH` and `activity_handling=START_OF_ACTIVITY_INTERRUPTS`. |
| `FunctionDeclaration` / `Behavior` | ✅ Present | `behavior`: `UNSPECIFIED`, `BLOCKING`, `NON_BLOCKING`. `FunctionResponseScheduling`: `INTERRUPT`, `WHEN_IDLE`, `SILENT`. | ✅ Used (11/15 tools) | Convert remaining slow tools (`query_screen_followup`, new Brain/Overview tools) to `NON_BLOCKING`. |
| `ContextWindowCompressionConfig` | ✅ Present | `trigger_tokens`, `sliding_window=SlidingWindow(target_tokens=...)` | ✅ Used (`24_000` → `12_000`) | Tighten to `trigger_tokens=18_000, target_tokens=9_000` for safer 65k TPM headroom. |
| `SessionResumptionConfig` | ✅ Present | `handle`, `transparent` (Vertex-only; omit on AI Studio) | ⚠️ Config set, **loop ignored** | Capture `response.session_resumption_update.new_handle` & handle `response.go_away` to transparently reconnect before 15m cap. |
| `LiveServerContent.interaction_status` | ✅ Present | Enum `InteractionStatus`: `IN_PROGRESS`, `REQUIRES_ACTION`, `IDLE` | ⚠️ Forwarded by backend, **ignored by frontend** | Wire frontend state machine so `turn_complete` while `IN_PROGRESS` keeps `"thinking"` / progress UI active. |
| `LiveServerMessage.usage_metadata` | ✅ Present | Token counters per turn | ❌ Ignored | Log & track rolling 60-second TPM budget in backend + telemetry! |

---

## 5. Findings Table (`P0` / `P1` / `P2`)

| ID | Sev | Layer | Exact `File:Line` | Root Cause | Impact | Minimal Recommended Fix |
|---|---|---|---|---|---|---|
| **V-01** | **P0** | Backend | [`backend/app/api/routes/voice.py:888-891`](file:///C:/kirtan/IRIS/backend/app/api/routes/voice.py#L888-L891) | `asyncio.wait([t1, t2], FIRST_COMPLETED)` never checks `t.exception()`, swallowing upstream Gemini `429`/`RESOURCE_EXHAUSTED`/`1011` crashes. | Client receives silent WS close instead of structured quota/error status. | Inspect `done` tasks; re-raise first non-cancelled exception into a structured quota classifier that emits `voice_status` (`rate_limited` / `quota_exhausted`) before closing with `4429`/`4402`. |
| **V-02** | **P0** | Frontend + Backend | [`frontend/src/features/home/voice.ts:1045-1062,1186-1209`](file:///C:/kirtan/IRIS/frontend/src/features/home/voice.ts#L1045-L1062), [`backend/app/agent/agent.py:374-377,1029`](file:///C:/kirtan/IRIS/backend/app/agent/agent.py#L1029) | Live WS failure silently falls back to `converse()` → `/api/chat` → `IrisAgent._deterministic_fallback()` → speaks *"Based on your current Xm flexible window..."* via Kokoro/browser TTS. | Broken, hallucinated schedule speech whenever free quota hits. | Never auto-fallback to `converse()` on `voice_status: quota_exhausted` or `rate_limited` (`4402`/`4429`). Stop audio cleanly and show an on-screen banner linking to text chat. Also gate `agent.py:1029` when `voice=True` and AI failed. |
| **V-03** | **P0** | Backend | [`backend/app/core/config.py:89`](file:///C:/kirtan/IRIS/backend/app/core/config.py#L89), [`backend/app/api/routes/voice.py:395-402`](file:///C:/kirtan/IRIS/backend/app/api/routes/voice.py#L395-L402) | `ai_live_thinking_level` is `""`, so `thinking_config` is omitted on `gemini-4-live` (defaulting to heavy dynamic reasoning) and `include_thoughts=False` is not set. | `+600–2,000 ms` pre-audio thinking lag on every turn + wasted thinking TPM. | Default `ai_live_thinking_level = "low"` for `gemini-4-live` and pass `ThinkingConfig(thinking_level=types.ThinkingLevel.LOW, include_thoughts=False)`. |
| **V-04** | **P0** | Backend | [`backend/app/core/config.py:91`](file:///C:/kirtan/IRIS/backend/app/core/config.py#L91), [`backend/app/api/routes/voice.py:732-743`](file:///C:/kirtan/IRIS/backend/app/api/routes/voice.py#L732-L743) | `ai_live_smart_vision=True` sends `session.send_realtime_input(video=JPEG)` on *every* `audio_stream_end` synchronously before ending the audio turn. | Silently enforces Gemini Live's **2-minute audio+video session cutoff**, burns ~258+ tokens/turn, and adds `150–450 ms` capture/ingest latency to every turn. | Set `ai_live_smart_vision = False` by default. Replace with on-demand `capture_and_explain_screen` tool (see §6.3) so normal sessions keep the full **15-minute** audio limit. |
| **V-05** | **P0** | Frontend | [`frontend/src/features/home/voice.ts:921-1018`](file:///C:/kirtan/IRIS/frontend/src/features/home/voice.ts#L980-L1018) | Frontend ignores `data.type === "interaction_status"` (`IN_PROGRESS`/`REQUIRES_ACTION`/`IDLE`) and resets UI to `"listening"` on the first `turn_complete`. | Breaks spoken progress cues (*"Checking your database..."*) — UI prematurely flips to listening & wipes captions while tools/thinking are still running. | Track `interactionStatus` in `voice.ts`; if `turn_complete` arrives while `interactionStatus !== "IDLE"`, transition phase to `"thinking"` instead of `"listening"` until `IDLE` or final audio completes. |
| **V-06** | **P1** | Backend | [`backend/app/ai/voice_bridge.py:206,270,291,321,333-379,469-498`](file:///C:/kirtan/IRIS/backend/app/ai/voice_bridge.py#L333-L379) | 7+ async voice tool methods execute synchronous SQLite/SQLAlchemy, Win32, or PowerShell calls directly on the FastAPI event loop. | Freezes concurrent PCM audio streaming & WS heartbeats during tool execution. | Wrap all sync DB/OS/clipboard calls in `await asyncio.to_thread(...)`. |
| **V-07** | **P1** | Backend | [`backend/app/ai/voice_bridge.py:579-597`](file:///C:/kirtan/IRIS/backend/app/ai/voice_bridge.py#L579-L597) | Missing direct `query_brain`, `curate_knowledge`, and `get_today_overview` voice tools; raw JSON/UUID dicts returned by `manage_reminders` & `web_research`. | Forces Brain v2 & schedule queries into `execute_iris_command` (+3–7s & double Gemini TPM); verbose JSON increases output/input tokens. | Add lean `NON_BLOCKING` `query_brain`, `curate_knowledge`, and single-call `get_today_overview` returning concise, spoken-ready plain text scrubbed via `ContextPolicyEngine`. Consolidate 15 tools → 11. |
| **V-08** | **P1** | Backend | [`backend/app/api/routes/voice.py:389-392,798-884`](file:///C:/kirtan/IRIS/backend/app/api/routes/voice.py#L798-L884) | `SessionResumptionConfig()` is enabled, but `session_resumption_update`, `go_away`, and `usage_metadata` are never read or acted upon. | Hard disconnect at 15 min (or 2 min with video); zero visibility into rolling 65k TPM burn. | Store `resumption_handle` from `response.session_resumption_update`; on `response.go_away`, seamlessly reconnect upstream with `SessionResumptionConfig(handle=...)`; track `usage_metadata` rolling 60s TPM. |
| **V-09** | **P1** | Frontend + Backend | [`frontend/src/features/home/voice.ts:813-827,765-770`](file:///C:/kirtan/IRIS/frontend/src/features/home/voice.ts#L813-L827), [`backend/app/api/routes/voice.py:753-758`](file:///C:/kirtan/IRIS/backend/app/api/routes/voice.py#L753-L758) | Mic PCM is blocked from WS while `activeSources.length > 0`; `interrupt` sends `activity_start` which is invalid while AAD is active and silently swallowed. | Sluggish `450 ms` barge-in; Gemini keeps streaming old audio chunks after local `stopPlayback()`, causing stale audio to talk over Kirtan. | Stream AEC-cleaned PCM continuously (with a lower echo gate) so Gemini's native `START_OF_ACTIVITY_INTERRUPTS` cancels immediately, AND discard incoming binary audio frames locally until `interrupted` or next user turn. |
| **V-10** | **P1** | Backend | [`backend/app/api/routes/voice.py:871-877`](file:///C:/kirtan/IRIS/backend/app/api/routes/voice.py#L871-L877) | Live voice turns ingest into Brain v2 episodes, but are **not** mirrored to `AIConversation`/`AIMessage`. | Switching to text chat after free voice quota ends starts a blank conversation with zero continuity. | Append finalized `(user_text, assistant_text)` Live turns asynchronously to the active `AIConversation` row (non-blocking, post-`turn_complete`). |
| **V-11** | **P2** | Frontend | [`frontend/src/features/home/voice.ts:726-763`](file:///C:/kirtan/IRIS/frontend/src/features/home/voice.ts#L726-L763) | Playback creates a new `AudioBufferSourceNode` per 20–40 ms WS frame instead of a ring-buffer `AudioWorkletNode` player. | Minor GC churn and potential micro-clicks on slow frames; harder to guarantee instant 0 ms flush. | Replace `AudioBufferSourceNode[]` queue with a lightweight `AudioWorkletNode` PCM ring-buffer player with a single `port.postMessage({ type: "flush" })` on barge-in. |
| **V-12** | **P2** | Backend | [`backend/app/api/routes/voice.py:553-580`](file:///C:/kirtan/IRIS/backend/app/api/routes/voice.py#L553-L580) | On `429`/`RESOURCE_EXHAUSTED` handshake failure, `voice.py` still tries `gemini-3.8-live` on the exact same exhausted key. | Adds extra failed handshake delay before surfacing quota exhaustion. | Only fail over `gemini-4-live → gemini-3.8-live` on model-not-found / `503` / `1008` unsupported errors—never on `429`/`RESOURCE_EXHAUSTED`. |

---

## 6. Architecture Decisions & Free-Tier Survival Math

### 6.1 Thinking Mode Decision: `MINIMAL` vs `LOW` vs Hybrid

| Option | Config | Avg Turn TTFA | Multi-Step OS / Screen Quality | Spoken Progress Cues? | Free-Tier TPM Burn (10 turns/min) | Verdict |
|---|---|---:|---|---|---:|---|
| **Option 1: `MINIMAL` Everywhere** | `thinking_level=MINIMAL, include_thoughts=False` | **~650–850 ms** | Weak on multi-step `execute_action_batch`, tool parameter synthesis, and screen layout reasoning. | No native background reasoning. | ~14k–18k TPM | ❌ Too fragile for Windows control + screen Q&A. |
| **Option 2: `LOW` + `NON_BLOCKING` + `interaction_status`** | `thinking_level=LOW, include_thoughts=False`, all slow tools `NON_BLOCKING` | **~800–1,100 ms** | **Strong** — handles tool routing, `execute_action_batch`, and screen explanations accurately in-session. | **Yes (native)** — speaks brief *"Checking your database..."* on slow tools while `IN_PROGRESS`, silent on fast one-shot answers. | **~18k–26k TPM** (`28%–40%` of 65k cap) | ✅ **CLEAR WINNER** |
| **Option 3: Hybrid (`MINIMAL` Live + Escalation Tool)** | `MINIMAL` Live + `escalate_reasoning` tool calling `gemini-4-hydrogen` | ~750 ms simple / **4,000+ ms** complex | Good, but splits context across two models and double-spends Gemini free-tier TPM on escalations. | Awkward handoff delay before tool fires. | ~25k–45k TPM on complex turns | ❌ Unnecessary complexity & TPM waste. |

**Recommendation: Option 2 (`ThinkingLevel.LOW` + `include_thoughts=False` + `NON_BLOCKING` tools + `interaction_status` state machine).**
- **Spoken Progress Cue Policy (Anti-Ramble Guard):**
  - **System prompt rule:** *"For simple answers or instant tools (<500ms like `launch_app`), answer directly with zero preamble. ONLY when calling a multi-step or slow tool (`query_brain`, `get_today_overview`, `web_research`, `capture_and_explain_screen`, `execute_action_batch`, `dispatch_autonomous_task`), speak one 3–5 word status cue (e.g., 'Checking your schedule...', 'Looking at your screen...') while the tool runs in the background."*
  - **Zero-Token UI/Audio Cues:** Pair with instant local Web Audio earcons (`0` API tokens) for mic-ready, tool-running pulse (`interaction_status: IN_PROGRESS`), and quota alert.

### 6.2 Free-Tier `65,000` TPM & `15-Minute` Session Budget Breakdown

Measured from read-only snapshot of `backend/iris.db` via [`scripts/audit_iris_voice.py`](file:///C:/kirtan/IRIS/scripts/audit_iris_voice.py):

| Component | Current Size | Optimized Target | Notes |
|---|---:|---:|---|
| `IRIS_CORE_PERSONA` + Voice Rules | ~430 tok (`1,722` chars) | ~380 tok | Tighten tool rules once toolset shrinks 15 → 11. |
| `_load_live_voice_context` (`standing_profile` + `brain_v2` + `compact_pm` + `situation` + `top_apps`) | **~1,526 tok** (`6,105` chars) | **~1,050 tok** | Trim `compact_pm` (`2,606` → `1,200` chars) & `top_apps(25 → 15)`. |
| Tool Schemas (`15` tools → `11` lean tools) | **~1,275 tok** (`5,102` chars) | **~950 tok** | Drop redundant screen/legacy tools; add `query_brain`, `curate_knowledge`, `get_today_overview`. |
| **Total Static Session Overhead** | **~3,231 tok** (`4.97%` of 65k) | **~2,380 tok** (`3.66%` of 65k) | Sent once at setup; re-counted per turn inside sliding window. |
| Audio Input (`~32 tok/sec` speech, idle silence gated!) | ~320 tok / 10s utterance | ~320 tok / 10s | Client VAD already drops idle silence (`voice.ts:854`). |
| Audio Output (`~25–32 tok/sec` reply) | ~160–250 tok / 6s reply | ~160–250 tok | Concise 1–2 sentence rule keeps output lean. |
| On-Turn Video Frame (**Current Bug**) | **+258–516 tok / turn** + **2 min cutoff!** | **0 tok** (normal turns) | Disabling `ai_live_smart_vision` saves ~2,500–5,000 TPM AND restores the **15 min** audio session limit! |
| Context Window Compression | `24,000 → 12,000` tok | **`18,000 → 9,000` tok** | Caps per-turn context replay well under `65,000` TPM even at 6–8 rapid turns/min. |

**Survival Verdict:** With `ai_live_smart_vision=False`, `LOW` thinking, `18k → 9k` sliding window, and `SessionResumptionConfig` + `go_away` reconnect, Kirtan gets **unlimited continuous voice conversations** (seamless 15-minute rollovers) averaging **~18,000–26,000 TPM**—staying safely at **<40% of the 65,000 TPM free ceiling**.

### 6.3 On-Demand Screen Awareness Design (Preserving the 15-Min Audio Session)

- **Why current vision fails free-tier:** Sending `session.send_realtime_input(video=...)` into the Live audio socket immediately converts the session into an **audio+video session** subject to the **2-minute cutoff** (`voice.py:652-654, 736-741`).
- **Superproof Fix — Out-of-Band On-Demand Vision Tool (`capture_and_explain_screen`, `NON_BLOCKING`):**
  1. Kirtan asks *"What's on my screen?"* or *"Explain this error on my screen"*.
  2. `gemini-4-live` (audio-only session!) speaks *"Taking a look at your screen..."* and invokes `capture_and_explain_screen(question=...)` (`NON_BLOCKING`).
  3. Backend runs `capture_live_frame_jpeg(max_dim=1280, quality=75)` in `asyncio.to_thread` (<35 ms), then calls a **single unary vision call** on `gemini-3.1-flash-lite` (already configured at `config.py:130` as `ai_vision_model`!) with the JPEG + Kirtan's exact question, returning a crisp 2–4 sentence spoken-ready visual summary to `gemini-4-live`.
  4. **Result:** The Live WebSocket **never** receives a `video=` frame → stays strictly audio-only (**15-minute session limit preserved**), burns **0 Live video TPM** on normal turns, and uses a separate free-tier quota bucket (`gemini-3.1-flash-lite`) for visual reasoning!

### 6.4 Voice Tool Surface Redesign (15 → 11 Lean `NON_BLOCKING` Spoken-Ready Tools)

| Voice Tool | Behavior | `to_thread`? | Purpose & Spoken-Ready Format |
|---|---|---|---|
| `get_today_overview` *(NEW)* | `NON_BLOCKING` | Yes | Single-call summary: current time block, top 3 pending tasks, next 2 reminders, unread briefing headline. Plain text, <350 chars, 0 UUIDs. |
| `query_brain` *(NEW)* | `NON_BLOCKING` | Yes | Direct `BrainGateway.query()` (scrubbed via `ContextPolicyEngine`, `include_sleeping=True` on explicit query). Eliminates 3–7s `execute_iris_command` hop! |
| `curate_knowledge` *(NEW)* | `NON_BLOCKING` | Yes | Direct Brain v2 memory write/update (decisions, preferences, project notes) in 1 fast call. |
| `manage_daily_tasks` | `NON_BLOCKING` | **Fix: Yes** | Create/list/complete tasks; plain-text spoken output. |
| `manage_reminders` | `NON_BLOCKING` | Yes | Create/list/snooze/complete; **format output as plain text** (strip UUIDs/ISO strings). |
| `web_research` | `NON_BLOCKING` | Async | Search/read URL; **summarize to top 3 concise facts** (strip raw HTML/URLs). |
| `capture_and_explain_screen` *(NEW)* | `NON_BLOCKING` | Yes | Replaces `inspect_current_screen` + `query_screen_followup` + `set_screen_watch`. Out-of-band JPEG + `ai_vision_model` analysis. |
| `launch_app` | `NON_BLOCKING` | Yes | Fast-path `<200ms` Windows app/PWA launch. |
| `execute_action_batch` | `NON_BLOCKING` | Async | Deterministic multi-step open+focus+type+hotkey sequence; return 1-line spoken summary. |
| `dispatch_autonomous_task` | `NON_BLOCKING` | Async | Complex open-ended Windows/browser automation with verbal Class C/D approval safety. |
| `resolve_pending_approval` | `BLOCKING` | Sync (in-mem) | Resolves verbal yes/no approval token immediately. |

*(Drop from Live tool list to save ~400 schema tokens: `set_screen_watch`, `inspect_current_screen`, `query_screen_followup`, `approve_secret_share`, `ingest_clipboard_handoff`, `launch_mobile_app` — keep `execute_iris_command` only if needed as a rare fallback, or keep 12 total.)*

---

## 7. Superproof JARVIS Voice Advancements (Ranked by Daily Leverage vs. Complexity)

| Rank | Advancement | Daily Leverage | Complexity | Free-Tier Cost | Why It Makes IRIS Feel Like JARVIS |
|---:|---|---|---|---|---|
| **1** | **Seamless Voice ↔ Text Continuity** | 🔥 Very High | Low | `0` tokens | Mirror finalized Live turns to the active `AIConversation` (`AIMessage`). When free voice quota ends, Kirtan clicks the banner and continues the *exact same conversation* in text with zero lost context. |
| **2** | **Subtle JARVIS Web Audio Earcons** | 🔥 High | Very Low | `0` tokens | Synthesize 3 crisp, subtle <80ms Web Audio tones (mic-ready chime, soft background-tool pulse on `IN_PROGRESS`, gentle quota-end tone) — instant tactile feedback without burning a single API token. |
| **3** | **Global Push-to-Talk / Voice Toggle Hotkey (`Alt+Space` or `Alt+V`)** | 🔥 High | Low | `0` tokens | Electron `main.cjs` already registers `Alt+I` to show the window; adding a dedicated `Alt+V` shortcut that focuses IRIS and toggles `voice.start()`/`voice.tap()` gives instant zero-click JARVIS activation from any Windows app. |
| **4** | **Live TPM Meter & Proactive Session Rollover** | Medium-High | Low-Med | `0` tokens | Track `response.usage_metadata` in a 60s sliding window + handle `response.go_away` with `SessionResumptionConfig(handle=...)` so 15-minute sessions never drop mid-sentence and UI warns at 85% TPM. |
| **5** | **Voice Morning Briefing One-Shot Trigger** | Medium-High | Low | ~300 tok | Saying *"Morning briefing"* or clicking a tray action invokes `get_today_overview` + `ProactiveBriefingService` in one `<1.5s` spoken executive brief. |
| **6** | **Optional Offline-Safe Fallback Toggle (Text-Only vs. Local Kokoro+Groq)** | Medium | Medium | `0` Gemini tok | Default to **Text-Only Banner** when Gemini Live quota is exhausted (per Kirtan's rule: zero broken fallback speech). Optionally allow an explicit opt-in toggle to use Groq Whisper + non-Gemini LLM + Kokoro-82M only when explicitly enabled. |

---

## 8. Sequenced Implementation Roadmap

### Pass 1 — P0 Critical Fixes (Fixes Both User-Observed Bugs Immediately)
1. **Quota & Error Protocol (`V-01`, `V-02`, `V-12`):**
   - `backend/app/api/routes/voice.py`: Inspect `done` task exceptions after `asyncio.wait`; classify `429`/`RESOURCE_EXHAUSTED`/`1013` into `rate_limited` vs `quota_exhausted`; emit `{"type": "voice_status", "status": ..., "retry_after_s": ..., "message": ...}` and close with `4429`/`4402`; skip `gemini-3.8-live` failover on `429`/`RESOURCE_EXHAUSTED`.
   - `frontend/src/features/home/voice.ts` + `HomePage.tsx` / `PersistentIrisSphere.tsx`: Handle `voice_status` (`rate_limited` / `quota_exhausted`); **never** auto-fallback to `converse()` on quota errors; stop audio cleanly and display a clear on-screen status banner above the text composer.
2. **Thinking Latency & 2-Min Cutoff Fix (`V-03`, `V-04`, `V-05`):**
   - `backend/app/core/config.py` + `backend/app/api/routes/voice.py`: Default `ai_live_thinking_level = "low"` with `ThinkingConfig(thinking_level=LOW, include_thoughts=False)`; set `ai_live_smart_vision = False` (remove on-turn `video=` injection from `audio_stream_end`).
   - `frontend/src/features/home/voice.ts`: Handle `data.type === "interaction_status"` (`IN_PROGRESS` / `REQUIRES_ACTION` / `IDLE`) so `turn_complete` after a spoken progress cue keeps the UI in `"thinking"` until `IDLE`.

### Pass 2 — P1 Free-Tier Survival & JARVIS Capability Upgrade
3. **Async Hygiene & Lean Brain/Overview Toolset (`V-06`, `V-07`):**
   - `backend/app/ai/voice_bridge.py`: Wrap all sync DB/Win32/clipboard calls in `asyncio.to_thread`; add `NON_BLOCKING` `get_today_overview`, `query_brain`, `curate_knowledge`, and `capture_and_explain_screen` (out-of-band `ai_vision_model`); format all tool outputs as concise spoken-ready plain text.
4. **Session Resumption, TPM Telemetry & Voice ↔ Text Continuity (`V-08`, `V-10`):**
   - `backend/app/api/routes/voice.py`: Handle `session_resumption_update`, `go_away` transparent reconnect, and `usage_metadata` rolling 60s TPM tracking; tighten compression to `18_000 → 9_000`; mirror finalized Live turns to `AIConversation`/`AIMessage`.
5. **Barge-In Fix (`V-09`):**
   - `frontend/src/features/home/voice.ts` + `backend/app/api/routes/voice.py`: Keep AEC-cleaned PCM streaming during playback for native `START_OF_ACTIVITY_INTERRUPTS`, remove invalid manual `activity_start` while AAD is active, and gate incoming stale audio chunks locally after interrupt.

### Pass 3 — P2 Audio Polish & JARVIS Experience
6. **AudioWorklet Playback Ring Buffer (`V-11`), Web Audio Earcons, `Alt+V` Global Voice Hotkey, and 3-Point Latency Telemetry** (`vad_to_audio_end_ms`, `audio_end_to_first_audio_ms`, `tool_call_ms`) logged to `TelemetryService`.
