"""Phase 2 acceptance tests for IRIS coworker autonomy, HITL pause/resume, and orchestration.

Validates:
1. Multi-step autonomous execution chaining multiple domain tools.
2. Adaptive replanning when a step fails mid-workflow.
3. Autonomous HITL approval pause -> API decision -> action execution & autonomous resumption (+ rejection safety).
4. Non-trivial Workspace coworker workflow (Slack channel discovery, history search, draft, governed send approval) + capability boundary.
5. Non-trivial Notification coworker workflow (privacy filter, GPay ingestion, duplicate detection, IRIS Core forwarding).
6. Non-trivial Scribe coworker workflow (Knowledge retrieval -> HITL-gated Diary ADR creation -> verification).
7. Non-trivial Developer coworker workflow against real remote companion app & git repository (+ protected branch push rejection).
8. Offline Colab / HTTP 530 failure propagation and dependency cancellation without fabrication.
9. End-to-end IRIS Core orchestrator delegation (`get_coworker_fleet_status` + `delegate_to_coworker`), Fleet isolation, and recursive delegation blocking.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.agent.registry import create_default_registry, create_orchestrator_registry
from app.ai.provider import ChatResult, ToolCallRequest
from app.ai.providers.mock import MockProvider
from app.coworkers import execution
from app.coworkers.execution import run_coworker_task
from app.coworkers.governance import GovernedCoworkerRegistry
from app.coworkers.registry import get_coworker_uuid
from app.knowledge.pipeline import capture_text
from app.models.coding_task import CodingTaskRecord
from app.models.coworker import Coworker, CoworkerApproval, CoworkerTask
from app.models.diary_entry import DiaryEntry
from app.models.finance import FinanceTransaction
from app.models.remote_workspace import RemoteWorkspace
from app.models.user import User
from app.schemas.diary import DiaryEntryCreate
from app.services import diary_service
from app.services.notification_coworker_service import notification_coworker_service
from app.services.slack_service import slack_service


def _ensure_user(db: Session) -> User:
    user = db.query(User).first()
    if not user:
        user = User(email="phase2@iris.local", name="Phase Two User")
        db.add(user)
        db.commit()
        db.refresh(user)
    return user


def _scripted_provider(results: list[ChatResult], seen: list[dict] | None = None) -> MockProvider:
    queue = list(results)

    def _gen(*, messages, tools):
        if seen is not None:
            seen.append({"messages": list(messages), "tools": [t.name for t in (tools or [])]})
        if not queue:
            return ChatResult(content="Completed.")
        return queue.pop(0)

    return MockProvider(chat_generator=_gen)


def _init_bare_and_seed_repo(tmp_path: Path) -> Path:
    bare_dir = tmp_path / "origin.git"
    seed_dir = tmp_path / "seed"
    subprocess.run(["git", "init", "--bare", str(bare_dir)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare_dir), str(seed_dir)], check=True, capture_output=True)
    subprocess.run(["git", "checkout", "-b", "main"], cwd=seed_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "IRIS Test"], cwd=seed_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@iris.local"], cwd=seed_dir, check=True, capture_output=True)
    (seed_dir / "README.md").write_text("# Companion Repo\n", encoding="utf-8")
    (seed_dir / "service.py").write_text("def status():\n    return 'v1'\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=seed_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial commit"], cwd=seed_dir, check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=seed_dir, check=True, capture_output=True)
    subprocess.run(["git", "--git-dir", str(bare_dir), "symbolic-ref", "HEAD", "refs/heads/main"], check=True, capture_output=True)
    return bare_dir


def test_phase2_1_multi_step_autonomous_tool_chaining(client, db: Session, monkeypatch):
    """Test 1: Autonomous coworker chains multiple read + safe-write tools over real DB state."""
    resp = client.get("/api/coworkers")
    assert resp.status_code == 200
    scribe = next(c for c in resp.json() if c["name"] == "Scribe")
    user = _ensure_user(db)

    entry = diary_service.create_diary_entry(
        db,
        user.id,
        DiaryEntryCreate(
            title="Latency Audit Notes",
            content="Target API p95 latency must stay below 120ms across core routes.",
            category="NOTE",
            tags=["latency", "architecture"],
        ),
    )
    capture_text(
        db,
        user_id=user.id,
        text="IRIS backend uses SQLite in local dev and Postgres in production.",
        title="Storage Topology",
        process_now=True,
    )

    seen: list[dict] = []
    provider = _scripted_provider(
        [
            ChatResult(
                tool_calls=[
                    ToolCallRequest(id="c1", name="read_diary_entries", arguments={"query": "Latency"}),
                    ToolCallRequest(id="c2", name="search_knowledge", arguments={"query": "SQLite"}),
                ]
            ),
            ChatResult(
                tool_calls=[
                    ToolCallRequest(
                        id="c3",
                        name="get_diary_entry",
                        arguments={"entry_id": entry.id},
                    )
                ]
            ),
            ChatResult(content="Consolidated diary latency notes (p95 < 120ms) and SQLite/Postgres topology."),
        ],
        seen=seen,
    )
    monkeypatch.setattr(execution, "get_ai_provider", lambda *args, **kwargs: provider)

    chat_res = client.post(
        f"/api/coworkers/{scribe['id']}/chat",
        json={"message": "Consolidate latency notes and storage topology details."},
    )
    assert chat_res.status_code == 202, chat_res.text
    task_id = chat_res.json()["task"]["id"]

    db.expire_all()
    task = db.query(CoworkerTask).filter_by(id=task_id).one()
    assert task.status == "completed", (task.status, task.error, task.result, task.verification)
    assert task.verification["independently_verified"] is True
    assert task.verification["state"] == "tool_verified"
    executed_names = [a["tool_name"] for a in task.result["actions"]]
    assert executed_names == ["read_diary_entries", "search_knowledge", "get_diary_entry"]
    assert all(a["success"] is True for a in task.result["actions"])
    assert len(seen) == 3
    # Verify tool observations reached step 2 in the real harness conversation
    step2_tool_text = "\n".join(m.content or "" for m in seen[1]["messages"] if m.role == "tool")
    assert "Latency Audit Notes" in step2_tool_text


def test_phase2_2_adaptive_replanning_on_tool_failure(client, db: Session, monkeypatch):
    """Test 2: When step 1 fails because Slack is disconnected, Workspace adapts cleanly without fabricating."""
    resp = client.get("/api/coworkers")
    assert resp.status_code == 200
    workspace = next(c for c in resp.json() if c["name"] == "Workspace")
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_USER_TOKEN", raising=False)

    seen: list[dict] = []
    provider = _scripted_provider(
        [
            ChatResult(tool_calls=[ToolCallRequest(id="c1", name="list_slack_channels", arguments={"limit": 10})]),
            ChatResult(
                tool_calls=[
                    ToolCallRequest(
                        id="c2",
                        name="draft_slack_message",
                        arguments={"channel": "eng-updates", "text": "Fallback draft ready pending Slack OAuth setup."},
                    )
                ]
            ),
            ChatResult(
                content=(
                    "Slack is not connected yet, so listing channels failed. "
                    "Prepared an offline draft message for #eng-updates instead."
                )
            ),
        ],
        seen=seen,
    )
    monkeypatch.setattr(execution, "get_ai_provider", lambda *args, **kwargs: provider)

    task_res = client.post(
        f"/api/coworkers/{workspace['id']}/tasks",
        json={"instruction": "Check #eng-updates and prepare release summary.", "run": True},
    )
    assert task_res.status_code == 202, task_res.text
    task_id = task_res.json()["id"]

    db.expire_all()
    task = db.query(CoworkerTask).filter_by(id=task_id).one()
    # Since a real tool step failed, verification must surface the issue honestly rather than silently claiming 100% pass
    assert task.status == "completed_with_issues"
    actions = task.result["actions"]
    assert [a["tool_name"] for a in actions] == ["list_slack_channels", "draft_slack_message"]
    assert actions[0]["success"] is False
    assert actions[1]["success"] is True
    step2_tool_text = "\n".join(m.content or "" for m in seen[1]["messages"] if m.role == "tool")
    assert "not connected" in step2_tool_text.lower()
    assert "Fallback draft ready" in task.output or "not connected" in task.output.lower()


def test_phase2_3_autonomous_hitl_approval_pause_resume_and_rejection(client, db: Session, monkeypatch):
    """Test 3: Protected mutating tool pauses autonomous loop -> approval executes & resumes -> rejection cancels cleanly."""
    resp = client.get("/api/coworkers")
    assert resp.status_code == 200
    workspace = next(c for c in resp.json() if c["name"] == "Workspace")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-phase2-test-token")

    posted_messages: list[tuple[str, str]] = []

    async def fake_post_message(channel: str, text: str, db=None, user_id=None):
        posted_messages.append((channel, text))
        return {"success": True, "channel": channel, "ts": "170000.123", "message": f"Posted to #{channel}"}

    monkeypatch.setattr(slack_service, "post_message", fake_post_message)

    # Part A: Pause on send_slack_message -> Approve -> Execute -> Autonomous Resume -> Completed
    provider = _scripted_provider(
        [
            ChatResult(
                tool_calls=[
                    ToolCallRequest(
                        id="d1",
                        name="draft_slack_message",
                        arguments={"channel": "general", "text": "Release v2.4 is green."},
                    )
                ]
            ),
            ChatResult(
                tool_calls=[
                    ToolCallRequest(
                        id="s1",
                        name="send_slack_message",
                        arguments={"channel": "general", "text": "Release v2.4 is green."},
                    )
                ]
            ),
            # Post-approval resumption turn executes one verification/read step or concludes cleanly
            ChatResult(
                content="Drafted and posted the approved update 'Release v2.4 is green.' to #general."
            ),
        ]
    )
    monkeypatch.setattr(execution, "get_ai_provider", lambda *args, **kwargs: provider)

    created = client.post(
        f"/api/coworkers/{workspace['id']}/tasks",
        json={"instruction": "Draft and post release v2.4 status to #general.", "run": True},
    )
    assert created.status_code == 202, created.text
    task_id = created.json()["id"]

    db.expire_all()
    task_paused = db.query(CoworkerTask).filter_by(id=task_id).one()
    assert task_paused.status == "waiting_approval"
    assert task_paused.result["autonomous_loop"] is True
    assert [a["tool_name"] for a in task_paused.result["prior_step_actions"]] == ["draft_slack_message"]
    assert posted_messages == []

    approval = db.query(CoworkerApproval).filter_by(task_id=task_id, status="pending").one()
    assert approval.capability == "send_slack_message"
    assert approval.action == {"channel": "general", "text": "Release v2.4 is green."}

    decision = client.post(
        f"/api/coworkers/approvals/{approval.id}/decision?approved=true",
        json={"reason": "Confirmed for #general"},
    )
    assert decision.status_code == 200, decision.text
    dec_json = decision.json()
    assert dec_json["status"] == "approved"
    assert dec_json["resumed"] is True
    assert dec_json["execution"]["success"] is True
    assert posted_messages == [("general", "Release v2.4 is green.")]

    db.expire_all()
    task_done = db.query(CoworkerTask).filter_by(id=task_id).one()
    assert task_done.status == "completed"
    assert task_done.verification["independently_verified"] is True
    assert task_done.verification["state"] == "tool_verified"
    assert "send_slack_message" in [a["tool_name"] for a in task_done.result["actions"]]

    # Part B: Rejection leaves external state unmutated & cancels ONLY rejected task
    provider_reject = _scripted_provider(
        [
            ChatResult(
                tool_calls=[
                    ToolCallRequest(
                        id="s2",
                        name="send_slack_message",
                        arguments={"channel": "random", "text": "Unapproved message"},
                    )
                ]
            )
        ]
    )
    monkeypatch.setattr(execution, "get_ai_provider", lambda *args, **kwargs: provider_reject)
    created_b = client.post(
        f"/api/coworkers/{workspace['id']}/tasks",
        json={"instruction": "Post to #random", "run": True},
    )
    task_b_id = created_b.json()["id"]
    db.expire_all()
    approval_b = db.query(CoworkerApproval).filter_by(task_id=task_b_id, status="pending").one()

    reject_res = client.post(
        f"/api/coworkers/approvals/{approval_b.id}/decision?approved=false",
        json={"reason": "Do not post"},
    )
    assert reject_res.status_code == 200
    assert reject_res.json()["resumed"] is False
    assert posted_messages == [("general", "Release v2.4 is green.")]

    db.expire_all()
    assert db.query(CoworkerTask).filter_by(id=task_b_id).one().status == "cancelled"
    assert db.query(CoworkerTask).filter_by(id=task_id).one().status == "completed"


def test_phase2_4_workspace_multi_step_slack_workflow_and_boundary(client, db: Session, monkeypatch):
    """Test 4: Workspace chains list_slack_channels -> search_slack_messages -> send approval & denies forbidden tools."""
    resp = client.get("/api/coworkers")
    workspace = next(c for c in resp.json() if c["name"] == "Workspace")
    user = _ensure_user(db)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-workspace-real-flow")

    monkeypatch.setattr(
        slack_service,
        "list_channels",
        AsyncMock(return_value=[{"id": "C01ENG", "name": "engineering", "is_private": False, "num_members": 12}]),
    )
    monkeypatch.setattr(
        slack_service,
        "search_messages",
        AsyncMock(return_value=[{"channel": "engineering", "username": "alice", "text": "Migration PR #42 ready", "ts": "111.2"}]),
    )
    posted: list[tuple[str, str]] = []

    async def _post(channel: str, text: str, db=None, user_id=None):
        posted.append((channel, text))
        return {"success": True, "channel": channel, "ts": "111.9", "message": "Sent"}

    monkeypatch.setattr(slack_service, "post_message", _post)

    # Verify governed registry strictly blocks unauthorized host/destructive tools for Workspace
    ws_row = db.query(Coworker).filter_by(id=workspace["id"]).one()
    dummy_task = CoworkerTask(id="boundary-check-ws", user_id=user.id, coworker_id=ws_row.id, instruction="Check")
    governed = GovernedCoworkerRegistry(db, user, ws_row, dummy_task)
    import asyncio
    denied = asyncio.run(governed.execute("run_laptop_terminal_command", db, user, {"command": "dir"}))
    assert denied.success is False
    assert "not granted" in (denied.error or "").lower() or "outside" in (denied.error or "").lower()

    provider = _scripted_provider(
        [
            ChatResult(tool_calls=[ToolCallRequest(id="w1", name="list_slack_channels", arguments={"limit": 5})]),
            ChatResult(tool_calls=[ToolCallRequest(id="w2", name="search_slack_messages", arguments={"query": "Migration"})]),
            ChatResult(
                tool_calls=[
                    ToolCallRequest(
                        id="w3",
                        name="send_slack_message",
                        arguments={"channel": "engineering", "text": "Confirmed PR #42 review queue."},
                    )
                ]
            ),
            ChatResult(content="Reviewed #engineering Slack history for Migration PR #42 and sent confirmation."),
        ]
    )
    monkeypatch.setattr(execution, "get_ai_provider", lambda *args, **kwargs: provider)

    res = client.post(
        f"/api/coworkers/{workspace['id']}/chat",
        json={"message": "Find Migration updates in Slack and notify #engineering."},
    )
    assert res.status_code == 202
    task_id = res.json()["task"]["id"]

    db.expire_all()
    paused = db.query(CoworkerTask).filter_by(id=task_id).one()
    assert paused.status == "waiting_approval"
    assert [a["tool_name"] for a in paused.result["prior_step_actions"]] == [
        "list_slack_channels",
        "search_slack_messages",
    ]
    approval = db.query(CoworkerApproval).filter_by(task_id=task_id, status="pending").one()
    client.post(f"/api/coworkers/approvals/{approval.id}/decision?approved=true", json={"reason": "Approved"})

    db.expire_all()
    final = db.query(CoworkerTask).filter_by(id=task_id).one()
    assert final.status == "completed"
    assert posted == [("engineering", "Confirmed PR #42 review queue.")]
    assert [a["tool_name"] for a in final.result["actions"]] == [
        "list_slack_channels",
        "search_slack_messages",
        "send_slack_message",
    ]


def test_phase2_5_notification_gpay_filtering_dedup_and_core_forwarding(client, db: Session, monkeypatch):
    """Test 5: Notification coworker filters personal noise, forwards GPay to Core, and prevents duplicate logging."""
    notification_coworker_service._recent_events.clear()
    notification_coworker_service._seen_refs.clear()

    resp = client.get("/api/coworkers")
    notif = next(c for c in resp.json() if c["name"] == "Notification")
    user = _ensure_user(db)

    provider = _scripted_provider(
        [
            ChatResult(tool_calls=[ToolCallRequest(id="n1", name="get_notification_status", arguments={})]),
            ChatResult(
                tool_calls=[
                    ToolCallRequest(
                        id="n2",
                        name="ingest_notification_event",
                        arguments={
                            "package_name": "com.whatsapp",
                            "title": "Personal Chat",
                            "text": "Dinner at 8pm?",
                        },
                    )
                ]
            ),
            ChatResult(
                tool_calls=[
                    ToolCallRequest(
                        id="n3",
                        name="ingest_notification_event",
                        arguments={
                            "package_name": "com.google.android.apps.nbu.paisa.user",
                            "title": "Google Pay",
                            "text": "Paid ₹480.00 to Third Wave Coffee via UPI. UPI Ref 998877665544",
                            "amount": 480.0,
                            "merchant": "Third Wave Coffee",
                            "transaction_ref": "998877665544",
                            "status": "completed",
                        },
                    )
                ]
            ),
            ChatResult(
                tool_calls=[
                    ToolCallRequest(
                        id="n4",
                        name="ingest_notification_event",
                        arguments={
                            "package_name": "com.google.android.apps.nbu.paisa.user",
                            "title": "Google Pay",
                            "text": "Paid ₹480.00 to Third Wave Coffee via UPI. UPI Ref 998877665544",
                            "amount": 480.0,
                            "merchant": "Third Wave Coffee",
                            "transaction_ref": "998877665544",
                            "status": "completed",
                        },
                    )
                ]
            ),
            ChatResult(tool_calls=[ToolCallRequest(id="n5", name="get_notification_events", arguments={"limit": 10})]),
            ChatResult(
                content=(
                    "Filtered private WhatsApp message, forwarded Third Wave Coffee ₹480.00 GPay event "
                    "to IRIS Core, and dropped the duplicate UPI Ref 998877665544."
                )
            ),
        ]
    )
    monkeypatch.setattr(execution, "get_ai_provider", lambda *args, **kwargs: provider)

    res = client.post(
        f"/api/coworkers/{notif['id']}/chat",
        json={"message": "Process incoming notification batch and verify deduplication."},
    )
    assert res.status_code == 202
    task_id = res.json()["task"]["id"]

    db.expire_all()
    task = db.query(CoworkerTask).filter_by(id=task_id).one()
    assert len(notification_coworker_service._recent_events) == 1, (task.status, task.error, task.result, task.verification)
    assert notification_coworker_service._recent_events[0]["merchant"] == "Third Wave Coffee"
    txns = db.query(FinanceTransaction).filter_by(user_id=user.id).all()
    assert len([t for t in txns if "Third Wave Coffee" in (t.note or "")]) == 1
    assert "Third Wave Coffee" in task.output


def test_phase2_6_scribe_knowledge_to_diary_adr_with_hitl_approval(client, db: Session, monkeypatch):
    """Test 6: Scribe reads durable Knowledge, pauses on HITL-gated Diary write, resumes & verifies persistence."""
    resp = client.get("/api/coworkers")
    scribe = next(c for c in resp.json() if c["name"] == "Scribe")
    user = _ensure_user(db)

    capture_text(
        db,
        user_id=user.id,
        text="ADR-007 requires human approval before coworkers execute durable writes.",
        title="ADR-007 Governance",
        process_now=True,
    )

    provider = _scripted_provider(
        [
            ChatResult(tool_calls=[ToolCallRequest(id="k1", name="search_knowledge", arguments={"query": "ADR-007"})]),
            ChatResult(
                tool_calls=[
                    ToolCallRequest(
                        id="k2",
                        name="create_diary_entry",
                        arguments={
                            "title": "ADR-007 Summary",
                            "content": "Human approval gates durable coworker writes.",
                            "category": "NOTE",
                            "tags": ["adr", "governance"],
                        },
                    )
                ]
            ),
            ChatResult(tool_calls=[ToolCallRequest(id="k3", name="read_diary_entries", arguments={"query": "ADR-007 Summary"})]),
            ChatResult(content="Retrieved ADR-007 from Knowledge and saved the verified Diary note after approval."),
        ]
    )
    monkeypatch.setattr(execution, "get_ai_provider", lambda *args, **kwargs: provider)

    res = client.post(
        f"/api/coworkers/{scribe['id']}/tasks",
        json={"instruction": "Look up ADR-007 in Knowledge and save a concise summary note in Diary.", "run": True},
    )
    assert res.status_code == 202
    task_id = res.json()["id"]

    db.expire_all()
    assert db.query(DiaryEntry).filter_by(user_id=user.id, title="ADR-007 Summary").count() == 0
    approval = db.query(CoworkerApproval).filter_by(task_id=task_id, status="pending").one()
    assert approval.capability == "create_diary_entry"

    dec = client.post(f"/api/coworkers/approvals/{approval.id}/decision?approved=true", json={"reason": "ADR approved"})
    assert dec.status_code == 200
    assert dec.json()["resumed"] is True

    db.expire_all()
    entries = db.query(DiaryEntry).filter_by(user_id=user.id, title="ADR-007 Summary").all()
    assert len(entries) == 1
    assert "Human approval gates" in entries[0].content
    done = db.query(CoworkerTask).filter_by(id=task_id).one()
    assert done.status == "completed"
    assert done.verification["independently_verified"] is True
    assert [a["tool_name"] for a in done.result["actions"]] == [
        "search_knowledge",
        "create_diary_entry",
        "read_diary_entries",
    ]


def test_phase2_7_developer_remote_companion_workflow_and_protected_branch_rejection(
    client, db: Session, monkeypatch, tmp_path: Path
):
    """Test 7: Developer executes via real remote companion app, captures diff/checkpoint/commit, rejects main push."""
    bare_dir = _init_bare_and_seed_repo(tmp_path)
    from remote_companion import main as companion_main

    import shutil
    orig_which = shutil.which
    orig_popen = subprocess.Popen

    monkeypatch.setattr(companion_main, "COMPANION_SECRET", "phase2-secret")
    monkeypatch.setenv("IRIS_COMPANION_SECRET", "phase2-secret")
    comp_root = tmp_path / "companion_workspaces"
    comp_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(companion_main, "WORKSPACES_ROOT", comp_root)
    monkeypatch.setattr(
        companion_main.shutil,
        "which",
        lambda cmd: "agy" if cmd == "agy" else orig_which(cmd),
    )

    def fake_popen(cmd, **kwargs):
        if cmd and "agy" in str(cmd[0]):
            cwd = Path(kwargs["cwd"])
            (cwd / "service.py").write_text("def status():\n    return 'v2-fixed'\n", encoding="utf-8")

            class _Proc:
                returncode = 0
                stdin = open(tmp_path / "stdin.tmp", "w+", encoding="utf-8")
                stdout = iter([json.dumps({"event": "assistant", "message": {"content": "Updated service.py"}}) + "\n"])
                stderr = iter([])

                def wait(self, timeout=None):
                    return 0

                def poll(self):
                    return 0

            return _Proc()
        return orig_popen(cmd, **kwargs)

    monkeypatch.setattr(companion_main.subprocess, "Popen", fake_popen)

    companion_client = TestClient(companion_main.app)

    resp = client.get("/api/coworkers")
    dev = next(c for c in resp.json() if c["name"] == "Developer")
    user = _ensure_user(db)

    from app.models.coding_project import CodingProject
    proj_dir = tmp_path / "local_proj"
    proj_dir.mkdir(parents=True, exist_ok=True)
    proj = CodingProject(
        user_id=user.id,
        name="Real Companion Proj",
        directory=str(proj_dir),
        active=True,
        is_active=True,
    )
    db.add(proj)
    db.flush()

    ws = RemoteWorkspace(
        id="ws-phase2-real",
        user_id=user.id,
        name="Real Companion Test",
        repo_url=str(bare_dir),
        branch="main",
        companion_url="http://companion.local",
        status="idle",
    )
    db.add(ws)
    db.flush()
    dev_row = db.query(Coworker).filter_by(id=dev["id"]).one()
    dev_row.project_id = proj.id
    dev_row.workspace_id = ws.id
    db.commit()

    # Wire RemoteCompanionClient HTTP calls to the real ASGI companion app
    from app.coding import remote_companion_client as rcc_mod

    orig_async_client = httpx.AsyncClient

    def _make_real_asgi_client(*args, **kwargs):
        kwargs["transport"] = httpx.ASGITransport(app=companion_main.app)
        kwargs.setdefault("base_url", "http://companion.local")
        return orig_async_client(*args, **kwargs)

    monkeypatch.setattr(rcc_mod.httpx, "AsyncClient", _make_real_asgi_client)

    res = client.post(
        f"/api/coworkers/{dev['id']}/chat",
        json={"message": "Update service status to v2-fixed", "project_id": proj.id, "execution_target": "remote"},
    )
    assert res.status_code == 202, res.text
    task_id = res.json()["task"]["id"]

    db.expire_all()
    task = db.query(CoworkerTask).filter_by(id=task_id).one()
    assert task.status == "completed", (task.status, task.error, task.result, task.verification)
    assert task.verification["independently_verified"] is True
    assert task.result["diff"]["total_files"] >= 1
    task_branch = task.result["task_branch"]
    assert task_branch.startswith("iris/task/")

    headers = {"Authorization": "Bearer phase2-secret"}
    cp = companion_client.post(f"/api/workspaces/{ws.id}/checkpoint", headers=headers)
    assert cp.status_code == 200 and cp.json()["has_uncommitted_changes"] is True

    commit_resp = companion_client.post(
        f"/api/workspaces/{ws.id}/commit",
        headers=headers,
        json={"message": "feat: update service status", "author_name": "IRIS Dev", "author_email": "dev@iris.local"},
    )
    assert commit_resp.status_code == 200 and commit_resp.json()["committed"] is True

    protected_push = companion_client.post(
        f"/api/workspaces/{ws.id}/push",
        headers=headers,
        json={"branch": "main", "github_pat": "dummy-pat"},
    )
    assert protected_push.status_code == 403
    assert "protected" in protected_push.json()["detail"].lower()


def test_phase2_8_offline_colab_530_failure_and_dependency_propagation(
    client, db: Session, monkeypatch, tmp_path: Path
):
    """Test 8: Offline Colab HTTP 530 interrupts parent cleanly and propagates dependency block/failure to child."""
    resp = client.get("/api/coworkers")
    dev = next(c for c in resp.json() if c["name"] == "Developer")
    scribe = next(c for c in resp.json() if c["name"] == "Scribe")
    user = _ensure_user(db)

    from app.models.coding_project import CodingProject
    proj_dir = tmp_path / "offline_proj"
    proj_dir.mkdir(parents=True, exist_ok=True)
    proj = CodingProject(
        user_id=user.id,
        name="Offline Colab Proj",
        directory=str(proj_dir),
        active=True,
        is_active=True,
    )
    db.add(proj)
    db.flush()

    ws = RemoteWorkspace(
        id="ws-offline-530",
        user_id=user.id,
        name="Offline Colab",
        repo_url="https://github.com/example/offline.git",
        branch="main",
        companion_url="https://irisforgecode.dpdns.org",
        status="idle",
    )
    db.add(ws)
    db.flush()
    dev_row = db.query(Coworker).filter_by(id=dev["id"]).one()
    dev_row.project_id = proj.id
    dev_row.workspace_id = ws.id
    db.commit()

    from app.coding import remote_companion_client as rcc_mod
    orig_async_client = httpx.AsyncClient

    def _offline_client(*args, **kwargs):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(530, text="error code: 1033")

        kwargs["transport"] = httpx.MockTransport(handler)
        return orig_async_client(*args, **kwargs)

    monkeypatch.setattr(rcc_mod.httpx, "AsyncClient", _offline_client)

    parent_res = client.post(
        f"/api/coworkers/{dev['id']}/tasks",
        json={"instruction": "Build feature on Colab", "project_id": proj.id, "run": False},
    )
    parent_id = parent_res.json()["id"]
    parent_row = db.query(CoworkerTask).filter_by(id=parent_id).one()
    parent_row.remote_workspace_id = ws.id
    parent_row.permission_scope = {
        **(parent_row.permission_scope or {}),
        "workspace_id": ws.id,
        "execution_target": "remote",
        "conversational_auto_execute": True,
    }
    db.commit()
    child_res = client.post(
        f"/api/coworkers/{scribe['id']}/tasks",
        json={
            "instruction": "Document the feature built by Developer",
            "project_id": proj.id,
            "parent_task_id": parent_id,
            "dependencies": [parent_id],
            "run": False,
        },
    )
    assert child_res.status_code == 202, child_res.text
    child_id = child_res.json()["id"]

    # Child is blocked while parent hasn't completed
    blocked = client.post(f"/api/coworkers/tasks/{child_id}/run")
    assert blocked.status_code == 409

    # Run parent against offline Colab 530
    import asyncio
    asyncio.run(run_coworker_task(parent_id, user.id))

    db.expire_all()
    parent = db.query(CoworkerTask).filter_by(id=parent_id).one()
    assert parent.status == "interrupted"
    assert "offline" in (parent.error or "").lower() or "530" in (parent.error or "") or "1033" in (parent.error or "")

    # Linked CodingTaskRecord must be failed/interrupted too (never left running/queued)
    if parent.coding_task_id:
        ct = db.query(CodingTaskRecord).filter_by(id=parent.coding_task_id).one()
        assert ct.status in {"failed", "interrupted", "cancelled"}

    # Cancelling interrupted parent cleanly fails dependent child on dispatch
    assert client.post(f"/api/coworkers/tasks/{parent_id}/cancel").status_code == 200
    child_after = client.post(f"/api/coworkers/tasks/{child_id}/run")
    assert child_after.status_code == 202
    assert child_after.json()["status"] == "failed"
    assert "dependency" in child_after.json()["error"].lower()


def test_phase2_9_iris_core_orchestrator_delegates_rejects_self_and_handles_approval(
    client, db: Session, monkeypatch
):
    """Test 9: IRIS Core orchestrator delegates cleanly, rejects IRIS Core/BUBBA, blocks recursion, surfaces HITL."""
    # 1. Registry isolation verification
    default_reg = create_default_registry()
    orch_reg = create_orchestrator_registry()
    assert default_reg.get("delegate_to_coworker") is None
    assert orch_reg.get("delegate_to_coworker") is not None
    assert orch_reg.get("get_coworker_fleet_status") is not None

    # 2. Fleet API isolation
    fleet = client.get("/api/coworkers").json()
    assert not any(c["name"].lower() in {"iris core", "bubba"} for c in fleet)
    user = _ensure_user(db)

    # 3. IRIS Core rejects delegating to IRIS Core or BUBBA
    delegate_tool = orch_reg.get("delegate_to_coworker")
    assert delegate_tool is not None
    import asyncio

    self_res = asyncio.run(
        delegate_tool.run(db, user, coworker_name="IRIS Core", instruction="Handle this yourself")
    )
    assert self_res.success is False
    bubba_res = asyncio.run(
        delegate_tool.run(db, user, coworker_name="BUBBA", instruction="Handle legacy request")
    )
    assert bubba_res.success is False

    # 4. Coworker cannot recursively invoke delegate_to_coworker (even if given orchestrator registry)
    scribe_row = db.query(Coworker).filter_by(user_id=user.id, name="Scribe").one()
    dummy_scribe_task = CoworkerTask(id="boundary-check-scribe", user_id=user.id, coworker_id=scribe_row.id, instruction="Check")
    db.add(dummy_scribe_task)
    db.commit()
    gov_orch = GovernedCoworkerRegistry(db, user, scribe_row, dummy_scribe_task)
    recursive = asyncio.run(
        gov_orch.execute("delegate_to_coworker", db, user, {"coworker_name": "Workspace", "instruction": "Hi"})
    )
    assert recursive.success is False
    assert "not granted" in (recursive.error or "").lower() or "outside" in (recursive.error or "").lower()

    # 5. IRIS Core inspects fleet and delegates to Scribe -> receives verified outcome
    fleet_tool = orch_reg.get("get_coworker_fleet_status")
    fleet_status = asyncio.run(fleet_tool.run(db, user))
    assert fleet_status.success is True
    assert {c["name"] for c in fleet_status.data["coworkers"]} >= {"Developer", "Workspace", "Notification", "Scribe"}

    diary_service.create_diary_entry(
        db,
        user.id,
        DiaryEntryCreate(title="Q3 OKRs", content="Ship coworker autonomy validation.", category="NOTE"),
    )
    scribe_provider = _scripted_provider(
        [
            ChatResult(tool_calls=[ToolCallRequest(id="c1", name="read_diary_entries", arguments={"query": "OKRs"})]),
            ChatResult(content="Found Q3 OKRs: Ship coworker autonomy validation."),
        ]
    )
    monkeypatch.setattr(execution, "get_ai_provider", lambda *args, **kwargs: scribe_provider)

    delegated = asyncio.run(
        delegate_tool.run(
            db,
            user,
            coworker_name="Scribe",
            instruction="Read Q3 OKRs from Diary and summarize.",
            wait_for_completion=True,
        )
    )
    assert delegated.success is True
    assert delegated.data["status"] == "completed"
    assert delegated.data["verification"]["independently_verified"] is True
    assert "Q3 OKRs" in delegated.data["output"]

    # 6. IRIS Core delegating HITL-gated task surfaces waiting_approval cleanly without hanging
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-core-approval")
    ws_provider = _scripted_provider(
        [
            ChatResult(
                tool_calls=[
                    ToolCallRequest(
                        id="s1",
                        name="send_slack_message",
                        arguments={"channel": "general", "text": "Delegated Core update"},
                    )
                ]
            )
        ]
    )
    monkeypatch.setattr(execution, "get_ai_provider", lambda *args, **kwargs: ws_provider)

    waiting = asyncio.run(
        delegate_tool.run(
            db,
            user,
            coworker_name="Workspace",
            instruction="Send delegated Core update to #general.",
            wait_for_completion=True,
        )
    )
    assert waiting.success is True
    assert waiting.data["status"] == "waiting_approval"
    assert len(waiting.data["pending_approvals"]) == 1
    assert waiting.data["pending_approvals"][0]["capability"] == "send_slack_message"
