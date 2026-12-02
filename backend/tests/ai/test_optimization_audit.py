"""Targeted unit tests for Batch 1 AI routing, quota discipline, voice live, and debt fixes."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from pydantic import BaseModel

from app.agent.agents.notification import NotificationAgent
from app.agent.supervisor import IrisSupervisor
from app.ai.factory import create_ai_provider
from app.ai.provider import AIRateLimitError, ChatMessage
from app.ai.providers.gemini import GeminiProvider
from app.ai.providers.openai_compatible import OpenAICompatibleProvider
from app.api.routes.voice import _build_live_connect_config
from app.core.config import settings


class _MiniSchema(BaseModel):
    answer: str


def test_notification_agent_initializes_without_undefined_setting():
    agent = NotificationAgent()
    assert agent.name == "Notification"
    assert agent.model_spec == settings.ai_notification_model


def test_gemini_free_tier_factory_defaults(monkeypatch):
    monkeypatch.setattr("app.core.config.settings.ai_model", "gemini-3.8-flash")
    monkeypatch.setattr("app.core.config.settings.ai_fallback_model", "gemini-3.5-flash-lite")
    monkeypatch.setattr("app.core.config.settings.gemini_api_key", "fake-key")

    provider = create_ai_provider("gemini")
    assert isinstance(provider, GeminiProvider)
    assert provider.model == "gemini-3.8-flash"
    assert provider.fallback_model == "gemini-3.5-flash-lite"
    assert "gemma-4-31b" not in (provider.fallback_model or "")


@pytest.mark.asyncio
async def test_fast_fail_on_429_avoids_retry_storm(monkeypatch):
    calls = 0

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            nonlocal calls
            calls += 1
            return httpx.Response(429, request=httpx.Request("POST", url), text="rate limited")

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)

    provider = OpenAICompatibleProvider(
        name="gemini",
        base_url="https://example.test/v1",
        model="gemini-3.8-flash",
        api_key="key",
        max_retries=2,
        fast_fail_on_429=True,
    )
    with pytest.raises(AIRateLimitError):
        await provider.chat([ChatMessage(role="user", content="hello")])

    # Fast fail on 429 must stop after a single attempt so caller switches quota buckets immediately.
    assert calls == 1


@pytest.mark.asyncio
async def test_gemini_context_caching_used_on_large_system_prompt(monkeypatch):
    monkeypatch.setattr("app.core.config.settings.ai_context_cache_enabled", True)
    monkeypatch.setattr("app.core.config.settings.ai_context_cache_ttl_seconds", 300)

    captured_configs = []
    cache_creations = 0

    class FakeCaches:
        def create(self, *, model, config):
            nonlocal cache_creations
            cache_creations += 1
            return SimpleNamespace(name="cachedContents/iris_test_cache_1")

    class FakeModels:
        def generate_content(self, *, model, contents, config):
            captured_configs.append(config)
            return SimpleNamespace(text='{"answer": "ok"}')

    provider = GeminiProvider(api_key="test-key", model="gemini-3.8-flash")
    provider._client = SimpleNamespace(caches=FakeCaches(), models=FakeModels())

    big_system = "IRIS Operating Manual. " * 500  # > 8192 chars
    res1 = await provider.generate_structured(system=big_system, prompt="first", schema=_MiniSchema)
    res2 = await provider.generate_structured(system=big_system, prompt="second", schema=_MiniSchema)

    assert res1.answer == "ok"
    assert res2.answer == "ok"
    assert cache_creations == 1  # Second call reuses cached content handle
    assert captured_configs[0].cached_content == "cachedContents/iris_test_cache_1"
    assert captured_configs[1].cached_content == "cachedContents/iris_test_cache_1"


@pytest.mark.asyncio
async def test_supervisor_router_falls_back_to_gemini_when_groq_key_missing(monkeypatch):
    monkeypatch.setattr("app.core.config.settings.ai_router_model", "groq:qwen/qwen3.8-27b")
    monkeypatch.setattr("app.core.config.settings.groq_api_key", None)
    monkeypatch.setattr("app.core.config.settings.gemini_api_key", "fake-gemini-key")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)

    posted: list[tuple[str, dict]] = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            posted.append((url, json))
            return httpx.Response(
                200,
                request=httpx.Request("POST", url),
                json={"choices": [{"message": {"content": "B"}}]},
            )

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)

    sup = IrisSupervisor()
    # Pick an ambiguous phrase that bypasses Tier-1 keywords and exercises Tier-2 router
    domains = await sup.route_intent_async("Can you help me organize tomorrow afternoon cleanly?")
    assert domains == ["planner"]
    assert len(posted) == 1
    url, body = posted[0]
    assert "generativelanguage.googleapis.com" in url
    assert body["model"] == "gemini-3.5-flash-lite"
    assert body.get("reasoning_effort") == "none"


def test_live_connect_config_enables_compression_resumption_and_explicit_vad():
    cfg = _build_live_connect_config(
        language="en-IN",
        voice_name="Puck",
        system_instruction="You are IRIS.",
        tools_list=[],
    )
    assert cfg.context_window_compression is not None
    assert cfg.context_window_compression.sliding_window is not None
    assert cfg.context_window_compression.sliding_window.target_tokens == 12_000
    assert cfg.session_resumption is not None
    assert not getattr(cfg.session_resumption, "transparent", False)
    assert not getattr(cfg, "explicit_vad_signal", False)


def test_openapi_schema_builds_cleanly():
    from app.main import app

    schema = app.openapi()
    assert "paths" in schema
    assert "/api/knowledge/search" in schema["paths"]

