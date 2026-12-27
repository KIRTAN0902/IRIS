# IRIS Unified Interface Architecture Audit (Voice + Text + System)

**Date**: 2026-12-26 · **Mode**: Non-Destructive Static + SDK Inspection Audit · **Security Baseline**: Security Pass 1 (`accept_authenticated_websocket` via `Sec-WebSocket-Protocol: ["iris-auth", token]`, `egress_redact()`, pinned CORS, localhost Host/Origin guards).

---

## 1. Unification Readiness Scorecard

| Dimension | Score | Current State Summary |
|---|---|---|
| **1. Thread Sync (`Voice ↔ Text`)** | **4.5 / 10** | `conversation_id` is passed on WS open and mirrored to DB post-turn (`voice.py:475-545`), but live transcripts/tool chips do not stream into `StudioLens`, text history is never seeded into Gemini Live on connect, mid-session text messages are never injected into the open Live session, and `HomePage.tsx` is orphaned behind `StudioLens.tsx`. |
| **2. Module Parity (`ToolRegistry` vs Voice)** | **5.0 / 10** | Text Chat registers **150** tools (`registry.py:250-392`); Live Voice exposes **12** static tools (`voice_bridge.py:988-1003`) with duplicated task/brain/reminder/web/device handlers and an un-scoped `execute_iris_command` catch-all that spawns a 2nd LLM turn + orphan conversation (`voice_bridge.py:566-573`). |
| **3. Live UI Reactivity (`/api/events`)** | **3.0 / 10** | `frontend/` uses TanStack Query v5 (`App.tsx:30-41`, `queryKeys.ts`) + Zustand (`lensStore.ts`), `brain-ui/` uses manual `useEffect` fetch (`brain-ui/src/App.tsx:86-112`). Zero shared state-change broadcast bus exists; voice, `/memory`, extension, MCP, and `AutonomyDaemon` mutations never invalidate open views. |
| **4. Cross-Modal Approvals** | **2.5 / 10** | Approvals are fragmented across **5 isolated stores** (`UnifiedVoiceBridge._pending_approvals`, `HandsfreeCommandManager`, `default_policy._approvals`, `security_policy._pending_approvals`, `kb_memory_plans`, plus `CoworkerApproval`). Voice requests never render UI cards; text `/memory` plans and Class C/D tokens cannot be confirmed verbally. |
| **5. Self-Navigation (`navigate_iris_ui`)** | **2.0 / 10** | All routes/lenses are URL-driven (`App.tsx:52-92`, `IrisOSStage.tsx:31-58`), but zero `navigate_iris_ui` tool or server→client navigation event exists, and `brain-ui` (`127.0.0.1:5179`) has zero navigation bridge from `frontend/` or `desktop/main.cjs`. |

**Overall Readiness**: **3.4 / 10** — Strong underlying primitives (TanStack Query v5, `ToolRegistry`, `kb_memory_plans`, `IrisOSStage`, `accept_authenticated_websocket`), but the 4 cross-modal seams remain siloed.

---

## 2. Module Parity Matrix (`ToolRegistry` vs `UnifiedVoiceBridge`)

