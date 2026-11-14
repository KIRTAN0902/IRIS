# Phase 2 Deliverable: IRIS Coworker Autonomy Validation

## 1. Objective & Scope

Validate and harden IRIS Core's autonomous multi-step coworker architecture without duplicating agent registries, execution engines, databases, or coworker personas, ensuring:

1. Specialized coworkers (`Developer`, `Workspace`, `Notification`, `Scribe`) operate purely inside scoped capability boundaries while host/destructive/financial/orchestration actions remain blocked or gated.
2. Autonomous multi-step workflows genuinely plan, execute, observe tool outputs, self-correct on errors, pause on Human-in-the-Loop (HITL) approvals, and resume remaining steps to completion after approval.
3. IRIS Core remains the central orchestrator (never in Fleet, `BUBBA` excluded) and delegates persistent `CoworkerTask` workflows cleanly with verified result and approval propagation.

---

## 2. Targeted Implementation Summary

Following the audit in [iris-coworker-autonomy-audit.md](file:///C:/kirtan/IRIS/docs/research/iris-coworker-autonomy-audit.md), the following minimal changes were implemented and verified:

### 2.1 Domain Tool Registration & Orchestrator Separation (`backend/app/agent/registry.py`, `backend/app/agent/tools/coworkers.py`)
- Registered `slack_tools()` and `notification_tools()` in `create_default_registry()` so `Workspace` and `Notification` coworkers can invoke their declared capabilities natively through the standard `ToolRegistry`.
- Added `GetCoworkerFleetStatusTool` (`get_coworker_fleet_status`) and `DelegateCoworkerTaskTool` (`delegate_to_coworker`) via `coworker_orchestration_tools()` exclusively inside `create_orchestrator_registry()`, keeping them absent from `create_default_registry()`.
- `DelegateCoworkerTaskTool.run()` explicitly rejects delegating to `"IRIS Core"` or `"BUBBA"`, checks live coworker availability via `evaluate_coworker_availability()`, persists a real `CoworkerTask` and `CoworkerEvent` (flushing the task row before inserting the event), executes `run_coworker_task()`, and returns verified outcomes, errors, or pending `CoworkerApproval` records to IRIS Core.

### 2.2 Scoped Capability Policy & HITL Interrupts (`backend/app/coworkers/governance.py`, `backend/app/agent/harness.py`)
- Added `COWORKER_PROTECTED_PREFIXES` (`agy_`, `desktop_`, `run_`, `execute_`, `mesh_`, `device_`, `coding_`, `delete_`, `finance_`, `delegate_`) and `COWORKER_PROTECTED_CATEGORIES` (`coding`, `coworker_orchestration`, `device`, `mesh`, `desktop`, `finance`) to prevent privileged host, financial, destructive, or recursive orchestration capabilities inside non-Core coworkers.
- Kept `ingest_notification_event` autonomous within `Notification`'s granted scope (unless overridden by `permission_profile["require_approval_for"]`) so passive privacy-filtering and UPI-deduplicated ingestion do not block on every incoming notification, while gating state-changing writes (`send_slack_message`, `create_diary_entry`, `update_diary_entry`, `send_email`, `create_task`, `complete_task`, etc.) via HITL.
- Added `CoworkerApprovalInterrupt` (`is_coworker_interrupt = True`) in `GovernedCoworkerRegistry.execute()` with cached exact-argument replay via `approved_actions`, and updated `AgentHarness._run_native` / `_run_structured` (`backend/app/agent/harness.py`) to re-raise coworker interrupts cleanly rather than catching them as normal tool errors.

### 2.3 Autonomous Pause / Approval / Resume Lifecycle (`backend/app/coworkers/execution.py`, `backend/app/api/routes/coworkers.py`)
- Updated `run_coworker_task()` (`backend/app/coworkers/execution.py`) to expose granted domain tools (including approval-gated mutating tools) to `AgentHarness(scoped, max_steps=8)`.
- On `CoworkerApprovalInterrupt`, `run_coworker_task()` persists a time-bounded `CoworkerApproval`, records `autonomous_loop=True`, `prior_step_actions`, and `approved_actions` inside `task.result`, transitions task/session/coworker status to `"waiting_approval"`, and emits `approval_requested`.
- Updated `POST /api/coworkers/approvals/{approval_id}/decision` (`decide_approval` in `backend/app/api/routes/coworkers.py`) so approving an autonomous loop task executes only the stored `approval.action`, appends the execution record to `task.result["approved_actions"]`, transitions `task.status` from `"waiting_approval"` back to `"queued"`, emits `task_resumed_after_approval`, and queues `run_coworker_task` in `BackgroundTasks`. Rejecting cancels only that task (`"cancelled"`) without executing the pending action.
- Preserved chronological action order (`prior_step_actions` -> executed `approved_actions` -> post-resume actions) and computed `independently_verified=True` / `state="tool_verified"` when verified tool evidence succeeded with zero failed actions, while keeping `completed_with_issues` whenever a tool failed or when `acceptance_criteria` exist without verified tool execution.

---

## 3. Phase 2 Acceptance Test Suite (`backend/tests/api/test_coworker_autonomy_validation.py`)

All 9 Phase 2 acceptance scenarios run against real FastAPI routes, SQLAlchemy models, `AgentHarness`, `GovernedCoworkerRegistry`, domain tools/services, and (for Developer remote workflow) the real `remote_companion.main.app` over ASGI + a local bare Git repository, using `MockProvider(chat_generator=...)` solely for deterministic model turn scripting:

| # | Test Function | Verified Scenario & Evidence |
| --- | --- | --- |
| 1 | `test_phase2_1_multi_step_autonomous_tool_chaining` | `Scribe` autonomously chains `read_diary_entries`, `search_knowledge`, and `get_diary_entry` across 3 turns, receives real DB tool results in step 2, and completes with `independently_verified=True`, `state="tool_verified"`. |
| 2 | `test_phase2_2_adaptive_replanning_on_tool_failure` | `Workspace` encounters real `list_slack_channels` failure when Slack is disconnected, adapts to `draft_slack_message`, records `[False, True]`, and honestly completes as `completed_with_issues`. |
| 3 | `test_phase2_3_autonomous_hitl_approval_pause_resume_and_rejection` | `Workspace` drafts (`draft_slack_message`), pauses cleanly on `send_slack_message` (`waiting_approval`), executes and resumes to `completed` on `POST .../decision?approved=true`, and rejects Part B cleanly (`cancelled`, external Slack untouched). |
| 4 | `test_phase2_4_workspace_multi_step_slack_workflow_and_boundary` | `Workspace` chains `list_slack_channels` -> `search_slack_messages` -> HITL-approved `send_slack_message`, while `GovernedCoworkerRegistry` rejects `run_laptop_terminal_command` with `"Capability was not granted to this coworker."`. |
| 5 | `test_phase2_5_notification_gpay_filtering_dedup_and_core_forwarding` | `Notification` inspects listener status, drops private WhatsApp message (`accepted=False`), ingests GPay payment (`Third Wave Coffee`, `₹480.00`), blocks duplicate `UPI Ref 998877665544` (single `FinanceTransaction` persisted), and verifies via `get_notification_events`. |
| 6 | `test_phase2_6_scribe_knowledge_to_diary_adr_with_hitl_approval` | `Scribe` retrieves `ADR-007` from Knowledge, pauses on HITL-gated `create_diary_entry` (0 DB rows before approval), creates `DiaryEntry` only after `approved=true`, resumes to verify via `read_diary_entries`, and marks `completed`. |
| 7 | `test_phase2_7_developer_remote_companion_workflow_and_protected_branch_rejection` | `Developer` runs against `remote_companion.main.app` (ASGI) and a local bare Git repo: provisions workspace, runs CLI stub modifying `service.py` on `iris/task/*`, records `diff`, `checkpoint`, `commit`, and verifies `/push` to protected `main` returns HTTP `403`. |
| 8 | `test_phase2_8_offline_colab_530_failure_and_dependency_propagation` | Offline Colab HTTP `530` (`error code: 1033`) transitions `Developer` parent task to `interrupted` cleanly without fabrication, blocks dependent `Scribe` child (`409`), and propagates failure (`failed`) when parent is cancelled. |
| 9 | `test_phase2_9_iris_core_orchestrator_delegates_rejects_self_and_handles_approval` | Verifies `delegate_to_coworker` / `get_coworker_fleet_status` exist only in `create_orchestrator_registry()`, Fleet never exposes IRIS Core or `BUBBA`, `delegate_to_coworker` rejects IRIS Core/`BUBBA`, `GovernedCoworkerRegistry` blocks recursive delegation, verified `Scribe` delegation returns output to Core, and HITL `waiting_approval` from `Workspace` propagates cleanly with `pending_approvals`. |

---

## 4. Verification Results

### 4.1 Phase 2 + Phase 1 + AgentHarness Backend Suite
Command executed after final code edit:
```powershell
$env:PYTHONPATH="C:\kirtan\IRIS;C:\kirtan\IRIS\backend"; backend\.venv\Scripts\pytest.exe backend/tests/api/test_coworker_autonomy_validation.py backend/tests/api/test_developer_stabilisation.py backend/tests/api/test_remote_workspace.py backend/tests/api/test_coworker_ecosystem.py backend/tests/api/test_coworkers.py backend/tests/api/test_coworker_conversational.py backend/tests/agent/test_harness.py -v
```
- **Observed Result:** `73 passed, 1 warning in 57.92s` (0 failed, 0 skipped):
  - `9` in `test_coworker_autonomy_validation.py`
  - `9` in `test_developer_stabilisation.py`
  - `13` in `test_remote_workspace.py`
  - `6` in `test_coworker_ecosystem.py`
  - `17` in `test_coworkers.py`
  - `4` in `test_coworker_conversational.py`
  - `15` in `test_harness.py`

### 4.2 Frontend Production Build
Command executed after all changes:
```powershell
npm --prefix frontend run build
```
- **Observed Result:** Exit code `0` (`tsc --noEmit && vite build`, `2373 modules transformed`, built in `8.12s`).

### 4.3 Runtime Limitations & Unverified External Endpoints
- **Live Google Colab Cloudflare Tunnel:** `https://irisforgecode.dpdns.org/health` returned `HTTP/1.1 530` (Cloudflare `error code: 1033`) during verification; live remote Colab execution remains unverified end-to-end against a booted Colab runtime, though the full `remote_companion` server app and `RemoteCompanionClient` HTTP `530` outage handling are verified locally.
- **External OAuth Providers & Android Device Listener:** Slack, Gmail/Drive OAuth tokens and live Android device notifications are not active in the local SQLite test environment; tool execution paths were verified using local service stubs/HTTP mocks (`slack_service`, `RemoteCompanionClient`) and real local DB/Git execution.
- **Full-repo unrelated backend tests:** Verification focused on all coworker, remote workspace, coding companion, stabilisation, autonomy, and agent harness test suites (`73` tests) rather than unrelated personal finance/workout/UI workspace suites.
