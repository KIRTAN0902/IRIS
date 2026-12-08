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
    assert "reasoning_effort" not in body


def test_live_connect_config_enables_compression_resumption_and_explicit_vad():
    cfg = _build_live_connect_config(
        language="en-IN",
        voice_name="Puck",
        system_instruction="You are IRIS.",
        tools_list=[],
    )
    assert cfg.context_window_compression is not None
    assert cfg.context_window_compression.sliding_window is not None
    assert cfg.context_window_compression.trigger_tokens == 18_000
    assert cfg.context_window_compression.sliding_window.target_tokens == 9_000
    assert cfg.session_resumption is not None
    assert not getattr(cfg.session_resumption, "transparent", False)
    assert not getattr(cfg, "explicit_vad_signal", False)


def test_openapi_schema_builds_cleanly():
    from app.main import app

    schema = app.openapi()
    assert "paths" in schema
    assert "/api/knowledge/search" in schema["paths"]


@pytest.mark.asyncio
async def test_gemini_4_hydrogen_request_safeguards_structured_and_chat(monkeypatch):
    from google.genai import types
    from app.ai.providers.gemini import thinking_level_override

    monkeypatch.setattr("app.core.config.settings.ai_context_cache_enabled", True)
    monkeypatch.setattr("app.core.config.settings.ai_hydrogen_thinking_level", "medium")
    monkeypatch.setattr("app.core.config.settings.gemini_api_key", "fake-hydrogen-key")

    cache_creations = 0
    captured_sdk_configs = []

    class FakeCaches:
        def create(self, *, model, config):
            nonlocal cache_creations
            cache_creations += 1
            return SimpleNamespace(name="cachedContents/should_never_be_called")

    class FakeModels:
        def generate_content(self, *, model, contents, config):
            captured_sdk_configs.append((model, config))
            return SimpleNamespace(text='{"answer": "hydrogen_ok"}')

    provider = GeminiProvider(
        api_key="fake-hydrogen-key",
        model="gemini-4-hydrogen",
        fallback_model="gemini-3.8-flash",
        temperature=0.7,
        max_tokens=2048,
        extra_body={"top_p": 0.9, "top_k": 40, "thinking_budget": 1024, "reasoning_effort": "minimal"},
    )
    provider._client = SimpleNamespace(caches=FakeCaches(), models=FakeModels())

    # 1. Native SDK structured output skips explicit cache, strips temperature, uses valid thinking_level & 65536 max_output_tokens
    big_system = "IRIS Operating Manual. " * 500
    res = await provider.generate_structured(system=big_system, prompt="hello", schema=_MiniSchema)
    assert res.answer == "hydrogen_ok"
    assert cache_creations == 0
    model_used, cfg = captured_sdk_configs[0]
    assert model_used == "gemini-4-hydrogen"
    assert cfg.cached_content is None
    assert cfg.temperature is None
    assert cfg.max_output_tokens == 65_536
    assert cfg.thinking_config is not None
    assert cfg.thinking_config.thinking_budget is None
    assert cfg.thinking_config.thinking_level == types.ThinkingLevel.MEDIUM

    # 2. OpenAI-compatible chat path strips sampling params, maps minimal -> low, omits thinking_budget, raises low max_tokens
    body = provider._chat_backend._build_body(
        [ChatMessage(role="user", content="hi")],
        tools=None,
        response_format=None,
        temperature=0.9,
        max_tokens=1024,
    )
    assert "temperature" not in body
    assert "top_p" not in body
    assert "top_k" not in body
    assert "thinking_budget" not in body
    assert body["reasoning_effort"] == "low"
    assert body["max_tokens"] == 65_536

    # 3. ContextVar thinking_level_override switches OpenAI-compat reasoning_effort cleanly
    tok = thinking_level_override.set("medium")
    try:
        body2 = provider._chat_backend._build_body(
            [ChatMessage(role="user", content="hi")],
            tools=None,
            response_format=None,
            temperature=0.5,
            max_tokens=4096,
        )
        assert body2["reasoning_effort"] == "medium"
        assert body2["max_tokens"] == 65_536
    finally:
        thinking_level_override.reset(tok)


