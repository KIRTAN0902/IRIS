"""Tests for foreground-only lifecycle, default disabled wake-word, and ephemeral shutdown."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.api.routes import system as system_routes
from app.core.config import Settings
from app.voice.wake_word import WakeWordService, WakeWordState


def test_wake_word_disabled_by_default(monkeypatch):
    monkeypatch.delenv("WAKE_WORD_ENABLED", raising=False)
    monkeypatch.delenv("IRIS_WAKE_WORD_ENABLED", raising=False)
    fresh_settings = Settings(_env_file=None)
    assert fresh_settings.wake_word_enabled is False

    svc = WakeWordService()
    st = svc.get_status()
    assert st["enabled"] is False
    assert st["state"] == WakeWordState.DISABLED.value
    assert st["privacy_mic_listening"] is False


def test_shutdown_rejected_when_ephemeral_mode_disabled(client: TestClient, monkeypatch):
    monkeypatch.delenv("IRIS_EPHEMERAL_MODE", raising=False)
    r = client.post("/api/system/shutdown")
    assert r.status_code == 403


def test_shutdown_rejected_for_non_localhost(monkeypatch):
    monkeypatch.setenv("IRIS_EPHEMERAL_MODE", "1")
    fake_req = SimpleNamespace(client=SimpleNamespace(host="192.168.1.50"))
    with pytest.raises(Exception) as exc_info:
        import asyncio

        asyncio.run(system_routes.shutdown_local_backend(fake_req))
    assert getattr(exc_info.value, "status_code", None) == 403


@pytest.mark.asyncio
async def test_shutdown_succeeds_in_ephemeral_localhost_mode(monkeypatch):
    monkeypatch.setenv("IRIS_EPHEMERAL_MODE", "1")
    triggered: list[bool] = []
    monkeypatch.setattr(system_routes, "_trigger_process_exit", lambda: triggered.append(True))

    fake_req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"))
    res = await system_routes.shutdown_local_backend(fake_req)
    assert res == {"status": "shutting_down"}

    import asyncio

    await asyncio.sleep(0.18)
    assert triggered == [True]
