# Phase 2 Research & Audit: IRIS Coworker Autonomy Architecture

## 1. Executive Summary

This audit evaluates the real coworker architecture in `C:\kirtan\IRIS` after Phase 1 Developer stabilisation, comparing it selectively against agent orchestration patterns from OpenWorker, OpenDots, LangGraph, MCP, and AG-UI, and classifying every required autonomous capability (`PASS`, `PARTIAL`, `FAIL`, `BLOCKED`).

IRIS already possesses strong foundational infrastructure:
- Canonical single-owner coworker registry (`Developer`, `Workspace`, `Notification`, `Scribe`) with strict exclusion of `IRIS Core` and `BUBBA` from Fleet (`backend/app/coworkers/registry.py`).
- Model-agnostic multi-step `AgentHarness` supporting both native tool calling and structured JSON chaining with anti-duplication guards (`backend/app/agent/harness.py`).
- Persistent SQLAlchemy models (`Coworker`, `CoworkerTask`, `CoworkerSession`, `CoworkerEvent`, `CoworkerApproval`, `RemoteWorkspace`, `CodingTaskRecord`) and restart interruption recovery (`backend/app/models/coworker.py`, `execution.py`).
- Action-scoped, time-bounded `CoworkerApproval` gateway (`backend/app/coworkers/governance.py`, `api/routes/coworkers.py`).

However, end-to-end inspection of `execution.py`, `governance.py`, `agent/registry.py`, `supervisor.py`, and `api/routes/coworkers.py` reveals **four genuine autonomy gaps** that prevent autonomous multi-step execution and HITL resumption inside real coworker tasks.

---

## 2. Architecture Audit & Capability Classification

| Capability | Status | Observed Evidence in Codebase | Root Cause / Notes |
| --- | --- | --- | --- |
| Canonical Registry & Fleet Boundary | **PASS** | `backend/app/coworkers/registry.py`, `api/routes/coworkers.py` | Exactly 4 specialized coworkers (`Developer`, `Workspace`, `Notification`, `Scribe`); IRIS Core & BUBBA excluded; duplicate Developer rows consolidated (verified in Phase 1). |
| Persistence & Restart Recovery | **PASS** | `backend/app/coworkers/execution.py` (`recover_interrupted_tasks`) | Interrupted tasks surface as `"interrupted"`, preserve outputs/checkpoints, and never rerun implicitly after restart. |
| Domain Tool Registration & Coworker Scoping | **FAIL** | `backend/app/agent/registry.py`, `coworkers/execution.py:783-793`, `coworkers/governance.py:35-40` | `notification_tools()` and `slack_tools()` are omitted from `create_default_registry()`; `execution.py` strips all `mutates_state` and `email_*`/`drive_*` tools; `governance.py` blanket-denies `"email"` and `"drive"` categories even for the authorized `Workspace` coworker. |
| Multi-Step Autonomous Loop & Adaptation | **PARTIAL** | `backend/app/agent/harness.py`, `coworkers/execution.py:837-859` | `AgentHarness` supports iterative chaining and returns errors for self-correction, but `run_coworker_task` uses `max_steps=5` and hides mutating tools so non-Developer coworkers cannot complete read→draft→act workflows. |
| Autonomous HITL Approval Pause & Resumption | **FAIL** | `coworkers/governance.py:60-68`, `api/routes/coworkers.py:850-876` | Manual `POST /capabilities/{cap}/invoke` creates `CoworkerApproval`, but autonomous `run_coworker_task` cannot trigger a `CoworkerApproval` pause (`waiting_approval`), and `decide_approval(..., approved=True)` executes the single action without resuming remaining coworker task steps. |
| IRIS Core -> Coworker Delegation & Result Propagation | **PARTIAL** | `backend/app/agent/agent.py:198-249`, `agent/supervisor.py`, `agent/registry.py` | `IrisSupervisor.dispatch_to_subagent()` invokes in-memory `BaseSubAgent` instances synchronously and bypasses persistent `CoworkerTask` / `CoworkerApproval`; IRIS Core lacks orchestrator tools to delegate persistent `CoworkerTask`s, inspect Fleet status, and return verified outputs/approvals cleanly. |
| Streaming Progress & Operator Visibility | **PASS** | `CoworkerEvent` table + `/tasks/{id}/events` + `/coworkers/{id}/messages` | Structured task events, diffs, verification state, and timeline turns are persisted and polled by the UI. |
| Live Google Colab Runtime Verification | **BLOCKED** | `curl.exe https://irisforgecode.dpdns.org/health` -> `HTTP 530` (Cloudflare `1033`) | External Colab tunnel is offline; companion server endpoints verified locally against `remote_companion.main.app` and bare git repos. |

---

## 3. Selective Comparison Against Reference Architectures

