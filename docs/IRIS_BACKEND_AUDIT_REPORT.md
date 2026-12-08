# IRIS Complete Backend Audit, Leak Check & JARVIS-Readiness Evaluation

**Audit Date:** 2026-12-07  
**Mode:** Strictly Non-Destructive (zero edits to application code; live `iris.db` snapshotted read-only via SQLite online backup API)  
**Repeatable Audit Runner:** [`scripts/audit_iris_backend.py`](../scripts/audit_iris_backend.py)  
**Existing Test Suite:** `851 passed, 6 skipped, 5 warnings` (`pytest -q --tb=short` in `backend/`)

---

## 1. Executive Scorecard

| Dimension | Score | Justification |
| :--- | :---: | :--- |
| **Intent Alignment** | **5.5 / 10** | Strong vision, but undermined by 3 competing memory/knowledge silos (`ai_memories`, Knowledge Graph v1, IRIS Brain v2) and 144 overlapping tools bolted onto one agent. |
| **Memory Hygiene & Leak-Freedom** | **4.5 / 10** | `_heuristic_extract`'s catch-all `else:` turns raw chat/voice utterances and meta-commands into Layer 1 `fact` stars (4 live leaks in `iris.db` incl. 1 `DEGREE=0` orphan); preference dedup is skipped when no project hub matches. |
| **Multi-Channel Ingestion** | **5.0 / 10** | MCP `stdio` and `CodebaseScanner` are solid, but `/api/brain/capture-chat` wakes `sleeping` projects and fails replay idempotency; `iris_voice` never loads `BrainGateway` context; `iris_chat` triple-writes all 3 memory stores. |
| **Tool Accuracy & Prompting** | **4.0 / 10** | `default_registry` exposes **144 tools (~30,491 schema tokens/turn)** with 9 overlapping memory tools across 3 silos, zero `query_brain` tool for chat, and divergent chat vs. voice system prompts. |
| **Latency & Concurrency** | **7.5 / 10** | `BrainGateway.query` is blazingly fast (p95 `4.6–14.1 ms` real DB; `14.0–111.6 ms` at 1,000 nodes), but `CodebaseScanner` takes `15.3 s` on `IRIS`, and `async def` routes run sync SQLite + embeddings on the asyncio event loop. |
| **Security & Egress** | **8.5 / 10** | `ContextPolicyEngine` masks 9/9 (100%) synthetic secret vectors, `0` secrets leaked in `iris.db`, `.env` values excluded by scanner; minor gaps in neighbor title scrubbing and unauthenticated loopback assumptions. |
| **JARVIS Completeness** | **5.5 / 10** | Impressive breadth (voice, desktop control, MCP, extension, finance/diary/email), but lacks unified cross-channel memory, proactive autonomy (briefings/consolidation/drift alerts), and automated self-healing. |

**Overall Verdict:** IRIS's **Brain v2 core (`BrainGateway` + SQLite WAL + FTS5 + `sqlite-vec`) is fast and structurally clean**, but the **surrounding backend is fragmented across three legacy/modern memory layers**, leaking conversational noise into `kb_nodes`, starving chat/voice of Brain v2 reads, and drowning the LLM in 144 tool schemas.

---

## 2. Exact Findings Table (P0 / P1 / P2)

**Summary Counts:** **6 P0** · **9 P1** · **5 P2** (**20 total findings**)

### P0 — Critical Bugs & Leaks (Fix Immediately)

