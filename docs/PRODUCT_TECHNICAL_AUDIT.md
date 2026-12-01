# IRIS — Principal Product Manager & Staff Systems Architecture Audit

> **Audit Date**: 2026-11-29  
> **Repository**: `IRIS` (Backend FastAPI + SQLAlchemy, Frontend React 18 / Vite 6 / Tailwind 4 / TanStack Query / Zustand, Desktop Electron 33)  
> **Operating Bar**: Make IRIS faster, sharper, simpler, and more reliable as a daily driver for a single operator managing **College**, **Internship**, **Startup (Strategic Priority)**, and **Personal**—strictly honoring **Progress > Activity** and **Gemini AI Studio free-tier quotas**.

---

## Executive Summary & Top 5 Product / Technical Bottlenecks

1. **Serverless / Cross-Platform Import Crash (`app/computer/*`)**:
   - `backend/app/computer/gui_ops.py`, `screen_perception.py`, and `native_ops.py` execute unconditional top-level Windows-only imports and Win32 bindings (`import pyautogui`, `import pyperclip`, `import mss`, `import win32con`, `import win32gui`, `ctypes.windll.user32`). Because `app/agent/tools/__init__.py` eagerly imports `computer_tools`, importing `app.main` or `app.agent` on Vercel serverless (`api/requirements.txt`), Docker, or Linux crashes immediately at import time (breaking 35 backend test modules on non-Windows hosts as well).
2. **AI Quota Burn, Broken Routing & Deprecated Tool Debt**:
   - `backend/app/agent/agents/notification.py:39` references undefined `settings.ai_default_model` (`AttributeError` at runtime).
   - `backend/app/agent/tools/coding.py` (`StartAutonomousCodingTool`, `GetCodingTaskStatusTool`, `ListCodingTasksTool`) still targets deprecated `autonomous_coder_service.py` (which tries to import nonexistent `google.antigravity.Agent` and was deprecated with HTTP 410 at `/api/coding/tasks`).
   - `backend/app/core/config.py` defaults main reasoning agents to `gemini-3.1-flash-lite` instead of `gemini-3.8-flash` (which supports free Gemini context caching for multi-step reasoning/tool workflows), leaves `ai_router_model="groq:qwen/qwen3.8-27b"` with **no Gemini fallback** when `GROQ_API_KEY` is absent (silently disabling System-1 routing and pushing every turn into the 100+ tool orchestrator), and still carries legacy `gemma-4-31b-it` / `gemini-2.5-flash` fallback remnants in `factory.py`, `providers/gemini.py`, and `ai/health.py`.
   - `OpenAICompatibleProvider` retries HTTP `429` inside primary and again inside each fallback backend, risking free-tier retry storms instead of failing fast across distinct Gemini model quota buckets (`gemini-3.8-flash` -> `gemini-3.5-flash-lite` -> `gemini-3.1-flash-lite`).
3. **Gemini Live Voice Token Bloat & Client Capture Leaks**:
   - `backend/app/api/routes/voice.py` configures `types.LiveConnectConfig` **without** `context_window_compression` (sliding window), `session_resumption(transparent=True)`, or `explicit_vad_signal=True`—causing long voice sessions to bloat audio tokens and lose continuity on reconnects. It also executes synchronous DB queries (`build_situation`, `build_personal_model`) on the async event loop, risks `UnboundLocalError` on `user` if DB init fails, and drops client `interrupt` events (`pass`).
   - `frontend/src/features/home/voice.ts` never checks `if (s.paused) return;` inside `processor.onaudioprocess`, continuously streaming silent PCM frames to Gemini Live even when the user pauses the mic, and hardcodes `loudCount * 50` despite a 4096-sample buffer (~85 ms at 48 kHz).
4. **Backend N+1 Queries, Blocking Sync I/O & Stale Context Cache**:
   - `priority_engine.py:rank_tasks()` executes an N+1 SQL query (`db.query(Goal).filter(Goal.id == task.goal_id).first()`) for every ranked task (up to 100 roundtrips on Supabase per `/intelligence/today` or chat context build).
   - `situation.py:_today_schedule()` lazy-loads `TimeBlock.task` inside a loop (N+1); `routes/coworkers.py:list_coworkers()` executes a separate `CoworkerTask` query per coworker (N+1).
   - `routes/mesh.py` runs synchronous `subprocess.run` (up to 120s timeout) and `time.sleep` directly inside `async def execute_laptop_terminal` and `launch_remote_application`, blocking the FastAPI event loop (and live voice/wake-word sockets).
   - `_USER_CONTEXT_CACHE` (60s TTL on remote PostgreSQL) is only invalidated inside `agent.py`; REST mutations via tasks, goals, schedule, habits, workouts, and finance routes leave IRIS's conversational context stale for up to 60 seconds.