1. **OpenWorker / Persistent Worker Queues:** IRIS already persists `CoworkerTask` + `CoworkerSession` + `CoworkerEvent` in SQLAlchemy. Adding an external broker (Celery/Redis/BullMQ) would violate Rule #4 cleanly—SQLite/PostgreSQL atomic claim updates + FastAPI `BackgroundTasks` are sufficient.
2. **LangGraph (Checkpointed State Machine & Interrupt/Resume):** LangGraph's core strength applicable here is **interrupt-on-sensitive-tool + state persistence + resume-after-approval**. Rather than introducing LangGraph as a new framework dependency, we can express the exact interrupt/resume contract natively inside `run_coworker_task` + `GovernedCoworkerRegistry` + `decide_approval()` using the existing `CoworkerTask.result` + `CoworkerApproval` rows (~60 lines of clean Python).
3. **OpenDots / Role-Scoped Capability Confinement:** Confirms IRIS's `GovernedCoworkerRegistry` pattern is sound—host shell (`run_laptop_terminal_command`, `agy_*`, `desktop_*`, `mesh_*`, `device_*`, `finance_*`, `delete_*`) must stay strictly denied unless specifically isolated, while explicitly granted workspace integrations (`Workspace`: Gmail/Drive/Slack, `Notification`: notification tools, `Scribe`: diary/notes) should be permitted within their declared `allowed_capabilities` and `permission_profile["require_approval_for"]`.
4. **MCP (Model Context Protocol):** Not needed right now; IRIS's `Tool` + `ToolRegistry` abstraction already handles JSON schemas (`compact_schema`), parameter validation, and verification cleanly.
5. **AG-UI (Event & HITL Surface):** IRIS already has typed `CoworkerEvent` rows (`execution_started`, `tool_invoked`, `approval_requested`, `approval_granted`, `task_interrupted`, `task_completed`). Persisting explicit HITL pause/resume events into `CoworkerEvent` covers operator visibility without inventing a new event bus.

---

## 4. Minimal Targeted Implementation Plan

To bring every failing/partial capability to verified **PASS** while strictly preserving existing tests and architecture:

1. **Register Missing Domain Tools (`backend/app/agent/registry.py`):**
   - Register `slack_tools()` and `notification_tools()` in `create_default_registry()` so `Workspace` and `Notification` coworkers can genuinely execute their declared capabilities.
2. **Fix Scoped Capability Policy (`backend/app/coworkers/governance.py` & `execution.py`):**
   - Preserve strict denial for host/system/financial/destructive tools (`run_*`, `desktop_*`, `agy_*`, `mesh_*`, `device_*`, `finance_*`, `delete_*`, `coding_*`, `execute_*`).
   - Allow explicitly granted scoped tools (`email`, `drive`, `slack`, `notification`, `diary`, `tasks`, `goals`) when listed in BOTH `coworker.allowed_capabilities` and `task.required_capabilities` (if non-empty).
   - Enforce `permission_profile.get("require_approval_for")` (e.g., `send_email`, `send_slack_message`, `upload_to_google_drive`) alongside `tool.mutates_state` so non-read actions trigger HITL approval rather than being silently hidden from the coworker.
3. **Autonomous HITL Pause & Continuation Loop (`backend/app/coworkers/execution.py` & `api/routes/coworkers.py`):**
   - In `GovernedCoworkerRegistry.execute()`: when a coworker autonomously calls an allowed capability with `requires_approval=True` that has NOT yet been approved for this exact `(capability, args)` on the task, raise a lightweight `ApprovalRequiredInterrupt(capability, arguments, reason)`.
   - In `run_coworker_task()`: catch `ApprovalRequiredInterrupt`, create a time-bounded `CoworkerApproval(status="pending")` record, save `pending_continuation` (step outputs + approved action ledger) inside `task.result`, transition `task.status = "waiting_approval"` (`coworker.status = "waiting_approval"`, `session.status = "waiting_approval"`), emit `approval_requested`, and exit cleanly.
   - In `POST /api/coworkers/approvals/{approval_id}/decision`: when `approved=True`, execute only the stored `approval.action`; if `task.result` contains `"autonomous_loop": True`, record the executed action result in `task.result["approved_actions"]`, re-queue `task.status = "queued"`, and schedule `background.add_task(run_coworker_task, task.id, user.id)` so the coworker autonomously consumes the approved action outcome and finishes remaining steps (preserving synchronous behavior for manual `/capabilities/{cap}/invoke` tasks).
   - Increase coworker harness `max_steps` from `5` to `8` and persist intermediate step plan/tool summaries cleanly.
4. **IRIS Core -> Persistent Coworker Orchestration Tools (`backend/app/agent/tools/coworkers.py` & `agent/registry.py`):**
   - Add two IRIS-Core-only tools (`delegate_to_coworker` and `get_coworker_fleet_status`) in `backend/app/agent/tools/coworkers.py`, registered inside `create_orchestrator_registry()` and explicitly blocked in `governance.py` for non-Core coworkers (preventing circular delegation).
   - `delegate_to_coworker` inspects live availability (refusing offline runtimes/unconnected integrations honestly), creates a persistent `CoworkerTask`, executes/tracks it cleanly, propagates HITL `waiting_approval` states or verified outputs/evidence back to IRIS Core, and never creates a duplicate coworker or exposes IRIS Core in Fleet.