| ID | Sev | Subsystem | Exact File:Line | Root Cause | Live Evidence / Benchmark Output | Minimal Recommended Fix |
| :--- | :---: | :--- | :--- | :--- | :--- | :--- |
| **P0-1** | P0 | Chat/Voice Ingestion | `backend/app/mcp/organizer.py:1077-1078` & `backend/app/mcp/ingestion.py:260-261` | `_heuristic_extract` has an unconditional `else:` branch that turns **every** non-empty utterance into a Layer 1 `fact` node (`title=cleaned[:160]`). When `sync_interaction_to_brain` runs with `use_llm_extractor=False`, raw chatter and meta-commands become `kb_nodes` stars. | Live `iris.db` contains 4 active noise leaks including `DEGREE=0` orphan `094cff1f` (`"alright then i have terminated the Nexus outreach..."`). Channel 1 test leaked `+1` `fact` for meta-command and `+1` orphan `fact` for `"I'm grabbing coffee until 5pm"`. | Remove the catch-all `else:` branch in `_heuristic_extract` (return `[]` when no high-confidence durable pattern matches), keeping verbatim transcripts strictly in `kb_episodes`. |
| **P0-2** | P0 | Noise Gate | `backend/app/mcp/gateway.py:61, 212-253` | `filter_layer1_noise` lacks filters for: (1) meta-commands aimed at IRIS, (2) raw `[USER]`/`[ASSISTANT]` voice transcripts, (3) general ephemeral chatter (`"grabbing coffee until 5pm"`), (4) questions without `?`, and (5) excludes `decision` from `NOISE_GATED_LAYER1_TYPES`. | Adversarial suite scored **4 / 9** (`noise_meta_command`, `noise_decision_meta`, `noise_ephemeral_coffee`, `noise_voice_transcript`, `noise_question_no_mark` all bypassed the gate). | Add `_META_COMMAND_RE`, `_VOICE_TRANSCRIPT_TAG_RE`, broader `_EPHEMERAL_CHATTER_RE`, and leading-interrogative checks without `?`; include `"decision"` in `NOISE_GATED_LAYER1_TYPES`. |
| **P0-3** | P0 | Dedup & Orphan Guard | `backend/app/mcp/ingestion.py:350, 451, 525-549` | Semantic deduplication (`reconcile_candidate`) only runs `if ... and parent_candidates:`. When no project hub matches (e.g. global preferences or unattached facts), dedup is **completely skipped** and `fact`/`decision`/`knowledge` nodes are created with **0 edges (`DEGREE=0`)**. | Channel 1 test: repeating `"from now on always use dark matte UI..."` twice created **2 duplicate `preference` nodes** (`+1` each time). `"I'm grabbing coffee until 5pm"` created a `DEGREE=0` orphan. | Default `parent_candidates` to `[ensure_self_anchor(db, self.organizer)]` for `preference`/`identity`/`habit_pattern` BEFORE line 350, and reject/drop unanchored `fact`/`knowledge` nodes with no hub. |
| **P0-4** | P0 | Lifecycle Integrity | `backend/app/mcp/organizer.py:301-302` & `backend/app/mcp/ingestion.py:188-194` | `resolve_or_create_node` defaults to `status="active"` and unconditionally executes `if status and status != node.status: node.status = status`. Any ingest with `project_hint` (extension `/capture-chat`, MCP `save_memory`, clipboard handoff) **silently wakes `sleeping` (or `archived`) projects back to `active`**. | Channel 5 E2E test: `project:marketory` (`status="sleeping"`) was **silently mutated to `status="active"`** after a single `POST /api/brain/capture-chat`. | Change `resolve_or_create_node` to `status: str | None = None`; only update `node.status` on an existing node when `status` is explicitly passed (and never overwrite `sleeping`/`archived` on implicit `project_hint` resolution). |
| **P0-5** | P0 | Chat & Voice Brain Reads | `backend/app/agent/registry.py:225-230`, `backend/app/agent/agent.py:538-655`, `backend/app/api/routes/voice.py:410-464` | **Neither `iris_chat` nor `iris_voice` reads `BrainGateway` (`kb_nodes`)!** Chat has `curate_knowledge` (write) but **no `query_brain` / `search_brain` tool** (its `search_knowledge` queries Knowledge Graph v1 `knowledge_nodes`). Voice startup `_load_live_voice_context` only queries `knowledge_claims` v1 and `ai_memories`. | `has_brain_query_tool_in_chat = false`; `voice_context_loads_brain_gateway = false`. Checkpoints, handoffs, codebase scans, and `/memory` updates in `kb_nodes` are invisible to both chat and voice. | Add a `query_brain` tool backed by `BrainGateway.query` to `brain_tools()`, and inject a compact `BrainGateway` active-project context pack into both chat and `_load_live_voice_context`. |
| **P0-6** | P0 | Architecture Split-Brain | `backend/app/agent/agent.py:439-465`, `backend/app/main.py:102-117`, `backend/app/models/knowledge.py`, `backend/app/models/ai_memory.py` | **Three competing memory systems** run simultaneously (`ai_memories`: 10 rows, Knowledge Graph v1: 36 nodes / 31 claims / 75 background jobs, IRIS Brain v2: 76 nodes / 61 episodes). Every chat turn triple-writes all three, while `knowledge.jobs.worker_loop` continuously polls/writes `iris.db` in the background. | Live `iris.db` has 67 tables with active rows across all 3 stores; running desktop backend PID `27792` mutated `iris.db` WAL/mtime during an idle 28s window. | Declare IRIS Brain v2 (`BrainGateway` + `kb_*`) the sole source of truth; deprecate/disable `knowledge.jobs.worker_loop` and `ai_memories` auto-extraction, migrating remaining `ai_memories` rows once into `kb_nodes`. |