| Domain | Text Chat (`ToolRegistry`, 150 tools) | Live Voice (`UnifiedVoiceBridge`, 12 tools) | Handler Sharing / Duplication Status |
|---|---|---|---|
| **Tasks** | Yes (`get_today_tasks`, `get_tasks`, `create_task`, `update_task`, `complete_task`, `complete_tasks`, `delete_task`, `delete_tasks`) | Partial (`manage_daily_tasks`: create/list/complete; no update/delete/bulk) | **Duplicated**: `voice_bridge.py:673-726` re-implements DB queries & `task_service` calls instead of `ToolRegistry`. |
| **Goals** | Yes (`get_goals`, `create_goal`, `update_goal`, `delete_goal`) | Indirect only (via `execute_iris_command` 2nd-LLM fallback) | **Missing direct voice handler**; fallback creates orphan thread. |
| **Projects** | Yes (`get_projects`, `create_project`, `update_project`, `delete_project` via `actions.py`) | Indirect only (`query_brain` read-only / `execute_iris_command`) | **Missing direct voice handler**. |
| **Reminders** | Yes (`manage_reminders` via `connectors.py`) | Yes (`manage_reminders`) | **Duplicated**: `voice_bridge.py:890-963` wraps `default_reminder_service` separately from `tools/connectors.py`. |
| **Schedules** | Yes (`get_schedule`, `create/update/delete_time_block`, `get/create/update/delete_recurring_schedule`) | Read-only (`get_today_overview` current/next block); writes indirect only | **Duplicated read**, missing direct voice write/reschedule. |
| **Finance** | Yes (`get_finances`, `log_transaction(s)`, `update/delete_transaction`, `set_budget`, `create/pay/update/delete_bill`, `savings_goals`) | Indirect only (`execute_iris_command`) | **Missing direct voice handler** (fast-path expense log only exists in `supervisor.py:199`). |
| **Diary** | Yes (`create/read/get/update/delete_diary_entry`, `vault_note`) | Indirect only (`execute_iris_command`) | **Missing direct voice handler**. |
| **Habits & Workouts** | Yes (`get/create/update/delete/check_routine`, `get/save/update/delete_workout`, `check/update_exercise`) | Indirect only (`execute_iris_command`) | **Missing direct voice handler**. |
| **Gmail** | Yes (`list_unread_emails`, `search_emails`, `get_email_details`, `create_email_draft`, `send_email`, `get_email_accounts`) | Indirect only (`execute_iris_command`) | **Missing direct voice handler**. |
| **Drive** | Yes (`list_google_drive_files`, `search_google_drive`, `read_google_drive_file`, `upload_to_google_drive`) | Indirect only (`execute_iris_command`) | **Missing direct voice handler**. |
| **Brain v2** | Yes (`query_brain`, `curate_knowledge`, `approve_secret_share`, `ingest_clipboard_handoff`, `/memory` slash engine) | Partial (`query_brain`, `curate_knowledge` add-only; no `set_status`/`update`/`preview_archive`, no `/memory` confirm) | **Duplicated**: `voice_bridge.py:424-503` re-instantiates `BrainGateway` and omits lifecycle/archive actions from `tools/brain.py`. |
| **Web Research** | Yes (`web_research`, `ingest_link` via `connectors.py`) | Partial (`web_research`; `ingest_link` missing) | **Duplicated**: `voice_bridge.py:854-888` wraps `default_web_research_service` separately. |
| **Desktop / OS Control** | Yes (`computer_control`, `desktop_operator_action`, `browser_operator`, `run_laptop_terminal_command`, `launch_laptop_app`, `lock_workstation`, `observe_screen`, etc.) | Yes (`launch_app`, `execute_action_batch`, `dispatch_autonomous_task`, `capture_and_explain_screen`, `resolve_pending_approval`) | **Divergent**: Voice uses `AutonomousLaptopLoop` + `system_app_registry`; Text uses `computer_tools` + `desktop_tools` + `supervisor` fast-path. |
| **UI Navigation** | **No** (`ui_orchestrator.py` only edits dashboard widget layouts, not routes/lenses) | **No** | **Missing everywhere** (0 tools in both registries). |

**Total Parity Gaps Found**: **9 missing/indirect domains in Voice** (`Goals`, `Projects`, `Schedules write`, `Finance`, `Diary`, `Habits/Workouts`, `Gmail`, `Drive`, `UI Navigation`) + **5 duplicated handler domains** (`Tasks`, `Reminders`, `Brain v2`, `Web Research`, `Desktop/OS`).

---

## 3. Exact Gaps Table

