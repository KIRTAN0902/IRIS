"""Phase 1 acceptance tests for Developer coworker stabilisation & Colab companion hardening."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from app.coding.remote_companion_client import (
    RemoteCompanionClient,
    RemoteCompanionUnavailableError,
)
from app.coworkers.execution import recover_interrupted_tasks, run_coworker_task
from app.coworkers.registry import get_coworker_uuid
from app.models.coding_project import CodingProject
from app.models.coding_task import CodingTaskRecord
from app.models.coworker import Coworker, CoworkerEvent, CoworkerSession, CoworkerTask
from app.models.remote_workspace import RemoteWorkspace
from app.models.user import User


def _get_default_user(db) -> User:
    user = db.query(User).first()
    if user:
        return user
    user = User(email="dev-test@iris.local", name="Test User")
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _init_local_project(tmp_path: Path, name: str = "sample-repo") -> Path:
    repo_dir = tmp_path / name
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "tester@iris.dev"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "README.md").write_text("# Sample Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial commit"], cwd=repo_dir, check=True, capture_output=True)
    return repo_dir


def test_duplicate_developer_rows_consolidated_preserving_workspace_and_history(client, db, tmp_path):
    """Legacy Coding Coworker duplicates are consolidated into the single canonical Developer without data loss."""
    # Hit GET /api/coworkers once to initialize default user + canonical 4 coworkers
    resp = client.get("/api/coworkers")
    assert resp.status_code == 200
    user = _get_default_user(db)
    canonical_id = get_coworker_uuid(user.id, "developer")

    ws = RemoteWorkspace(
        id="ws-legacy-colab-1",
        user_id=user.id,
        name="Colab Sandbox",
        repo_url="https://github.com/example/repo.git",
        branch="main",
        companion_url="https://irisforgecode.dpdns.org",
        status="idle",
    )
    proj = CodingProject(
        user_id=user.id,
        name="Legacy Proj",
        directory=str(tmp_path),
        active=True,
        is_active=True,
    )
    db.add_all([ws, proj])
    db.flush()

    # Simulate legacy duplicate "Coding Coworker" row owning workspace, project, task, session, event
    legacy = Coworker(
        id="legacy-coding-cw-id",
        user_id=user.id,
        name="Coding Coworker",
        role="Coding Coworker",
        description="Old duplicate",
        specialisation="coding",
        responsibilities=[],
        system_instructions="",
        allowed_capabilities=["workspace_read", "workspace_write"],
        permission_profile={},
        workspace_id=ws.id,
        project_id=proj.id,
        status="idle",
        availability=True,
    )
    db.add(legacy)
    db.flush()

    legacy_task = CoworkerTask(
        id="task-legacy-1",
        user_id=user.id,
        coworker_id=legacy.id,
        instruction="Old refactor task",
        status="completed",
        output="Done previously",
    )
    db.add(legacy_task)
    db.flush()

    legacy_session = CoworkerSession(
        id="sess-legacy-1",
        task_id=legacy_task.id,
        coworker_id=legacy.id,
        user_id=user.id,
        provider="antigravity",
        status="completed",
    )
    legacy_event = CoworkerEvent(
        user_id=user.id,
        coworker_id=legacy.id,
        task_id=legacy_task.id,
        event_type="task_completed",
        payload={},
    )
    db.add_all([legacy_session, legacy_event])
    db.commit()

    # Re-listing coworkers triggers registry deduplication
    resp2 = client.get("/api/coworkers")
    assert resp2.status_code == 200
    items = resp2.json()
    dev_items = [c for c in items if "developer" in c["name"].lower() or "coding" in c["name"].lower()]
    assert len(dev_items) == 1
    assert dev_items[0]["id"] == canonical_id

    db.expire_all()
    assert db.query(Coworker).filter_by(id="legacy-coding-cw-id").first() is None
    canonical = db.query(Coworker).filter_by(id=canonical_id).first()
    assert canonical is not None
    assert canonical.workspace_id == ws.id
    assert canonical.project_id == proj.id
    assert db.query(CoworkerTask).filter_by(id="task-legacy-1").first().coworker_id == canonical_id
    assert db.query(CoworkerSession).filter_by(id="sess-legacy-1").first().coworker_id == canonical_id


async def test_remote_companion_client_detects_cloudflare_530_and_connect_error():
    """HTTP 530 (Cloudflare 1033 offline tunnel) and connection errors raise RemoteCompanionUnavailableError."""
    def _530_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(530, text="error code: 1033")

    client = RemoteCompanionClient(base_url="https://irisforgecode.dpdns.org")
    transport = httpx.MockTransport(_530_handler)
    real_async_client = httpx.AsyncClient
    with patch(
        "app.coding.remote_companion_client.httpx.AsyncClient",
        side_effect=lambda *a, **kw: real_async_client(transport=transport),
    ):
        status = await client.check_runtime_status()
        assert status["available"] is False
        assert status["status"] == "unavailable"
        assert "530" in (status.get("detail") or status.get("error") or "")

    # Verify Direct method raises typed UnavailableError
    client2 = RemoteCompanionClient(base_url="http://127.0.0.1:59999")
    with pytest.raises(RemoteCompanionUnavailableError):
        await client2.health()


def test_developer_status_endpoint_reports_offline_and_updates_workspace(client, db):
    """GET /api/coworkers/developer/status and /api/workspaces/{id}/health mark offline workspaces accurately."""
    client.get("/api/coworkers")
    user = _get_default_user(db)
    ws = RemoteWorkspace(
        id="ws-health-probe-1",
        user_id=user.id,
        name="Colab",
        repo_url="https://github.com/example/repo.git",
        branch="main",
        companion_url="https://irisforgecode.dpdns.org",
        status="idle",
    )
    db.add(ws)
    db.commit()

    offline_probe = {
        "available": False,
        "status": "unavailable",
        "companion_url": "https://irisforgecode.dpdns.org",
        "error": "Companion HTTP 530: error code: 1033",
        "antigravity_available": False,
        "codex_available": False,
    }
    with patch.object(RemoteCompanionClient, "check_runtime_status", AsyncMock(return_value=offline_probe)):
        dev_resp = client.get("/api/coworkers/developer/status")
        assert dev_resp.status_code == 200
        data = dev_resp.json()
        assert data["status"] == "unavailable"
        assert data["availability"] is False
        assert data["runtime"]["available"] is False
        assert data["workspace_status"] == "offline"

        ws_health = client.get(f"/api/workspaces/{ws.id}/health")
        assert ws_health.status_code == 200
        assert ws_health.json()["workspace_status"] == "offline"


def test_companion_no_fake_simulator_when_cli_missing_and_dirty_branch_preserved(tmp_path, monkeypatch):
    """remote_companion/main.py never falls back to fake simulator when CLI is absent and preserves dirty branches."""
    import remote_companion.main as companion_main

    ws_root = tmp_path / "workspaces"
    ws_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(companion_main, "WORKSPACES_ROOT", ws_root)
    monkeypatch.setattr(companion_main, "COMPANION_SECRET", "test-companion-secret")
    auth_headers = {"Authorization": "Bearer test-companion-secret"}

    # Create bare remote repo + clone via companion
    origin = _init_local_project(tmp_path, "origin-repo")
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "clone", "--bare", str(origin), str(bare)], check=True, capture_output=True)

    c_client = TestClient(companion_main.app)

    # Check honest /health when CLIs unavailable
    with patch("remote_companion.main.shutil.which", return_value=None):
        h = c_client.get("/health")
        assert h.status_code == 200
        hb = h.json()
        assert hb["antigravity_available"] is False
        assert hb["antigravity"] == "not installed"

    # Provision workspace cleanly
    prov = c_client.post(
        "/api/workspaces/provision",
        json={"workspace_id": "ws-real-1", "repo_url": str(bare), "branch": "main"},
        headers=auth_headers,
    )
    assert prov.status_code == 200

    # Simulate dirty uncommitted work on an iris/task branch; re-provisioning must NOT clobber it
    ws_dir = ws_root / "ws-real-1"
    subprocess.run(["git", "checkout", "-b", "iris/task/preserve-me"], cwd=ws_dir, check=True, capture_output=True)
    (ws_dir / "feature.py").write_text("print('in-progress')\n", encoding="utf-8")

    prov2 = c_client.post(
        "/api/workspaces/provision",
        json={"workspace_id": "ws-real-1", "repo_url": str(bare), "branch": "main"},
        headers=auth_headers,
    )
    assert prov2.status_code == 200
    assert (ws_dir / "feature.py").read_text(encoding="utf-8") == "print('in-progress')\n"

    # Execute when agy & codex are missing -> must emit error + exit_code 127 (NO 'Task processed.')
    real_which = __import__("shutil").which
    with patch(
        "remote_companion.main.shutil.which",
        side_effect=lambda name: None if name.startswith(("agy", "codex")) else real_which(name),
    ):
        exec_resp = c_client.post(
            "/api/workspaces/ws-real-1/execute",
            json={"task_id": "t1", "prompt": "do work", "task_branch": "iris/task/preserve-me"},
            headers=auth_headers,
        )
        assert exec_resp.status_code == 200
        events = [json.loads(line) for line in exec_resp.text.strip().splitlines() if line.strip()]
        assert all("Task processed." not in json.dumps(e) for e in events)
        assert any(e.get("event") == "error" for e in events)
        completed = [e for e in events if e.get("event") == "completed"]
        assert completed and completed[-1]["exit_code"] == 127

    # Diff / Commit / Protected branch push rejection check
    diff_resp = c_client.get("/api/workspaces/ws-real-1/diff", headers=auth_headers)
    assert diff_resp.status_code == 200
    assert any(f["path"] == "feature.py" for f in diff_resp.json()["changed_files"])
    push_main = c_client.post(
        "/api/workspaces/ws-real-1/push",
        json={"branch": "main", "github_pat": "dummy-pat"},
        headers=auth_headers,
    )
    assert push_main.status_code in (400, 403)


async def test_remote_execution_offline_marks_interrupted_and_never_orphans_coding_task(db, tmp_path):
    """Offline Colab during provision marks task interrupted (NOT completed) and leaves no blocking awaiting_approval CodingTaskRecord."""
    proj_dir = _init_local_project(tmp_path)
    user = _get_default_user(db)
    dev_id = get_coworker_uuid(user.id, "developer")
    dev = Coworker(id=dev_id, user_id=user.id, name="Developer", role="Software Engineering", status="idle")
    proj = CodingProject(user_id=user.id, name="App", directory=str(proj_dir), active=True, is_active=True)
    ws = RemoteWorkspace(
        id="ws-offline-exec",
        user_id=user.id,
        name="Colab Offline",
        repo_url=str(proj_dir),
        branch="main",
        companion_url="https://irisforgecode.dpdns.org",
        status="idle",
    )
    db.add_all([dev, proj, ws])
    db.flush()

    task = CoworkerTask(
        id="task-offline-1",
        user_id=user.id,
        coworker_id=dev.id,
        project_id=proj.id,
        remote_workspace_id=ws.id,
        instruction="Implement module",
        objectives=["Implement module"],
        acceptance_criteria=["Tests pass"],
        permission_scope={"conversational_auto_execute": True},
        status="queued",
    )
    db.add(task)
    db.commit()

    with patch(
        "app.coding.remote_companion_client.RemoteCompanionClient.provision_workspace",
        AsyncMock(side_effect=RemoteCompanionUnavailableError("Companion HTTP 530: error code: 1033")),
    ):
        await run_coworker_task(task.id, user.id)

    db.expire_all()
    t = db.query(CoworkerTask).filter_by(id=task.id).first()
    w = db.query(RemoteWorkspace).filter_by(id=ws.id).first()
    ct = db.query(CodingTaskRecord).filter_by(id=t.coding_task_id).first()
    sess = db.query(CoworkerSession).filter_by(task_id=task.id).first()

    assert t.status == "interrupted"
    assert "unavailable" in (t.error or "").lower()
    assert t.ended_at is not None
    assert w.status == "offline"
    assert ct is not None and ct.status == "failed"  # never orphaned awaiting_approval
    assert sess is not None and sess.status == "interrupted"


async def test_remote_execution_midstream_drop_and_nonzero_exit_states(db, tmp_path):
    """Mid-stream connection drop marks interrupted with partial output; non-zero exit marks failed."""
    proj_dir = _init_local_project(tmp_path)
    user = _get_default_user(db)
    dev_id = get_coworker_uuid(user.id, "developer")
    dev = Coworker(id=dev_id, user_id=user.id, name="Developer", role="Software Engineering", status="idle")
    proj = CodingProject(user_id=user.id, name="App", directory=str(proj_dir), active=True, is_active=True)
    ws = RemoteWorkspace(
        id="ws-midstream",
        user_id=user.id,
        name="Colab",
        repo_url=str(proj_dir),
        branch="main",
        companion_url="https://irisforgecode.dpdns.org",
        status="idle",
    )
    db.add_all([dev, proj, ws])
    db.flush()

    t_drop = CoworkerTask(
        id="task-drop-1",
        user_id=user.id,
        coworker_id=dev.id,
        project_id=proj.id,
        remote_workspace_id=ws.id,
        instruction="Step 1",
        permission_scope={"conversational_auto_execute": True},
        status="queued",
    )
    db.add(t_drop)
    db.commit()

    async def _failing_stream(*args, **kwargs):
        yield {"event": "delta", "text": "Partial analysis before disconnect"}
        raise RemoteCompanionUnavailableError("Tunnel dropped")

    with (
        patch("app.coding.remote_companion_client.RemoteCompanionClient.provision_workspace", AsyncMock(return_value={"base_commit_sha": "abc"})),
        patch("app.coding.remote_companion_client.RemoteCompanionClient.execute_task_stream", side_effect=_failing_stream),
    ):
        await run_coworker_task(t_drop.id, user.id)

    db.expire_all()
    td = db.query(CoworkerTask).filter_by(id=t_drop.id).first()
    assert td.status == "interrupted"
    assert "Partial analysis before disconnect" in (td.output or "")
    assert db.query(RemoteWorkspace).filter_by(id=ws.id).first().status == "offline"

    # Second task on SAME project must NOT be blocked by first task, and non-zero exit marks failed
    t_fail = CoworkerTask(
        id="task-fail-1",
        user_id=user.id,
        coworker_id=dev.id,
        project_id=proj.id,
        remote_workspace_id=ws.id,
        instruction="Step 2",
        permission_scope={"conversational_auto_execute": True},
        status="queued",
    )
    db.add(t_fail)
    db.commit()

    async def _nonzero_stream(*args, **kwargs):
        yield {"event": "error", "error": "SyntaxError in build"}
        yield {"event": "completed", "exit_code": 1}

    with (
        patch("app.coding.remote_companion_client.RemoteCompanionClient.provision_workspace", AsyncMock(return_value={"base_commit_sha": "abc"})),
        patch("app.coding.remote_companion_client.RemoteCompanionClient.execute_task_stream", side_effect=_nonzero_stream),
        patch("app.coding.remote_companion_client.RemoteCompanionClient.checkpoint", AsyncMock(return_value={"patch": "", "current_commit_sha": "abc"})),
        patch("app.coding.remote_companion_client.RemoteCompanionClient.get_diff", AsyncMock(return_value={"changed_files": [], "total_files": 0, "stat": "", "diff": ""})),
    ):
        await run_coworker_task(t_fail.id, user.id)

    db.expire_all()
    tf = db.query(CoworkerTask).filter_by(id=t_fail.id).first()
    assert tf.status == "failed"
    assert "SyntaxError in build" in (tf.error or "")


async def test_remote_execution_success_with_real_diff_and_session_completion(db, tmp_path):
    """Successful remote stream + real diff produces completed task, independently_verified=True, and clean session/coding_task."""
    proj_dir = _init_local_project(tmp_path)
    user = _get_default_user(db)
    dev_id = get_coworker_uuid(user.id, "developer")
    dev = Coworker(id=dev_id, user_id=user.id, name="Developer", role="Software Engineering", status="idle")
    proj = CodingProject(user_id=user.id, name="App", directory=str(proj_dir), active=True, is_active=True)
    ws = RemoteWorkspace(
        id="ws-ok-1",
        user_id=user.id,
        name="Colab Healthy",
        repo_url=str(proj_dir),
        branch="main",
        companion_url="https://irisforgecode.dpdns.org",
        status="idle",
    )
    db.add_all([dev, proj, ws])
    db.flush()

    task = CoworkerTask(
        id="task-ok-1",
        user_id=user.id,
        coworker_id=dev.id,
        project_id=proj.id,
        remote_workspace_id=ws.id,
        instruction="Add helper module",
        permission_scope={"conversational_auto_execute": True},
        status="queued",
    )
    db.add(task)
    db.commit()

    async def _ok_stream(*args, **kwargs):
        yield {"event": "started", "workspace_id": ws.id}
        yield {"event": "result", "result": {"response": "Created helper.py and ran pytest (2 passed)."}}
        yield {"event": "completed", "exit_code": 0}

    real_diff = {
        "changed_files": [{"path": "helper.py", "status": "A"}],
        "total_files": 1,
        "stat": " helper.py | 5 +++++\n 1 file changed",
        "diff": "+++ b/helper.py\n+def add(a, b): return a + b\n",
    }
    with (
        patch("app.coding.remote_companion_client.RemoteCompanionClient.provision_workspace", AsyncMock(return_value={"base_commit_sha": "abc"})),
        patch("app.coding.remote_companion_client.RemoteCompanionClient.execute_task_stream", side_effect=_ok_stream),
        patch("app.coding.remote_companion_client.RemoteCompanionClient.checkpoint", AsyncMock(return_value={"patch": real_diff["diff"], "current_commit_sha": "abc"})),
        patch("app.coding.remote_companion_client.RemoteCompanionClient.get_diff", AsyncMock(return_value=real_diff)),
    ):
        await run_coworker_task(task.id, user.id)

    db.expire_all()
    t = db.query(CoworkerTask).filter_by(id=task.id).first()
    sess = db.query(CoworkerSession).filter_by(task_id=task.id).first()
    ct = db.query(CodingTaskRecord).filter_by(id=t.coding_task_id).first()

    assert t.status == "completed"
    assert t.verification["independently_verified"] is True
    assert t.verification["changed_files_count"] == 1
    assert "helper.py" in (t.output or "")
    assert sess.status == "completed"
    assert ct.status == "completed"


def test_cancel_task_stops_remote_companion_and_recover_working_task(client, db, tmp_path):
    """Cancel calls companion stop(); recover_interrupted_tasks catches working/running tasks and allows explicit resume."""
    coworkers = client.get("/api/coworkers").json()
    dev_id = [c for c in coworkers if c["name"] == "Developer"][0]["id"]
    user = _get_default_user(db)
    ws = RemoteWorkspace(
        id="ws-cancel-1",
        user_id=user.id,
        name="Colab",
        repo_url="https://github.com/example/repo.git",
        branch="main",
        companion_url="https://irisforgecode.dpdns.org",
        status="running",
    )
    db.add(ws)
    db.flush()

    t_work = CoworkerTask(
        id="task-working-1",
        user_id=user.id,
        coworker_id=dev_id,
        remote_workspace_id=ws.id,
        instruction="Build widget",
        status="working",
    )
    db.add(t_work)
    db.commit()

    # Cancel triggers RemoteCompanionClient.stop
    with patch("app.coding.remote_companion_client.RemoteCompanionClient.stop", AsyncMock(return_value={"stopped": True})) as stop_mock:
        c_resp = client.post(f"/api/coworkers/tasks/{t_work.id}/cancel")
        assert c_resp.status_code == 200
        assert c_resp.json()["status"] == "cancelled"
        assert stop_mock.called

    # Now test restart recovery on a running/working task -> interrupted -> explicit resume
    t_rec = CoworkerTask(
        id="task-recover-1",
        user_id=user.id,
        coworker_id=dev_id,
        remote_workspace_id=ws.id,
        instruction="Finish widget",
        status="working",
    )
    db.add(t_rec)
    db.commit()

    recovered_count = recover_interrupted_tasks(db)
    assert recovered_count >= 1
    db.expire_all()
    assert db.query(CoworkerTask).filter_by(id=t_rec.id).first().status == "interrupted"

    with patch("app.api.routes.coworkers.run_coworker_task"):
        res_resp = client.post(f"/api/coworkers/tasks/{t_rec.id}/run")
        assert res_resp.status_code == 202
        assert res_resp.json()["status"] == "queued"


def test_chat_explicit_remote_target_resolves_workspace_via_settings(client, db, tmp_path):
    """POST /api/coworkers/{id}/chat with execution_target='remote' auto-creates a RemoteWorkspace using settings URL."""
    proj_dir = _init_local_project(tmp_path)
    coworkers = client.get("/api/coworkers").json()
    dev_id = [c for c in coworkers if c["name"] == "Developer"][0]["id"]
    user = _get_default_user(db)
    proj = CodingProject(user_id=user.id, name="Remote Target Proj", directory=str(proj_dir), active=True, is_active=True)
    db.add(proj)
    db.commit()

    with patch("app.api.routes.coworkers.run_coworker_task"):
        chat_resp = client.post(
            f"/api/coworkers/{dev_id}/chat",
            json={
                "message": "Inspect repo structure",
                "project_id": proj.id,
                "execution_target": "remote",
            },
        )
        assert chat_resp.status_code == 202
        body = chat_resp.json()
        assert body["task"]["remote_workspace_id"] is not None
        db.expire_all()
        ws = db.query(RemoteWorkspace).filter_by(id=body["task"]["remote_workspace_id"]).first()
        assert ws is not None
        assert ws.companion_url == "https://irisforgecode.dpdns.org"