### P1 — High-Impact Architecture, Accuracy & Latency Fixes

| ID | Sev | Subsystem | Exact File:Line | Root Cause | Live Evidence / Benchmark Output | Minimal Recommended Fix |
| :--- | :---: | :--- | :--- | :--- | :--- | :--- |
| **P1-1** | P1 | Tool Bloat | `backend/app/agent/registry.py:116-250` | `default_registry` registers **144 tools** (`146` in orchestrator), including 9 overlapping memory/knowledge tools across 3 silos. | Tool JSON schemas total **`121,965` chars (~`30,491` tokens)** injected on every LLM turn! | Consolidate memory tools to 2 (`query_brain`, `curate_knowledge`) and introduce intent-based dynamic tool routing (load domain toolpacks on demand, targeting ≤ 25 tools/turn). |
| **P1-2** | P1 | Browser Extension | `backend/app/api/routes/brain.py:341-361` | `/api/brain/capture-chat` bypasses `BrainGateway.ingest`, omits `fingerprint` on `IngestEnvelope`, and passes `structured_nodes=[]` (extracting no Layer 1 facts unless `save_as_handoff=True`). | Replaying the exact same `/capture-chat` payload twice produced **2 duplicate `kb_episodes` and 2 duplicate `handoff` nodes** (`replay_idempotent = false`). | Route `/capture-chat` through `BrainGateway.ingest` and compute a deterministic SHA-256 `fingerprint` from `(source_site, url, len(messages), last_message_hash)` for both episodes and handoffs. |
| **P1-3** | P1 | `/memory` Durability | `backend/app/mcp/memory_commands.py:39-40, 287` | `_PENDING_PLANS` and `_UNDO_TOKENS` are volatile process-local Python dicts. Also `_plan_removal` failed to enter `awaiting_confirmation` when matching a `sleeping` project hub. | Simulated restart caused `confirm_memory_plan` and `undo_memory_action` to throw `ValueError: not found or expired` (`confirm_survives_restart = false`, `undo_survives_restart = false`). | Persist pending plans and undo snapshots in a lightweight SQLite table (`kb_memory_plans`) with `expires_at` TTL; include `sleeping` projects in `_plan_removal` search scope. |
| **P1-4** | P1 | Gateway Bypasses | `backend/app/mcp/hooks.py:21`, `backend/app/api/routes/brain.py:342`, `backend/app/agent/tools/brain.py:99-113` | Multiple writers bypass `BrainGateway`: `hooks.py` instantiates `_hook_pipeline` directly; `brain.py:/capture-chat` instantiates `OntologyIngestionPipeline` directly; `ingest_clipboard_handoff_action` writes `KBNode` and `KBEpisode` raw. | Static audit confirmed 4 distinct write bypasses around `BrainGateway.ingest`. | Route all 4 write paths through a shared `BrainGateway.ingest(db, envelope)` helper. |
| **P1-5** | P1 | Async Event-Loop Blocking | `backend/app/api/routes/chat.py:117, 208`, `backend/app/agent/agent.py:457`, `backend/app/api/routes/ai.py`, `assistant.py`, `email.py`, `drive.py` | Dozens of `async def` FastAPI routes execute synchronous SQLAlchemy queries, `MemoryCommandEngine.execute_command`, and `sync_interaction_to_brain` (SQLite + embedding math) directly on the asyncio event loop. | Static audit found 50+ `async def` handlers using sync `Session = Depends(get_db)`. Blocks live voice WebSockets and concurrent HTTP requests during chat turns. | Offload sync DB/embedding calls in `async def` routes via `asyncio.to_thread(...)` or convert pure-sync endpoints to `def` so FastAPI runs them in the threadpool. |
| **P1-6** | P1 | CodebaseScanner Latency | `backend/app/mcp/codebase_scanner.py:1-1045` | `CodebaseScanner.scan` on `C:\kirtan\IRIS` took **`15.34 seconds`** (7.6× over its `< 2s` SLA) and emitted a **`67,468`-char (~`16.8k`-token)** blueprint. | Benchmark on `C:\kirtan\IRIS`: `duration_ms = 15338.2`, `blueprint_chars = 67468`. Also missed linking newly created project hubs to `self:kirtan`. | Skip large non-code dirs (`backups`, `data`, `docs` binaries, `tests` fixtures), parallelize/cache AST parsing by `(path, mtime, size)`, and cap blueprint output to ≤ 12k chars. |
| **P1-7** | P1 | Bridge Embedding Collision | `backend/app/mcp/organizer.py` (`EmbeddingService`) & `backend/app/mcp/gateway.py:561-579` | Distinct `tech` nodes (`React` vs `TypeScript` = **0.84**, `FastAPI` vs `TypeScript` = **0.796**) cluster dangerously close to the `0.85` global bridge dedup threshold. | Forensic dedup scan flagged **19 `tech` pairs ≥ 0.72** in live `iris.db` (top pair `tech:react` vs `tech:typescript` = `0.84`). | Strip generic `"tech "`/`"concept "` boilerplate prefix before embedding bridge nodes, or require lexical/alias overlap alongside cosine ≥ 0.92 for `BRIDGE_TYPES`. |
| **P1-8** | P1 | MCP Global Sleeping Leak | `backend/app/mcp/service.py` (`get_context_pack`) | Calling `iris_get_context_pack(project=None)` included a reference to `project:marketory` even when `status="sleeping"`. | Channel 4 MCP test: `sleeping_omitted_globally = false` (while `sleeping_accessible_explicitly = true`). | Exclude `sleeping` projects completely from default global `get_context_pack(project=None)` (or gate behind explicit `include_sleeping=True`). |
| **P1-9** | P1 | SQLite Lock Safety | `backend/app/mcp/hooks.py:137-255` | `sync_task_to_brain`, `sync_goal_to_brain`, `sync_project_to_brain`, and `sync_interaction_to_brain` perform read-then-write inside default `DEFERRED` transactions without `begin_immediate_write(db)` and swallow exceptions silently at `DEBUG` level. | Under cross-process FastAPI + MCP writes, SQLite ignores `busy_timeout` on `DEFERRED`→`WRITE` lock upgrades and throws `SQLITE_BUSY` immediately. | Wrap all `hooks.py` writes in `with begin_immediate_write(db):` and log failures at `WARNING` level. |