| ID | Seam | Exact `File:Line` | Current Silo Behavior | Minimal Fix |
|---|---|---|---|---|
| **G-01** | 1 (Sync) | `frontend/src/app/App.tsx:52-57`, `frontend/src/components/layout/IrisOSStage.tsx:65-72`, `frontend/src/features/home/HomePage.tsx:27` | `HomePage.tsx` (which has `/memory` menu + `MemoryActionCard` + `SphereDock`) is **never mounted as a page**; `/` renders `ProductivityHomePage` and `/chat` renders `StudioLens.tsx`. | Treat `StudioLens.tsx` as the canonical chat surface; port `/memory` slash popover + `MemoryActionCard` + live voice stream into `StudioLens.tsx` (keep `TaskRow` export). |
| **G-02** | 1 (Sync) | `frontend/src/features/studio/StudioLens.tsx:73-77` | `setParams({ c: String(voice.conversationId) }, { replace: true })` strips `?lens=studio` from URL query params when voice attaches a thread. | Preserve existing search params (`const next = new URLSearchParams(params); next.set("c", String(cid)); setParams(next, { replace: true });`). |
| **G-03** | 1 (Sync) | `frontend/src/features/home/VoiceSession.tsx:382-390`, `frontend/src/features/home/voice.ts:1047-1208` | `VoiceSession` only invalidates `["chat-conversation", cid]` on WS `ready`/`session_meta`, never on `turn_complete`. `voice.ts` puts live transcripts into ephemeral `heard`/`said` strings and clears `said` on playback end—nothing streams into `StudioLens` chat list and `heard` isn't reset between Live turns. | Add live streaming turn state (`liveUserText`, `liveAssistantText`, `liveTools[]`) to `VoiceSession` context rendered as an optimistic in-flight bubble in `StudioLens`; reset `heard` on `turn_complete`; refetch thread on `iris_state_changed(domains:["chat"])` emitted after DB mirror commits. |
| **G-04** | 1 (Sync) | `backend/app/api/routes/voice.py:475-545, 1047-1074, 1236-1245` | `schedule_voice_chat_mirror` persists USER/ASSISTANT text only after `turn_complete`, drops `actions_taken` metadata, and emits no WS event after DB commit. `_run_tool_and_respond` never sends `tool_call_start`/`tool_call_done` frames to `client_ws`. | Track per-turn `turn_actions[]` in `voice_live_websocket`, emit `{type:"tool_event", status:"start"|"done", tool, summary}` to `client_ws`, store `actions_taken` in `AIMessage.metadata_json`, and emit `iris_state_changed(domains:["chat"], conversation_id)` after `db.commit()`. |
| **G-05** | 1 (Sync) | `backend/app/api/routes/voice.py:828-894` | Opening `WS /api/voice/live?conversation_id=X` on an existing text thread never loads or seeds recent `AIConversation.messages` into Gemini Live. | Immediately after `client.aio.live.connect(...)` succeeds (when `resumption_handle` is None and `active_conversation_id` has prior rows), fetch last 6–8 text messages and call `await session.send_client_content(turns=[...], turn_complete=False)`. |
| **G-06** | 1 (Sync) | `backend/app/api/routes/chat.py:114-260`, `backend/app/api/routes/voice.py:890-1015` | No active-session registry links `conversation_id` to an open Live `AsyncSession`. Typing a text message while Live voice is active runs `default_agent.run_turn` in isolation; Gemini Live never sees the typed turn. | Register `{conversation_id: (session, lock)}` in a lightweight `live_session_registry` on connect/disconnect. After `chat.py:send_message` persists a text turn, if a Live session is active on that `conversation_id`, inject `[Typed user + IRIS reply]` via `session.send_client_content(turns=[...], turn_complete=False)` (redacted via `egress_redact()`). |
| **G-07** | 2 (Parity) | `backend/app/ai/voice_bridge.py:566-573, 673-726, 854-963, 988-1003` | `UnifiedVoiceBridge` duplicates handlers for tasks, brain, reminders, web research; `execute_iris_command` omits `conversation_id` and `voice=True` (creating orphan conversations + 2nd LLM latency); 9 IRIS domains have no direct voice reach. | Introduce shared `UnifiedActionBus` (`backend/app/agent/action_bus.py`) wrapping `ToolRegistry.execute()` + `egress_redact()` + event emission. Expose a single `run_iris_action(domain, action, params)` tool on `UnifiedVoiceBridge` (keeping total Live schema count at `12`), pass `active_conversation_id` + `voice=True` on supervisor fallback, and delegate duplicated voice methods through `UnifiedActionBus`. |
| **G-08** | 2 (Fast-Path) | `backend/app/agent/supervisor.py:131-300, 617-652` | `try_fast_path` handles time, tasks, habits, remote lock, and app launch, but lacks local Windows volume, media play/pause/next, brightness, and local workstation lock (`supervisor.py:622` skips local Windows host). | Extract stateless `LocalCommandFastPath` (`backend/app/agent/fast_commands.py`) for `~0.1s` zero-LLM time/volume/media/brightness/local-lock/app-launch; hook at top of `IrisSupervisor._try_fast_path_impl` (`supervisor.py:149`) so Text Chat, Cascade Voice, and Wake-Word Quick-Command share one path. |
| **G-09** | 3 (Events) | `backend/app/main.py:424-465`, `backend/app/api/routes/voice.py:1429`, `frontend/src/components/layout/AppShell.tsx:143` | No backend→frontend state broadcast bus exists (`wake-word/events` is disabled in Electron via `WAKE_WORD_ENABLED='false'` at `desktop/main.cjs:250`; `mesh/ws` is device-scoped). Mutations from voice, `/memory`, extension, MCP, or `AutonomyDaemon` leave UI caches stale until 15–60s poll or window focus. | Add `IrisEventBus` (`backend/app/services/event_bus.py`) + `WS /api/events` (`accept_authenticated_websocket` + `egress_redact()`). Mount `useIrisEvents()` once in `AppShell.tsx` to invalidate TanStack Query keys by `domains[]` and handle navigation/approval events. |
| **G-10** | 3 (Brain-UI) | `brain-ui/src/App.tsx:86-112`, `brain-ui/src/api/brainApi.ts:12-43` | `brain-ui` fetches graph/telemetry once in `useEffect` via `loadAll()` with zero live reactivity when voice/chat/extension/MCP mutates Brain v2. | Subscribe `brain-ui/src/App.tsx` to `WS /api/events` (using `Sec-WebSocket-Protocol: ["iris-auth", token]` from `resolveBrainAuthToken()`); debounce-call `loadAll()` whenever `iris_state_changed` includes `"brain"` or `"memory"`. |
| **G-11** | 4 (Approvals) | `backend/app/ai/voice_bridge.py:121, 174-195, 268-278`, `backend/app/api/routes/voice.py:1557-1635`, `backend/app/execution/policy.py:203-230`, `backend/app/computer/security.py:213, 274-283`, `backend/app/mcp/memory_commands.py:40-108`, `backend/app/api/routes/memory_commands.py:129` | 5 isolated approval stores; voice approvals have no chat UI card; text `/memory` & Class C/D tokens cannot be confirmed verbally; `memory_commands.py:129` calls `cancel_memory_plan(plan_id)` without `db=db`, leaking the `kb_memory_plans` row until TTL. | Add `UnifiedApprovalBroker` (`backend/app/services/approval_broker.py`) + `GET /api/approvals/pending` + `POST /api/approvals/{id}/resolve`. Broadcast `approval_requested` over `WS /api/events` (render clickable `ApprovalActionCard` in `StudioLens`) AND mirror pending text/memory approvals into any active Live voice session so `resolve_pending_approval` resolves all kinds. Pass `db=db` in `memory_commands.py:129`. |
| **G-12** | 4 (Nav) | `frontend/src/app/App.tsx:52-92`, `frontend/src/stores/lensStore.ts:3-25`, `desktop/main.cjs:854-863` | No `navigate_iris_ui` tool or UI navigation event handler exists; `brain-ui` (`127.0.0.1:5179`) is unreachable from frontend/Electron commands. | Register `navigate_iris_ui` in `ToolRegistry` + `UnifiedVoiceBridge` (or via `run_iris_action`), emitting `{type:"iris_navigate", route, lens, tab, params, target}` over `WS /api/events`; handle in `useIrisEvents()` via `react-router` `navigate()` + `useLensStore` + Electron IPC for `brain-ui` / `agy-drawer`. |

