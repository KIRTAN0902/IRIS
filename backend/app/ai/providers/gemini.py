"""Google Gemini AI Provider Implementation.

Connects to Google GenAI API using structured outputs while normalizing all
SDK errors into IRIS AIProviderError hierarchy.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from contextvars import ContextVar
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from app.ai.capabilities import ModelCapabilities, resolve_capabilities
from app.ai.deadline import get_current_deadline
from app.ai.provider import (
    AICapabilityError,
    AIConfigurationError,
    AIConnectionError,
    AIProvider,
    AIProviderError,
    AISchemaValidationError,
    ChatMessage,
    ChatResult,
    ToolDefinition,
)
from app.ai.providers.openai_compatible import OpenAICompatibleProvider
from app.ai.structured import _clean_json_markdown, extract_json
from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger("iris.ai.providers.gemini")

T = TypeVar("T", bound=BaseModel)

GEMINI_OPENAI_URL = "https://generativelanguage.googleapis.com/v1beta/openai"

# Free context caching on Gemini AI Studio (gemini-3.8-flash only; gemini-4-hydrogen uses implicit prefix caching).
_CONTEXT_CACHE_MIN_CHARS = 8192
_CONTEXT_CACHE_MAX_ENTRIES = 16
_CONTEXT_CACHE_SUPPORTED_MODELS = ("gemini-3.8-flash",)

_HYDROGEN_VALID_THINKING_LEVELS = ("low", "medium", "high", "xhigh")
_HYDROGEN_MIN_OUTPUT_TOKENS = 16_384
_HYDROGEN_MAX_OUTPUT_TOKENS = 65_536
_PAID_ONLY_GEMINI_MODELS = ("gemini-4-argon", "gemini-4-carbon", "gemini-4-neon")

active_turn_backend: ContextVar[OpenAICompatibleProvider | None] = ContextVar(
    "active_turn_backend", default=None
)
thinking_level_override: ContextVar[str | None] = ContextVar(
    "thinking_level_override", default=None
)


def is_gemini_4_hydrogen(model_name: str | None) -> bool:
    clean = (model_name or "").replace("models/", "").strip().lower()
    return clean == "gemini-4-hydrogen" or clean.startswith("gemini-4-hydrogen-")


def is_paid_only_gemini_model(model_name: str | None) -> bool:
    """Block paid-only Gemini 4 / Pro-Preview models on Google Developer free-tier routing."""
    clean = (model_name or "").replace("models/", "").strip().lower()
    if not clean or is_gemini_4_hydrogen(clean):
        return False
    if "pro-preview" in clean:
        return True
    return any(clean == blocked or clean.startswith(f"{blocked}-") for blocked in _PAID_ONLY_GEMINI_MODELS)


def normalize_hydrogen_thinking_level(level: str | None, *, default: str | None = None) -> str:
    """Return a valid gemini-4-hydrogen thinking_level ('low', 'medium', 'high', 'xhigh')."""
    fallback = (default or getattr(settings, "ai_hydrogen_thinking_level", "medium") or "medium").strip().lower()
    if fallback not in _HYDROGEN_VALID_THINKING_LEVELS:
        fallback = "medium"
    raw = (level or "").strip().lower()
    if not raw:
        return fallback
    if raw in {"minimal", "none"}:
        return "low"
    if raw in _HYDROGEN_VALID_THINKING_LEVELS:
        return raw
    return fallback


class GeminiProvider(AIProvider):
    """AIProvider implementation for Google Gemini.

    Structured output uses the native SDK (server-side schema enforcement +
    optional free context caching on gemini-3.8-flash; implicit prefix caching
    on gemini-4-hydrogen); multi-turn chat and tool calling go through Gemini's
    OpenAI-compatible endpoint so the agent harness can drive Gemini like any
    other model while preserving thought_signature across tool turns.
    """

    def __init__(
        self,
        api_key: str | None = None,
        model: str = "gemini-4-hydrogen",
        fallback_model: str | None = None,
        timeout_seconds: float = 45.0,
        *,
        capability_overrides: dict[str, Any] | None = None,
        **chat_kwargs: Any,
    ):
        self._api_key = api_key or ""
        self._model = model or "gemini-4-hydrogen"
        if is_paid_only_gemini_model(self._model):
            raise AIConfigurationError(
                f"Model '{self._model}' is blocked on Google Developer free-tier routing. "
                "Use 'gemini-4-hydrogen' or 'gemini-3.8-flash' instead.",
                provider="gemini",
            )
        self._fallback_model = fallback_model if (fallback_model and fallback_model != self._model) else None
        if self._fallback_model and is_paid_only_gemini_model(self._fallback_model):
            logger.warning(
                "Blocked paid-only fallback model '%s'; substituting 'gemini-3.8-flash'.",
                self._fallback_model,
            )
            self._fallback_model = "gemini-3.8-flash" if self._model != "gemini-3.8-flash" else "gemini-3.5-flash-lite"
        self._timeout = timeout_seconds
        self._client = None
        self._context_caches: dict[str, tuple[str, float]] = {}
        self._caps: ModelCapabilities = resolve_capabilities(self._model, capability_overrides)
        chat_model = (
            f"models/{self._model}"
            if self._model.startswith("gemma-") and not self._model.startswith("models/")
            else self._model
        )
        is_live_key = bool(
            self._api_key and settings.gemini_api_key and self._api_key == settings.gemini_api_key
        )
        has_fallback_chain = bool(self._fallback_model or is_live_key)

        def _prepare_backend_kwargs(target_model: str, base_kwargs: dict[str, Any], *, fast_fail: bool) -> dict[str, Any]:
            kw = dict(base_kwargs)
            if (kw.get("max_retries") or 0) > 1:
                kw["max_retries"] = 1
            if fast_fail:
                kw.setdefault("fast_fail_on_429", True)
            extra = dict(kw.get("extra_body") or {})
            if is_gemini_4_hydrogen(target_model):
                kw.pop("temperature", None)
                extra.pop("temperature", None)
                extra.pop("top_p", None)
                extra.pop("top_k", None)
                extra.pop("thinking_budget", None)
                extra["reasoning_effort"] = normalize_hydrogen_thinking_level(extra.get("reasoning_effort"))
                if kw.get("max_tokens") is not None and int(kw["max_tokens"]) < _HYDROGEN_MIN_OUTPUT_TOKENS:
                    kw["max_tokens"] = _HYDROGEN_MAX_OUTPUT_TOKENS
                kw["extra_body"] = extra
            elif is_live_key and "gemma" not in target_model.lower() and "flash-lite" not in target_model.lower():
                kw["extra_body"] = {
                    "reasoning_effort": "none",
                    **extra,
                }
            return kw

        primary_kwargs = _prepare_backend_kwargs(self._model, chat_kwargs, fast_fail=has_fallback_chain)
        per_attempt_timeout = min(timeout_seconds, 22.0) if self._fallback_model else timeout_seconds
        self._chat_backend = OpenAICompatibleProvider(
            name="gemini",
            label="Gemini",
            base_url=GEMINI_OPENAI_URL,
            model=chat_model,
            api_key=self._api_key,
            timeout_seconds=per_attempt_timeout,
            capabilities=self._caps,
            **primary_kwargs,
        )
        if self._fallback_model:
            fallback_chat_model = (
                f"models/{self._fallback_model}"
                if self._fallback_model.startswith("gemma-") and not self._fallback_model.startswith("models/")
                else self._fallback_model
            )
            fb_kwargs = _prepare_backend_kwargs(self._fallback_model, chat_kwargs, fast_fail=is_live_key)
            self._fallback_chat_backend = OpenAICompatibleProvider(
                name="gemini",
                label="Gemini",
                base_url=GEMINI_OPENAI_URL,
                model=fallback_chat_model,
                api_key=self._api_key,
                timeout_seconds=per_attempt_timeout,
                capabilities=resolve_capabilities(self._fallback_model),
                **fb_kwargs,
            )
        else:
            self._fallback_chat_backend = None

        self._secondary_fallbacks: list[OpenAICompatibleProvider] = []
        if is_live_key:
            seen_models = {
                self._model.replace("models/", ""),
                (self._fallback_model or "").replace("models/", ""),
            }
            # Strictly Gemini-only free-tier failover chain:
            # gemini-4-hydrogen -> gemini-3.8-flash -> gemini-3.5-flash-lite
            # (Groq is reserved strictly for Whisper voice STT, never chat/agent LLM failover.)
            free_tier_candidates = [
                cand
                for cand in ("gemini-3.8-flash", "gemini-3.5-flash-lite")
                if cand not in seen_models
            ]
            for idx, cand in enumerate(free_tier_candidates):
                seen_models.add(cand)
                is_last = idx == len(free_tier_candidates) - 1
                sec_extra = {"reasoning_effort": "none"} if "flash-lite" not in cand.lower() else {}
                self._secondary_fallbacks.append(
                    OpenAICompatibleProvider(
                        name="gemini",
                        label="Gemini",
                        base_url=GEMINI_OPENAI_URL,
                        model=cand,
                        api_key=self._api_key,
                        timeout_seconds=timeout_seconds,
                        capabilities=resolve_capabilities(cand),
                        max_retries=1,
                        fast_fail_on_429=not is_last,
                        extra_body=sec_extra,
                    )
                )

    @property
    def name(self) -> str:
        return "gemini"

    @property
    def model(self) -> str:
        return self._model

    @property
    def fallback_model(self) -> str | None:
        return self._fallback_model

    @property
    def enabled(self) -> bool:
        return bool(self._api_key)

    @property
    def capabilities(self) -> ModelCapabilities:
        return self._caps

    @staticmethod
    def _backend_supports_request(
        backend: OpenAICompatibleProvider,
        messages: list[ChatMessage],
        tools: list[ToolDefinition] | None,
        max_tokens: int | None,
    ) -> bool:
        caps = backend.capabilities
        if tools and not caps.native_tools:
            return False
        if any(message.images for message in messages) and not caps.image_input:
            return False
        input_chars = sum(len(message.content or "") for message in messages)
        input_chars += sum(
            len(tool.name) + len(tool.description) + len(str(tool.parameters))
            for tool in (tools or [])
        )
        estimated_tokens = input_chars // 4 + (len(messages) * 8)
        return estimated_tokens + (max_tokens or caps.max_output_tokens) <= caps.context_window

    async def chat(
        self,
        messages: list[ChatMessage],
        *,
        tools: list[ToolDefinition] | None = None,
        response_format: dict[str, Any] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> ChatResult:
        if not self.enabled:
            raise AIConfigurationError(
                "Gemini provider is not enabled (missing API key)",
                provider=self.name,
            )

        # Check turn-level stickiness: if a secondary backend already executed a tool call
        # in this turn, keep subsequent steps on that backend to prevent cross-provider signature rejections.
        sticky_backend = active_turn_backend.get()
        if sticky_backend is not None:
            try:
                return await sticky_backend.chat(
                    messages,
                    tools=tools,
                    response_format=response_format,
                    temperature=temperature,
                    max_tokens=max_tokens,
                )
            except AIProviderError as exc:
                logger.warning(
                    "Sticky backend %s/%s failed in turn category=%s error_type=%s; resetting stickiness and initiating failover",
                    sticky_backend.name,
                    sticky_backend.model,
                    exc.category,
                    type(exc).__name__,
                )
                # Provider-specific thought signatures are part of the model's
                # tool-call continuation contract. Switching providers here
                # loses that state and can cause invalid or repeated actions.
                has_signature = any(
                    call.extra_content
                    for message in messages
                    if message.role == "assistant"
                    for call in message.tool_calls
                )
                if has_signature:
                    raise
                active_turn_backend.set(None)

        try:
            res = await self._chat_backend.chat(
                messages,
                tools=tools,
                response_format=response_format,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            active_turn_backend.set(self._chat_backend)
            logger.info(
                "AI chat turn completed: provider=%s model=%s failover=false",
                self._chat_backend.name,
                self._chat_backend.model,
            )
            return res
        except AIProviderError as exc:
            last_err: AIProviderError = exc
            logger.warning(
                "Gemini primary model %s chat failed category=%s error_type=%s; checking compatible fallbacks",
                self._model,
                exc.category,
                type(exc).__name__,
            )
            fallbacks = []
            if self._fallback_chat_backend:
                fallbacks.append(self._fallback_chat_backend)
            fallbacks.extend(self._secondary_fallbacks)
            compatible_fallback_found = False
            for sec_backend in fallbacks:
                if not sec_backend.enabled or not self._backend_supports_request(
                    sec_backend, messages, tools, max_tokens
                ):
                    logger.info(
                        "Gemini fallback skipped as incompatible: model=%s tools=%s image_input=%s",
                        sec_backend.model,
                        bool(tools),
                        any(message.images for message in messages),
                    )
                    continue
                compatible_fallback_found = True
                try:
                    logger.warning(
                        "Gemini fallback chain trying secondary model %s/%s",
                        sec_backend.name,
                        sec_backend.model,
                    )
                    res = await sec_backend.chat(
                        messages,
                        tools=tools,
                        response_format=response_format,
                        temperature=temperature,
                        max_tokens=max_tokens,
                    )
                    active_turn_backend.set(sec_backend)
                    logger.warning(
                        "AI chat turn completed via failover: provider=%s model=%s primary=%s",
                        sec_backend.name,
                        sec_backend.model,
                        self._model,
                    )
                    return res
                except AIProviderError as sec_exc:
                    last_err = sec_exc
            if fallbacks and not compatible_fallback_found:
                raise AICapabilityError(
                    "No configured fallback model supports the tools, image inputs, or context required for this request.",
                    provider=self.name,
                    cause=last_err,
                ) from last_err
            raise last_err

    def _get_client(self):
        if self._client is None:
            if not self.enabled:
                raise AIConfigurationError(
                    "Gemini API key is not configured",
                    provider=self.name,
                )
            try:
                from google import genai

                self._client = genai.Client(api_key=self._api_key)
            except Exception as exc:
                raise AIConfigurationError(
                    "Failed to initialize Google GenAI client.",
                    provider=self.name,
                    cause=exc,
                ) from exc
        return self._client

    async def generate_structured(
        self,
        *,
        system: str,
        prompt: str,
        schema: type[T],
    ) -> T:
        if not self.enabled:
            raise AIConfigurationError(
                "Gemini provider is not enabled (missing GEMINI_API_KEY)",
                provider=self.name,
            )

        client = self._get_client()

        logger.info(
            "AI request started: provider=%s, model=%s",
            self.name,
            self._model,
        )

        def _strip_additional_properties(schema_obj: Any) -> Any:
            if isinstance(schema_obj, dict):
                return {
                    k: _strip_additional_properties(v)
                    for k, v in schema_obj.items()
                    if k != "additionalProperties"
                }
            if isinstance(schema_obj, list):
                return [_strip_additional_properties(item) for item in schema_obj]
            return schema_obj

        clean_response_schema = (
            _strip_additional_properties(schema.model_json_schema())
            if hasattr(schema, "model_json_schema")
            else schema
        )

        def _maybe_get_context_cache(model_to_use: str) -> str | None:
            if not settings.ai_context_cache_enabled or len(system) < _CONTEXT_CACHE_MIN_CHARS:
                return None
            clean_m = model_to_use.replace("models/", "").lower()
            # gemini-4-hydrogen (and gemini-4-*) relies on automatic implicit prefix caching.
            if is_gemini_4_hydrogen(clean_m) or clean_m.startswith("gemini-4-"):
                return None
            if not any(clean_m.startswith(m) for m in _CONTEXT_CACHE_SUPPORTED_MODELS):
                return None
            caches_api = getattr(client, "caches", None)
            if caches_api is None or not hasattr(caches_api, "create"):
                return None
            cache_key = f"{clean_m}:{hashlib.sha256(system.encode('utf-8')).hexdigest()}"
            now = time.monotonic()
            cached = self._context_caches.get(cache_key)
            if cached and cached[1] > now + 15.0:
                return cached[0]
            try:
                from google.genai import types

                ttl_s = max(60, int(settings.ai_context_cache_ttl_seconds or 300))
                created = caches_api.create(
                    model=model_to_use,
                    config=types.CreateCachedContentConfig(
                        system_instruction=system,
                        ttl=f"{ttl_s}s",
                    ),
                )
                cache_name = getattr(created, "name", None)
                if cache_name:
                    if len(self._context_caches) >= _CONTEXT_CACHE_MAX_ENTRIES:
                        oldest_key = min(self._context_caches, key=lambda k: self._context_caches[k][1])
                        self._context_caches.pop(oldest_key, None)
                    self._context_caches[cache_key] = (cache_name, now + ttl_s)
                    return cache_name
            except Exception as cache_exc:
                logger.debug("Gemini context cache skipped for %s: %s", model_to_use, type(cache_exc).__name__)
            return None

        def _call_gemini(model_to_use: str) -> str:
            from google.genai import types

            normalized_model = (
                f"models/{model_to_use}"
                if model_to_use.startswith("gemma-") and not model_to_use.startswith("models/")
                else model_to_use
            )
            cached_name = _maybe_get_context_cache(normalized_model)
            config_kwargs: dict[str, Any] = {
                "response_mime_type": "application/json",
                "response_schema": clean_response_schema,
            }
            if is_gemini_4_hydrogen(normalized_model):
                resolved_level = normalize_hydrogen_thinking_level(thinking_level_override.get())
                if hasattr(types, "ThinkingConfig"):
                    config_kwargs["thinking_config"] = types.ThinkingConfig(thinking_level=resolved_level)
                config_kwargs["max_output_tokens"] = _HYDROGEN_MAX_OUTPUT_TOKENS
            else:
                config_kwargs["temperature"] = self._caps.structured_temperature
            if cached_name:
                config_kwargs["cached_content"] = cached_name
            else:
                config_kwargs["system_instruction"] = system
            config = types.GenerateContentConfig(**config_kwargs)
            response = client.models.generate_content(
                model=normalized_model,
                contents=prompt,
                config=config,
            )
            return response.text or ""

        models_to_try = [self._model]
        if self._fallback_model:
            models_to_try.append(self._fallback_model)

        last_exc: Exception | None = None
        for idx, model_to_use in enumerate(models_to_try):
            logger.info(
                "AI request started: provider=%s, model=%s",
                self.name,
                model_to_use,
            )
            try:
                deadline = get_current_deadline()
                if deadline is not None:
                    per_call_timeout = max(1.0, deadline.per_attempt_timeout(self._timeout))
                else:
                    per_call_timeout = self._timeout
                raw_text = await asyncio.wait_for(
                    asyncio.to_thread(_call_gemini, model_to_use),
                    timeout=per_call_timeout,
                )
                if not raw_text:
                    raise AISchemaValidationError(
                        "Gemini returned empty response text",
                        provider=self.name,
                    )

                try:
                    parsed_json = extract_json(raw_text)
                except json.JSONDecodeError:
                    cleaned_text = _clean_json_markdown(raw_text)
                    parsed_json = json.loads(cleaned_text)
                result = schema.model_validate(parsed_json)

                if idx > 0:
                    logger.info(
                        "AI request completed using fallback model: provider=%s, model=%s",
                        self.name,
                        model_to_use,
                    )
                else:
                    logger.info(
                        "AI request completed: provider=%s, model=%s, status=success",
                        self.name,
                        self._model,
                    )
                return result
            except Exception as exc:
                last_exc = exc
                if idx < len(models_to_try) - 1:
                    logger.warning(
                        "Gemini model %s failed error_type=%s; trying fallback model %s",
                        model_to_use,
                        type(exc).__name__,
                        models_to_try[idx + 1],
                    )
                    continue

        # If native SDK calls fail (e.g. 503 UNAVAILABLE or schema incompatibility),
        # fall back to prompt-driven chat JSON generation.
        try:
            logger.info("Falling back to chat backend for structured generation: provider=%s", self.name)
            return await super().generate_structured(
                system=system,
                prompt=prompt,
                schema=schema,
            )
        except Exception as fallback_exc:
            logger.warning("Chat backend structured fallback failed: error_type=%s", type(fallback_exc).__name__)

        if isinstance(last_exc, TimeoutError):
            logger.warning("AI request timeout: provider=%s, model=%s", self.name, self._model)
            raise AIConnectionError(
                f"Gemini request timed out after {self._timeout}s",
                provider=self.name,
                cause=last_exc,
            ) from last_exc
        if isinstance(last_exc, (json.JSONDecodeError, ValidationError)):
            raise AISchemaValidationError(
                "Gemini output did not match the expected response schema.",
                provider=self.name,
                cause=last_exc,
            ) from last_exc
        if isinstance(last_exc, AIProviderError):
            raise last_exc
        logger.warning("AI Gemini SDK error: provider=%s error_type=%s", self.name, type(last_exc).__name__)
        raise AIProviderError(
            "Gemini API request failed.",
            provider=self.name,
            cause=last_exc,
            category="provider_failure",
        ) from last_exc