### P2 — Polish & Hardening

| ID | Sev | Subsystem | Exact File:Line | Root Cause | Live Evidence / Benchmark Output | Minimal Recommended Fix |
| :--- | :---: | :--- | :--- | :--- | :--- | :--- |
| **P2-1** | P2 | Prompt Caching & Hygiene | `backend/app/agent/agent.py:552-624` | Dynamic `{unavailable}` and `{email_summary}` are interpolated inside the static system prompt prefix (invalidating Gemini implicit prompt caching); rule numbering skips `7.` → `9.`; chat and voice prompts diverge in persona. | Static inspection of `agent.py:560-624` vs `voice.py:507-521`. | Move `{unavailable}` and `{email_summary}` to the volatile tail section; share a single canonical `IRIS_CORE_PERSONA` constant across chat and voice. |
| **P2-2** | P2 | Skeleton Filter | `backend/app/mcp/ingestion.py:124` | `load_live_skeleton` filters `KBNode.status != "superseded"` but does **not** exclude `archived` hubs. | Archived projects/tasks can still match free-form text in `haystack` and receive new child edges. | Filter `KBNode.status.notin_(("superseded", "archived"))`. |
| **P2-3** | P2 | Relational Bridge Scaling | `backend/app/mcp/gateway.py:1251` | `_retrieve_relational_bridge` loads **all** active `KBEdge` rows into Python (`db.query(KBEdge).filter(valid_to.is_(None)).all()`). | At 1,000 nodes, `relational_bridge` p95 jumped to **`111.64 ms`** (vs `14–27 ms` for all other intents). Will exceed 150 ms around ~1,500–2,000 nodes. | Filter SQL query to `relation_type.in_(("USES_TECH", "APPLIES_CONCEPT"))` or join through `KBNode.node_type.in_(("tech", "concept"))`. |
| **P2-4** | P2 | Graph UI Title Scrubbing | `backend/app/api/routes/brain.py:962-972` | `_serialize_neighbor` returns `n.title` raw without running `policy.scrub_outbound_payload` (unlike `summary`/`attributes`). | Static audit of `brain.py:966`. | Mask `n.title` when `n.sensitivity == "secret"` and scrub operational titles through `policy.scrub_outbound_payload`. |
| **P2-5** | P2 | Deprecation & Cleanups | `backend/tests/*` & `backend/app/*` | 5 pytest warnings (`HTTP_422_UNPROCESSABLE_ENTITY`, `datetime.utcnow()`); `desktop/backend.pid` untracked in repo root. | `pytest -q` emitted 5 warnings. | Replace `datetime.utcnow()` with `utcnow()` and add `desktop/backend.pid` to `.gitignore`. |