---

## 4. SDK & Architecture Check

### A. `google-genai 2.19.0` Live Session Verification (Local Static Inspection, 0 API Calls)
Inspected `google.genai.live.AsyncSession` in `C:\kirtan\IRIS\backend\.venv\Scripts\python.exe`:
- **Installed version**: `google-genai 2.19.0`
- **Public `AsyncSession` methods**: `['close', 'receive', 'send', 'send_client_content', 'send_realtime_input', 'send_tool_response', 'start_stream']`
- **`send_client_content` — VERIFIED PRESENT**:
  ```python
  send_client_content(
      self,
      *,
      turns: Content | ContentDict | list[Content | ContentDict] | None = None,
      turn_complete: bool = True,
  ) -> None
  ```
  Supports silent history seeding on connect and silent text-turn injection mid-session using `turn_complete=False` (wrapped in `bridge._live_send_lock`).
- **`send_context_update` — NOT PRESENT** in `google-genai 2.19.0` (no dynamic mid-session tool-declaration swap method exists on `AsyncSession` or `google.genai.types`).
- **Recommended Voice Tool Scaling Pattern**: Because mid-session tool swaps are unsupported in SDK `2.19.0` and startup Live declarations must stay lean (`~11–12` tools to protect latency & the 65k TPM ceiling), keep the **12-tool static Live ceiling** by routing non-core domains through **one compact `run_iris_action(domain, action, params)` dispatcher** backed by a shared `UnifiedActionBus` → `ToolRegistry.execute(...)` (0 extra LLM calls, automatic `egress_redact()` + event bus broadcast), reserving `execute_iris_command` strictly for multi-step open-ended synthesis with `conversation_id` and `voice=True` propagated.

