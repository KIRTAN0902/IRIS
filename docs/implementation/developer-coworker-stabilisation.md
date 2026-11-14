# Phase 1 Deliverable: Developer Coworker Stabilisation

## 1. Scope & Objective

Stabilise and verify the single canonical Google Colab-connected **Developer** coworker end-to-end before entering Phase 2 autonomy evaluation, eliminating duplicate registrations, fake success/simulator fallbacks, silent connection-drop swallowing, orphaned blocking tasks, and broken Fleet/UI health surfaces.

## 2. Canonical Developer Identity & Consolidation

- `backend/app/coworkers/registry.py`: Added `is_developer_coworker_row()` and updated `ensure_specialized_coworkers()` to consolidate any legacy `"Coding Coworker"`, `"Coding Co-Worker"`, `"Software Developer"`, or duplicate `"Developer"` rows into the single deterministic canonical `Developer` record (`get_coworker_uuid(user.id, "developer")`), preserving `workspace_id`, `project_id`, `CoworkerTask`, `CoworkerSession`, `CoworkerEvent`, and `CoworkerApproval` foreign keys before removing duplicate rows.
- `backend/app/api/routes/coworkers.py`: Added duplicate-Developer guard inside `list_coworkers()` so Fleet exposes at most one canonical `Developer`.
- Maintained strict separation: IRIS Core never appears in Fleet and `BUBBA` remains excluded.

## 3. Defects Fixed & Architectural Hardening

### 3.1 Remote Companion (`remote_companion/main.py`)
- **Removed fake simulator fallback:** When neither `agy`/`agy.exe` nor `codex`/`codex.exe` is installed on the companion host, `execute_task()` no longer runs the Python print stub emitting `{'event': 'result', 'result': {'response': 'Task processed.'}}`; it now emits an explicit `error` NDJSON event and `completed` with `exit_code: 127`.
- **Honest `/health` probing:** `/health` now reports `antigravity_available`, `codex_available`, and `"not installed"` when CLI binaries are absent instead of reporting `"available via SDK/CLI"`.
- **Git worktree/branch safety in `provision_workspace()`:** Added `check: bool = True` to `run_git_safe()`, handles non-git leftovers cleanly, fetches without clobbering uncommitted edits or active `iris/task/*` branches.
- **Stream protocol & stderr handling:** Emits Antigravity `{"event": "user", "message": {"content": ...}}` JSON input, drains `proc.stderr` in a background thread to prevent pipe deadlocks, and emits an `error` event if the subprocess exits non-zero.

### 3.2 Remote Companion Client & Workspace Routes
- `backend/app/coding/remote_companion_client.py`:
  - Added typed `RemoteCompanionUnavailableError` (Cloudflare 530 / 1033, 502/503/504, `TimeoutException`, `RequestError`) and `RemoteCompanionAuthError` (401/403/500 auth secret errors).
  - Added `check_runtime_status()` returning factual `{available, reachable, ready, status, antigravity_available, companion_url, git, active_tasks_count, detail, error}` dictionaries.
- `backend/app/api/routes/remote_workspaces.py`:
  - Added `GET /api/workspaces/{workspace_id}/health` probing `check_runtime_status()` and updating `ws.status` (`"offline"` vs `"idle"`).
  - Updated `recover_workspace()` to distinguish `RemoteCompanionUnavailableError` (`503`) and `RemoteCompanionAuthError` (`502`) from internal errors (`500`).

### 3.3 Developer Execution Lifecycle (`backend/app/coworkers/execution.py` & `contracts.py`)
- **Eliminated false-positive completion on Colab offline/errors:**
  - `provision_workspace()` raising `RemoteCompanionUnavailableError` now transitions task/session to `"interrupted"`, `remote_ws.status` to `"offline"`, and `coding_task.status` to `"failed"`.
  - Mid-stream connection drops preserve captured partial output and transition cleanly to `"interrupted"` (`recoverable: True`).
  - Non-zero CLI `exit_code` or fatal errors mark the task `"failed"`; warnings alongside partial verification mark `"completed_with_issues"` (`independently_verified: False`).
  - `coding_task` is transitioned alongside `task` so no orphaned `awaiting_approval` record permanently blocks future tasks on the project.
  - Missing configured `RemoteWorkspace` fails explicitly rather than silently falling back to local execution.
- **Restart Recovery & Cancellation Consistency:**
  - Standardized active coding task status to `"running"` and expanded `recover_interrupted_tasks()` + `contracts.py` `TASK_TRANSITIONS` to handle `"running"`, `"working"`, `"paused"`, and `"interrupted"` cleanly.
  - `POST /api/coworkers/tasks/{task_id}/cancel` and `stop_coworker` now call `RemoteCompanionClient.stop()` when cancelling remote tasks.
  - `POST /api/coworkers/{id}/chat` accepts `execution_target` and resolves `RemoteWorkspace` via `os.getenv("REMOTE_COMPANION_URL") or settings.remote_companion_url` when `execution_target="remote"`.
  - Added `GET /api/coworkers/developer/status` for live runtime probing.

### 3.4 Frontend Integration
- `frontend/src/features/fleet/FleetLens.tsx` & `CoworkerChatPage.tsx`: Fixed missing `coworkerId` / `onBack` props when opening a coworker from Fleet.
- `frontend/src/features/coworkers/CoworkerChatView.tsx`: Sends `execution_target`, fetches live `/coworkers/developer/status` instead of displaying a hardcoded `"Ready"` badge, and renders a `"Resume Interrupted Task"` button for `"interrupted"` turns.

## 4. Verification Results & Live Runtime Status

### Automated Test Execution
Command:
```powershell
$env:PYTHONPATH="C:\kirtan\IRIS;C:\kirtan\IRIS\backend"; backend\.venv\Scripts\pytest.exe backend/tests/api/test_developer_stabilisation.py backend/tests/api/test_remote_workspace.py backend/tests/api/test_coworker_ecosystem.py backend/tests/api/test_coworkers.py backend/tests/api/test_coworker_conversational.py -v
```
- **Result:** `49 passed, 1 warning in 30.59s` (`9` new Phase 1 stabilisation tests in `test_developer_stabilisation.py`, `13` in `test_remote_workspace.py`, `6` in `test_coworker_ecosystem.py`, `17` in `test_coworkers.py`, `4` in `test_coworker_conversational.py`).
- **Frontend Build:** `npm --prefix frontend run build` (`tsc --noEmit && vite build`) exited with code `0`.

### Live Google Colab Endpoint Observation
- `curl.exe -s -i -m 8 https://irisforgecode.dpdns.org/health` returned `HTTP/1.1 530` (Cloudflare `error code: 1033`), showing that the external Google Colab notebook Cloudflare tunnel was offline during verification. End-to-end companion protocol behavior (`provision`, dirty branch preservation, `/health`, missing CLI failure, push protection) was exercised against the real `remote_companion.main.app` and real bare git repositories locally, while network outage/530 handling was exercised via `httpx.MockTransport` and mocked client streams.