---

## 3. Live `iris.db` Forensic Breakdown

Snapshot taken read-only from `C:\kirtan\IRIS\backend\iris.db` (`3,018,752` bytes, `67` tables):

### 3.1 Competing Memory Store Row Counts
| Subsystem | Tables & Live Row Counts |
| :--- | :--- |
| **IRIS Brain v2 (`kb_*`)** | `kb_nodes`: **76** · `kb_edges`: **90** · `kb_episodes`: **61** · `kb_nodes_fts`: **76** · `mcp_policy_audit`: **5** · `mcp_sync_cursors`: **0** |
| **Knowledge Graph v1 (`knowledge_*`)** | `knowledge_nodes`: **36** · `knowledge_claims`: **31** · `knowledge_embeddings`: **31** · `knowledge_jobs`: **75** · `knowledge_sources`: **46** · `knowledge_versions`: **91** |
| **Legacy Memory (`ai_memories`)** | `ai_memories`: **10** · `ai_conversations`: **8** · `ai_messages`: **82** |
| **Active Domain Tables** | `goals`: **7** · `projects`: **2** · `tasks`: **2** · `recurring_schedules`: **10** · `leads`: **4** · `outreach_activities`: **3** · `coworkers`: **4** · `focus_sessions`: **4** (finance, habits, workouts, diary, email, coding: **0** rows each) |

