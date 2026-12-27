"""Offline verification suite for Voice Upgrade Session 1 (V-01 through V-10 + V-12).

Uses isolated tmp_path SQLite DBs + mocked Gemini Live sessions & vision analyzer (0 live API calls).
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.agent.agent import IrisAgent
from app.ai.voice_bridge import UnifiedVoiceBridge, format_voice_tool_result
from app.api.routes import voice as voice_routes
from app.core.config import Settings, settings
from app.core.database import Base
from app.main import create_app
from app.models.ai_conversation import AIConversation, AIMessage
from app.models.knowledge_brain import KBNode
from app.models.task import Task
from app.models.user import User


def _make_isolated_db(tmp_path):
    db_file = tmp_path / "voice_upgrade_test.db"
    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    with SessionLocal() as db:
        user = User(name="Kirtan", email="kirtan@local.test")
        db.add(user)
        db.commit()
        db.refresh(user)
        db.expunge(user)
    return engine, SessionLocal, user


# --- V-03, V-04, V-09: LiveConnectConfig & Config Defaults -------------------


def test_v03_v04_v09_live_connect_config_defaults_and_barge_in():
    from google.genai import types

    fresh = Settings(_env_file=None)
    assert fresh.ai_live_thinking_level == "low"
    assert fresh.ai_live_smart_vision is False

    cfg = voice_routes._build_live_connect_config(
        language="en-IN",
        voice_name="Aoede",
        system_instruction="Be concise.",
        tools_list=[],
        model_name="gemini-4-live",
        resumption_handle="handle_abc123",
    )
    assert cfg.thinking_config is not None
    assert cfg.thinking_config.thinking_level == types.ThinkingLevel.LOW
    assert cfg.thinking_config.include_thoughts is False

    assert cfg.context_window_compression is not None
    assert cfg.context_window_compression.trigger_tokens == 18_000
    assert cfg.context_window_compression.sliding_window.target_tokens == 9_000

    assert cfg.realtime_input_config is not None
    assert cfg.realtime_input_config.activity_handling == types.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS
    aad = cfg.realtime_input_config.automatic_activity_detection
    assert aad.start_of_speech_sensitivity == types.StartSensitivity.START_SENSITIVITY_HIGH
    assert aad.end_of_speech_sensitivity == types.EndSensitivity.END_SENSITIVITY_HIGH
    assert aad.silence_duration_ms == 350

    assert cfg.session_resumption is not None
    assert cfg.session_resumption.handle == "handle_abc123"


# --- V-01 & V-12: Quota Classification, No Swallowed Exceptions, No Failover -


def test_v01_upstream_quota_error_not_swallowed_and_emits_voice_status(tmp_path):
    engine, SessionLocal, user = _make_isolated_db(tmp_path)
    try:
        class _CrashingSession:
            async def send_realtime_input(self, **kwargs):
                pass

            async def send_client_content(self, **kwargs):
                pass

            async def receive(self):
                await asyncio.sleep(0.01)
                raise RuntimeError("429 RESOURCE_EXHAUSTED: Free tier quota exceeded for quota metric")
                if False:  # pragma: no cover
                    yield None

        @asynccontextmanager
        async def _connect(**_kwargs):
            yield _CrashingSession()

        fake_client = SimpleNamespace(
            _api_client=SimpleNamespace(vertexai=False),
            aio=SimpleNamespace(live=SimpleNamespace(connect=_connect)),
        )
        app = create_app()
        with (
            patch("app.api.routes.voice.voice.is_live_enabled", return_value=True),
            patch("app.api.routes.voice.voice.get_genai_client", return_value=fake_client),
            patch("app.api.routes.voice._load_live_voice_context", return_value=(user, "Kirtan", "", "")),
            patch("app.core.database.SessionLocal", SessionLocal),
            TestClient(app) as client,
        ):
            from app.core.config import settings as _s
            with client.websocket_connect("/api/voice/live", subprotocols=["iris-auth", _s.get_effective_api_token()]) as ws:
                ready = ws.receive_json()
                assert ready["type"] == "ready"
                msgs = []
                for _ in range(3):
                    try:
                        msgs.append(ws.receive_json())
                    except Exception:
                        break
                status_msgs = [m for m in msgs if m.get("type") == "voice_status"]
                assert status_msgs, f"Expected voice_status event, got {msgs}"
                assert status_msgs[0]["status"] == "quota_exhausted"
                assert "text chat" in status_msgs[0]["message"].lower()
    finally:
        engine.dispose()


def test_v12_handshake_429_skips_gemini_38_failover(tmp_path):
    engine, SessionLocal, user = _make_isolated_db(tmp_path)
    attempted: list[str] = []
    try:
        @asynccontextmanager
        async def _connect(*, model, config):
            attempted.append(model)
            raise RuntimeError("HTTP 429 rate limit exceeded, retry in 20s")
            yield None  # pragma: no cover

        fake_client = SimpleNamespace(
            _api_client=SimpleNamespace(vertexai=False),
            aio=SimpleNamespace(live=SimpleNamespace(connect=_connect)),
        )
        app = create_app()
        with (
            patch("app.api.routes.voice.voice.is_live_enabled", return_value=True),
            patch("app.api.routes.voice.voice.get_genai_client", return_value=fake_client),
            patch("app.api.routes.voice._load_live_voice_context", return_value=(user, "Kirtan", "", "")),
            patch("app.core.database.SessionLocal", SessionLocal),
            TestClient(app) as client,
        ):
            from app.core.config import settings as _s
            with client.websocket_connect("/api/voice/live", subprotocols=["iris-auth", _s.get_effective_api_token()]) as ws:
                ev = ws.receive_json()
                assert ev["type"] == "voice_status"
                assert ev["status"] == "rate_limited"
                assert ev["retry_after_s"] == 20
        assert attempted == ["gemini-4-live"]
    finally:
        engine.dispose()


# --- V-02: IrisAgent Suppresses "flexible window" Fallback on Voice Turns ----


@pytest.mark.asyncio
async def test_v02_voice_chat_fallback_never_speaks_flexible_window(tmp_path):
    engine, SessionLocal, user = _make_isolated_db(tmp_path)
    try:
        agent = IrisAgent()

        class _FailingProvider:
            enabled = True
            name = "gemini"
            model = "gemini-4-hydrogen"
            capabilities = SimpleNamespace(context_window=32000, history_messages=6)

        with SessionLocal() as db:
            with (
                patch("app.agent.agent.get_ai_provider", return_value=_FailingProvider()),
                patch.object(agent.harness, "run", side_effect=RuntimeError("429 RESOURCE_EXHAUSTED")),
            ):
                resp, _conv = await agent.run_turn(
                    db=db,
                    user=user,
                    user_message="What is my plan for Marketory?",
                    voice=True,
                    skip_memory=True,
                )
        assert "flexible window" not in resp.content.lower()
        assert "text chat" in resp.content.lower() or "unavailable" in resp.content.lower()
    finally:
        engine.dispose()


# --- V-06 & V-07: Lean 11-Tool Surface, Spoken-Ready Plain Text, Vision ------


@pytest.mark.asyncio
async def test_v06_v07_lean_tools_brain_overview_and_out_of_band_vision(tmp_path):
    engine, SessionLocal, user = _make_isolated_db(tmp_path)
    try:
        with SessionLocal() as db:
            db.add(Task(user_id=user.id, title="Ship voice upgrade", area="STARTUP", priority="HIGH", status="TODO"))
            db.commit()

        bridge = UnifiedVoiceBridge(SessionLocal, user)
        tools = bridge.get_live_tools(None)
        decls = tools[0].function_declarations
        assert len(decls) <= 12
        names = {d.name for d in decls}
        for required in ("get_today_overview", "query_brain", "curate_knowledge", "capture_and_explain_screen"):
            assert required in names
        for d in decls:
            if d.name != "resolve_pending_approval":
                assert d.behavior.value == "NON_BLOCKING"

        # Test format_voice_tool_result strips UUIDs and markdown
        cleaned = format_voice_tool_result(
            {"summary": "**Done** for id 550e8400-e29b-41d4-a716-446655440000 at https://example.com/secret"},
            max_chars=200,
        )
        assert "550e8400" not in cleaned
        assert "**" not in cleaned
        assert "https://" not in cleaned

        # Test get_today_overview
        overview = await bridge.get_today_overview()
        assert "Ship voice upgrade" in overview
        assert len(overview) <= 400

        # Test curate_knowledge + query_brain
        curated = await bridge.curate_knowledge(
            title="IRIS Voice Architecture",
            summary="Uses gemini-4-live with LOW thinking and out-of-band screen vision.",
            node_type="decision",
            project="iris",
        )
        assert "Saved" in curated
        queried = await bridge.query_brain("IRIS Voice Architecture")
        assert "IRIS Voice Architecture" in queried or "gemini-4-live" in queried

        # Test capture_and_explain_screen (out-of-band vision, zero Live video frames)
        seen_vision_calls: list[tuple[int, str]] = []

        def _fake_vision(jpeg_bytes: bytes, prompt: str) -> str:
            seen_vision_calls.append((len(jpeg_bytes), prompt))
            return "You have VS Code open showing voice_bridge.py with all tests passing."

        bridge._vision_analyzer = _fake_vision
        with patch(
            "app.computer.screen_perception.capture_live_frame_jpeg",
            return_value=(b"\xff\xd8\xff\xe0FAKEJPEG", "h1", {"window_title": "VS Code"}),
        ):
            vision_text = await bridge.capture_and_explain_screen("What editor is open?")
        assert "VS Code" in vision_text
        assert len(seen_vision_calls) == 1
        assert len(vision_text) <= 550
    finally:
        engine.dispose()


# --- V-08 & V-10: Session Resumption, go_away, TPM Warning, Chat Mirror ------


def test_v08_v10_session_resumption_go_away_tpm_warning_and_chat_mirror(tmp_path):
    engine, SessionLocal, user = _make_isolated_db(tmp_path)
    connect_handles: list[str | None] = []
    try:
        class _Session1:
            async def send_realtime_input(self, **kwargs):
                pass

            async def send_client_content(self, **kwargs):
                pass

            async def receive(self):
                yield SimpleNamespace(
                    session_resumption_update=SimpleNamespace(new_handle="resume_tok_999"),
                    usage_metadata=SimpleNamespace(prompt_token_count=30000, response_token_count=26000, total_token_count=56000),
                    go_away=None,
                    tool_call=None,
                    server_content=SimpleNamespace(
                        model_turn=None,
                        input_transcription=SimpleNamespace(text="Check my schedule"),
                        output_transcription=SimpleNamespace(text="You have one task today."),
                        interaction_status="IDLE",
                        turn_complete=True,
                        interrupted=False,
                    ),
                )
                yield SimpleNamespace(
                    session_resumption_update=None,
                    usage_metadata=None,
                    go_away=SimpleNamespace(time_left="10s"),
                    tool_call=None,
                    server_content=None,
                )

        class _Session2:
            async def send_realtime_input(self, **kwargs):
                pass

            async def send_client_content(self, **kwargs):
                pass

            async def receive(self):
                yield SimpleNamespace(
                    session_resumption_update=None,
                    usage_metadata=None,
                    go_away=None,
                    tool_call=None,
                    server_content=SimpleNamespace(
                        model_turn=None,
                        input_transcription=None,
                        output_transcription=SimpleNamespace(text="Resumed cleanly."),
                        interaction_status="IDLE",
                        turn_complete=True,
                        interrupted=False,
                    ),
                )

        sessions = [_Session1(), _Session2()]

        @asynccontextmanager
        async def _connect(*, model, config):
            handle = getattr(getattr(config, "session_resumption", None), "handle", None)
            connect_handles.append(handle)
            yield sessions.pop(0)

        fake_client = SimpleNamespace(
            _api_client=SimpleNamespace(vertexai=False),
            aio=SimpleNamespace(live=SimpleNamespace(connect=_connect)),
        )
        app = create_app()
        with (
            patch("app.api.routes.voice.voice.is_live_enabled", return_value=True),
            patch("app.api.routes.voice.voice.get_genai_client", return_value=fake_client),
            patch("app.api.routes.voice._load_live_voice_context", return_value=(user, "Kirtan", "", "")),
            patch("app.core.database.SessionLocal", SessionLocal),
            TestClient(app) as client,
        ):
            from app.core.config import settings as _s
            with client.websocket_connect("/api/voice/live", subprotocols=["iris-auth", _s.get_effective_api_token()]) as ws:
                received = []
                for _ in range(11):
                    received.append(ws.receive_json())

        types_seen = [m.get("type") for m in received]
        assert "ready" in types_seen
        ready_msg = next(m for m in received if m.get("type") == "ready")
        assert ready_msg.get("conversation_id") is not None
        assert any(m.get("type") == "voice_status" and m.get("status") == "tpm_warning" for m in received)
        # Verify transparent reconnect with captured handle!
        assert connect_handles == [None, "resume_tok_999"]

        # Verify V-10: Voice <-> Text conversation mirror persisted AIMessage rows
        with SessionLocal() as db:
            convs = db.query(AIConversation).all()
            msgs = db.query(AIMessage).order_by(AIMessage.id.asc()).all()
            assert len(convs) >= 1
            contents = [m.content for m in msgs]
            assert any("Check my schedule" in c for c in contents)
            assert any("You have one task today." in c for c in contents)
    finally:
        engine.dispose()