@pytest.mark.asyncio
async def test_gemini_4_hydrogen_429_fast_fails_over_to_gemini_3_8_flash(monkeypatch):
    monkeypatch.setattr("app.core.config.settings.gemini_api_key", "fake-hydrogen-key")
    monkeypatch.setattr("app.core.config.settings.groq_api_key", None)

    models_called: list[str] = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            m = json["model"]
            models_called.append(m)
            if m == "gemini-4-hydrogen":
                return httpx.Response(429, request=httpx.Request("POST", url), text="quota exhausted")
            return httpx.Response(
                200,
                request=httpx.Request("POST", url),
                json={"choices": [{"message": {"content": "fallback_flash_ok"}}]},
            )

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)

    from app.ai.providers.gemini import active_turn_backend

    active_turn_backend.set(None)
    provider = GeminiProvider(
        api_key="fake-hydrogen-key",
        model="gemini-4-hydrogen",
        fallback_model="gemini-3.8-flash",
        max_retries=2,
    )
    res = await provider.chat([ChatMessage(role="user", content="hello")])
    assert res.content == "fallback_flash_ok"
    assert models_called == ["gemini-4-hydrogen", "gemini-3.8-flash"]


@pytest.mark.parametrize("blocked_model", ["gemini-4-argon", "gemini-4-carbon", "gemini-4-neon", "gemini-3.8-pro-preview"])
def test_paid_only_gemini_4_models_blocked_while_hydrogen_allowed(blocked_model):
    from app.ai.provider import AIConfigurationError

    with pytest.raises(AIConfigurationError):
        GeminiProvider(api_key="fake-key", model=blocked_model)

    allowed = GeminiProvider(api_key="fake-key", model="gemini-4-hydrogen")
    assert allowed.model == "gemini-4-hydrogen"


@pytest.mark.asyncio
async def test_autonomous_loop_uses_hydrogen_low_thinking_and_escalates_to_medium_on_stall():
    from app.ai.provider import AIProvider
    from app.ai.providers.gemini import thinking_level_override
    from app.computer.autonomous_loop import AutonomousLaptopLoop, AutonomousPlanStep

    seen_levels: list[str | None] = []
    call_idx = 0

    class FakeHydrogenPlanner(AIProvider):
        name = "gemini"
        model = "gemini-4-hydrogen"
        enabled = True

        async def chat(self, messages, **kwargs):
            seen_levels.append(thinking_level_override.get())
            return SimpleNamespace(content='{"status":"done","reasoning":"ok","spoken_summary":"done"}')

        async def generate_structured(self, *, system, prompt, schema):
            nonlocal call_idx
            call_idx += 1
            seen_levels.append(thinking_level_override.get())
            if call_idx == 1:
                return AutonomousPlanStep(
                    status="continue",
                    reasoning="wait once",
                    primitive="vision_gui",
                    args={"action": "wait", "seconds": 0.01},
                )
            return AutonomousPlanStep(status="done", reasoning="recovered", spoken_summary="done")

    loop = AutonomousLaptopLoop(
        planner_provider=FakeHydrogenPlanner(),
        handsfree_mode=True,
        uia_inspector=lambda max_nodes=80: {"window_title": "Desktop", "process_name": "explorer.exe", "nodes": []},
        window_lister=lambda max_windows=25: [],
        screenshot_capturer=lambda **kw: {"success": True, "image_base64": "ZmFrZQ=="},
    )
    assert loop.planner_model == "gemini-4-hydrogen"

    res = await loop.run("test stall escalation")
    assert res.status == "done"
    assert loop.thinking_level_history[0] == "low"
    assert loop.thinking_level_history[1] == "medium"
    assert seen_levels[0] == "low"
    assert seen_levels[1] == "medium"