### 3.2 `kb_nodes` Distribution & Health
- **By Layer:** Layer 1 (`knowledge`): **57** · Layer 2 (`execution`): **19**
- **By Type:** `tech` (15), `fact` (14), `decision` (12), `concept` (9), `goal` (7), `checkpoint` (7), `project` (5), `task` (2), `handoff` (2), `habit_pattern` (1), `priority` (1), `self` (1)
- **By Status:** `active` (63), `completed` (9), `archived` (2), `pending` (2), `sleeping` (0)
- **Index, Vector & Relational Integrity (ALL PASS ✅):**
  - FTS5 Parity: `76 / 76` (`0` missing, `0` extra)
  - Vectors: `76 / 76` populated, `768`-dim, `0` NULL, `0` NaN/Inf, `0` non-unit L2 norms
  - Graph Structure: `self:kirtan` present, `0` unanchored projects, `0` dangling edges, `0` self-loops, `0` duplicate edges, `0` unlinked episodes
  - Secrets: `0` secret patterns in `kb_nodes`; `ContextPolicyEngine` scrubbed **9 / 9 (100%)** synthetic secrets

### 3.3 Live Noise & Orphan Leaks Detected in `iris.db`
| Node ID | Type | Degree | Source Client | Leak Class | Preview |
| :--- | :--- | :---: | :--- | :--- | :--- |
| `094cff1f...` | `fact` | **0** | `iris_chat` | `meta_command` + **orphan** | `"alright then i have terminated the Nexus outreach for now and stopped working on NEXUS..."` |
| `15e49a73...` | `fact` | 1 | `iris_chat` | `verbatim_question` | `"hi iris can you update your database based upon whatever information i provide?"` |
| `27474e94...` | `fact` | 1 | `iris_memory_sync` | `ephemeral_chatter` | `"Has a deep work block for MARKETORY lasting until 8 pm."` |
| `a2c18e08...` | `fact` | 1 | `iris_memory_sync` | `ephemeral_chatter` | `"Deep Work block is scheduled for 11:00–20:00 daily."` |

---

## 4. Channel-by-Channel Audit Matrix

| Channel | Gateway Enforced? | Reads Brain v2? | Noise / Dedup Fidelity | Lifecycle (`sleeping`) Safe? | Key Gaps Found |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **1. Text Chat (`iris_chat`)** | ❌ Bypass (`hooks.py` → `_hook_pipeline`) | ❌ No (`search_knowledge` reads v1; no `query_brain` tool) | ❌ Leaks meta-commands & ephemeral chatter; skips dedup on unattached preferences | ⚠️ Indirectly safe if no `project_hint`, but leaks raw text | Triple-writes all 3 memory stores; sync DB/embeddings on `async def` event loop; 144 tool schemas (~30.5k tokens). |
| **2. Voice (`iris_voice`)** | ❌ Bypass (`voice.py` → `hooks.py`) | ❌ No (`_load_live_voice_context` reads v1 + `ai_memories` only) | ❌ `[USER]...[ASSISTANT]...` bypasses `filter_layer1_noise` on non-`?` turns | ⚠️ Same as chat | Separate hardcoded persona prompt; cannot see MCP checkpoints/handoffs/codebase scans at voice startup. |
| **3. `/memory` Commands** | ✅ Uses `BrainGateway` | ✅ Yes | ✅ Deterministic switch/sleep fast-paths work | ⚠️ `_plan_removal` missed `sleeping` project hub | `_PENDING_PLANS` & `_UNDO_TOKENS` are in-memory dicts (lost on server restart/reload). |
| **4. Antigravity MCP (`stdio`)** | ✅ Uses `IrisBrainService` + `BrainGateway` | ✅ Yes | ✅ Clean structured tools; `CodebaseScanner` excludes `.env` values & binaries | ❌ `sleeping` project appeared in global `get_context_pack(project=None)` | Spawns cleanly from `%TEMP%` (`2.16s` cold start, 10 tools / ~`1,879` schema tokens); `iris_scan_codebase` takes `15.3s` on `IRIS`. |
| **5. Browser Extension (`/api/brain/*`)** | ❌ Bypass (`/capture-chat` calls `OntologyIngestionPipeline`) | ✅ Yes (`/inject-context` via service + policy) | ❌ Non-idempotent replay (2 replays → 2 episodes + 2 handoffs); `structured_nodes=[]` | ❌ **Wakes `sleeping` projects to `active`!** | Missing replay `fingerprint` and `preserve_status` guard. |
| **6. Other Subsystems** | ⚠️ Partial (`tasks`/`goals`/`projects` via `hooks.py`) | ❌ No | ⚠️ `hooks.py` omits `begin_immediate_write` | ⚠️ `sync_project_to_brain` overwrites status | Finance, Habits, Workouts, Diary, Email, Drive, Coding, Coworkers, Mesh are wired as 100+ routes/tools but have 0 live rows in `iris.db` (massive unused surface area). |