5. **Frontend Bundle Weight, Render Thrash & Home "Progress > Activity" Gaps**:
   - Baseline production entry chunk `index-*.js` is **453.29 kB** (gzip **137.48 kB**) because `IrisOSStage.tsx` statically imports all 5 lenses (`StudioLens`, `HorizonLens`, `FleetLens`, `VaultLens`), `AppShell.tsx` statically imports `SettingsOverlay` and `AgyDrawer`, and `StudioLens.tsx` statically imports `screenCapture.ts` (triggering Vite chunk-splitting warnings).
   - Broad `useLensStore()` destructuring in `IrisOSStage`, `PersistentIrisSphere`, `IrisTopHUD`, `IrisBottomHUD`, `SettingsOverlay`, `ProductivityHomePage`, `StudioLens`, `HorizonLens`, `FleetLens`, and `VaultLens` causes unnecessary re-renders across the shell on every UI toggle.
   - `IrisSphere.tsx` allocates ~48 radial gradients per frame at 60 fps continuously—even when `document.hidden` is true or `prefers-reduced-motion` is enabled—while `PersistentIrisSphere.tsx` animates layout properties (`left`, `bottom`) instead of GPU-composited `transform`.
   - `hooks/queries.ts:useInvalidateAll()` calls `qc.invalidateQueries()` with no filter on every task/goal/focus/startup click, causing full-app refetch storms. `useSendMessage()` triggers `remember()` even on deterministic fast-paths and fires 18 invalidations even on read-only Q&A turns.
   - **PM / UX Gaps**: `ProductivityHomePage` omits the deterministic *"What should I do right now?"* recommendation (`useRecommendation`) and **Startup Strategic Priority** outcome metrics (*Progress > Activity*), instead showing a hardcoded static "Knowledge Vault" card; `VaultLens` renders blank when `vaultTab === "vault"`; `IrisTopHUD` `Alt+1..5` hotkeys update store without updating URL route; `AppShell` `iris-auto-voice` targets wrong `aria-label` (`"Talk to IRIS"` instead of the sphere button).

---

## Prioritized Backlog

### P0 — Bugs, Broken Wiring, Latency & Quota Killers (Implement Now)
- **P0-1**: Guard Windows-only / optional desktop dependencies (`pyautogui`, `pyperclip`, `mss`, `PIL`, `win32con`, `win32gui`, `ctypes.windll`, `websockets`) in `backend/app/computer/{gui_ops,screen_perception,native_ops,browser_ops}.py` so `app.main` and `app.agent` load cleanly in serverless/Linux/CI while remaining 100% identical on Windows.
- **P0-2**: Fix `backend/app/agent/agents/notification.py` undefined `settings.ai_default_model` crash; add `ai_notification_model` (defaulting to `gemini:gemini-3.5-flash-lite`) in `config.py`.
- **P0-3**: Rewire `backend/app/agent/tools/coding.py` (`StartAutonomousCodingTool`, `GetCodingTaskStatusTool`, `ListCodingTasksTool`) away from deprecated `autonomous_coder_service.py` to the reviewed `CodingProject` + `CodingTaskRecord` workflow (`awaiting_approval` state, isolated Git worktree branch metadata).
- **P0-4**: Align Gemini AI Studio free-tier model defaults & fallbacks across `config.py`, `ai/factory.py`, `ai/providers/gemini.py`, `ai/providers/openai_compatible.py`, `ai/health.py`, and `agent/supervisor.py`:
  - Main reasoning/tool workflows (`ai_model`, `ai_orchestrator_model`, `ai_operator_model`, `ai_planner_model`, `ai_bubba_model`): `gemini-3.8-flash` with fallback `gemini-3.5-flash-lite` -> `gemini-3.1-flash-lite`.
  - Fast routing, extraction, scribe/notification, vision: `gemini-3.5-flash-lite` / `gemini-3.1-flash-lite`.
  - Voice live: `gemini-3.8-live`.
  - Keep `gemma-4-31b` off latency-sensitive Google Developer endpoints and remove stale `gemini-2.5-flash` / `gemma-4-31b-it` fallback remnants.
  - Fix `supervisor.route_intent_async()` to automatically fall back to Gemini (`gemini-3.5-flash-lite`) when `ai_router_model` is `groq:...` and `GROQ_API_KEY` is unset, and pass `reasoning_effort="none"` on Gemini router calls.
  - Prevent 429 retry storms: fast-failover across fallback models on HTTP 429 (skip sleeping inside rate-limited primary when a fallback model exists; keep bounded jittered retry when no fallback exists).
  - Add optional Gemini 3.8 Flash explicit context caching helper (`GeminiProvider` cache manager with safe fallback when payload < minimum cacheable tokens or unsupported).
