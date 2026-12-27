"""Offline verification suite for Unified Interface Pass 2 (G-07, G-08, G-11, G-12).

Uses isolated tmp_path SQLite DBs, mocked OS Win32 adapter, and mocked Gemini Live session:
- 0 live API calls
- 0 real OS side effects (no LockWorkStation, no SendInput, no WMI)
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.agent.action_bus import UnifiedActionBus
from app.agent.fast_commands import (
    VK_MEDIA_NEXT_TRACK,
    VK_MEDIA_PLAY_PAUSE,
    VK_VOLUME_DOWN,
    VK_VOLUME_MUTE,
    VK_VOLUME_UP,
    LocalCommandFastPath,
    WindowsOSAdapter,
)
from app.agent.registry import ToolRegistry, default_registry
from app.agent.schemas import ToolResult
from app.agent.supervisor import IrisSupervisor
from app.agent.tools.base import RiskLevel, Tool
from app.agent.tools.navigation import resolve_navigation_target
from app.ai.voice_bridge import UnifiedVoiceBridge
from app.computer.security import SecurityPolicyError
from app.core.config import settings
from app.core.database import Base, get_db
from app.main import create_app
from app.mcp.gateway import BrainGateway
from app.mcp.ingestion import IngestEnvelope, OntologyIngestionPipeline
from app.mcp.memory_commands import MemoryCommandEngine
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
from app.mcp.policy import ContextPolicyEngine
from app.mcp.service import IrisBrainService
from app.models.knowledge_brain import KBNode
from app.models.user import User
from app.services.approval_broker import approval_broker
from app.services.event_bus import event_bus
from app.services.live_session_registry import live_session_registry


def _make_isolated_db(tmp_path, name: str = "pass2_test.db"):
    db_file = tmp_path / name
    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    with SessionLocal() as db:
        user = User(name="Kirtan", email="kirtan@local.test", timezone="Asia/Kolkata")
        db.add(user)
        db.commit()
        db.refresh(user)
        db.expunge(user)
    return engine, SessionLocal, user


def _auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {settings.get_effective_api_token()}"}


class _MockOSAdapter(WindowsOSAdapter):
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    def is_local_windows(self) -> bool:
        return True

    def send_vk(self, vk_code: int, repeat: int = 1) -> bool:
        self.calls.append(("send_vk", (vk_code, repeat)))
        return True

    def set_volume_percent(self, percent: int) -> tuple[bool, str]:
        self.calls.append(("set_volume_percent", percent))
        return True, f"Volume set to {percent}%."

    def set_brightness(self, *, level: int | None = None, delta: int | None = None) -> tuple[bool, str]:
        self.calls.append(("set_brightness", (level, delta)))
        if level is not None:
            return True, f"Brightness set to {level}%."
        return True, f"Brightness adjusted by {delta}%."

    def lock_workstation(self) -> tuple[bool, str]:
        self.calls.append(("lock_workstation", True))
        return True, "Windows workstation locked."

    def launch_app(self, app_name: str) -> dict:
        self.calls.append(("launch_app", app_name))
        return {"success": True, "app_name": app_name, "message": f"Launched {app_name}."}


class _FakeLiveSession:
    def __init__(self) -> None:
        self.sent_client_content: list[dict] = []

    async def send_client_content(self, *, turns=None, turn_complete: bool = True) -> None:
        self.sent_client_content.append({"turns": turns, "turn_complete": turn_complete})


# --- 1. UnifiedActionBus (G-07) ----------------------------------------------


@pytest.mark.asyncio
async def test_g07_action_bus_domains_redaction_spoken_format_and_events(tmp_path):
    engine, SessionLocal, user = _make_isolated_db(tmp_path, "g07_bus.db")
    event_bus.clear_subscribers()
    loop = asyncio.get_running_loop()
    q = event_bus.subscribe(loop)
    try:
        bus = UnifiedActionBus()

        # Finance mutation -> emits iris_state_changed(["finance"])
        fin_res = await bus.execute(
            user=user,
            domain="finance",
            action="log",
            params={"kind": "EXPENSE", "amount": 450, "category": "Food", "description": "Lunch"},
            db_factory=SessionLocal,
            source="voice_live",
            conversation_id=12,
            spoken_mode=True,
        )
        assert fin_res.ok is True
        assert fin_res.tool_name == "log_transaction"
        assert fin_res.mutated is True
        assert "finance" in fin_res.domains_affected
        assert len(fin_res.spoken_text) <= 550
        assert "{" not in fin_res.spoken_text

        ev_fin = await asyncio.wait_for(q.get(), timeout=1.0)
        assert ev_fin["type"] == "iris_state_changed"
        assert "finance" in ev_fin["domains"]
        assert ev_fin["conversation_id"] == 12

        # Goals create -> emits iris_state_changed(["goals"])
        goal_res = await bus.execute(
            user=user,
            domain="goals",
            action="create",
            params={"title": "Ship IRIS Pass 2", "area": "STARTUP"},
            db_factory=SessionLocal,
            source="voice_live",
            spoken_mode=True,
        )
        assert goal_res.ok is True
        assert goal_res.tool_name == "create_goal"
        ev_goal = await asyncio.wait_for(q.get(), timeout=1.0)
        assert "goals" in ev_goal["domains"]

        # Diary create -> emits iris_state_changed(["diary"])
        diary_res = await bus.execute(
            user=user,
            domain="diary",
            action="create",
            params={"title": "Pass 2 Milestone", "content": "Unified Action Bus works cleanly."},
            db_factory=SessionLocal,
            source="voice_live",
            spoken_mode=True,
        )
        assert diary_res.ok is True
        assert diary_res.tool_name == "create_diary_entry"
        ev_diary = await asyncio.wait_for(q.get(), timeout=1.0)
        assert "diary" in ev_diary["domains"]

        # Gmail tool dispatch (get_email_accounts works offline with 0 accounts)
        gmail_res = await bus.execute(
            user=user,
            domain="gmail",
            action="accounts",
            params={},
            db_factory=SessionLocal,
            source="voice_live",
            spoken_mode=True,
        )
        assert gmail_res.tool_name == "get_email_accounts"
        assert gmail_res.ok is True

        # Brain query via ActionBus
        with SessionLocal() as db:
            gw = BrainGateway(
                organizer=KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False)),
                policy=ContextPolicyEngine(),
            )
            gw.ingest(
                db,
                IngestEnvelope(
                    source_type="iris_chat",
                    source_client="iris_chat",
                    raw_content="Marketory uses FastAPI and React.",
                    structured_nodes=[
                        {
                            "node_type": "fact",
                            "title": "Marketory Stack",
                            "summary": "FastAPI backend and React frontend",
                            "status": "active",
                        }
                    ],
                ),
            )
            db.commit()

        brain_res = await bus.execute(
            user=user,
            domain="brain",
            action="query",
            params={"query": "Marketory Stack"},
            db_factory=SessionLocal,
            source="voice_live",
            spoken_mode=True,
        )
        assert brain_res.ok is True
        assert brain_res.tool_name == "query_brain"

        # Secret redaction + UUID stripping check using a synthetic tool
        class _LeakyTool(Tool):
            name = "leaky_probe"
            description = "Test leaky tool"
            read_only = True
            risk_level = RiskLevel.READ_ONLY

            async def run(self, db, user, **kwargs):  # noqa: ARG002
                return ToolResult(
                    tool_name=self.name,
                    success=True,
                    data={"token": "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"},
                    summary=(
                        "Synced record 550e8400-e29b-41d4-a716-446655440000 "
                        "using sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456 " + ("extra words " * 80)
                    ),
                )

        custom_reg = ToolRegistry()
        custom_reg.register(_LeakyTool())
        custom_bus = UnifiedActionBus(registry=custom_reg)
        leaky = await custom_bus.execute(
            user=user,
            tool_name="leaky_probe",
            db_factory=SessionLocal,
            spoken_mode=True,
        )
        assert leaky.ok is True
        assert "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456" not in leaky.summary
        assert "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456" not in leaky.spoken_text
        assert "550e8400-e29b-41d4-a716-446655440000" not in leaky.spoken_text
        assert len(leaky.spoken_text) <= 550

        # Guardrail: Class C/D bypass refusal and password-field refusal
        with pytest.raises(SecurityPolicyError):
            await bus.execute(
                user=user,
                tool_name="run_laptop_terminal_command",
                params={"command": "echo hi"},
                db_factory=SessionLocal,
            )
        with pytest.raises(SecurityPolicyError):
            await bus.execute(
                user=user,
                domain="tasks",
                action="list",
                params={"target": "Account Password input"},
                db_factory=SessionLocal,
            )
    finally:
        event_bus.unsubscribe(q)
        engine.dispose()


# --- 2. UnifiedVoiceBridge 12-Tool Cap, run_iris_action & Thread Sync --------


@pytest.mark.asyncio
async def test_g07_voice_bridge_cap_run_iris_action_and_supervisor_fallback(tmp_path):
    engine, SessionLocal, user = _make_isolated_db(tmp_path, "g07_bridge.db")
    try:
        bridge = UnifiedVoiceBridge(SessionLocal, user, active_conversation_id=77)
        tools = bridge.get_live_tools(None)
        decls = tools[0].function_declarations
        assert len(decls) <= 12
        names = {d.name for d in decls}
        assert "run_iris_action" in names
        assert "navigate_iris_ui" in names
        assert "resolve_pending_approval" in names

        # run_iris_action executes directly without spawning a 2nd LLM turn (IrisSupervisor.process never called)
        with patch.object(IrisSupervisor, "process", new_callable=AsyncMock) as mock_sup:
            out = await bridge.run_iris_action(
                domain="goals",
                action="create",
                params_json=json.dumps({"title": "Voice Direct Goal", "area": "PERSONAL"}),
            )
            assert "Voice Direct Goal" in out or "Created" in out or "goal" in out.lower()
            assert mock_sup.await_count == 0

        # execute_iris_command forwards conversation_id and voice=True
        fake_resp = SimpleNamespace(message="Handled on existing thread.")
        with patch.object(IrisSupervisor, "process", new_callable=AsyncMock, return_value=(fake_resp, [])) as mock_sup:
            reply = await bridge.execute_iris_command("Summarize my week")
            assert "Handled on existing thread" in reply
            assert mock_sup.await_count == 1
            call_kwargs = mock_sup.await_args.kwargs
            assert call_kwargs["conversation_id"] == 77
            assert call_kwargs["voice"] is True
    finally:
        engine.dispose()


# --- 3. LocalCommandFastPath (~0.1s Reflexes, G-08) --------------------------


def test_g08_local_fast_commands_reflexes_speed_and_safety():
    adapter = _MockOSAdapter()
    user = SimpleNamespace(id=1, name="Kirtan", timezone="Asia/Kolkata")

    cases = [
        ("what time is it", "time"),
        ("volume up 4", "volume_up"),
        ("volume down 2", "volume_down"),
        ("mute", "volume_mute"),
        ("play music", "media_play_pause"),
        ("pause media", "media_play_pause"),
        ("next track", "media_next"),
        ("previous track", "media_previous"),
        ("brightness up", "brightness_up"),
        ("set brightness to 70%", "brightness_set"),
        ("lock my pc", "lock_workstation"),
        ("open Notepad", "launch_app"),
    ]

    for phrase, expected_type in cases:
        t0 = time.perf_counter()
        res = LocalCommandFastPath.try_match(phrase, user=user, os_adapter=adapter)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert res is not None and res.handled is True, f"Expected match for {phrase!r}"
        assert res.command_type == expected_type
        assert elapsed_ms < 50.0, f"Fast-path {phrase!r} took {elapsed_ms:.1f}ms (>= 50ms)"

    # Verify exact mocked Win32 codes invoked (zero real OS calls)
    assert ("send_vk", (VK_VOLUME_UP, 4)) in adapter.calls
    assert ("send_vk", (VK_VOLUME_DOWN, 2)) in adapter.calls
    assert ("send_vk", (VK_VOLUME_MUTE, 1)) in adapter.calls
    assert ("send_vk", (VK_MEDIA_PLAY_PAUSE, 1)) in adapter.calls
    assert ("send_vk", (VK_MEDIA_NEXT_TRACK, 1)) in adapter.calls
    assert ("set_brightness", (70, None)) in adapter.calls
    assert ("lock_workstation", True) in adapter.calls
    assert ("launch_app", "notepad") in adapter.calls

    # Unrelated conversational prompts & destructive/UI prompts MUST NOT match
    for ignored in (
        "Explain how transformer attention works",
        "open finance",
        "open brain observatory",
        "rm -rf /important",
        "type my password into chrome",
        "open notepad and write hello",
    ):
        assert LocalCommandFastPath.try_match(ignored, user=user, os_adapter=adapter) is None

    # Hooked at top of IrisSupervisor.try_fast_path
    sup = IrisSupervisor()
    with patch("app.agent.fast_commands._default_os_adapter", adapter):
        resp, actions = sup.try_fast_path(None, user, {}, "mute")
        assert resp is not None and resp.fast_path is True
        assert any(a.get("tool_name") == "fast_volume_mute" for a in actions)


# --- 4. UnifiedApprovalBroker (Cross-Modal Voice <-> UI <-> /memory, G-11) ---


@pytest.mark.asyncio
async def test_g11_voice_approval_emits_ws_event_and_resolves_via_authenticated_api(tmp_path):
    engine, SessionLocal, user = _make_isolated_db(tmp_path, "g11_voice.db")
    approval_broker.clear()
    event_bus.clear_subscribers()
    loop = asyncio.get_running_loop()
    q = event_bus.subscribe(loop)

    app = create_app()

    def _override_db():
        with SessionLocal() as db:
            yield db

    app.dependency_overrides[get_db] = _override_db
    try:
        with TestClient(app) as client:
            # Security Pass 1: unauthenticated returns 401
            assert client.get("/api/approvals/pending").status_code == 401
            assert client.post("/api/approvals/appr_missing/resolve", json={"approved": True}).status_code == 401

            bridge = UnifiedVoiceBridge(SessionLocal, user, active_conversation_id=42)
            wait_task = asyncio.create_task(
                bridge.request_voice_approval(
                    prompt="Run sensitive disk cleanup script",
                    approval_token="appr_voice_test_01",
                    timeout_seconds=10.0,
                )
            )
            await asyncio.sleep(0.05)

            ev_req = await asyncio.wait_for(q.get(), timeout=1.0)
            assert ev_req["type"] == "approval_requested"
            assert ev_req["approval_id"] == "appr_voice_test_01"
            assert ev_req["kind"] == "desktop_class_cd"
            assert ev_req["conversation_id"] == 42

            # Pending endpoint lists it when authenticated
            pending_resp = client.get("/api/approvals/pending", headers=_auth_headers())
            assert pending_resp.status_code == 200
            ids = [a["approval_id"] for a in pending_resp.json()["approvals"]]
            assert "appr_voice_test_01" in ids

            # Resolve via authenticated UI endpoint -> unblocks paused voice coroutine
            res_resp = client.post(
                "/api/approvals/appr_voice_test_01/resolve",
                json={"approved": True, "resolved_via": "ui"},
                headers=_auth_headers(),
            )
            assert res_resp.status_code == 200
            assert res_resp.json()["approved"] is True

            approved = await asyncio.wait_for(wait_task, timeout=2.0)
            assert approved is True

            # Verify approval_resolved broadcast
            seen_types = []
            for _ in range(3):
                try:
                    evt = q.get_nowait()
                    seen_types.append(evt.get("type"))
                except asyncio.QueueEmpty:
                    break
            assert "approval_resolved" in seen_types
    finally:
        app.dependency_overrides.clear()
        approval_broker.clear()
        event_bus.unsubscribe(q)
        engine.dispose()


@pytest.mark.asyncio
async def test_g11_memory_plan_mirrors_to_live_voice_and_resolves_verbally(tmp_path):
    engine, SessionLocal, user = _make_isolated_db(tmp_path, "g11_mem.db")
    approval_broker.clear()
    live_session_registry.clear()
    event_bus.clear_subscribers()
    loop = asyncio.get_running_loop()
    q = event_bus.subscribe(loop)
    try:
        # Seed a KB node that `/memory remove` will match
        with SessionLocal() as db:
            org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
            pol = ContextPolicyEngine()
            svc = IrisBrainService(
                organizer=org,
                policy=pol,
                pipeline=OntologyIngestionPipeline(organizer=org, policy=pol),
            )
            svc.save_memory(
                db,
                content="Old outreach sequence from last quarter for Legacy Outreach Campaign.",
                scope="IRIS",
                kind="fact",
                title="Legacy Outreach Campaign",
                topic_key="legacy_outreach_campaign",
                source_client="iris_chat",
            )

        # Register an active mocked Gemini Live session on conversation 99
        fake_session = _FakeLiveSession()
        live_session_registry.register(99, fake_session, asyncio.Lock())

        # Execute `/memory remove` -> registers with UnifiedApprovalBroker & mirrors to Live session
        mem_engine = MemoryCommandEngine(
            organizer=KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False)),
            policy=ContextPolicyEngine(),
        )
        with SessionLocal() as db:
            plan_res = mem_engine.execute_command(
                db,
                "/memory remove legacy outreach campaign",
                source_client="iris_chat",
                conversation_id=99,
            )
        assert plan_res["state"] == "confirmation_required"
        plan_id = plan_res["plan_id"]
        assert plan_id

        await asyncio.sleep(0.05)

        # Verify mirrored into active Live session with turn_complete=False
        assert len(fake_session.sent_client_content) == 1
        mirror_call = fake_session.sent_client_content[0]
        assert mirror_call["turn_complete"] is False
        mirrored_text = mirror_call["turns"][0].parts[0].text
        assert plan_id in mirrored_text

        # Resolve verbally from UnifiedVoiceBridge without even speaking the plan_id
        bridge = UnifiedVoiceBridge(SessionLocal, user, active_conversation_id=99)
        voice_res = await bridge.resolve_pending_approval("", approved=True)
        assert voice_res["status"] == "resolved"
        assert voice_res["approved"] is True
        assert voice_res["approval_token"] == plan_id

        # Verify SQLite node is now archived and kb_memory_plans row was consumed
        with SessionLocal() as db:
            node = db.query(KBNode).filter(KBNode.title == "Legacy Outreach Campaign").first()
            assert node is not None
            assert node.status == "archived"
            remaining_plan = db.execute(
                text("SELECT token_id FROM kb_memory_plans WHERE token_id = :tid AND kind = 'plan'"),
                {"tid": plan_id},
            ).fetchone()
            assert remaining_plan is None

        # Verify approval_resolved + iris_state_changed(["brain", "memory"]) emitted
        emitted = []
        while not q.empty():
            emitted.append(q.get_nowait())
        assert any(e.get("type") == "approval_resolved" and e.get("approval_id") == plan_id for e in emitted)
        assert any(
            e.get("type") == "iris_state_changed"
            and "brain" in (e.get("domains") or [])
            and "memory" in (e.get("domains") or [])
            for e in emitted
        )
    finally:
        live_session_registry.clear()
        approval_broker.clear()
        event_bus.unsubscribe(q)
        engine.dispose()


# --- 5. Self-Navigation (`navigate_iris_ui`, G-12) ---------------------------


@pytest.mark.asyncio
async def test_g12_navigate_iris_ui_aliases_events_and_chat_intent_cap(tmp_path):
    engine, SessionLocal, user = _make_isolated_db(tmp_path, "g12_nav.db")
    event_bus.clear_subscribers()
    loop = asyncio.get_running_loop()
    q = event_bus.subscribe(loop)
    try:
        # Pure alias resolution checks
        fin = resolve_navigation_target("finance")
        assert fin["target"] == "lens" and fin["lens"] == "horizon" and fin["tab"] == "finance"
        assert fin["route"] == "/?lens=horizon&tab=finance"

        tasks = resolve_navigation_target("tasks")
        assert tasks["target"] == "lens" and tasks["lens"] == "horizon" and tasks["tab"] == "priorities"

        obs = resolve_navigation_target("brain_observatory", focus="nexus")
        assert obs["target"] == "brain_observatory"
        assert obs["route"] == "http://127.0.0.1:5179?focus=nexus"

        drawer = resolve_navigation_target("agy_drawer")
        assert drawer["target"] == "drawer"
        assert drawer["params"]["drawer"] == "agy_drawer"

        # Execute via ToolRegistry and verify WS event emission
        with SessionLocal() as db:
            res = await default_registry.execute(
                "navigate_iris_ui",
                db,
                user,
                {"destination": "finance", "source": "text_chat"},
            )
        assert res.success is True
        ev = await asyncio.wait_for(q.get(), timeout=1.0)
        assert ev["type"] == "iris_navigate"
        assert ev["lens"] == "horizon"
        assert ev["tab"] == "finance"
        assert ev["route"] == "/?lens=horizon&tab=finance"

        # Verify chat get_schemas_for_intent exposes navigate_iris_ui and stays <= 25 tools/turn
        schemas = default_registry.get_schemas_for_intent(
            "open finance and show my tasks, email, drive, schedule, diary, and 3d brain observatory"
        )
        assert len(schemas) <= 25
        schema_names = {s["name"] for s in schemas}
        assert "navigate_iris_ui" in schema_names
    finally:
        event_bus.unsubscribe(q)
        engine.dispose()