---

## 5. Latency, Payload & Concurrency Benchmarks

Measured via `scripts/audit_iris_backend.py` (offline embeddings, SQLite WAL + `sqlite-vec`):

### 5.1 `BrainGateway.query` Latency (Real `iris.db` [76 nodes] vs. Stress DB [1,000 nodes])
| Intent | Real DB p50 (ms) | Real DB p95 (ms) | 1,000-Node p50 (ms) | 1,000-Node p95 (ms) | Target (<150ms) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `project_brief` | 3.10 | 14.08 | 11.78 | 15.73 | ✅ PASS |
| `exact_identifier` | 3.85 | 5.58 | 15.71 | 21.49 | ✅ PASS |
| `temporal_history` | 5.75 | 9.58 | 22.56 | 27.58 | ✅ PASS |
| `relational_bridge` | 2.95 | 5.07 | 23.05 | **111.64** | ⚠️ Watch (full edge scan) |
| `execution_status` | 2.67 | 4.63 | 8.57 | 13.97 | ✅ PASS |
| `semantic_recall` | 5.71 | 7.35 | 19.73 | 27.41 | ✅ PASS |

### 5.2 Write, Scan, MCP Payload & Concurrency Metrics
| Benchmark | Result | Assessment |
| :--- | :--- | :--- |
| `BrainGateway.ingest` (`filtered_noise`, 1k DB) | p50 `9.40 ms` / p95 `26.73 ms` | ✅ Fast |
| `BrainGateway.ingest` (`ADD`, 1k DB) | p50 `19.58 ms` / p95 `26.09 ms` | ✅ Fast |
| `BrainGateway.ingest` (`NOOP`, 1k DB) | p50 `20.21 ms` / p95 `26.30 ms` | ✅ Fast |
| `CodebaseScanner.scan` (`C:\kirtan\IRIS`) | **`15,338.2 ms`** (`67,468` chars blueprint) | ❌ 7.6× over `<2s` target |
| MCP `stdio` Cold Start (from `%TEMP%`) | `2,157.9 ms` (`10` tools, `7,516` chars / ~`1,879` tokens) | ✅ Healthy |
| MCP `iris_get_context_pack` Global Payload | `3,294` chars (~`823` tokens) | ✅ Compact |
| Chat `default_registry` Tool Schema Footprint | **`121,965` chars (~`30,491` tokens)** across `144` tools | ❌ Critical bloat |
| SQLite WAL Concurrency (6 threads × 10 writes) | `0` lock errors (`begin_immediate` & `deferred`) | ✅ WAL + `busy_timeout=5000` solid in-process (still add `begin_immediate` to `hooks.py` for cross-process safety) |

---

## 6. JARVIS Completeness Gap Analysis & Prioritized Roadmap

