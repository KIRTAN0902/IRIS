# IRIS — Complete System Architecture & Knowledge Transfer Specification

> **System Designation**: IRIS (*Intelligent Responsive Information System*)  
> **Repository**: `C:\kirtan\IRIS`  
> **Snapshot Date**: 2026-11-26 (verified against codebase state through commit `376956b`)  
> **Target Audience**: Core Engineers, Systems Architects, and Technical Maintainers  

---

## Table of Contents
1. [Executive Summary & What IRIS Is](#1-executive-summary--what-iris-is)
2. [Core Principles & Design Philosophy](#2-core-principles--design-philosophy)
3. [End-to-End System Architecture](#3-end-to-end-system-architecture)
4. [The Multi-Agent Swarm & Supervisor](#4-the-multi-agent-swarm--supervisor)
5. [Coworkers, Autonomous Coding & Remote Companion](#5-coworkers-autonomous-coding--remote-companion)
6. [Hybrid Persistent Knowledge & Memory Architecture](#6-hybrid-persistent-knowledge--memory-architecture)
7. [Universal Device Intelligence & Windows Computer Control](#7-universal-device-intelligence--windows-computer-control)
8. [Ephemeral Multimodal Vision Pipeline](#8-ephemeral-multimodal-vision-pipeline)
9. [Unified Voice Intelligence, Wake-Word & Screen Perception](#9-unified-voice-intelligence-wake-word--screen-perception)
10. [Sovereign Mesh Network, Mirroring & UPI Auto-Logging](#10-sovereign-mesh-network-mirroring--upi-auto-logging)
11. [Ambient Android System Assistant (Kotlin / Compose)](#11-ambient-android-system-assistant-kotlin--compose)
12. [Comprehensive Tech Stack & UI Architecture](#12-comprehensive-tech-stack--ui-architecture)
13. [Hosting, Environments & Deployment Topologies](#13-hosting-environments--deployment-topologies)
14. [Codebase Anatomy & Operational Runbook](#14-codebase-anatomy--operational-runbook)

---

## 1. Executive Summary & What IRIS Is

### What is IRIS?
**IRIS** is a **Sovereign Personal Operating System (Personal OS) and Executive Command Center** engineered for a single operator managing four concurrent life pillars:
- **COLLEGE**: Academic deadlines, course assignments, lab deliverables, exam prep.
- **INTERNSHIP**: Software engineering deliverables, code reviews, standups.
- **STARTUP (Strategic Priority)**: Customer prospecting, outreach CRM pipeline, experiments, product shipping.
- **PERSONAL**: Health, weightlifting routines, daily yoga tracking, habit streaks, diary, personal finance & UPI cash flow.

Instead of splitting state across separate SaaS tools, **IRIS unifies all four life domains** into one self-hosted intelligence and execution fabric organized around five Operating Lenses (**Home**, **Studio**, **Horizon**, **Fleet**, **Vault**), answering four core operational questions in real time:
1. **What matters today?** (High-leverage focus vs trivial busyness)
2. **What should I do right now?** (Deterministic constraint-aware recommendation)
3. **Is anything urgent or falling behind?** (Deadlines, outreach follow-ups, habit consistency)
4. **Am I making meaningful progress?** (Concrete outcomes: customers, code merged, workouts finished — *Progress > Activity*)

```mermaid
flowchart TD
    subgraph LifeAreas ["Four Life Pillars"]
        A["College"]
        B["Internship"]
        C["Startup (Strategic Priority)"]
        D["Personal (Health, Yoga, Finance, Diary)"]
    end

    subgraph IRISCore ["IRIS Intelligence & Execution Core"]
        FastPath["Deterministic Fast-Path Engine<br/>(0 LLM Tokens, Prefix Normalizer)"]
        Supervisor["IrisSupervisor & AgentHarness<br/>(System-1 Router + Domain Sub-Agents)"]
        Coworkers["Governed Coworker Fleet<br/>(Developer, Workspace, Notification, Scribe)"]
        Knowledge["Hybrid Knowledge & Memory<br/>(iris-hash-v1 + pgvector + PrivacyShield)"]
        VisionVoice["Vision & Voice Engines<br/>(Ephemeral Vision, Gemini Live, Offline Wake-Word)"]
    end

    subgraph Surfaces ["Unified Client & Device Surfaces"]
        Desktop["Windows Desktop (Electron 33, iris://app + Kill-Switch)"]
        Mobile["Android Companion & Assistant (Capacitor 8 + Kotlin/Compose)"]
        Mesh["Sovereign Mesh, Computer Control & Chrome CDP"]
        Colab["Remote Coding Companion (Colab / HF / Render)"]
    end

    LifeAreas --> IRISCore
    IRISCore --> Surfaces
```

---

## 2. Core Principles & Design Philosophy

1. **Progress > Activity**: Success is measured by verified outcomes (prospects contacted, code committed in isolated worktrees, workouts logged), not raw time spent.
2. **Deterministic Truth, AI Reasoning**: Deterministic engines own hard state (constraints, deadlines, priority scoring, UPI classification, notifications, postcondition checks). Generative models handle reasoning, synthesis, and open-ended planning—and every AI feature degrades gracefully to a deterministic fallback.
3. **Zero-Latency Fast-Paths (Jev Principle)**: Known deterministic queries and actions (e.g., `"what's my task?"`, `"gym done"`, `"lock pc"`, `"agy ..."`, `"/usage"`, `"spent 250 on lunch"`, `"approve appr_..."`) execute in `try_fast_path()` with zero LLM tokens and zero rate-limit exposure.
4. **Multi-Layer Context Caching**: Against remote PostgreSQL (Supabase), `IrisAgent` caches per-user decision context, personal profiles, and situations in `_USER_CONTEXT_CACHE` for 60 seconds, invalidating automatically on write actions.
5. **Zero-Image-Storage Guarantee**: Uploaded images and screen captures exist strictly in RAM for the duration of a single `VisionService` inference pass. Zero image bytes are written to disk, database tables, or logs.
6. **Governed Sovereignty & Safety Rails**: Sensitive coworker tools require human-in-the-loop (`CoworkerApprovalInterrupt`), Windows desktop actions use Class A/B/C/D permission gates and single-use tokens, and an out-of-band Electron emergency stop sentinel (`iris_emergency_stop.signal`) can halt automation immediately.
7. **Daylight UI/UX**: The frontend uses the light-only **"Daylight"** design system (`#ffffff` card surface, `#f8fafb` page ground, `#1f645f` alpine sage accent) paired with system UI + monospace typography (`tokens.css`) and a persistent 3D-styled matte-black **IRIS Sphere** across routes.
8. **Sovereign Ownership**: Runs locally on Windows (`127.0.0.1:8000` + SQLite/Supabase) and deploys cleanly to Vercel serverless, Docker/Coolify, Render, and optional Google Colab / Hugging Face remote companions.

---

## 3. End-to-End System Architecture

```mermaid
flowchart TB
    subgraph Clients ["Client Layer"]
        Electron["Windows Desktop<br/>(Electron 33, iris://app, Tray, Kill-Switch)"]
        MobileApp["Android App & System Assistant<br/>(Capacitor 8 + Kotlin/Compose + UPI Listener)"]
        Browser["Web SPA (Vercel / Vite)"]
    end

    subgraph Gateway ["API & Transport Layer"]
        ElectronProxy["Electron /api/* Proxy -> 127.0.0.1:8000"]
        VercelEdge["Vercel Serverless Entry (api/index.py)"]
        FastAPIRouter["FastAPI Backend (:8000, 30+ Routers)"]
        Streams["WebSockets & Streams<br/>(/voice/live, /voice/speak/stream, /voice/wake-word/stream, /agy/stream, /mesh/ws)"]
    end

    subgraph Intelligence ["Reasoning, Coworkers & Knowledge Core"]
        Supervisor["IrisSupervisor & AgentHarness"]
        FastPath["Fast-Path Interceptor"]
        Router["System-1 Router (groq:qwen/qwen3.8-27b)"]
        SubAgents["Sub-Agents: Operator, Planner, Scribe, Workspace, Developer"]
        CoworkerExec["Coworker Execution & Git Worktrees"]
        KnowledgeSvc["Knowledge Graph, Hash Embeddings & MemoryService"]
        VisionSvc["VisionService (Gemini Flash / NIM Fallback)"]
    end

    subgraph Execution ["Device, Mesh & Remote Execution"]
        WinComputer["ComputerControlEngine, DesktopExecutionRegistry & Chrome CDP"]
        MeshRelay["MeshService & MeshRelayService (Supabase Queue)"]
        WakeWord["Offline 'HEY IRIS' Wake-Word (.NET System.Speech)"]
        RemoteComp["Remote Companion (Colab / HF / Render + Cloudflare Tunnel)"]
    end

    subgraph Storage ["Persistence & Vault"]
        SQLite["Local SQLite (iris.db, WAL)"]
        Supabase["Supabase PostgreSQL 17 + Storage Vault"]
    end

    Clients --> Gateway
    Gateway --> FastAPIRouter & Streams
    FastAPIRouter & Streams --> Supervisor & CoworkerExec & VisionSvc
    Supervisor --> FastPath & Router & SubAgents
    SubAgents & CoworkerExec --> KnowledgeSvc & WinComputer & MeshRelay & RemoteComp
    KnowledgeSvc & CoworkerExec & MeshRelay --> Storage
```

---

## 4. The Multi-Agent Swarm & Supervisor

At the center of IRIS's conversational layer is `IrisSupervisor` ([`supervisor.py`](file:///C:/kirtan/IRIS/backend/app/agent/supervisor.py)), `IrisAgent` ([`agent.py`](file:///C:/kirtan/IRIS/backend/app/agent/agent.py)), and `AgentHarness` ([`harness.py`](file:///C:/kirtan/IRIS/backend/app/agent/harness.py)).

### 1. Deterministic Fast-Path Interceptor (`try_fast_path`)
Before invoking any model, `IrisSupervisor.try_fast_path()` normalizes spoken prefixes (`"hey iris"`, `"can you please"`, etc.) and handles:
- **Antigravity Terminal Shortcuts**: `agy ...`, `/resume`, `/models`, `/usage`, `/clear`, `/compact`, `/status`, `/help`, `attach <project>`, `what changed in <project>`.
- **Desktop Approval Execution**: `approve appr_<hex>` executes queued Class-C desktop commands via `DesktopExecutionRegistry`.
- **Finance & Schedule**: `"spent <amount> on <item>"` (`_fast_log_expense`), `"reflow schedule"` / `"pushed back by"`.
- **Tasks, Habits, Workouts, Device Control & Memory**: Today's task checklist, task creation/completion (`deterministic_decision`), gym/yoga checkoffs, `"lock pc"`, `"ring phone"`, app launching (`LaunchLaptopApp` / `LaunchMobileApp`), and memory lookups.

### 2. Two-Tier Intent Routing
When a request does not match a deterministic fast-path:
1. **Tier 1 (Rule-based match)**: Instant domain classification.
2. **Tier 2 (`route_intent_async`, System-1 Decision Router)**: Single-pass, zero-tool-schema `httpx` POST to `settings.ai_router_model` (default `groq:qwen/qwen3.8-27b`, falling back to Gemini/NVIDIA when configured; `gemma-4-31b` is explicitly skipped on the Gemini developer endpoint to avoid 47s thinking latency). Classifies into `[A]` Developer/Operator, `[B]` Planner, `[C]` Scribe, `[D]` Workspace (BUBBA), or `[E]` Core Chat.

### 3. Specialized Chat Sub-Agents ([`backend/app/agent/agents/`](file:///C:/kirtan/IRIS/backend/app/agent/agents))
All chat sub-agents inherit `BaseSubAgent` (`base_agent.py`) and run through `AgentHarness` using `settings.ai_multi_agent_enabled`:
- **Operator** (`operator.py`): Workstation OS actions, controlled shell execution, files, Chrome/app launching, `agy` ConPTY sessions, mesh control.
- **Developer** (`developer.py`): Software engineering guidance, `agy` session inspection, and coding brief preparation.
- **Planner** (`planner.py`): Chronos dynamic availability, schedule time-blocking, tasks, goals, daily reviews.
- **Scribe** (`scribe.py`): Notes/diary, memory/knowledge tools, workouts/yoga, habits, finance, startup CRM.
- **Workspace** (`workspace.py`, with legacy alias `bubba.py`): Gmail inbox triage/drafting/sending, Google Drive search/reading, Slack integration.
- **Notification** (`notification.py`): Stub sub-agent (*note: line 39 currently references `settings.ai_default_model`, which is not defined on `Settings`; live notification ingestion runs through `NotificationCoworkerService`*).

### 4. `AgentHarness`, Thought Signatures & Verification
- **Dual Execution Modes**: Uses `native_tools` (`AIProvider.chat` with `final_answer` tool) when supported, automatically falling back to `structured_json` (`AIProvider.generate_structured` against `AgentResponseSchema`) with `repair_instruction` retries (`ai_structured_retries=1`), soft/hard step caps (`ai_agent_max_steps=8`, `ai_agent_max_steps_hard=24`), and `RequestDeadline` propagation.
- **Gemini Thought Signature Stickiness**: `GeminiProvider` preserves `extra_content.google.thought_signature` on `ToolCallRequest` across multi-step turns via `active_turn_backend`, and `OpenAICompatibleProvider` omits it on non-Gemini models.
- **Postcondition Verification & Approvals**: Tools declare `RiskLevel` and `VerificationStrategy` (`NONE`, `DB_CHECK`, `FILE_CHECK`, `PROCESS_CHECK`, `CUSTOM`). Sensitive desktop/computer-use actions halt with `APPROVAL_REQUIRED` and issue single-use `appr_...` tokens.

---

## 5. Coworkers, Autonomous Coding & Remote Companion

IRIS separates **ad-hoc chat sub-agents** from **persistent, governed Coworkers** ([`backend/app/coworkers/`](file:///C:/kirtan/IRIS/backend/app/coworkers) and [`backend/app/coding/`](file:///C:/kirtan/IRIS/backend/app/coding)).

### 1. Canonical Fleet Coworkers (`coworkers/registry.py`)
`IRIS Core` is the orchestrator (explicitly excluded from the Fleet coworker list in `FleetLens.tsx`). Four canonical specialized coworkers are registered:
1. **Developer** (`developer`): Software engineering, isolated Git worktrees, tests, diffs.
2. **Workspace** (`workspace`): Gmail, Google Drive, and Slack workflows.
3. **Notification** (`notification`): Deterministic Android notification intelligence & GPay/UPI event ingestion (`NotificationCoworkerService`).
4. **Scribe** (`scribe`): Writing, technical documentation, diary/content production.

Custom coworkers can also be created from `coworkers/templates.py` (`coding_coworker`, `developer`, `researcher`, `analyst`, `writer`, `project_manager`).

### 2. Coworker Governance (`coworkers/governance.py` & `execution.py`)
- **`GovernedCoworkerRegistry`**: Strips protected prefixes (`agy_`, `desktop_`, `run_`, `execute_`, `mesh_`, `device_`, `coding_`, `delete_`, `finance_`, `delegate_`) and protected categories (`desktop`, `mesh`, `device`, `coding`, `finance`, `coworker_orchestration`) so autonomous coworkers cannot invoke raw host/destructive tools.
- **Human-in-the-Loop Approvals**: Any state-mutating tool (except `ingest_notification_event`) raises `CoworkerApprovalInterrupt`, pausing the task in `waiting_approval` until approved via `/api/coworkers/approvals/{id}/decision`.
- **Developer Coworker Intercept (`execution.py:114`)**: Tasks for Developer/coding coworkers bypass `AgentHarness` and route to the reviewed coding execution pipeline (`CodingProject` + `TaskBrief` + `CodingTaskRecord`).

### 3. Local & Remote Coding Engines
- **Isolated Git Worktrees (`coding/git_workspace.py`)**: Creates per-task worktrees under `.iris_worktrees/` on dedicated `iris/task/...` branches, protecting `main`/`master` and capturing diffs/commits.
- **CLI Adapters**:
  - **Antigravity (`agy`)**: `AntigravityHeadlessManager` (`coding/headless.py` using `--input-format stream-json --output-format stream-json --sandbox`), `AntigravityEngine` (`coding/antigravity_engine.py`), and `AgySessionManager` (`services/agy_bridge.py` ConPTY bridge + `/api/agy/stream/{key}`).
  - **Codex (`codex`)**: `CodexCLIAdapter` (`coding/adapters/codex_adapter.py`).
  - *(Legacy `services/autonomous_coder_service.py` using `google.antigravity.Agent` is deprecated at `POST /api/coding/tasks` with HTTP 410, though `StartAutonomousCodingTool` still references it.)*
- **Remote Coding Companion (`remote_companion/`)**:
  - FastAPI service (`remote_companion/main.py`) + Gradio mount (`app.py`, `PORT=7860`) deployable to **Google Colab** (`IRIS_Colab_Companion.ipynb` via Cloudflare Tunnel at `https://irisforgecode.dpdns.org`), **Hugging Face Spaces**, or **Render** (`render.yaml`).
  - Communicates with IRIS backend via `RemoteCompanionClient` (`coding/remote_companion_client.py`) for repo provisioning, NDJSON task streaming, branch commit/push, and **SHA-256 verified uncommitted diff checkpoints** persisted in Supabase (`RemoteWorkspace` table) for recovery after Colab/container sleep.

---

## 6. Hybrid Persistent Knowledge & Memory Architecture

IRIS maintains two complementary persistence layers: conversational `AIMemory` (`services/memory_service.py`) and the hybrid **IRIS Knowledge Subsystem** ([`backend/app/knowledge/`](file:///C:/kirtan/IRIS/backend/app/knowledge)).

- **Single-Boundary Access**: Routes and agents access durable knowledge exclusively through `KnowledgeService` (`service.py`), `knowledge_retrieval` (`retrieval.py`), and `markdown_sync` (`markdown_sync.py`), ensuring permissions, sensitivity, and provenance are enforced consistently.
- **Principal Isolation (`knowledge/permissions.py`)**: Enforces caller principals (e.g., `iris_core` vs `coworker:developer`), bounding injected context (`knowledge_max_context_chars=6000`).
- **Zero-Cost Local Embeddings (`knowledge/embeddings.py`)**: Uses `HashEmbeddingProvider` (`iris-hash-v1`, 256-dim BLAKE2b signed feature hashing over word unigrams, bigrams, and char 3-grams) stored in `KnowledgeEmbedding.vector_json` with optional `pgvector` SQL column mirroring (`knowledge_pgvector_enabled=True`). No external embedding API calls are made.
- **Extraction & Consolidation (`extraction.py`, `consolidation.py`, `jobs.py`)**: Combines a deterministic heuristic baseline with optional `AIProvider.generate_structured(..., schema=LLMKnowledgeExtraction)` extraction, credential redaction (`contains_credential`), and a durable leased job queue (`KnowledgeJob`) run either by the persistent `worker_loop` (`main.py:86`) or drained on-demand on serverless via `POST /api/knowledge/jobs/drain`.
- **Vault & Markdown Sync (`storage.py`, `markdown_sync.py`)**: Stores/syncs knowledge artifacts via Supabase Storage (`iris-knowledge-vault` bucket) or a local vault directory when Supabase keys are absent.

---

## 7. Universal Device Intelligence & Windows Computer Control

### 1. P2 Cross-Device Capability Framework (`backend/app/devices/`)
- **Core Principle**: *"Discover device capabilities rather than depend on hardcoded device-command mappings."*
- **Contracts & Target Resolution**: Typed `DeviceExecutionRequest` / `DeviceExecutionResult` (`devices/contracts.py`) and `DeviceTargetResolver` (`devices/target_resolver.py`) resolve `WINDOWS_LAPTOP` vs `ANDROID_PHONE`.
- **Windows App & Browser Discovery (`devices/windows/`)**: Indexes Start Menu `.lnk` files, Windows Registry `App Paths`, and system binaries (`WindowsAppDiscovery`), falls back to web service URLs in discovered browsers (`WindowsBrowserDiscovery`), and exposes Win32 `LockWorkStation` + battery telemetry (`WindowsSystemControl`).

### 2. Windows Computer Control & Execution Policy ([`backend/app/computer/`](file:///C:/kirtan/IRIS/backend/app/computer), [`backend/app/execution/`](file:///C:/kirtan/IRIS/backend/app/execution))
- **`DesktopExecutionRegistry` (`execution/registry.py` & `policy.py`)**: Classifies shell/filesystem/process/app actions into Permission Classes **A/B/C/D** (`CLASS_D_DESTRUCTIVE` blocked by default; `CLASS_C_SENSITIVE` requires single-use `approval_token`), with secret scrubbing (`redact_secrets`).
- **`ComputerControlEngine` (`computer/engine.py`)**: Coordinates GUI automation (`gui_ops.py`), UIA/native operations (`native_ops.py`), screen perception (`computer/screen_perception.py`), and **Chrome CDP browser automation** (`computer/browser_ops.py`).
- **Mandatory Auth & Out-of-Band Kill-Switch**: Local computer endpoints authenticate via `X-Computer-Auth-Token` (`%LOCALAPPDATA%\IRIS\device.key` or `IRIS_COMPANION_SECRET`). Electron global hotkeys (`Ctrl+Alt+K` / `Pause`), the tray menu, or `/api/computer/kill-switch` write an atomic sentinel file `iris_emergency_stop.signal` to halt computer-control execution out-of-band.

---

## 8. Ephemeral Multimodal Vision Pipeline

The vision pipeline ([`vision_service.py`](file:///C:/kirtan/IRIS/backend/app/services/vision_service.py), [`routes/vision.py`](file:///C:/kirtan/IRIS/backend/app/api/routes/vision.py)) handles receipts, invoices, code/error screenshots, and documents:
- **RAM-Only Processing**: Accepts `image_base64` or `images` (PNG/JPEG/WebP, up to `vision_max_image_mb=10`) in RAM via `POST /api/vision/ingest` or `POST /api/chat/conversations/{id}/messages`. Never writes image bytes to disk, DB, or logs.
- **Batch + Serial Fallback**: Attempts fast multi-image batch extraction first; if rate-limited (`429`), oversized (`413`), or timed out, automatically falls back to image-by-image serial processing (`_analyze_single_image`) and merges OCR text, transactions/actionable items, and memory facts (`_merge_results`).
- **Provider Defaults**: Configured in `config.py` with `vision_provider="gemini"`, `vision_model_name="gemini-3.1-flash-lite"`, `vision_fallback_model="gemini-3.5-flash"`, and secondary failover to NVIDIA NIM (`nvidia/nemotron-3.5-super-vl-120b-a12b`) when `NVIDIA_API_KEY` is configured.

---

## 9. Unified Voice Intelligence, Wake-Word & Screen Perception

### 1. Unified Voice Bridge (`backend/app/ai/voice_bridge.py` & `voice.py`)
- **Zero-Silo Dispatch**: `UnifiedVoiceBridge` connects `/api/voice/live` function calls directly to `IrisSupervisor.process()`, P2 `WindowsDeviceExecutor` / `AndroidDeviceExecutor`, and `ScreenPerceptionService` (while maintaining compatibility for legacy function names).
- **STT / TTS / Live Stack (`config.py` defaults)**:
  - **STT**: `ResilientSpeechToText` defaulting to `GroqSpeechToText` (`whisper-large-v3-turbo` via Groq OpenAI-compat `/audio/transcriptions`), with fallback to `GeminiSpeechToText` or OpenAI-compatible endpoints.
  - **TTS**: `GeminiTextToSpeech` with comma-separated fallback across `gemini-3.8-live,gemini-3.8-flash-tts,gemini-3.1-flash-tts-preview` (`voice="Puck"`, default language `en-IN`), streaming 24 kHz 16-bit mono PCM over `POST /api/voice/speak/stream` or `/api/voice/speak`.
  - **Live Bidirectional Audio**: `WS /api/voice/live` uses `google.genai` `client.aio.live.connect` (`gemini-3.8-live`).
  - **Client Fallbacks (`frontend/src/features/home/voice.ts`)**: On HTTP 429/503 or WS close, the frontend falls back to turn-based recording and browser `SpeechRecognition` / `window.speechSynthesis`.

### 2. Offline `"HEY IRIS"` Wake-Word Service (`backend/app/voice/wake_word.py`)
- Runs natively on Windows 11 inside the local backend lifespan (`main.py:63`), using `winmm.dll` device enumeration and an offline `.NET System.Speech.Recognition` grammar spotter with false-positive rejection (`_AMBIENT_NOISE_EXACT`).
- Emits real-time state transitions (`disabled`, `standby`, `listening`, `thinking`, `speaking`, `paused`, `error`) over `GET /api/voice/wake-word/stream` (SSE, consumed by Electron) and `WS /api/voice/wake-word/events` (consumed by `VoiceSessionProvider` + `PersistentIrisSphere`).
- Electron's `powerMonitor` automatically pauses wake-word listening on Windows lock-screen and resumes on unlock.

### 3. Screen Perception (`ScreenPerceptionService`)
- Captures Windows buffers (Win32/MSS) or Android screens (`WS /api/voice/live` `request_screen_capture` roundtrip via `IrisScreenCaptureManager.java`), analyzes ephemerally via `VisionService`, and caches structured UI/OCR text in `ActiveVisualPerception` with a **120-second freshness window**.

---

## 10. Sovereign Mesh Network, Mirroring & UPI Auto-Logging

### 1. Sovereign Mesh (`services/mesh_service.py`, `mesh_relay_service.py`, `routes/mesh.py`)
- **Zero-QR 6-Digit Pairing**: Phone opens `/companion` (or Vault → Mesh), displays a 6-digit PIN, laptop pairs on `/mesh`, and Supabase `mesh_pairings` activates a permanent pairing token.
- **Capabilities**: Bidirectional app launching, clipboard sync, file relay, workstation lock, ring phone, WebRTC 30 FPS screen mirroring with touch/keyboard injection, and `AGY_TASK_COMPLETED` completion cards.
- **Clock-Drift Resiliency**: Uses a symmetric `abs(now - last_seen) < 300.0s` window and active relay polling (`LaptopRelayDaemon`) across serverless/desktop/5G boundaries.

### 2. Automatic UPI & Bank Payment Logging
- **Android Notification Listener ([`PaymentNotificationListener.java`](file:///C:/kirtan/IRIS/frontend/android/app/src/main/java/com/kirtan/iris/PaymentNotificationListener.java) + `PaymentPlugin.java`)**: Intercepts notifications from GPay, PhonePe, Paytm, CRED, BHIM, major Indian bank apps, and SMS apps, extracts amount/direction/merchant/RRN (redacting account balances), and POSTs to `/api/finance/auto-log`.
- **Deterministic Categorizer ([`payment_listener_service.py`](file:///C:/kirtan/IRIS/backend/app/services/payment_listener_service.py))**: Classifies merchants into categories (`Food & Dining`, `Groceries`, `Transport`, `Shopping`, `Bills & Utilities`, `Subscriptions`, `Entertainment`, `Health`, etc.) with zero AI calls and deduplicates transactions.

---

## 11. Ambient Android System Assistant (Kotlin / Compose)

The Android ambient assistant layer (`frontend/android/app/src/main/java/com/kirtan/iris/`, currently `versionCode 3`, `versionName "2.1"`) was rebuilt in **Kotlin + Jetpack Compose** (commit `88250d2`):

- **System Assistant Integration**:
  - `IrisVoiceInteractionService.kt` + `IrisVoiceInteractionSession.kt` + `IrisVoiceInteractionSessionService.kt`: Registers IRIS as `ROLE_ASSISTANT` (`BIND_VOICE_INTERACTION`), capturing OS assist screenshots (`onHandleScreenshot`) and foreground context (`onHandleAssist`).
  - `AssistantEntryActivity.kt`: Translucent Compose entry activity handling `ASSIST`, `VOICE_COMMAND`, `ACTION_WAKE`, `ACTION_AMBIENT_VOICE`, and `ACTION_SPHERE`.
  - `AssistantTileService.kt` (Quick Settings tile) & `IrisWidgetProvider.java` (home widget).
- **Native Voice & Overlay UI**:
  - `AssistantOverlay.kt` + `AssistantTheme.kt`: Edge-to-edge ambient Compose overlay.
  - `VoiceSessionController.kt` + `AudioEngine.kt`: Uses `OkHttpClient` WebSocket directly to `wss://irisai.runs-on.dev/api/voice/live`, streaming 24 kHz mono PCM and dispatching `launch_mobile_app` and `request_screen_capture` natively.
  - `HotwordController.kt`: Probes hardware `AlwaysOnHotwordDetector` support and surfaces device capability honestly in `AssistantSettingsActivity.kt`.
- **Capacitor Plugins (`MainActivity.java`)**:
  - `IrisAmbientPlugin.java`, `AppLauncherPlugin.java`, and `PaymentPlugin.java`, paired with `IrisScreenCaptureManager.java` (OS assist screenshot → `MediaProjection` VirtualDisplay → `PixelCopy` fallback).

---

## 12. Comprehensive Tech Stack & UI Architecture

### Frontend (`frontend/package.json`)
- **Core**: React `18.3.1`, TypeScript `~5.7.2`, Vite `^6.0.7`, Tailwind CSS `^4.0.0` (`@tailwindcss/vite`).
- **Routing & State**: `react-router-dom` `^6.28.1`, `@tanstack/react-query` `^5.62.11`, `zustand` `^5.0.2`, `recharts` `^2.15.0`, `lucide-react` `^0.469.0`, `html2canvas` `^1.4.1`, `@radix-ui/react-{dialog,dropdown-menu,tooltip}`.
- **5 Operating Lenses (`IrisOSStage.tsx`)**:
  1. **Home** (`ProductivityHomePage`): Priority focus, habits, desktop/computer status, pending coworker approvals.
  2. **Studio** (`StudioLens`): Conversational workspace with multimodal image/screen capture.
  3. **Horizon** (`HorizonLens`): Overview, priorities, Chronos schedule, routines, projects, finance, fitness/yoga, diary.
  4. **Fleet** (`FleetLens` & `CoworkerChatPage` / `CoworkerChatView`): Specialized coworkers, approvals, remote/local coding execution & diffs.
  5. **Vault** (`VaultLens`): Knowledge graph, markdown vault, memories, and Sovereign Mesh / devices.
  - Plus dedicated routes for `/agy` (`AgyTerminalDeck` + `Alt+G` `AgyDrawer`), `/settings`, `/startup`, `/college`, `/internship`, `/insights`, `/modules`, and `Ctrl/Cmd+K` `AskIrisConsole`.
- **Mobile Container**: Capacitor `^8.5.3` (`@capacitor/core`, `@capacitor/android`).

### Backend (`backend/requirements.txt` & `pyproject.toml`)
- **Runtime**: Python `>=3.12` (`.venv` running Python 3.13), FastAPI `>=0.115`, Uvicorn `>=0.32`, Pydantic v2 (`>=2.9`), `pydantic-settings>=2.6`.
- **Data**: SQLAlchemy `>=2.0`, Alembic `>=1.13` (18 migrations through `l5d6e7f8a9b0_add_knowledge_system.py`), `psycopg[binary]>=3.2`, SQLite WAL mode.
- **AI Clients**: `google-genai>=1.0`, `httpx>=0.27` (serving OpenAI-compatible providers: Gemini, Groq, NVIDIA NIM, OpenAI, OpenRouter, Ollama, LM Studio, vLLM, etc.).

### Native Desktop (`desktop/package.json` & `desktop/main.cjs`)
- **Electron `^33.2.1`** with `contextIsolation: true`, `nodeIntegration: false`, single-instance lock, and IPC sender validation (`security.cjs`).
- **Local Serving & Proxy**: Serves static frontend assets over custom `iris://app/index.html` (prioritizing `frontend/dist`, falling back to `dist-frontend`, with `fs.watch` live auto-reload) and proxies `iris://app/api/*` to `http://127.0.0.1:8000/api/*`.
- **Lifecycle & Safety**: 30s health watchdog (`start-mesh-silent.vbs` → `run_daemon.py`), wake-word SSE listener, screen-lock pause/resume, tray menu, `Alt+I` / `Alt+G` / `Ctrl+Alt+K` / `Pause` global hotkeys, and emergency stop sentinel.

---

## 13. Hosting, Environments & Deployment Topologies

- **Topology A — Windows Desktop Workstation (Primary Daily Driver)**: `start-iris-app.bat` / `IRIS.exe` launches the silent daemon (`backend/run_daemon.py` on `:8000`) and Electron shell (`iris://app/index.html`), enabling full local execution (Computer Control, Chrome CDP, Wake-Word, `agy` ConPTY/headless, Git worktrees).
- **Topology B — Cloud Serverless (`vercel.json` + `api/index.py` + Supabase)**: Serves the Vite SPA and FastAPI via `api/index.py` (`maxDuration: 300`, `sin1` region) connected to Supabase PostgreSQL (`NullPool`). `execution_provider.py` (`is_serverless_runtime()`) disables process-local workers, `agy`, wake-word, and desktop control when running in Vercel.
- **Topology C — Self-Hosted Docker / Coolify (`docker-compose.yml`, `COOLIFY.md`)**: Two containers (Nginx frontend + FastAPI backend) with persistent `/app/data/iris.db`.
- **Topology D — Remote Coding Companion (`remote_companion/`, `render.yaml`, `IRIS_Colab_Companion.ipynb`)**: Runs on Google Colab (12.7 GB RAM, Cloudflare Tunnel `https://irisforgecode.dpdns.org`), Hugging Face Spaces (`app.py` Gradio), or Render (`render.yaml`) to execute remote Git worktree tasks and checkpoint diffs back to Supabase.
- **Android APK (`frontend/capacitor.config.ts`)**: `capacitor.config.json` bundles `frontend/dist` inside the APK (no `server.url` override), while HTTP/WebSocket calls default to `https://irisai.runs-on.dev/api` (`client.ts`, `AssistantPreferences.kt`, `PaymentNotificationListener.java`). Updating bundled frontend UI on Android requires rebuilding/syncing the APK (`npm run cap:build`).

---

## 14. Codebase Anatomy & Operational Runbook

### Directory Tree (Actual Structure)
```text
C:\kirtan\IRIS\
├── api/                                  # Vercel serverless FastAPI adapter (index.py, requirements.txt)
├── backend/
│   ├── alembic/versions/                 # 18 migrations (up to l5d6e7f8a9b0_add_knowledge_system.py)
│   ├── app/
│   │   ├── agent/                        # IrisSupervisor, IrisAgent, AgentHarness, UnifiedReasoningEngine
│   │   │   ├── agents/                   # developer, operator, planner, scribe, workspace (+ bubba shim), notification
│   │   │   └── tools/                    # agy, awareness, coding, computer, coworkers, desktop, diary, drive, email, finance, goals, habits, intelligence, knowledge, memory, mesh, notification, schedule, slack, startup, tasks, workouts
│   │   ├── ai/                           # AIProvider, capabilities, factory, structured, deadline, health, voice, voice_bridge, providers/
│   │   ├── api/routes/                   # 30+ FastAPI routers (agy, ai, assistant, chat, coding, coding_execution, computer, coworkers, finance, knowledge, mesh, remote_workspaces, ui_orchestrator, vision, voice, ...)
│   │   ├── coding/                       # AntigravityHeadlessManager, AntigravityEngine, CodexCLIAdapter, git_workspace, persistence, remote_companion_client
│   │   ├── computer/                     # ComputerControlEngine, browser_ops (CDP), gui_ops, native_ops, screen_perception, security, session
│   │   ├── core/                         # config, database, errors, execution_provider, logging, security
│   │   ├── coworkers/                    # contracts, execution, governance, registry, templates, computer_use
│   │   ├── devices/                      # contracts, registry, target_resolver, android/, windows/
│   │   ├── execution/                    # DesktopExecutionRegistry, policy (Class A-D), verification, windows/
│   │   ├── intelligence/                 # decision_engine, priority_engine, constraint_engine, goal_engine, briefing, reasoning, personal_model, situation, signals/
│   │   ├── knowledge/                    # service, retrieval, embeddings (iris-hash-v1), extraction, consolidation, jobs, permissions, markdown_sync, storage
│   │   ├── models/                       # SQLAlchemy ORM models
│   │   ├── schemas/                      # Pydantic schemas
│   │   ├── services/                     # agy_bridge, context_builder, memory_service, mesh_service, mesh_relay_service, payment_listener_service, notification_coworker_service, privacy_shield, vision_service, screen_perception_service, ...
│   │   ├── voice/                        # wake_word.py ('HEY IRIS' offline detector)
│   │   └── main.py                       # FastAPI lifespan & router wiring
│   ├── scripts/                          # migrate_sqlite_to_postgres.py, seed.py, backup_db.py, verify_*.py
│   ├── tests/                            # 702 pytest test cases
│   ├── pyproject.toml
│   ├── requirements.txt
│   └── run_daemon.py
├── desktop/                              # Electron 33 shell (main.cjs, preload.cjs, security.cjs, dist/)
├── docs/                                 # Architecture audits, milestone records, research docs
├── frontend/
│   ├── android/                          # Capacitor 8 + Kotlin/Compose assistant + Java plugins/listeners
│   ├── src/
│   │   ├── api/                          # client.ts, endpoints.ts, queryKeys.ts
│   │   ├── app/                          # App.tsx routes
│   │   ├── components/layout/            # AppShell, IrisOSStage, PersistentIrisSphere, HUDs
│   │   ├── features/                     # agy, ai, areas, chat, continuity, coworkers, diary, finance, fleet, focus, goals, gym, home, horizon, insights, knowledge, mesh, modules, projects, schedule, settings, startup, studio, tasks, today, vault
│   │   ├── hooks/                        # queries.ts (TanStack Query hooks)
│   │   ├── lib/                          # appLauncher.ts, irisAmbient.ts, screenCapture.ts, format.ts
│   │   ├── modules/registry.ts           # Module & navigation contract
│   │   ├── stores/                       # Zustand stores (index.ts, lensStore.ts)
│   │   └── styles/tokens.css             # Daylight design system tokens
│   └── package.json
├── remote_companion/                     # Colab / HF Spaces / Render companion (main.py, app.py, IRIS_Colab_Companion.ipynb)
├── scripts/                              # create-desktop-shortcut.ps1, install-desktop.ps1, iris-agy-profile.ps1, Launcher.cs, sync-desktop.cjs
├── COOLIFY.md / SUPABASE.md / VERCEL.md  # Deployment guides
├── docker-compose.yml / render.yaml / vercel.json
└── start-iris-app.bat / start-dev.bat / start-dev.ps1 / start-mesh-silent.vbs / reinstall-desktop.bat
```

### Operational Cheatsheet

```powershell
# 1. Launch Windows Desktop App + Silent Backend Daemon
C:\kirtan\IRIS\start-iris-app.bat

# 2. Run Development Servers Manually (Backend :8000 + Vite :5173)
C:\kirtan\IRIS\start-dev.ps1

# 3. Backend Test Suite (702 tests collected)
cd C:\kirtan\IRIS\backend
.\.venv\Scripts\python.exe -m pytest -q

# 4. Frontend Typecheck & Production Build
cd C:\kirtan\IRIS\frontend
npm run build

# 5. Sync Frontend Build + Electron Scripts into Packaged Desktop App
node C:\kirtan\IRIS\scripts\sync-desktop.cjs
# Or full clean reinstall:
C:\kirtan\IRIS\reinstall-desktop.bat

# 6. Rebuild & Sync Bundled Android Capacitor App
cd C:\kirtan\IRIS\frontend
npm run cap:build

# 7. Apply Database Migrations
cd C:\kirtan\IRIS\backend
.\.venv\Scripts\alembic.exe upgrade head
```

---
*IRIS Architecture Specification & Knowledge Transfer Guide — Synchronized with repository state on 2026-11-26.*
