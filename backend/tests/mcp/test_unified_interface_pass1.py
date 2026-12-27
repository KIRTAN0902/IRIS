"""Offline tests for Unified Interface Pass 1:
- Authenticated `WS /api/events` (Security Pass 1 subprotocol + egress_redact)
- `live_session_registry` history seeding & mid-session typed chat injection (`turn_complete=False`)
- Live voice `tool_event` chips, mirrored `actions_taken`, and post-commit `iris_state_changed`
- `cancel_memory_plan(plan_id, db=db)` immediate SQLite cleanup + event emission
- Mutating REST middleware & `ToolRegistry.execute()` event emissions
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import text
from starlette.websockets import WebSocketDisconnect

from app.agent.registry import ToolRegistry
from app.agent.schemas import ToolResult
from app.agent.tools.base import Tool
from app.models.ai_conversation import AIConversation, AIMessage
from app.models.enums import AIRole
from app.models.knowledge_brain import KBNode
from app.services.event_bus import emit_state_changed, event_bus
from app.services.live_session_registry import live_session_registry
from tests.conftest import TEST_API_TOKEN


# ---------------------------------------------------------------------------
# 1. WS /api/events Authentication (Security Pass 1) & Egress Redaction
# ---------------------------------------------------------------------------


def test_ws_events_rejects_unauthenticated_and_query_token(unauthenticated_client):
    """WS /api/events must reject missing auth and `?token=` query params with 4401."""
    with pytest.raises(WebSocketDisconnect) as exc_unauth:
        with unauthenticated_client.websocket_connect("/api/events"):
            pass
    assert exc_unauth.value.code == 4401

    with pytest.raises(WebSocketDisconnect) as exc_qs:
        with unauthenticated_client.websocket_connect(f"/api/events?token={TEST_API_TOKEN}"):
            pass
    assert exc_qs.value.code == 4401

    # Even with a valid subprotocol, supplying `?token=` in query params is forbidden.
    with pytest.raises(WebSocketDisconnect) as exc_qs_both:
        with unauthenticated_client.websocket_connect(
            f"/api/events?token={TEST_API_TOKEN}",
            subprotocols=["iris-auth", TEST_API_TOKEN],
        ):
            pass
    assert exc_qs_both.value.code == 4401


def test_ws_events_accepts_subprotocol_delivers_and_redacts_secrets(client):
    """WS /api/events accepts `['iris-auth', token]`, delivers events, and scrubs secrets."""
    raw_secret = "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890"
    with client.websocket_connect(
        "/api/events",
        subprotocols=["iris-auth", TEST_API_TOKEN],
    ) as ws:
        ready = ws.receive_json()
        assert ready["type"] == "events_ready"
        assert "ts" in ready

        emit_state_changed(
            ["tasks", "brain"],
            source="voice_live",
            conversation_id=7,
            summary=f"Updated note with key {raw_secret}",
        )
        evt = ws.receive_json()
        assert evt["type"] == "iris_state_changed"
        assert evt["domains"] == ["tasks", "brain"]
        assert evt["conversation_id"] == 7
        assert evt["source"] == "voice_live"
        assert raw_secret not in evt["summary"]
        assert "REDACTED" in evt["summary"]


# ---------------------------------------------------------------------------
# 2. live_session_registry History Seeding & Mid-Session Text Injection
# ---------------------------------------------------------------------------


class _FakeLiveSession:
    def __init__(self, *, fail_send: bool = False) -> None:
        self.fail_send = fail_send
        self.client_content_calls: list[dict[str, Any]] = []
        self.tool_responses: list[Any] = []

    async def send_client_content(self, *, turns=None, turn_complete: bool = True) -> None:
        if self.fail_send:
            raise RuntimeError("simulated transport error")
        self.client_content_calls.append({"turns": turns, "turn_complete": turn_complete})

    async def send_realtime_input(self, **kwargs) -> None:
        return None

    async def send_tool_response(self, *, function_responses=None) -> None:
        self.tool_responses.append(function_responses)


@pytest.mark.asyncio
async def test_live_session_registry_seed_and_inject_text_turn():
    """seed_history_turns and inject_text_turn must scrub secrets and use turn_complete=False."""
    live_session_registry.clear()
    fake = _FakeLiveSession()
    lock = asyncio.Lock()

    gh_secret = "ghp_1234567890abcdefghijklmnopqrstuvwxyzABCD"
    seeded = await live_session_registry.seed_history_turns(
        fake,
        lock,
        [
            {"role": "USER", "content": f"Remember token {gh_secret}"},
            {"role": "ASSISTANT", "content": "Got it, noted safely."},
        ],
        max_chars=2000,
    )
    assert seeded is True
    assert len(fake.client_content_calls) == 1
    call = fake.client_content_calls[0]
    assert call["turn_complete"] is False
    assert [t.role for t in call["turns"]] == ["user", "model"]
    assert gh_secret not in call["turns"][0].parts[0].text
    assert "REDACTED" in call["turns"][0].parts[0].text

    live_session_registry.register(42, fake, lock)
    api_secret = "AIzaSyDummySecretKey1234567890123456789"
    injected = await live_session_registry.inject_text_turn(
        42,
        f"Check key {api_secret} in project",
        "Checked cleanly.",
    )
    assert injected is True
    assert len(fake.client_content_calls) == 2
    inj = fake.client_content_calls[1]
    assert inj["turn_complete"] is False
    assert inj["turns"][0].role == "user"
    assert inj["turns"][0].parts[0].text.startswith("[Typed in chat] ")
    assert api_secret not in inj["turns"][0].parts[0].text
    assert "REDACTED" in inj["turns"][0].parts[0].text
    assert inj["turns"][1].role == "model"

    # Transport error must be swallowed gracefully so Live audio never crashes.
    broken = _FakeLiveSession(fail_send=True)
    live_session_registry.register(99, broken, asyncio.Lock())
    ok = await live_session_registry.inject_text_turn(99, "hello", "world")
    assert ok is False
    live_session_registry.clear()


# ---------------------------------------------------------------------------
# 3. Voice Live End-to-End Mock: History Seed, Tool Chips, Mirror, Mid-Session Chat
# ---------------------------------------------------------------------------


def test_voice_live_seeds_history_emits_tool_events_mirrors_actions_and_injects_chat(
    client, db, user_id, monkeypatch
):
    """Opening WS /api/voice/live on an existing thread seeds history, streams tool_event chips,
    persists actions_taken in AIMessage.metadata_json, emits iris_state_changed, and accepts mid-session chat."""
    from app.ai import voice as voice_mod
    from app.api.routes import voice as voice_route
    from app.ai.voice_bridge import UnifiedVoiceBridge

    conv = AIConversation(user_id=user_id, title="Unified Thread")
    db.add(conv)
    db.commit()
    db.refresh(conv)
    db.add(AIMessage(conversation_id=conv.id, role=AIRole.USER.value, content="Prior text question"))
    db.add(AIMessage(conversation_id=conv.id, role=AIRole.ASSISTANT.value, content="Prior text answer"))
    db.commit()

    published: list[dict[str, Any]] = []
    orig_publish = event_bus.publish

    def _spy_publish(evt: dict[str, Any]) -> int:
        published.append(dict(evt))
        return orig_publish(evt)

    monkeypatch.setattr(event_bus, "publish", _spy_publish)

    tool_done_event = asyncio.Event()
    proceed_finish = asyncio.Event()

    class _MockStreamingSession(_FakeLiveSession):
        async def send_tool_response(self, *, function_responses=None) -> None:
            await super().send_tool_response(function_responses=function_responses)
            tool_done_event.set()

        async def receive(self):
            # 1. Trigger a tool call
            fc = SimpleNamespace(id="call_task_1", name="manage_daily_tasks", args={"action": "list"})
            yield SimpleNamespace(
                session_resumption_update=None,
                usage_metadata=None,
                go_away=None,
                tool_call=SimpleNamespace(function_calls=[fc]),
                server_content=None,
            )
            await asyncio.wait_for(tool_done_event.wait(), timeout=3.0)
            # 2. Wait briefly for client ping (after mid-session text chat injection) before finishing turn
            await asyncio.wait_for(proceed_finish.wait(), timeout=3.0)
            yield SimpleNamespace(
                session_resumption_update=None,
                usage_metadata=None,
                go_away=None,
                tool_call=None,
                server_content=SimpleNamespace(
                    model_turn=None,
                    interaction_status=None,
                    input_transcription=SimpleNamespace(text="List my tasks"),
                    output_transcription=SimpleNamespace(text="You have no open tasks."),
                    turn_complete=True,
                    interrupted=False,
                ),
            )
            await asyncio.sleep(0.05)

    fake_session = _MockStreamingSession()

    class _FakeLiveConnector:
        @asynccontextmanager
        async def connect(self, *, model, config):
            yield fake_session

    fake_client = SimpleNamespace(
        _api_client=SimpleNamespace(vertexai=False),
        aio=SimpleNamespace(live=_FakeLiveConnector()),
    )

    monkeypatch.setattr(voice_mod, "is_live_enabled", lambda: True)
    monkeypatch.setattr(voice_mod, "get_genai_client", lambda: fake_client)
    monkeypatch.setattr(
        voice_route,
        "_load_live_voice_context",
        lambda force_refresh=False: (
            db.get(type(conv).user.property.mapper.class_, user_id),
            "Kirtan",
            "",
            "",
        ),
    )

    async def _fake_dispatch(self, name: str, args: dict[str, Any]) -> str:
        return "You have no open tasks."

    monkeypatch.setattr(UnifiedVoiceBridge, "dispatch_tool_call", _fake_dispatch)

    with client.websocket_connect(
        f"/api/voice/live?conversation_id={conv.id}",
        subprotocols=["iris-auth", TEST_API_TOKEN],
    ) as ws:
        ready = ws.receive_json()
        assert ready["type"] == "ready"
        assert ready["conversation_id"] == conv.id

        # Seeded prior text history immediately on connect with turn_complete=False
        assert len(fake_session.client_content_calls) >= 1
        seed_call = fake_session.client_content_calls[0]
        assert seed_call["turn_complete"] is False
        assert any("Prior text question" in t.parts[0].text for t in seed_call["turns"])

        # Receive live tool start & done frames
        received_events: list[dict[str, Any]] = []
        for _ in range(10):
            frame = ws.receive_json()
            received_events.append(frame)
            if frame.get("type") == "tool_event" and frame.get("status") == "done":
                break

        tool_starts = [f for f in received_events if f.get("type") == "tool_event" and f.get("status") == "start"]
        tool_dones = [f for f in received_events if f.get("type") == "tool_event" and f.get("status") == "done"]
        assert len(tool_starts) == 1 and tool_starts[0]["tool"] == "manage_daily_tasks"
        assert len(tool_dones) == 1 and tool_dones[0]["ok"] is True

        # Send a mid-session typed chat message on the same conversation_id
        chat_res = client.post(
            f"/api/chat/conversations/{conv.id}/messages",
            json={"content": "what time is it"},
        )
        assert chat_res.status_code == 200
        assert any(
            c["turn_complete"] is False
            and any("[Typed in chat] what time is it" in t.parts[0].text for t in (c["turns"] or []))
            for c in fake_session.client_content_calls[1:]
        )

        # Let Live turn finish and mirror to DB
        proceed_finish.set()
        for _ in range(10):
            frame = ws.receive_json()
            if frame.get("type") == "turn_complete":
                break

    # Verify mirrored assistant message persists actions_taken & emitted iris_state_changed(chat)
    db.expire_all()
    msgs = (
        db.query(AIMessage)
        .filter(AIMessage.conversation_id == conv.id)
        .order_by(AIMessage.id.asc())
        .all()
    )
    voice_asst_msgs = [
        m for m in msgs if m.role == AIRole.ASSISTANT.value and (m.metadata_json or {}).get("source") == "iris_voice_live"
    ]
    assert len(voice_asst_msgs) == 1
    actions_taken = (voice_asst_msgs[0].metadata_json or {}).get("actions_taken") or []
    assert any(a.get("tool_name") == "manage_daily_tasks" and a.get("success") is True for a in actions_taken)

    assert any(
        e.get("type") == "iris_state_changed"
        and "chat" in (e.get("domains") or [])
        and e.get("conversation_id") == conv.id
        and e.get("source") == "voice_live"
        for e in published
    )
    assert live_session_registry.get(conv.id) is None


# ---------------------------------------------------------------------------
# 4. cancel_memory_plan(plan_id, db=db) Leak Fix & Event Emission
# ---------------------------------------------------------------------------


def test_cancel_memory_plan_deletes_sqlite_row_and_emits_event(client, db, monkeypatch):
    """Cancelling a `/memory` archive plan must delete its `kb_memory_plans` row immediately and emit brain/memory event."""
    node = KBNode(
        id="node_outreach_test_1",
        canonical_key="project:legacy_outreach",
        node_type="project",
        title="Legacy Outreach Program",
        summary="Old outreach campaign to test removal planning.",
        status="active",
        sensitivity="normal",
        importance=0.6,
    )
    db.add(node)
    db.commit()

    published: list[dict[str, Any]] = []
    orig_publish = event_bus.publish

    def _spy_publish(evt: dict[str, Any]) -> int:
        published.append(dict(evt))
        return orig_publish(evt)

    monkeypatch.setattr(event_bus, "publish", _spy_publish)

    plan_resp = client.post(
        "/api/memory/command",
        json={"instruction": "/memory remove legacy outreach program"},
    )
    assert plan_resp.status_code == 200
    body = plan_resp.json()
    assert body["state"] == "confirmation_required"
    plan_id = body["plan_id"]
    assert plan_id

    count_before = db.execute(
        text("SELECT COUNT(*) FROM kb_memory_plans WHERE token_id = :pid"),
        {"pid": plan_id},
    ).scalar()
    assert count_before == 1

    cancel_resp = client.post(f"/api/memory/command/{plan_id}/cancel", json={})
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["state"] == "cancelled"

    count_after = db.execute(
        text("SELECT COUNT(*) FROM kb_memory_plans WHERE token_id = :pid"),
        {"pid": plan_id},
    ).scalar()
    assert count_after == 0

    assert any(
        e.get("type") == "iris_state_changed"
        and "brain" in (e.get("domains") or [])
        and "memory" in (e.get("domains") or [])
        and e.get("source") == "memory_cmd"
        for e in published
    )


# ---------------------------------------------------------------------------
# 5. Mutating REST Middleware & ToolRegistry.execute() Emitters
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mutating_rest_and_tool_registry_emit_state_changed(client, db, user_id, monkeypatch):
    """Mutating REST routes and ToolRegistry.execute() must emit mapped `iris_state_changed` events."""
    published: list[dict[str, Any]] = []
    orig_publish = event_bus.publish

    def _spy_publish(evt: dict[str, Any]) -> int:
        published.append(dict(evt))
        return orig_publish(evt)

    monkeypatch.setattr(event_bus, "publish", _spy_publish)

    # Read-only endpoints must NOT emit state changes.
    r_health = client.get("/api/health")
    assert r_health.status_code == 200
    r_list = client.get("/api/tasks")
    assert r_list.status_code == 200
    assert not published

    # Mutating REST POST /api/tasks must emit tasks invalidation.
    r_create = client.post(
        "/api/tasks",
        json={"title": "Verify Pass 1 events", "area": "PERSONAL", "priority": "MEDIUM"},
    )
    assert r_create.status_code in (200, 201)
    assert any(
        e.get("type") == "iris_state_changed"
        and "tasks" in (e.get("domains") or [])
        and e.get("source") == "rest"
        for e in published
    )

    published.clear()

    # Mutating ToolRegistry.execute() must emit mapped domain with source="text_chat".
    class _DummyMutatingTool(Tool):
        name = "create_task"
        description = "Dummy mutating task tool"
        mutates_state = True

        async def run(self, db_sess, user, **kwargs) -> ToolResult:
            return ToolResult(tool_name=self.name, success=True, summary="Created task via tool")

    reg = ToolRegistry()
    reg.register(_DummyMutatingTool())
    from app.models.user import User

    user = db.query(User).filter(User.id == user_id).first()
    res = await reg.execute("create_task", db, user, {})
    assert res.success is True
    assert any(
        e.get("type") == "iris_state_changed"
        and "tasks" in (e.get("domains") or [])
        and e.get("source") == "text_chat"
        for e in published
    )