- **P0-5**: Upgrade Gemini Live voice session in `backend/app/api/routes/voice.py` and `frontend/src/features/home/voice.ts`:
  - Add `ContextWindowCompressionConfig(sliding_window=SlidingWindow(...))`, `SessionResumptionConfig(transparent=True)`, and `explicit_vad_signal=True` (with graceful SDK compatibility guard).
  - Offload sync DB situation/personal-model snapshot in `/api/voice/live` via `asyncio.to_thread(...)` and fix `user` uninitialized edge case.
  - Fix `voice.ts` to stop streaming PCM frames when `s.paused === true`, compute barge-in duration from actual audio buffer duration instead of hardcoded `50ms`, and forward `audio_stream_end` / clean interrupt handling.
- **P0-6**: Eliminate N+1 SQLAlchemy queries (`priority_engine.py:rank_tasks`, `situation.py:_today_schedule`, `routes/coworkers.py:list_coworkers`), offload blocking sync subprocess calls in `routes/mesh.py` (`execute_laptop_terminal`, `launch_remote_application`) via `asyncio.to_thread`, and wire `invalidate_user_context_cache(user_id)` across REST mutation services (`task_service`, `goal_service`, `habit_service`, `workout_service`, `finance_service`, `routes/schedule`).

### P1 — High-Impact UX Clarity, Tool-Calling Accuracy, Render & Bundle Wins (Implement Now)
- **P1-1**: Tighten overlapping tool schemas & `AgentHarness` efficiency:
  - Deduplicate/trim verbose tool schemas where safe and ensure `GeminiProvider` + `AgentHarness` preserve `thought_signature`, enforce `RequestDeadline`, and cap unnecessary tool list bloat in `orchestrator_registry` / `BaseSubAgent`.
- **P1-2**: Upgrade `ProductivityHomePage.tsx` to directly answer all 4 daily questions (*Progress > Activity*):
  - Surface deterministic **"Right Now" Recommendation** (`useRecommendation`) with 1-click Focus Sprint on the recommended task, source badge (`DETERMINISTIC` / `AI`), and honest loading/error states (never falsely showing "All urgent priorities cleared" while loading or offline).
  - Replace hardcoded static "Knowledge Vault" card with live **Startup Pipeline (Strategic Priority)** outcomes card (`useStartupAnalytics`: leads, replies, meetings, customers) + live links to Approvals & Vault.
  - Make pending approvals in Home directly clickable to Fleet.
- **P1-3**: Fix `VaultLens.tsx` blank tab when `vaultTab === "vault"` (map `"vault"` cleanly to `KnowledgePage` Vault view or tab parity), unify coworker/approval query keys across `Home`, `Studio`, `TopHUD`, and `Fleet` (sharing TanStack Query cache so approving an action updates all surfaces immediately), and remove hardcoded `"4"` specialist counts in `FleetLens.tsx`.
- **P1-4**: Code-split heavy lenses and overlays (`StudioLens`, `HorizonLens`, `FleetLens`, `VaultLens`, `SettingsOverlay`, `AgyDrawer`) via `React.lazy()` and switch `StudioLens.tsx` to dynamic `import("@/lib/screenCapture")` (eliminating Vite static/dynamic warning and fixing `URL.createObjectURL` leak + O(N²) base64 loop).
- **P1-5**: Fix broad Zustand `useLensStore()` selectors across all layout/lens components to atomic selectors.
- **P1-6**: Optimize `IrisSphere.tsx` and `PersistentIrisSphere.tsx`:
  - Cache pre-rendered specular bead sprite offscreen instead of creating ~48 radial gradients per frame.
  - Pause `requestAnimationFrame` when `document.hidden` is true, render once when `prefers-reduced-motion` is enabled, and throttle idle (`phase === "off"`) frame rate to ~24 fps (full 60 fps when active).
  - Replace layout-thrashing `left`/`bottom` transitions in `PersistentIrisSphere.tsx` with compositor-only `transform` transitions.
- **P1-7**: Replace global `useInvalidateAll()` nuke in `hooks/queries.ts` with targeted domain invalidation helpers (`invalidateProductivity()`, `invalidateStartup()`, `invalidateSchedule()`, etc.), skip `chatApi.remember()` on `fast_path` turns, and skip mutating-domain invalidations when `actions_taken` is empty.