### B. Frontend State Management & Data-Fetching Pattern
- **`frontend/`**: Centralized **TanStack Query v5** (`@tanstack/react-query ^5.62.11`, `App.tsx:30-41`, `queryKeys.ts`, `hooks/queries.ts`) + **Zustand** (`stores/lensStore.ts`, `stores/index.ts`). Every domain page (`ProductivityHomePage`, `StudioLens`, `TasksPage`, `SchedulePage`, `ProjectsPage`, `FinancePage`, `WorkoutsPage`, `DiaryPage`, `TodayPage`, `GoalsPage`, `KnowledgePage`, `FleetLens`) reads via `useQuery`. Therefore, invalidating canonical query-key prefixes from a single `useIrisEvents()` hook in `AppShell.tsx` updates **every open view simultaneously** with zero per-page refactoring.
- **`brain-ui/`**: Standalone React 18 SPA (`127.0.0.1:5179`) using local `useState`/`useEffect` (`brain-ui/src/App.tsx:86-112`). One debounced `WS /api/events` listener calling `loadAll()` gives immediate 3D graph reactivity.

### C. Shared `~0.1 s` Zero-LLM Local Command Fast-Path Hook Point
- **Hook Point**: Extract `LocalCommandFastPath.try_match(user_message, db, user)` in `backend/app/agent/fast_commands.py` and call it at the top of `IrisSupervisor._try_fast_path_impl` (`backend/app/agent/supervisor.py:149`).
- **Coverage**: Automatically intercepts **Text Chat** (`chat.py` → `agent.py:144`), **Turn-Based / Cascade Voice** (`VoiceSession.tsx:218` → `chat.py`), and **Wake-Word Quick Commands** (`voice.py:1408` → `supervisor.process`) with zero duplication. Add local Windows controls for time, volume (`pycaw`/nircmd/VK_VOLUME), media (`VK_MEDIA_PLAY_PAUSE/NEXT/PREV`), brightness (WMI `WmiMonitorBrightnessMethods`), local workstation lock (`LockWorkStation`), and app launch (`system_app_registry.launch_app`).

### D. Complete `navigate_iris_ui` Target Map
- **Lenses & Tabs (`/?lens=<lens>&tab=<tab>`)**:
  - `home` (`/home`)
  - `studio` (`/chat`, `/conversations`, optional `&c=<conversation_id>`)
  - `horizon`: `overview` (`/today`, `/focus`), `priorities` (`/tasks`), `schedule` (`/schedule`), `routines`, `projects` (`/projects`, `/goals`), `finance` (`/finance`), `fitness` (`/gym`), `diary` (`/diary`)
  - `fleet` (`/coworkers`, `/coworkers/:coworkerId/chat`)
  - `vault`: `graph` | `vault` (`/knowledge`, `/settings/knowledge`), `memories` (`/memory`), `mesh` (`/mesh`, `/devices`, `/laptop`, `/phone`)
