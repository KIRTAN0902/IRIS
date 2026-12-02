"""Provider Abstraction, NVIDIA NIM, Gemini, Factory, and Architectural Tests."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from pydantic import BaseModel

from app.ai.factory import create_ai_provider, set_ai_provider
from app.ai.provider import (
    AICapabilityError,
    AIRateLimitError,
    AIConfigurationError,
    AIConnectionError,
    AIProvider,
    AIProviderError,
    AISchemaValidationError,
    ChatMessage,
)
from app.ai.providers.gemini import GeminiProvider
from app.ai.providers.mock import MockProvider
from app.ai.providers.nvidia import NVIDIA_DEFAULT_MODEL, NvidiaProvider
from app.ai.providers.openai_compatible import OpenAICompatibleProvider
from app.intelligence.decision_engine import decide_now
from app.intelligence.recommendation import DecisionType
from app.models.enums import LifeArea
from app.models.user import User
from tests.conftest import make_task


class SampleSchema(BaseModel):
    title: str
    score: int
    tags: list[str] = []


# --- NVIDIA Provider Tests ---------------------------------------------------


@pytest.mark.asyncio
async def test_nvidia_successful_json_response():
    provider = NvidiaProvider(
        base_url="https://integrate.api.nvidia.com/v1",
        api_key="test-key",
        model="nvidia/nemotron-3.5-lightning-30b-a3b",
    )

    mock_response = httpx.Response(
        200,
        json={
            "choices": [
                {"message": {"content": '{"title": "Deep Work", "score": 95, "tags": ["focus"]}'}}
            ]
        },
        request=httpx.Request("POST", "https://integrate.api.nvidia.com/v1/chat/completions"),
    )

    with patch.object(httpx.AsyncClient, "post", new_callable=AsyncMock) as mock_post:
        mock_post.return_value = mock_response

        result = await provider.generate_structured(
            system="system prompt",
            prompt="user prompt",
            schema=SampleSchema,
        )

        assert isinstance(result, SampleSchema)
        assert result.title == "Deep Work"
        assert result.score == 95
        assert result.tags == ["focus"]


@pytest.mark.asyncio
async def test_nvidia_markdown_fenced_json_response():
    provider = NvidiaProvider(
        base_url="https://integrate.api.nvidia.com/v1",
        api_key="test-key",
    )

    mock_response = httpx.Response(
        200,
        json={
            "choices": [
                {
                    "message": {
                        "content": (
                            "```json\n"
                            '{\n  "title": "Markdown Wrapped",\n'
                            '  "score": 88,\n  "tags": ["ai"]\n}\n'
                            "```"
                        )
                    }
                }
            ]
        },
        request=httpx.Request("POST", "https://integrate.api.nvidia.com/v1/chat/completions"),
    )

    with patch.object(httpx.AsyncClient, "post", new_callable=AsyncMock) as mock_post:
        mock_post.return_value = mock_response

        result = await provider.generate_structured(
            system="system prompt",
            prompt="user prompt",
            schema=SampleSchema,
        )

        assert result.title == "Markdown Wrapped"
        assert result.score == 88


@pytest.mark.asyncio
async def test_nvidia_malformed_json_raises_schema_error():
    provider = NvidiaProvider(
        base_url="https://integrate.api.nvidia.com/v1",
        api_key="test-key",
    )

    mock_response = httpx.Response(
        200,
        json={"choices": [{"message": {"content": "Not a JSON document at all"}}]},
        request=httpx.Request("POST", "https://integrate.api.nvidia.com/v1/chat/completions"),
    )

    with patch.object(httpx.AsyncClient, "post", new_callable=AsyncMock) as mock_post:
        mock_post.return_value = mock_response

        with pytest.raises(AISchemaValidationError) as exc_info:
            await provider.generate_structured(
                system="system",
                prompt="prompt",
                schema=SampleSchema,
            )
        assert "not valid JSON" in str(exc_info.value)


@pytest.mark.asyncio
async def test_nvidia_schema_mismatch_raises_schema_error():
    provider = NvidiaProvider(
        base_url="https://integrate.api.nvidia.com/v1",
        api_key="test-key",
    )

    # Missing required 'score' field
    mock_response = httpx.Response(
        200,
        json={"choices": [{"message": {"content": '{"title": "Missing Score"}'}}]},
        request=httpx.Request("POST", "https://integrate.api.nvidia.com/v1/chat/completions"),
    )

    with patch.object(httpx.AsyncClient, "post", new_callable=AsyncMock) as mock_post:
        mock_post.return_value = mock_response

        with pytest.raises(AISchemaValidationError) as exc_info:
            await provider.generate_structured(
                system="system",
                prompt="prompt",
                schema=SampleSchema,
            )
        assert "failed schema validation" in str(exc_info.value)


@pytest.mark.asyncio
async def test_nvidia_timeout_raises_connection_error():
    provider = NvidiaProvider(
        base_url="https://integrate.api.nvidia.com/v1",
        api_key="test-key",
        timeout_seconds=1.0,
    )

    with patch.object(httpx.AsyncClient, "post", new_callable=AsyncMock) as mock_post:
        mock_post.side_effect = httpx.TimeoutException("Read timed out")

        with pytest.raises(AIConnectionError) as exc_info:
            await provider.generate_structured(
                system="system",
                prompt="prompt",
                schema=SampleSchema,
            )
        assert "timed out" in str(exc_info.value)


@pytest.mark.asyncio
async def test_nvidia_connect_error_raises_connection_error():
    provider = NvidiaProvider(
        base_url="https://integrate.api.nvidia.com/v1",
        api_key="test-key",
    )

    with patch.object(httpx.AsyncClient, "post", new_callable=AsyncMock) as mock_post:
        mock_post.side_effect = httpx.ConnectError("Connection refused")

        with pytest.raises(AIConnectionError) as exc_info:
            await provider.generate_structured(
                system="system",
                prompt="prompt",
                schema=SampleSchema,
            )
        assert "Failed to connect" in str(exc_info.value)


@pytest.mark.asyncio
async def test_nvidia_http_500_raises_provider_error():
    provider = NvidiaProvider(
        base_url="https://integrate.api.nvidia.com/v1",
        api_key="test-key",
    )

    mock_req = httpx.Request("POST", "https://integrate.api.nvidia.com/v1/chat/completions")
    mock_resp = httpx.Response(500, text="Internal Server Error", request=mock_req)

    with patch.object(httpx.AsyncClient, "post", new_callable=AsyncMock) as mock_post:
        mock_post.return_value = mock_resp

        with pytest.raises(AIProviderError) as exc_info:
            await provider.generate_structured(
                system="system",
                prompt="prompt",
                schema=SampleSchema,
            )
        assert "HTTP 500" in str(exc_info.value)
        assert "Internal Server Error" not in str(exc_info.value)
        assert exc_info.value.category == "network"


@pytest.mark.asyncio
async def test_rate_limit_error_is_classified_and_response_body_is_not_exposed():
    provider = OpenAICompatibleProvider(
        base_url="https://api.example.com/v1",
        model="test-model",
        api_key="test-key",
        max_retries=0,
    )
    response = httpx.Response(
        429,
        text="private prompt echoed by provider",
        request=httpx.Request("POST", "https://api.example.com/v1/chat/completions"),
    )
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock, return_value=response):
        with pytest.raises(AIRateLimitError) as exc_info:
            await provider.chat([ChatMessage(role="user", content="hello")])
    assert exc_info.value.retryable is True
    assert exc_info.value.category == "rate_limited"
    assert "private prompt" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_unknown_model_profile_does_not_receive_image_payload():
    provider = OpenAICompatibleProvider(
        base_url="https://api.example.com/v1",
        model="unknown-text-model",
        api_key="test-key",
    )
    with pytest.raises(AICapabilityError, match="does not confirm image input support"):
        await provider.chat([
            ChatMessage(role="user", content="describe this", images=["data:image/png;base64,AAAA"])
        ])


@pytest.mark.asyncio
async def test_nvidia_empty_choices_raises_schema_error():
    provider = NvidiaProvider(
        base_url="https://integrate.api.nvidia.com/v1",
        api_key="test-key",
    )

    mock_response = httpx.Response(
        200,
        json={"choices": []},
        request=httpx.Request("POST", "https://integrate.api.nvidia.com/v1/chat/completions"),
    )

    with patch.object(httpx.AsyncClient, "post", new_callable=AsyncMock) as mock_post:
        mock_post.return_value = mock_response

        with pytest.raises(AISchemaValidationError):
            await provider.generate_structured(
                system="system",
                prompt="prompt",
                schema=SampleSchema,
            )


def test_nvidia_enabled_property():
    p_disabled = NvidiaProvider(base_url="https://integrate.api.nvidia.com/v1", api_key="")
    assert p_disabled.enabled is False

    p_enabled = NvidiaProvider(base_url="https://integrate.api.nvidia.com/v1", api_key="nvapi-test")
    assert p_enabled.enabled is True
    assert p_enabled.name == "nvidia"
    assert p_enabled.model == NVIDIA_DEFAULT_MODEL


@pytest.mark.asyncio
async def test_nvidia_disabled_raises_configuration_error():
    provider = NvidiaProvider(base_url="https://integrate.api.nvidia.com/v1", api_key="")
    with pytest.raises(AIConfigurationError):
        await provider.generate_structured(
            system="system",
            prompt="prompt",
            schema=SampleSchema,
        )


# --- Gemini Provider Tests ----------------------------------------------------


def test_gemini_enabled_property():
    p_disabled = GeminiProvider(api_key="")
    assert p_disabled.enabled is False

    p_enabled = GeminiProvider(api_key="fake-gemini-key")
    assert p_enabled.enabled is True
    assert p_enabled.name == "gemini"
    assert p_enabled.model == "gemini-4-hydrogen"


@pytest.mark.asyncio
async def test_gemini_disabled_raises_configuration_error():
    provider = GeminiProvider(api_key="")
    with pytest.raises(AIConfigurationError):
        await provider.generate_structured(
            system="system",
            prompt="prompt",
            schema=SampleSchema,
        )


@pytest.mark.asyncio
async def test_gemini_fallback_on_primary_failure():
    provider = GeminiProvider(
        api_key="fake-gemini-key",
        model="gemma-4-31b-it",
        fallback_model="gemma-4-26b-a4b-it",
    )

    call_models = []

    class FakeResponse:
        text = '{"title": "Fallback Success", "score": 99, "tags": ["gemma"]}'

    def mock_generate_content(model, contents, config=None):
        call_models.append(model)
        if "gemma-4-31b-it" in model:
            raise RuntimeError("500 INTERNAL: Internal error encountered.")
        return FakeResponse()

    fake_client = MagicMock()
    fake_client.models.generate_content.side_effect = mock_generate_content

    with patch.object(provider, "_get_client", return_value=fake_client):
        res = await provider.generate_structured(
            system="system prompt",
            prompt="user prompt",
            schema=SampleSchema,
        )
        assert res.title == "Fallback Success"
        assert res.score == 99
        assert call_models == ["models/gemma-4-31b-it", "models/gemma-4-26b-a4b-it"]


@pytest.mark.asyncio
async def test_gemini_chat_fallback_on_primary_failure():
    from app.ai.provider import ChatMessage, ChatResult

    provider = GeminiProvider(
        api_key="fake-gemini-key",
        model="gemma-4-31b-it",
        fallback_model="gemma-4-26b-a4b-it",
    )

    assert provider.fallback_model == "gemma-4-26b-a4b-it"

    async def fail_chat(*args, **kwargs):
        raise AIProviderError("Gemini HTTP error 500: Server error", provider="gemini")

    async def success_chat(*args, **kwargs):
        return ChatResult(content="Fallback Chat Response")

    with patch.object(provider._chat_backend, "chat", side_effect=fail_chat):
        with patch.object(provider._fallback_chat_backend, "chat", side_effect=success_chat):
            res = await provider.chat([ChatMessage(role="user", content="hello")])
            assert res.content == "Fallback Chat Response"



# --- Factory & Configuration Switching Tests ----------------------------------


def test_factory_creates_nvidia_provider(monkeypatch):
    monkeypatch.setattr("app.core.config.settings.ai_provider", "nvidia")
    monkeypatch.setattr("app.core.config.settings.nvidia_base_url", "https://integrate.api.nvidia.com/v1")
    monkeypatch.setattr("app.core.config.settings.nvidia_api_key", "nvapi-test")
    monkeypatch.setattr("app.core.config.settings.nvidia_model", "nvidia/nemotron-3.5-lightning-30b-a3b")

    provider = create_ai_provider()
    assert isinstance(provider, NvidiaProvider)
    assert provider.name == "nvidia"
    assert provider.model == "nvidia/nemotron-3.5-lightning-30b-a3b"
    assert provider.enabled is True


def test_factory_migrates_legacy_models(monkeypatch):
    from app.ai.providers.nvidia import NVIDIA_DEFAULT_MODEL

    monkeypatch.setattr("app.core.config.settings.ai_provider", "nvidia")
    monkeypatch.setattr("app.core.config.settings.nvidia_api_key", "nvapi-test")
    monkeypatch.setattr("app.core.config.settings.ai_model", "nvidia/nemotron-3-ultra-550b-a55b")

    provider = create_ai_provider()
    assert provider.model == NVIDIA_DEFAULT_MODEL
    assert provider._timeout >= 90.0

    monkeypatch.setattr("app.core.config.settings.ai_model", "nvidia/nemotron-3-super-120b-a12b")
    provider2 = create_ai_provider()
    assert provider2.model == "nvidia/nemotron-3-super-120b-a12b"


def test_factory_creates_gemini_provider(monkeypatch):
    monkeypatch.setattr("app.core.config.settings.ai_provider", "gemini")
    monkeypatch.setattr("app.core.config.settings.gemini_api_key", "secret-key")
    monkeypatch.setattr("app.core.config.settings.gemini_model", "gemini-3.5-flash")

    provider = create_ai_provider()
    assert isinstance(provider, GeminiProvider)
    assert provider.name == "gemini"
    assert provider.model == "gemini-3.5-flash"
    assert provider.enabled is True


def test_factory_creates_mock_provider(monkeypatch):
    monkeypatch.setattr("app.core.config.settings.ai_provider", "mock")

    provider = create_ai_provider()
    assert isinstance(provider, MockProvider)
    assert provider.name == "mock"
    assert provider.enabled is True


def test_factory_unsupported_provider_raises_configuration_error():
    with pytest.raises(AIConfigurationError) as exc_info:
        create_ai_provider("unknown-provider-xyz")
    assert "Unsupported AI provider" in str(exc_info.value)


# --- Architectural Provider-Independence Test --------------------------------


@pytest.mark.asyncio
async def test_architectural_provider_independence(db, user_id):
    """Proves that the Decision Engine and Reasoning flow work identically across
    different AI providers (MockProviderA vs MockProviderB) without changing any
    business logic.
    """
    user = db.query(User).filter(User.id == user_id).first()
    task = make_task(db, user_id, title="Sprint task", area=LifeArea.STARTUP.value)

    # Provider A: NIM-style mock
    class MockProviderA(AIProvider):
        @property
        def name(self) -> str:
            return "provider-alpha"

        @property
        def model(self) -> str:
            return "model-alpha-v1"

        @property
        def enabled(self) -> bool:
            return True

        async def generate_structured(self, *, system: str, prompt: str, schema: type[BaseModel]):
            return schema(
                recommendation_type="TASK",
                decision_type=DecisionType.MUST_DO,
                decision="STARTUP_EXECUTION",
                task_id=task.id,
                title="Sprint task via Alpha",
                reason="Alpha provider evaluated startup urgency.",
                confidence=0.92,
            )

    # Provider B: Gemini/Anthropic-style mock with different model metadata
    class MockProviderB(AIProvider):
        @property
        def name(self) -> str:
            return "provider-beta"

        @property
        def model(self) -> str:
            return "model-beta-pro"

        @property
        def enabled(self) -> bool:
            return True

        async def generate_structured(self, *, system: str, prompt: str, schema: type[BaseModel]):
            return schema(
                recommendation_type="TASK",
                decision_type=DecisionType.MUST_DO,
                decision="STARTUP_EXECUTION",
                task_id=task.id,
                title="Sprint task via Beta",
                reason="Beta provider evaluated startup urgency.",
                confidence=0.95,
            )

    # Execute through same Decision Engine with Provider A
    set_ai_provider(MockProviderA())
    res_a, src_a = await decide_now(db, user, available_minutes=60)
    assert src_a == "AI"
    assert res_a.title == "Sprint task via Alpha"
    assert res_a.task_id == task.id
    assert res_a.confidence == pytest.approx(0.92)

    # Execute through same Decision Engine with Provider B
    set_ai_provider(MockProviderB())
    res_b, src_b = await decide_now(db, user, available_minutes=60)
    assert src_b == "AI"
    assert res_b.title == "Sprint task via Beta"
    assert res_b.task_id == task.id
    assert res_b.confidence == pytest.approx(0.95)
