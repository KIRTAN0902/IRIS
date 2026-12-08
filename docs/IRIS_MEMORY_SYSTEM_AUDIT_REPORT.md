# IRIS Complete Memory System Audit, Lone-Star Forensics & Librarian Architecture Critique

**Audit Date:** 2026-12-08  
**Mode:** Strictly Non-Destructive Offline Forensics (`0` live LLM calls, `0` mutations to `iris.db`, backups, or application code)  
**Snapshots Analyzed:**
- Live DB (via SQLite Online Backup API temp copy): `C:\kirtan\IRIS\backend\iris.db` (`102` nodes, `119` edges, `90` episodes, `102/102` FTS5 parity)
- Pre-Librarian Baseline: `C:\kirtan\IRIS\backend\backups\iris_pre_librarian_20261208_112056.db` (`97` nodes, `114` edges)
- Diagnostic Script: [diagnose_memory_graph.py](file:///C:/kirtan/IRIS/scripts/diagnose_memory_graph.py)

---

## 1. Executive Verdict & Memory System Scorecard

### Executive Verdict
1. **Why ~24 Lone Stars Appeared Around the Outer Perimeter of `brain-ui`:**
   - **Surprise Forensic Ground Truth:** In SQLite (`iris.db`) and `/api/brain/graph`, **ZERO** Layer-1 nodes have `degree == 0` and **ZERO** Layer-1 nodes are unreachable from `self:kirtan`. (Only **4** pre-existing Layer-2 execution nodes form 2 disconnected SQL islands.)
   - **The Real Culprit (24 Visually Detached Stars):** All **24 `tech:*` and `concept:*` nodes** have **zero `CONTAINMENT` edges** — they connect *exclusively* via `ASSOCIATIVE` edges (`USES_TECH`, `APPLIES_CONCEPT`). When Librarian shipped, `CosmosCanvas.tsx` was changed to render associative edges at **`0.11` opacity** (`rgba(164, 182, 206, 0.11)` on `#020306` black, `CosmosCanvas.tsx:550`) and **`0.28px` width** (`CosmosCanvas.tsx:586`) — **literally invisible** unless hovered — while slashing their spring strength to **`0.12`** (`CosmosCanvas.tsx:296`, **6.8× weaker** than containment's `0.82`) under full outward charge repulsion (`-91` to `-134`, `CosmosCanvas.tsx:249`). Worse, `librarian_reshelve_db.py --apply` re-linked **14** of those 24 stars from `project:iris` (depth 1) down to depth-2 `feature:iris-*` shelves, pushing them to **depth 3** with `0.12` spring force, flinging them to the outer perimeter as apparent disconnected lone stars.
2. **Collateral Damage from `librarian_reshelve_db.py --apply`:**
   - Blind offline clustering (`_SPLIT_BUCKETS` + `_derive_cluster_title`) polluted `project:iris` with nonsensical/misplaced shelves: **`feature:iris-nutrition-recovery` ("Nutrition & Recovery")** inside a software project (triggered by a mis-attached sleep constraint!), **`feature:iris-hands-free` ("Hands & Free")** from splitting a hyphenated word, **`feature:iris-core-notes`** as a junk drawer, and **`feature:iris-brain-memory`** still overcrowded at **24 edges** (3× the `max_direct_leaves=8` cap).
   - `split_shelf` (`librarian.py:1244, 1360-1369`) moved **all 7 `checkpoint:*`, 1 `handoff:*`, and 2 `priority:*` Layer-2 execution nodes** off `project:iris` onto depth-2 `feature:*` shelves — **silently breaking** `brain.py:780-797` (`expand_project_execution`), `brain.py:820-856` (`exec_summaries` badges), and `gateway.py:1445-1446` (`_exec_execution_status`), all of which query strictly 1-hop neighbors of `project:iris`.
3. **Librarian Verdict:** **OPTION B — SIMPLIFY / HYBRIDIZE.** Keep emergent depth (`depth = 0..N` via BFS), explicit/curated shelves (`feature`, `pillar`, `topic`), and `kb_memory_plans` undo snapshots. **Remove** deterministic offline `SPLIT_SHELF` auto-clustering (`_SPLIT_BUCKETS`, `_derive_cluster_title`, and `SleepTimeConsolidator` Pass E auto-splitting) and fix the `CONTAINMENT`/`ASSOCIATIVE` UI physics + 1-hop execution regressions.
4. **Immediate Recovery Action:** **ROLL BACK FIRST** (either revert via undo token `libundo-a5b5dde8bf67` or restore `iris_pre_librarian_20261208_112056.db`) before applying any code fixes.

### Memory System Scorecard (`0–10`)

| Dimension | Score | Evidence-Backed Assessment |
|---|---|---|
| **Graph Integrity** | **5.5 / 10** | `0` SQL degree-0 nodes & `102/102` FTS5 parity are strong, but `4` Layer-2 nodes sit in 2 unreachable SQL islands, `split_shelf` hard-deletes edges (`db.delete`) with zero post-write invariant checks, and Layer-2 execution nodes were detached from `project:iris`. |
| **Ingestion Quality** | **4.0 / 10** | Raw browser chat chrome (`"You said..."`, `"Gemini said..."`), ephemeral voice commands (`"hands-free mode is activated"`), personal sleep constraints, and contacts (`Ishita Shah`) were all dumped as permanent `decision`/`fact` nodes under `project:iris`. |
| **Librarian Design** | **4.5 / 10** | Dynamic BFS `depth` + `kb_memory_plans` undo are solid; deterministic offline `SPLIT_SHELF` clustering (`_SPLIT_BUCKETS`, `"Hands & Free"`, `"Nutrition & Recovery"` under `project:iris`) and automatic Pass E splitting are net-negative noise generators. |
| **Retrieval Accuracy** | **5.0 / 10** | Intent routing works for explicit `project_brief` (`NETR`), but `semantic_recall_rrf` and `exact_identifier` have **zero minimum relevance threshold** — querying `"workout gym fitness"` returns 12 unrelated NEXUS/NETR nodes, and `limit=8` returns `12` nodes. |
| **Temporal / Conflict Handling** | **3.5 / 10** | `0` superseded nodes in live DB; `project:netra` and `project:city-surveillance` ("NETR") coexist as active hubs; exact duplicates coexist across types (`fact` vs `priority`, `fact` vs `preference`, `fact` vs `decision`). |
| **UI Parity (`brain-ui`)** | **4.5 / 10** | `/api/brain/graph` omits `KBEdge.valid_to.is_(None)` filter (`brain.py:808-817`), and `CosmosCanvas.tsx` makes 24 associative-only stars fly to the perimeter with invisible `0.11`-opacity / `0.28px` links. |
| **Foolproof Readiness** | **4.2 / 10** | Missing transactional post-write graph invariant gate, missing retrieval regression eval harness, and dangerous autonomous Pass E re-shelving in `SleepTimeConsolidator`. |

---

## 2. Complete Per-Star Forensic Table (All 28 Flagged Stars)

### Summary Counts (Live `iris.db` vs. `pre_librarian` Backup vs. `/api/brain/graph`)

| Metric | `pre_librarian` Backup | Live `iris.db` (SQL) | `/api/brain/graph` (Default UI) |
|---|---:|---:|---:|
| Total nodes (`non-archived, non-superseded`) | 91 | 96 (`L1=74`, `L2=22`) | 74 (`L1` only) |
| Active edges (`valid_to IS NULL`) | 113 | 118 (`+46` added, `-41` deleted) | 86 (`0` expired leaked currently, though filter is missing!) |
| Degree-0 nodes (true SQL orphans) | 0 | **0** | **0** |
| Unreachable from `self:kirtan` (all active edges) | 4 (`L2` islands) | **4** (`L2` islands) | **0** |
| Unreachable via `CONTAINMENT` edges only | 28 | **28** (`4` L2 islands + `24` associative-only L1) | **24** (all `tech:*` / `concept:*` stars) |
| Visually detached outer-perimeter stars in `brain-ui` | 0 (prior to 0.12 spring / 0.11 opacity) | — | **24** (`14` re-linked deeper by Librarian + `10` untouched associative-only) |

### Complete Per-Star Diagnostic Table (Every Lone / Disconnected / Visually Detached Star)

| # | Node ID | Canonical Key | Title | Type | Layer | Status | Source | API Depth | Edges Before (`pre_librarian`) | Active SQL Edges Now | Exp SQL | API Vis | Exact Root Cause |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | `12484bda` | `tech:typescript` | TypeScript | `tech` | `knowledge` | `active` | `antigravity` | `2` | `IN:USES_TECH->project:city-surveillance` | `IN:USES_TECH->project:city-surveillance` | 0 | 1 | `associative_only_no_containment_ui_invisible` |
| 2 | `17ed33f3` | `goal:build-marketory-into-a-leading-ai-systems-company` | Build MARKETORY into a leading AI systems co | `goal` | `execution` | `active` | `iris` | `None` | `IN:ADVANCES->task:draft-initial-nexus-architecture-spec` | `IN:ADVANCES->task:draft-initial-nexus-architecture-spec` | 0 | 0 | `disconnected_island_in_sql` |
| 3 | `1e68e803` | `tech:react` | React | `tech` | `knowledge` | `active` | `antigravity` | `2` | `IN:USES_TECH->project:iris; project:city-surveillance; project:nexus` | `IN:USES_TECH->project:iris; project:city-surveillance; project:nexus` | 0 | 3 | `associative_only_no_containment_ui_invisible` |
| 4 | `255c6008` | `tech:websockets` | WebSockets | `tech` | `knowledge` | `active` | `antigravity` | `2` | `IN:USES_TECH->project:city-surveillance; project:netra` | `IN:USES_TECH->project:city-surveillance; project:netra` | 0 | 2 | `associative_only_no_containment_ui_invisible` |
| 5 | `2729ab90` | `concept:deterministic-verification` | Deterministic Verification | `concept` | `knowledge` | `active` | `antigravity` | `2` | `IN:APPLIES_CONCEPT->project:city-surveillance; project:nexus` | `IN:APPLIES_CONCEPT->project:city-surveillance; project:nexus` | 0 | 2 | `associative_only_no_containment_ui_invisible` |
| 6 | `2d72105f` | `concept:egress-only-policy` | Egress-Only Policy | `concept` | `knowledge` | `active` | `reconcile` | `3` | `IN:APPLIES_CONCEPT->project:iris` | `IN:APPLIES_CONCEPT->feature:iris-brain-memory` | 0 | 1 | `associative_only_relinked_by_librarian_ui_invisible` |
| 7 | `5a1d2dd3` | `tech:threejs` | Three.js | `tech` | `knowledge` | `active` | `reconcile` | `3` | `IN:USES_TECH->project:iris` | `IN:USES_TECH->feature:iris-core-notes` | 0 | 1 | `associative_only_relinked_by_librarian_ui_invisible` |
| 8 | `62d7d4e0` | `concept:ontology-governance` | Ontology Governance | `concept` | `knowledge` | `active` | `reconcile` | `3` | `IN:APPLIES_CONCEPT->project:iris` | `IN:APPLIES_CONCEPT->feature:iris-brain-memory` | 0 | 1 | `associative_only_relinked_by_librarian_ui_invisible` |
| 9 | `6409d3a8` | `concept:local-first-architecture` | Local-First Architecture | `concept` | `knowledge` | `active` | `reconcile` | `2` | `IN:APPLIES_CONCEPT->project:iris; project:city-surveillance` | `IN:APPLIES_CONCEPT->project:city-surveillance; feature:iris-brain-memory` | 0 | 2 | `associative_only_relinked_by_librarian_ui_invisible` |
| 10 | `89c02dd4` | `tech:remotion` | Remotion | `tech` | `knowledge` | `active` | `antigravity` | `2` | `IN:USES_TECH->project:city-surveillance` | `IN:USES_TECH->project:city-surveillance` | 0 | 1 | `associative_only_no_containment_ui_invisible` |
| 11 | `8df84457` | `tech:gemini-live` | Gemini Live | `tech` | `knowledge` | `active` | `reconcile` | `3` | `IN:USES_TECH->project:iris` | `IN:USES_TECH->feature:iris-brain-memory` | 0 | 1 | `associative_only_relinked_by_librarian_ui_invisible` |
| 12 | `91e2f6c4` | `task:draft-initial-nexus-architecture-spec` | Draft initial NEXUS architecture spec | `task` | `execution` | `completed` | `iris` | `None` | `OUT:ADVANCES->goal:build-marketory-into-a-leading-ai-systems-company` | `OUT:ADVANCES->goal:build-marketory-into-a-leading-ai-systems-company` | 0 | 0 | `disconnected_island_in_sql` |
| 13 | `9d82da64` | `tech:vite` | Vite | `tech` | `knowledge` | `active` | `antigravity` | `2` | `IN:USES_TECH->project:nexus` | `IN:USES_TECH->project:nexus` | 0 | 1 | `associative_only_no_containment_ui_invisible` |
| 14 | `9fca8940` | `goal:b-tech-ai-ml-semester-4-excellence` | B.Tech AI & ML Semester 4 Excellence | `goal` | `execution` | `active` | `iris` | `None` | `IN:ADVANCES->task:compiler-design-lab-quiz-1` | `IN:ADVANCES->task:compiler-design-lab-quiz-1` | 0 | 0 | `disconnected_island_in_sql` |
| 15 | `a7396049` | `tech:sqlite-vec` | sqlite-vec | `tech` | `knowledge` | `active` | `reconcile` | `3` | `IN:USES_TECH->project:iris` | `IN:USES_TECH->feature:iris-brain-memory` | 0 | 1 | `associative_only_relinked_by_librarian_ui_invisible` |
| 16 | `b2a1a6db` | `concept:multi-agent-orchestration` | Multi-Agent Orchestration | `concept` | `knowledge` | `active` | `gemini_browser` | `2` | `IN:APPLIES_CONCEPT->project:iris; project:city-surveillance` | `IN:APPLIES_CONCEPT->project:city-surveillance; feature:iris-brain-memory` | 0 | 2 | `associative_only_relinked_by_librarian_ui_invisible` |
| 17 | `ba020e9e` | `tech:fastapi` | FastAPI | `tech` | `knowledge` | `active` | `antigravity` | `2` | `IN:USES_TECH->project:city-surveillance` | `IN:USES_TECH->project:city-surveillance` | 0 | 1 | `associative_only_no_containment_ui_invisible` |
| 18 | `bd61d75f` | `tech:playwright` | Playwright | `tech` | `knowledge` | `active` | `antigravity` | `2` | `IN:USES_TECH->project:city-surveillance; project:nexus` | `IN:USES_TECH->project:city-surveillance; project:nexus` | 0 | 2 | `associative_only_no_containment_ui_invisible` |
| 19 | `c2e4061d` | `concept:knowledge-graph` | Knowledge Graph | `concept` | `knowledge` | `active` | `reconcile` | `3` | `IN:APPLIES_CONCEPT->project:iris` | `IN:APPLIES_CONCEPT->feature:iris-brain-memory` | 0 | 1 | `associative_only_relinked_by_librarian_ui_invisible` |
| 20 | `c92e0183` | `task:compiler-design-lab-quiz-1` | Compiler Design Lab quiz 1 | `task` | `execution` | `completed` | `iris` | `None` | `OUT:ADVANCES->goal:b-tech-ai-ml-semester-4-excellence` | `OUT:ADVANCES->goal:b-tech-ai-ml-semester-4-excellence` | 0 | 0 | `disconnected_island_in_sql` |
| 21 | `cac834c6` | `tech:sqlite-wal` | SQLite WAL | `tech` | `knowledge` | `active` | `reconcile` | `2` | `IN:USES_TECH->project:iris; project:city-surveillance` | `IN:USES_TECH->project:city-surveillance; feature:iris-brain-memory` | 0 | 2 | `associative_only_relinked_by_librarian_ui_invisible` |
| 22 | `d6eb5ee4` | `tech:chrome-extension` | Manifest V3 Extension | `tech` | `knowledge` | `active` | `reconcile` | `3` | `IN:USES_TECH->project:iris` | `IN:USES_TECH->feature:iris-brain-memory` | 0 | 1 | `associative_only_relinked_by_librarian_ui_invisible` |
| 23 | `d6ff0b8f` | `concept:spatial-visualization` | Spatial Visualization | `concept` | `knowledge` | `active` | `reconcile` | `3` | `IN:APPLIES_CONCEPT->project:iris` | `IN:APPLIES_CONCEPT->feature:iris-core-notes` | 0 | 1 | `associative_only_relinked_by_librarian_ui_invisible` |
| 24 | `dae5465a` | `concept:voice-pipeline` | Voice Pipeline | `concept` | `knowledge` | `active` | `reconcile` | `2` | `IN:APPLIES_CONCEPT->project:iris; project:city-surveillance` | `IN:APPLIES_CONCEPT->project:city-surveillance; feature:iris-agent-tools` | 0 | 2 | `associative_only_relinked_by_librarian_ui_invisible` |
| 25 | `db6321a0` | `tech:fts5` | SQLite FTS5 | `tech` | `knowledge` | `active` | `reconcile` | `3` | `IN:USES_TECH->project:iris` | `IN:USES_TECH->feature:iris-brain-memory` | 0 | 1 | `associative_only_relinked_by_librarian_ui_invisible` |
| 26 | `ddf395db` | `tech:python` | Python | `tech` | `knowledge` | `active` | `gemini_browser` | `2` | `IN:USES_TECH->project:iris; project:city-surveillance; project:nexus` | `IN:USES_TECH->project:iris; project:city-surveillance; project:nexus` | 0 | 3 | `associative_only_no_containment_ui_invisible` |
| 27 | `f0a29178` | `tech:mcp` | MCP | `tech` | `knowledge` | `active` | `reconcile` | `3` | `IN:USES_TECH->project:iris` | `IN:USES_TECH->feature:iris-brain-memory` | 0 | 1 | `associative_only_relinked_by_librarian_ui_invisible` |
| 28 | `fc808187` | `concept:computer-vision` | Computer Vision | `concept` | `knowledge` | `active` | `antigravity` | `2` | `IN:APPLIES_CONCEPT->project:city-surveillance` | `IN:APPLIES_CONCEPT->project:city-surveillance` | 0 | 1 | `associative_only_no_containment_ui_invisible` |

### Exact `File:Line` Root-Cause Trace
1. **[CosmosCanvas.tsx:249,279,296,550,586](file:///C:/kirtan/IRIS/brain-ui/src/components/CosmosCanvas.tsx#L249-L299) (Visual Lone-Star Mechanism):**
   - `linkForce.strength` returns `0.12` for associative links (`:296`) vs `0.82` for containment (`:297`), while `charge.strength` pushes all non-root nodes outward at `-91` to `-134` (`:249`) and `linkForce.distance` sets bridge target distance to `105 * scaleDist` (`:279`).
   - `linkColor` draws associative filaments at `rgba(164, 182, 206, 0.11)` (`:550`) with `linkWidth` of `0.28` (`:586`) — effectively invisible on `#020306`. Because `tech` and `concept` nodes have **zero** containment edges, all **24** float out to the perimeter as apparent disconnected lone stars.
2. **[librarian.py:1282-1297,1371-1383](file:///C:/kirtan/IRIS/backend/app/mcp/librarian.py#L1282-L1383) (Depth-3 Drift & Mis-Assignment of 14 Satellites):**
   - `split_shelf` moves `USES_TECH`/`APPLIES_CONCEPT` edges off `project:iris` onto depth-2 `feature:*` shelves using crude token overlap. This pushed 10 IRIS-only tech/concept nodes to depth 3 and mis-assigned `tech:gemini-live` to `feature:iris-brain-memory`, `tech:threejs` to `feature:iris-core-notes`, and `concept:voice-pipeline` to `feature:iris-agent-tools`.
3. **[librarian.py:1244,1360-1369](file:///C:/kirtan/IRIS/backend/app/mcp/librarian.py#L1244-L1369) (Layer-2 Execution Detachment):**
   - `split_shelf` does not exclude Layer-2 execution classes (`checkpoint`, `handoff`, `priority`, `goal`, `task`). Deleting `HAS_CHECKPOINT`/`HAS_HANDOFF` -> `project:iris` and replacing with `feature:* --CONTAINS--> checkpoint` broke 1-hop execution lookups in [brain.py:780-797](file:///C:/kirtan/IRIS/backend/app/api/routes/brain.py#L780-L797), [brain.py:820-856](file:///C:/kirtan/IRIS/backend/app/api/routes/brain.py#L820-L856), and [gateway.py:1445-1446](file:///C:/kirtan/IRIS/backend/app/mcp/gateway.py#L1445-L1446).
4. **[librarian.py:185-254,1425-1488,1513-1521](file:///C:/kirtan/IRIS/backend/app/mcp/librarian.py#L1425-L1521) (Artificial Shelf Pollution):**
   - Global `_SPLIT_BUCKETS` mixed fitness keywords (`"sleep"` -> `"Nutrition & Recovery"`) into software project splitting; `_derive_cluster_title` joined top-2 lowercase words with `" & "` (`"hands-free"` -> `"Hands & Free"`); tail buckets collapsed into `"Core & Notes"`.
5. **Pre-existing Layer-2 SQL Islands (4 nodes: `17ed33f3`, `91e2f6c4`, `9fca8940`, `c92e0183`):**
   - `goal:build-marketory-into-a-leading-ai-systems-company` and `goal:b-tech-ai-ml-semester-4-excellence` were created without an anchor edge to `self:kirtan`, `project:nexus`, or `domain:academics`, leaving 2 isolated 2-node islands in SQLite.

---

## 3. Brutally Honest Evaluation of the Librarian Architecture

### Verdict: **OPTION B — SIMPLIFY / HYBRIDIZE**

Do **not** throw away emergent depth, and do **not** keep offline automatic `SPLIT_SHELF` clustering.

### What Actually Works (Keep)
1. **Emergent BFS Depth (`compute_graph_depths`)** — Removing the hardcoded 4-tier cap is strictly better when Kirtan *explicitly* creates a project feature (`feature:iris-voice`) or life pillar (`pillar:strength-training`).
2. **Containment vs. Associative Edge Semantics** — Separating structural hierarchy (`HAS_FEATURE`, `HAS_DECISION`) from cross-cutting bridges (`USES_TECH`, `APPLIES_CONCEPT`) is sound knowledge-graph modeling **provided** the UI renders single-owner satellites firmly tethered to their hub (and multi-hub bridges visibly tethered between hubs) rather than flinging them to infinity.
3. **Reversible `kb_memory_plans` Undo Snapshots** — Logging before-state snapshots with an undo token (`libundo-a5b5dde8bf67`) is genuinely good engineering hygiene.

### What Fails in Reality (Remove)
1. **Deterministic Offline `SPLIT_SHELF` Auto-Clustering is Fundamentally Broken:**
   - **Evidence from live `iris.db` (only 102 nodes!):** A single run of `split_shelf` on `project:iris` produced **5 shelves**, of which **3 are actively harmful** (`feature:iris-nutrition-recovery` inside a software repo, `feature:iris-hands-free` "Hands & Free" for two ephemeral voice logs, and `feature:iris-core-notes` junk drawer), while `feature:iris-brain-memory` immediately landed at **24 edges** (still 3× over the `max_direct_leaves=8` threshold!).
   - **Autonomous Pass E Recursion Hazard:** Because `SleepTimeConsolidator` Pass E ([consolidator.py:424-458](file:///C:/kirtan/IRIS/backend/app/mcp/consolidator.py#L424-L458)) calls `split_shelf(..., dry_run=False)` automatically on any hub with `> 8` leaves, the very next consolidation run will split `feature:iris-brain-memory` into depth-3 `topic:*` shelves (`Brain & Memory Decisions`, `Brain & Memory Core`, `Brain & Memory Details`), creating artificial bureaucracy with zero retrieval benefit.
2. **Deep Trees Hurt LLM Retrieval More Than They Help:**
   - LLMs do not navigate 5-level Dewey Decimal trees better than hybrid vector + BM25 + 1-to-2-hop hub expansion. Every extra synthetic shelf layer (`project -> feature -> topic -> subtopic -> fact`) **breaks 1-hop sibling superseding** (`ingestion.py:711-826`), **breaks 1-hop contradiction detection** (`consolidator.py:381-400`), and **breaks 1-hop execution rollups** (`brain.py:820-856`, `gateway.py:1445-1446`).

### Scaling Math (`100` → `2,000` → `10,000` Nodes)

| Graph Scale | Current Librarian (`max_direct_leaves=8`, auto `SPLIT_SHELF`) | Hybrid Simplified Model (Explicit Depth ≤ 3 + Typed Graph + Hybrid Retrieval) |
|---|---|---|
| **100 nodes** (now) | 5 synthetic shelves (3 noisy), depth hits 3, `exec_summaries` broken, 24 UI lone stars | ~6 hubs (`project`/`domain`), ~5–10 curated features, depth 0–2, 0 synthetic noise |
| **2,000 nodes** | `~250` auto-minted `feature`/`topic` shelves (`2000/8`), depth 4–5, frequent `"Core & Notes"` junk drawers, 30%+ of retrieval slots wasted on shelf headers | ~15 hubs, ~40–60 explicit features/pillars, leaves stay 1–2 hops from hub; `brain-ui` defaults to hubs+features and expands leaves on click |
| **10,000 nodes** | `~1,250` synthetic shelves, depth 5–7, severe taxonomy drift across sleep runs, `collect_recursive_subtree(max_depth=5)` truncates deep facts! | Flat-ish typed knowledge graph (`depth ≤ 3`) backed by SQLite-vec + FTS5 + bi-temporal edges; retrieval stays O(log N) and never truncates |

**Conclusion:** Keep emergent depth for **human-curated or codebase-scanned** subsystems (`project -> feature -> leaf` or `domain -> pillar -> leaf`), cap auto-depth at **depth 2–3**, and **delete blind offline `SPLIT_SHELF` auto-clustering + Pass E auto-mutation**.

---

## 4. Full End-to-End Memory System Findings (`P0` / `P1` / `P2`)

| Sev | Layer | `File:Line` | Root Cause | Concrete Evidence | Minimal Fix |
|---|---|---|---|---|---|
| **P0** | UI Parity | [CosmosCanvas.tsx:296,550,586](file:///C:/kirtan/IRIS/brain-ui/src/components/CosmosCanvas.tsx#L296) | Associative edges have `0.12` spring strength, `0.11` opacity, `0.28` width while charge repulsion stays `-91..-134`. | All **24** `tech`/`concept` stars visually detach to the outer perimeter in `brain-ui`. | Raise associative spring to `0.42` (single-owner) / `0.28` (multi-hub bridge), opacity to `0.26–0.32`, width to `0.55`; tether single-owner `tech`/`concept` tightly to their owning hub. |
| **P0** | Librarian | [librarian.py:1244,1360-1369](file:///C:/kirtan/IRIS/backend/app/mcp/librarian.py#L1244) | `split_shelf` re-parents Layer-2 `checkpoint`, `handoff`, `priority` nodes onto depth-2 `feature:*` shelves and hard-deletes original edges (`db.delete`). | All 7 IRIS checkpoints & 1 handoff detached from `project:iris`; `exec_summaries`, `expand_project_execution`, and `_exec_execution_status` return `0` for IRIS. | Exclude Layer-2 execution classes from shelf re-parenting permanently; keep `checkpoint`/`handoff`/`priority` anchored directly to their `project`/`domain` hub. |
| **P0** | Write Safety | [librarian_reshelve_db.py:164-193](file:///C:/kirtan/IRIS/scripts/librarian_reshelve_db.py#L164) & [librarian.py:1326-1408](file:///C:/kirtan/IRIS/backend/app/mcp/librarian.py#L1326) | Zero post-write graph invariant checks before commit. | `librarian_reshelve_db.py --apply` committed 5 noisy shelves + detached execution nodes without error. | Add a transactional **Graph Invariant Gate** inside `begin_immediate_write`: assert `0` new degree-0 orphans, `0` new unreachable islands, `0` detached L2 hubs, `0` containment cycles — else rollback. |
| **P0** | Consolidation | [consolidator.py:424-458](file:///C:/kirtan/IRIS/backend/app/mcp/consolidator.py#L424) | Pass E automatically executes `split_shelf(..., dry_run=False)` in background sleep runs. | `feature:iris-brain-memory` already has 24 edges; next sleep run will recursively fracture it into depth-3 junk shelves. | Disable Pass E auto-splitting (`dry_run=True` alert-only, or remove Pass E auto-split entirely). |
| **P1** | Retrieval | [gateway.py:1487-1632](file:///C:/kirtan/IRIS/backend/app/mcp/gateway.py#L1487) & [gateway.py:1151-1264](file:///C:/kirtan/IRIS/backend/app/mcp/gateway.py#L1151) | `semantic_recall_rrf` and `exact_identifier` enforce **no minimum relevance cutoff** and ignore `limit` when appending neighbors. | Offline eval: `"workout gym fitness"` returned **12** unrelated NEXUS/NETR nodes; `"librarian_reshelve_db split_shelf"` returned **12** unrelated nodes; `limit=8` returned `12` hits. | Add minimum RRF/cosine relevance floor (return `[]` when no match clears threshold) and strictly enforce `[:limit]` after neighbor expansion. |
| **P1** | Ingestion | [brain.py:120-163](file:///C:/kirtan/IRIS/backend/app/api/routes/brain.py#L120) & [organizer.py](file:///C:/kirtan/IRIS/backend/app/mcp/organizer.py) | Regex heuristic extraction ingests raw UI chrome (`"You said..."`, `"Gemini said..."`), ephemeral voice commands (`"hands-free mode is activated"`), and mis-routes life facts under `project:iris`. | Live `iris.db` contains 8+ noisy/mis-shelved nodes under `project:iris`, directly causing `feature:iris-nutrition-recovery` and `feature:iris-hands-free`. | Strip chat UI prefixes (`You said`, `Gemini said`), reject ephemeral session commands on hot path, and run cheap structured-JSON LLM distillation on `kb_episodes` during sleep time with deterministic schema + entity verification. |
| **P1** | Temporal & Dedup | [ingestion.py:699-826](file:///C:/kirtan/IRIS/backend/app/mcp/ingestion.py#L699) & [consolidator.py:381-400](file:///C:/kirtan/IRIS/backend/app/mcp/consolidator.py#L381) | Superseding & duplicate detection only check **1-hop siblings** of the **exact same `node_type`**; `project` & `fact` are non-functional. | `0` superseded nodes in live DB; `project:netra` + `project:city-surveillance` ("NETR") both active; exact cross-type duplicates (`fact` vs `priority`, `fact` vs `preference`, `fact` vs `decision`). | Check semantic duplicates across compatible Layer-1 types (`fact`/`decision`/`preference`/`priority`) across the entire project subtree, and support explicit alias/rename superseding (`project:netra` -> `project:city-surveillance`). |
| **P1** | API Parity | [brain.py:808-817](file:///C:/kirtan/IRIS/backend/app/api/routes/brain.py#L808) | `/api/brain/graph` queries `KBEdge` **without** `KBEdge.valid_to.is_(None)`. | Currently 0 expired edges between L1 nodes (by luck), but any future bi-temporal edge expiry will leak dead edges into `brain-ui`. | Add `KBEdge.valid_to.is_(None)` to the `KBEdge` query in `get_brain_graph` (and `all_hub_edges` at `:826`). |
| **P2** | Graph Data | Live `iris.db` (pre-existing) | 2 active goals (`goal:build-marketory...`, `goal:b-tech-ai-ml...`) and their 2 completed tasks have no edge to `self:kirtan` or any `project`/`domain`. | `4` Layer-2 nodes form 2 unreachable SQL islands (`17ed33f3`, `91e2f6c4`, `9fca8940`, `c92e0183`). | Anchor goals to `self:kirtan` (or `domain:academics` / `project:nexus`) via `TARGETS`/`BELONGS_TO` and enforce goal anchoring at ingest time. |
| **P2** | Retrieval | [gateway.py:1445-1446](file:///C:/kirtan/IRIS/backend/app/mcp/gateway.py#L1445) & [brain.py:780-797,820-856](file:///C:/kirtan/IRIS/backend/app/api/routes/brain.py#L780) | 1-hop `_collect_hub_neighbor_ids` cannot traverse curated `project -> feature -> leaf` hierarchies if execution or specs live at depth 2. | Any future curated feature shelf hides its children from 1-hop execution rollups. | Keep execution nodes at 1-hop AND upgrade `_collect_hub_neighbor_ids` to 2-hop containment traversal for safety. |

---

## 5. Foolproof Memory System Blueprint

### Step 0: Exact Rollback & Recovery Procedure (Do First!)
**Recommendation: ROLL BACK BEFORE FIXING.** Do not try to patch the 5 noisy shelves in place.
1. Stop any running IRIS backend server.
2. Restore the clean pre-librarian backup (or execute `LibrarianOrchestrator.revert_reorganization(db, "libundo-a5b5dde8bf67")`):
   - Backup file: `C:\kirtan\IRIS\backend\backups\iris_pre_librarian_20261208_112056.db` (verified 97 nodes, 0 noisy `feature:iris-*` shelves, all 7 IRIS checkpoints & 1 handoff intact on `project:iris`).
3. Verify restoration by running:
   ```powershell
   backend\.venv\Scripts\python.exe scripts\diagnose_memory_graph.py
   ```
4. Next, run a targeted one-time data hygiene cleanup on the restored DB:
   - Merge/supersede `project:netra` into `project:city-surveillance` ("NETR") with a `SUPERSEDES` edge.
   - Deduplicate the 4 cross-type duplicate pairs (sleep constraint `fact`/`priority`, minimize window `fact`/`preference`, user name `fact`/`preference`, NEXUS spec `fact`/`decision`).
   - Archive the raw `"You said..."` / `"Gemini said..."` browser-scrape nodes and ephemeral `"hands-free mode is activated"` nodes.
   - Anchor the 2 disconnected `goal:*` islands to `self:kirtan` / `domain:academics`.

### 1. MUST FIX IMMEDIATELY (P0)
1. **Fix `brain-ui` Associative Physics & Filament Visibility (`CosmosCanvas.tsx:249,279,296,550,586`):**
   - Raise associative link spring strength from `0.12` to `0.42` (single-owner `tech`/`concept`) and `0.28` (multi-hub bridges); raise default associative opacity from `0.11` to `0.28` and width from `0.28` to `0.55`.
2. **Add `KBEdge.valid_to.is_(None)` to `/api/brain/graph` (`brain.py:808-817, 826`):**
   - Guarantee expired bi-temporal edges never render as active connections in `brain-ui`.
3. **Disable Autonomous `SPLIT_SHELF` in `SleepTimeConsolidator` Pass E (`consolidator.py:424-458`):**
   - Never auto-create shelves or re-parent nodes in background sleep runs; emit a maintenance alert if a hub grows large, or let Kirtan/codebase-scanner create explicit `feature`/`pillar` shelves.
4. **Hard-Exclude Layer-2 Execution Nodes from Any Shelf Re-Parenting (`librarian.py:1244`):**
   - `checkpoint`, `handoff`, `priority`, `goal`, `task`, `blocker` stay anchored directly to their `project`/`domain`/`self` hub.

### 2. SHOULD REMOVE OR SIMPLIFY
1. **Remove Offline `_SPLIT_BUCKETS` & `_derive_cluster_title` Auto-Clustering (`librarian.py:185-254, 1410-1521`):**
   - Replace blind keyword/cosine splitting with **explicit shelf creation only** (`CREATE_SHELF` via `/memory`, MCP curation, or `CodebaseScanner` module structure).
2. **Replace Regex Browser-Chat Scraping (`brain.py:120-163`) for Layer-1 Promotion:**
   - Keep `/capture-chat` lossless into `kb_episodes` on the hot path, but stop promoting raw `"You said..."` / `"Gemini said..."` regex matches straight into permanent `decision` nodes.

### 3. SHOULD ADD (High-Leverage Foolproof Pillars, Ranked)
1. **Transactional Graph Invariant Gate (P0 Pillar):**
   - A shared `assert_graph_invariants(db, before_stats)` helper called before every commit in `librarian.py`, `consolidator.py`, and migration scripts. Rejects and rolls back any mutation that creates new `degree == 0` nodes, new unreachable components from `self:kirtan`, containment cycles, or detached Layer-2 execution hubs.
2. **Relevance Floor & Strict `limit` Enforcement in `BrainGateway.query` (P1 Pillar):**
   - Add calibrated minimum RRF/cosine cutoffs so zero-match queries return `[]` (not 12 hallucinations), and enforce `[:limit]` after neighbor expansion.
3. **25-Question Golden Retrieval Eval Harness (P1 Pillar):**
   - Automated offline pytest benchmark (`tests/test_memory_retrieval_eval.py`) running 25 representative queries (project briefs, cross-project tech, life/preferences, exact identifiers, negative/absent topics, sleeping-project isolation) measuring Recall@5, Precision@5, Zero-Hallucination rate, and Zero-Leak rate on every memory PR.
4. **Tiered Sleep-Time LLM Distillation with Deterministic Gate (P1 Pillar):**
   - Keep hot-path ingestion fast & lossless (`kb_episodes`), and during idle/sleep consolidation run a cheap structured-JSON LLM extractor (`gemini-2.5-flash-lite` / local model) with strict Pydantic schema + deterministic entity/ontology/duplicate verification before committing Layer-1 nodes.
5. **Cross-Type Bi-Temporal Superseding (`valid_from` / `valid_to` + `SUPERSEDES`) (P2 Pillar):**
   - Expand superseding beyond 1-hop same-type siblings to subtree-wide semantic conflict resolution across `decision`/`fact`/`preference`/`priority` and project renames, preserving full audit history without leaving contradicting active stars side by side.
6. **Usage-Weighted Salience & Provenance Confidence (P2 Pillar):**
   - Track `last_recalled_at` and `recall_count` on `kb_nodes` so frequently verified architectural facts rise in ranking while unreferenced noise gently decays in salience (never deleting immutable `kb_episodes`).