### 6.1 Verified Strengths Today
- **Fast, deterministic Brain v2 core:** Sub-30 ms hybrid FTS5 + vector + graph retrieval even at 1,000 nodes; 100% FTS5/vector/edge integrity in live `iris.db`.
- **Rock-solid egress security:** `ContextPolicyEngine` masks 100% of tested credential formats; `CodebaseScanner` safely extracts `.env` keys without values.
- **Clean MCP `stdio` server:** Zero relative-path bugs, compact ~1.9k-token tool schema, independent client cursors, and structured handoffs/checkpoints.
- **Rich execution primitives:** Working Windows app registry, action batching, Gemini Live voice bridge, and 851 passing unit/integration tests.

### 6.2 Architectural Missteps ("Built the Wrong Thing")
1. **Three Parallel Memory Brains:** Keeping `ai_memories`, Knowledge Graph v1 (`knowledge_*` + background worker), and Brain v2 (`kb_*`) all alive simultaneously causes triple-writes, split-brain reads, and confused tool routing.
2. **Monolithic 144-Tool Dump:** Registering every speculative life-management tool (finance, workouts, habits, slack, coworkers, drive, mesh) into every chat prompt wastes ~30.5k tokens/turn and degrades tool selection even when those tables have 0 rows.
3. **Unfiltered Raw-Turn Capture into Layer 1:** Treating `kb_nodes` like a chat log via `_heuristic_extract`'s `else:` branch defeats the entire purpose of a curated two-layer knowledge graph.

### 6.3 Missing JARVIS Pillars (Ranked by Effort vs. Daily Leverage)
1. **True Cross-Channel Memory Continuity (Low Effort · Massive Leverage):** Wire `BrainGateway` reads into `iris_chat` (`query_brain` tool + compact context pack) and `iris_voice` (`_load_live_voice_context`), and unify IRIS's persona prompt across text and voice so every surface shares one live brain.
2. **Proactive Autonomy & Sleep-Time Consolidation (Medium Effort · Massive Leverage):** Add a lightweight scheduled daemon (or on-idle job) that generates daily morning/evening briefings, surfaces overdue tasks/blockers/pending MCP handoffs proactively, and runs nightly **sleep-time memory consolidation** (extracting durable facts from `kb_episodes`, resolving contradictions, decaying stale operational facts, and pruning `DEGREE=0` orphans).
3. **Dynamic Tool Routing + Real-World Action Reliability (Medium Effort · High Leverage):** Replace the 144-tool dump with intent-scoped toolpacks (≤20 tools/turn), add automated `iris.db` backup/export/restore snapshots, and add structured observability (per-turn latency, token cost, tool-call success rate, and subsystem health dashboard).
4. **External World Connectors (Medium-High Effort · High Leverage):** Live web research/browsing tool in chat/voice, calendar/reminder push notifications, and lightweight tech/article/Instagram intake directly into `BrainGateway`.

### 6.4 Prioritized Fix Roadmap
- **Week 1 (P0 Leak & Split-Brain Closure):** Fix `P0-1` through `P0-6` — remove `_heuristic_extract` catch-all, harden `filter_layer1_noise`, fix unanchored preference dedup, preserve `sleeping` status in `resolve_or_create_node`, wire `query_brain` + Brain v2 context into chat & voice, clean the 4 live leaks in `iris.db`, and retire Knowledge Graph v1 worker + `ai_memories` auto-writes.
- **Week 2 (P1 Accuracy, Idempotency & Latency):** Fix `P1-1` through `P1-9` — dynamic tool routing (144 → ≤25 tools/turn), `/capture-chat` replay fingerprinting + `BrainGateway` routing, SQLite-backed `/memory` plans/undo, `asyncio.to_thread` offload on async routes, `CodebaseScanner` caching (<2s), `hooks.py` `begin_immediate_write`, and MCP global sleeping omission.
- **Week 3+ (Phase-Next JARVIS Pillars):** Ship nightly sleep-time `kb_episodes` consolidation + orphan self-healer, proactive morning briefing + handoff notifications, automated `iris.db` versioned backups, and web-search / calendar triggers.