### P2 — Low-Risk Polish & Cross-Surface Alignment (Implement Now)
- **P2-1**: Fix `IrisTopHUD.tsx` `Alt+1..5` hotkeys to also navigate to `/` (`handleSelectLens`), remove duplicate `Ctrl/Cmd+K` listener (keep single source in `AppShell.tsx`), remove hardcoded fallback model string `"gemini-3.1-flash-lite"` and hardcoded secret `"iris_colab_secret_2026"` from `IrisTopHUD.tsx`.
- **P2-2**: Fix `AppShell.tsx` `onAutoVoice` selector to match `PersistentIrisSphere`'s actual button (`button[data-iris-voice-trigger="true"]`).
- **P2-3**: Harden `desktop/main.cjs`:
  - Avoid duplicate `checkUrl` calls in watchdog loop and avoid stacking `wakeStreamRetryTimer` timers.
  - Match Daylight ground color (`#f8fafb`) on `BrowserWindow` `backgroundColor`.
  - Send `X-Computer-Auth-Token` consistently on kill-switch HTTP dispatch (while keeping atomic sentinel file primary) and strip `host` header cleanly when proxying `iris://app/api/*`.
- **P2-4**: Add missing composite DB index definitions on high-frequency filter patterns (`Task(user_id, status, deadline)`, `TimeBlock(user_id, start_time, end_time)`) in SQLAlchemy models (non-breaking declarative index metadata).

### Deferred (Explicitly Skipped & Why)
- **Full Recharts v2 -> v3 migration**: Breaking API changes across `InsightsPage` charts; better handled in a dedicated chart upgrade PR (`InsightsPage` is already lazy-loaded so main bundle is unaffected).
- **Splitting `supervisor.py` (2,182 lines) into submodules**: High refactor surface area with risk of circular imports across 15+ test files that import directly from `app.agent.supervisor`; surgical targeted fixes inside `supervisor.py` deliver the full latency/routing gain safely.
- **Replacing `ScriptProcessorNode` with `AudioWorkletNode` in `voice.ts`**: Requires serving/bundling a separate worklet asset across Vite, Electron `iris://app`, and Capacitor WebView origins; pausing silence streaming and fixing barge-in timing delivers the quota/UX win with zero cross-origin worklet breakage risk.
- **Adding new Alembic schema migration**: Keeping DB changes backward-compatible across existing SQLite/Supabase databases without requiring manual `alembic upgrade` before next boot.

---

## Exact File List for Implementation

### Batch 1 — AI Routing, Tool Calling, Voice Latency & Broken Debt
- `backend/app/computer/gui_ops.py`
- `backend/app/computer/screen_perception.py`
- `backend/app/computer/native_ops.py`
- `backend/app/computer/browser_ops.py`
- `backend/app/core/config.py`
- `backend/app/ai/factory.py`
- `backend/app/ai/providers/gemini.py`
- `backend/app/ai/providers/openai_compatible.py`
- `backend/app/ai/health.py`
- `backend/app/agent/agents/notification.py`
- `backend/app/agent/agents/scribe.py`
- `backend/app/agent/tools/coding.py`
- `backend/app/agent/supervisor.py`
- `backend/app/api/routes/voice.py`
- `backend/tests/agent/test_coding_tools.py`
- `backend/tests/ai/test_optimization_audit.py` (new targeted unit tests)

### Batch 2 — Backend Logic, Async Hygiene & Query/Cache Performance
- `backend/app/intelligence/priority_engine.py`
- `backend/app/intelligence/situation.py`
- `backend/app/api/routes/coworkers.py`
- `backend/app/api/routes/mesh.py`
- `backend/app/services/task_service.py`
- `backend/app/services/goal_service.py`
- `backend/app/services/habit_service.py`
- `backend/app/services/workout_service.py`
- `backend/app/services/finance_service.py`
- `backend/app/api/routes/schedule.py`
- `backend/app/models/task.py`
- `backend/app/models/time_block.py`
- `backend/tests/services/test_backend_optimizations.py` (new targeted unit tests)

### Batch 3 — Frontend Product UX, Render Optimization & Code Splitting
- `frontend/src/components/layout/IrisOSStage.tsx`
- `frontend/src/components/layout/AppShell.tsx`
- `frontend/src/components/layout/PersistentIrisSphere.tsx`
- `frontend/src/components/layout/IrisTopHUD.tsx`
- `frontend/src/components/layout/IrisBottomHUD.tsx`
- `frontend/src/components/layout/SettingsOverlay.tsx`
- `frontend/src/features/home/IrisSphere.tsx`
- `frontend/src/features/home/ProductivityHomePage.tsx`
- `frontend/src/features/home/voice.ts`
- `frontend/src/features/studio/StudioLens.tsx`
- `frontend/src/features/horizon/HorizonLens.tsx`
- `frontend/src/features/fleet/FleetLens.tsx`
- `frontend/src/features/vault/VaultLens.tsx`
- `frontend/src/hooks/queries.ts`

### Batch 4 — Desktop (Electron) & Cross-Surface Parity
- `desktop/main.cjs`
- `frontend/src/api/client.ts` (verify parity / headers)
- `frontend/src/api/endpoints.ts` (verify coworker/computer parity)