- **Standalone Routes (`App.tsx:73-91`)**: `/agy` (`/terminal`), `/settings`, `/startup`, `/college`, `/internship`, `/insights`, `/modules`.
- **UI Drawers / Overlays (`lensStore.ts`, `desktop/main.cjs`)**: `settings_overlay`, `history_drawer`, `studio_inspector`, `agy_drawer` (`desktop/main.cjs:967`).
- **3D Brain Observatory (`brain-ui`)**: `brain_observatory` (`http://127.0.0.1:5179`, optional `?focus=<node_id|query>`), opened via Electron IPC (`open-brain-observatory` / allowlisted `openExternal`) or `window.open` in browser.

### E. Backend Mutation Entrypoints That Must Emit `iris_state_changed`
1. `ToolRegistry.execute()` (`backend/app/agent/registry.py:223`) — when `result.success and tool.mutates_state` (covers all 150 agent tools).
2. `IrisSupervisor.try_fast_path()` (`backend/app/agent/supervisor.py:131`) — when fast-path executes any mutating action.
3. `UnifiedVoiceBridge.dispatch_tool_call()` (`backend/app/ai/voice_bridge.py:1022`) + `voice.py:schedule_voice_chat_mirror()` (`voice.py:475`) — post-commit thread/domain updates.
4. `chat.py:send_message` (`backend/app/api/routes/chat.py:194-260`) & `memory_commands.py` (`confirm`/`cancel`/`undo`, lines 60-156).
5. `brain.py` mutating routes (`capture-chat`, `graph/node/*`, `reminders/*`, `intake/*`, `nudges/*`, `approvals`, `maintenance/consolidate`) — covers browser **extension** (`extension/background.js:7`) and `brain-ui`.
6. `BrainGateway.ingest()` / `KnowledgeOrganizer.curate_node()` (`backend/app/mcp/`) — covers external MCP clients.
7. `AutonomyDaemon` (`backend/app/services/autonomy_daemon.py:41-137`) — when consolidation, briefings, nudges, or due reminders create rows.
8. Direct REST mutation routes (`tasks`, `goals`, `projects`, `schedule`, `finance`, `diary`, `habits`, `workouts`, `coworkers`, `computer`) — via a thin domain-prefix middleware hook in `main.py` on `2xx` `POST/PUT/PATCH/DELETE` responses.

---

## 5. Recommended Implementation Plan

**Recommended Cadence**: **2 tight, verifiable passes** (avoids risking Live audio regression while wiring global events + approvals cleanly).

### Shared Event Schema (`WS /api/events`)
Security Pass 1: Authenticated via `accept_authenticated_websocket(websocket)` (`Sec-WebSocket-Protocol: ["iris-auth", token]`), all string/dict payloads scrubbed through `egress_redact()`, loopback/CORS origins strictly pinned.

```json
// 1. State Invalidation
{"type": "iris_state_changed", "domains": ["tasks", "schedule", "chat"], "conversation_id": 42, "summary": "Completed task #12", "source": "voice_live|text_chat|memory_cmd|extension|mcp|autonomy|rest", "ts": 1735232000.1}

// 2. Self-Navigation
{"type": "iris_navigate", "target": "lens|route|drawer|brain_observatory", "lens": "horizon", "tab": "finance", "route": "/?lens=horizon&tab=finance", "params": {"c": 42, "focus": "nexus"}, "source": "voice_live|text_chat"}

// 3. Cross-Modal Approvals
{"type": "approval_requested", "approval_id": "appr_...", "kind": "desktop_class_cd|memory_plan|coworker", "conversation_id": 42, "summary": "...", "proposed_actions": [], "expires_at": 1735232300.0, "source": "voice_live|text_chat"}
{"type": "approval_resolved", "approval_id": "appr_...", "kind": "...", "approved": true, "resolved_via": "voice|ui", "summary": "..."}
```

