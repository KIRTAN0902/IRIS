"""Tests for Smart On-Turn Vision & 1 FPS set_screen_watch in WS /api/voice/live."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import create_app


class _FakeLiveSession:
    def __init__(self, *, tool_calls: list | None = None) -> None:
        self.realtime_inputs: list[dict] = []
        self.tool_responses: list = []
        self._tool_calls = list(tool_calls or [])
        self._closed = asyncio.Event()

    async def send_realtime_input(self, **kwargs) -> None:
        self.realtime_inputs.append(kwargs)

    async def send_client_content(self, **kwargs) -> None:
        self.realtime_inputs.append({"client_content": kwargs})

    async def send_tool_response(self, **kwargs) -> None:
        self.tool_responses.append(kwargs)

    async def receive(self):
        for fc in self._tool_calls:
            yield SimpleNamespace(
                tool_call=SimpleNamespace(function_calls=[fc]),
                server_content=None,
            )
            await asyncio.sleep(0.05)
        await self._closed.wait()
        if False:  # pragma: no cover
            yield None


def _make_fake_client(fake_session: _FakeLiveSession):
    @asynccontextmanager
    async def _connect(**_kwargs):
        try:
            yield fake_session
        finally:
            fake_session._closed.set()

    return SimpleNamespace(
        _api_client=SimpleNamespace(vertexai=False),
        aio=SimpleNamespace(live=SimpleNamespace(connect=_connect)),
    )


def test_smart_on_turn_vision_sends_ram_jpeg_before_audio_stream_end_and_skips_duplicates():
    fake_session = _FakeLiveSession()
    fake_client = _make_fake_client(fake_session)
    fake_user = SimpleNamespace(id=1, name="Kirtan")

    # Frame 1 -> hash_a (sent), Frame 2 -> hash_a (duplicate, skipped), Frame 3 -> hash_b (sent)
    frames = iter([
        (b"\xff\xd8\xff\xe0FRAME_A", "hash_a", {"capture_ms": 12.4, "window_title": "VS Code"}),
        (b"\xff\xd8\xff\xe0FRAME_A", "hash_a", {"capture_ms": 11.2, "window_title": "VS Code"}),
        (b"\xff\xd8\xff\xe0FRAME_B", "hash_b", {"capture_ms": 14.1, "window_title": "Chrome"}),
    ])

    def fake_capture(max_dim: int = 1024, quality: int = 72):
        return next(frames)

    app = create_app()
    with (
        patch("app.api.routes.voice.settings.ai_live_smart_vision", True),
        patch("app.api.routes.voice.voice.is_live_enabled", return_value=True),
        patch("app.api.routes.voice.voice.get_genai_client", return_value=fake_client),
        patch("app.api.routes.voice._load_live_voice_context", return_value=(fake_user, "Kirtan", "", "")),
        patch("app.computer.screen_perception.capture_live_frame_jpeg", side_effect=fake_capture),
        TestClient(app) as client,
    ):
        from app.core.config import settings as _s
        with client.websocket_connect("/api/voice/live", subprotocols=["iris-auth", _s.get_effective_api_token()]) as ws:
            ready = ws.receive_json()
            assert ready["type"] == "ready"

            ws.send_json({"type": "audio_stream_end"})
            ws.send_json({"type": "audio_stream_end"})
            ws.send_json({"type": "audio_stream_end"})
            ws.send_json({"type": "ping"})
            pong = ws.receive_json()
            assert pong["type"] == "pong"

    # Inspect exact ordering of send_realtime_input calls
    video_calls = [i for i, c in enumerate(fake_session.realtime_inputs) if "video" in c]
    end_calls = [i for i, c in enumerate(fake_session.realtime_inputs) if c.get("audio_stream_end") is True]

    assert len(end_calls) == 3
    # Only 2 video frames sent (frame 2 was skipped because hash_a was unchanged within 15s)
    assert len(video_calls) == 2
    assert video_calls[0] < end_calls[0]
    assert video_calls[1] < end_calls[2]
    assert fake_session.realtime_inputs[video_calls[0]]["video"].mime_type == "image/jpeg"
    assert fake_session.realtime_inputs[video_calls[0]]["video"].data == b"\xff\xd8\xff\xe0FRAME_A"
    assert fake_session.realtime_inputs[video_calls[1]]["video"].data == b"\xff\xd8\xff\xe0FRAME_B"


def test_set_screen_watch_starts_and_stops_cleanly_on_disconnect():
    fc_start = SimpleNamespace(name="set_screen_watch", id="fc_1", args={"enabled": True})
    fc_stop = SimpleNamespace(name="set_screen_watch", id="fc_2", args={"enabled": False})
    fake_session = _FakeLiveSession(tool_calls=[fc_start, fc_stop])
    fake_client = _make_fake_client(fake_session)
    fake_user = SimpleNamespace(id=1, name="Kirtan")

    capture_count = {"n": 0}

    def fake_capture(max_dim: int = 768, quality: int = 65):
        capture_count["n"] += 1
        return (
            f"jpeg_{capture_count['n']}".encode("utf-8"),
            f"hash_{capture_count['n']}",
            {"capture_ms": 9.5, "window_title": "Desktop"},
        )

    app = create_app()
    with (
        patch("app.api.routes.voice.settings.ai_live_smart_vision", True),
        patch("app.api.routes.voice.voice.is_live_enabled", return_value=True),
        patch("app.api.routes.voice.voice.get_genai_client", return_value=fake_client),
        patch("app.api.routes.voice._load_live_voice_context", return_value=(fake_user, "Kirtan", "", "")),
        patch("app.computer.screen_perception.capture_live_frame_jpeg", side_effect=fake_capture),
        TestClient(app) as client,
    ):
        from app.core.config import settings as _s
        with client.websocket_connect("/api/voice/live", subprotocols=["iris-auth", _s.get_effective_api_token()]) as ws:
            ready = ws.receive_json()
            assert ready["type"] == "ready"
            # Wait briefly for tool calls to fire and watch loop to capture at least 1 frame
            import time

            time.sleep(0.25)
            ws.send_json({"type": "ping"})
            assert ws.receive_json()["type"] == "pong"

    assert capture_count["n"] >= 1
    assert len(fake_session.tool_responses) == 2
    assert any("video" in c for c in fake_session.realtime_inputs)