### Pass 1: Unified Event Bus, Live Reactivity & Bidirectional Thread Sync (~1–1.5 days)
- **New Backend Files**:
  - `backend/app/services/event_bus.py` (`IrisEventBus` pub/sub using `asyncio.Queue`, `egress_redact()` on emit)
  - `backend/app/api/routes/events.py` (`WS /api/events` with `accept_authenticated_websocket` + heartbeat)
  - `backend/app/services/live_session_registry.py` (maps `conversation_id` ↔ active Live `(session, lock)`)
- **Backend Edits**:
  - `backend/app/main.py` (mount `events.router` under `/api`; lightweight post-mutation domain emitter for REST routes)
  - `backend/app/api/routes/voice.py` (history seeding via `send_client_content(..., turn_complete=False)`, `live_session_registry` attach/detach, `tool_event` WS frames, persist `actions_taken` in mirror + emit `iris_state_changed`)
  - `backend/app/api/routes/chat.py` (push typed turns into active Live session via `send_client_content(..., turn_complete=False)`; emit `iris_state_changed`)
  - `backend/app/agent/registry.py`, `backend/app/services/autonomy_daemon.py`, `backend/app/api/routes/brain.py`, `backend/app/api/routes/memory_commands.py` (emit `iris_state_changed`; fix `cancel_memory_plan(plan_id, db=db)`)
- **Frontend & Brain-UI Edits**:
  - `frontend/src/hooks/useIrisEvents.ts` (new global WS hook invalidating `queryClient` by `domains[]` + handling `iris_navigate`)
  - `frontend/src/components/layout/AppShell.tsx` (mount `useIrisEvents()`)
  - `frontend/src/features/home/voice.ts`, `VoiceSession.tsx`, `frontend/src/features/studio/StudioLens.tsx` (preserve `lens=studio` param, stream live `heard`/`said`/`tool_event` bubbles into `StudioLens`, port `/memory` slash menu + `MemoryActionCard`)
  - `brain-ui/src/App.tsx` (subscribe to `WS /api/events`, debounced `loadAll()` on `"brain"`/`"memory"`)

### Pass 2: Unified Action Bus, Fast-Path, Cross-Modal Approvals & Self-Navigation (~1–1.5 days)
- **New Backend Files**:
  - `backend/app/agent/action_bus.py` (`UnifiedActionBus` dispatching `ToolRegistry.execute()` + `egress_redact()` + event emit)
  - `backend/app/agent/fast_commands.py` (`~0.1s` local Windows time/volume/media/brightness/lock/app-launch fast-path)
  - `backend/app/services/approval_broker.py` + `backend/app/api/routes/approvals.py` (`UnifiedApprovalBroker` + `GET /api/approvals/pending`, `POST /api/approvals/{id}/resolve`)
  - `backend/app/agent/tools/navigation.py` (`navigate_iris_ui` tool emitting `iris_navigate`)
- **Backend Edits**:
  - `backend/app/ai/voice_bridge.py` (add `run_iris_action` + `navigate_iris_ui` within 12-tool budget; delegate duplicated handlers to `UnifiedActionBus`; route `request_voice_approval` & `resolve_pending_approval` through `UnifiedApprovalBroker`; pass `conversation_id` + `voice=True` on supervisor fallback)
  - `backend/app/agent/supervisor.py` (hook `fast_commands.py` at top of `_try_fast_path_impl`; route Class C/D tokens through `UnifiedApprovalBroker`)
  - `backend/app/agent/registry.py` (register `navigate_iris_ui`)
  - `backend/app/mcp/memory_commands.py` & `backend/app/api/routes/voice.py` (register pending `/memory` & Handsfree approvals with `UnifiedApprovalBroker`)
- **Frontend & Desktop Edits**:
  - `frontend/src/features/studio/ApprovalActionCard.tsx` + `StudioLens.tsx` (render live clickable Approve/Reject cards for voice-originated Class C/D actions & `/memory` plans via `approval_requested`/`approval_resolved`)
  - `desktop/main.cjs` & `desktop/preload.cjs` (optional `open-brain-observatory` IPC + `showWindow()` focus on `iris_navigate`)
