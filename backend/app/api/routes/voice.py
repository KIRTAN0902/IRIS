"""Voice endpoints: transcribe the user's speech and speak IRIS's replies.

The phone records audio and posts it raw; replies come back as audio bytes.
A 429/503 here tells the client to fall back to the phone's own speech engines.
"""

from __future__ import annotations

import asyncio
import base64
from typing import Any

from fastapi import APIRouter, Depends, Request, Response, WebSocket, WebSocketDisconnect, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.ai import voice
from app.api.deps import current_user
from app.core.config import settings
from app.core.database import get_db
from app.core.errors import AppError
from app.core.logging import get_logger
from app.models.user import User
from app.voice.wake_word import list_input_microphones, wake_word_service
from sqlalchemy.orm import Session

logger = get_logger("iris.api.voice")

router = APIRouter(prefix="/voice", tags=["Voice"])

# Stays under Vercel's 4.5 MB request limit; about 4 minutes of Opus audio.
MAX_AUDIO_BYTES = 4 * 1024 * 1024

SUPPORTED_LIVE_LANGUAGES = ("en-IN", "en-US", "en-GB")
SUPPORTED_LIVE_VOICES = (
    "Aoede",
    "Charon",
    "Kore",
    "Fenrir",
    "Puck",
    "Leda",
    "Orus",
    "Zephyr",
    "Gacrux",
    "Umbriel",
)


def schedule_voice_turn_ingest(
    user_text: str,
    assistant_text: str,
    pending_tasks: set[asyncio.Task[Any]],
    *,
    db_factory: Any = None,
) -> asyncio.Task[Any] | None:
    """Schedule non-blocking post-turn voice ingestion into OntologyIngestionPipeline.

    Runs strictly asynchronously AFTER `turn_complete` so audio streaming and
    `audio_end_to_first_chunk_ms` incur 0 ms overhead, and drains cleanly on WS close.
    """
    u_clean = (user_text or "").strip()
    a_clean = (assistant_text or "").strip()
    if not u_clean and not a_clean:
        return None

    combined = "\n".join(
        part for part in (f"[USER] {u_clean}" if u_clean else "", f"[ASSISTANT] {a_clean}" if a_clean else "") if part
    )

    def _persist_sync() -> None:
        from app.core.database import SessionLocal
        from app.mcp.hooks import sync_interaction_to_brain

        factory = db_factory or SessionLocal
        db = factory()
        try:
            sync_interaction_to_brain(
                db,
                combined,
                source_type="iris_voice",
                source_client="iris_voice",
            )
        finally:
            db.close()

    async def _runner() -> None:
        try:
            await asyncio.to_thread(_persist_sync)
        except Exception as exc:  # noqa: BLE001
            logger.debug("voice_brain_ingest_skipped error=%s", type(exc).__name__)

    task = asyncio.create_task(_runner())
    pending_tasks.add(task)
    task.add_done_callback(pending_tasks.discard)
    return task


def _normalise_language(raw: str | None) -> str:
    """Keep live speech in a supported English variant; default to English (India)."""
    tag = (raw or "").strip().replace("_", "-")
    for candidate in SUPPORTED_LIVE_LANGUAGES:
        if tag.lower() == candidate.lower():
            return candidate
    configured = (settings.ai_voice_language or "").strip().replace("_", "-")
    for candidate in SUPPORTED_LIVE_LANGUAGES:
        if configured.lower() == candidate.lower():
            return candidate
    return "en-IN"


def _normalise_voice(raw: str | None) -> str:
    name = (raw or "").strip()
    for candidate in SUPPORTED_LIVE_VOICES:
        if name.lower() == candidate.lower():
            return candidate
    configured = (settings.ai_tts_voice or "").strip()
    for candidate in SUPPORTED_LIVE_VOICES:
        if configured.lower() == candidate.lower():
            return candidate
    return "Aoede"


def _live_language(websocket: WebSocket) -> str:
    return _normalise_language(
        websocket.query_params.get("language") or websocket.headers.get("x-iris-language")
    )


def _live_voice(websocket: WebSocket) -> str:
    return _normalise_voice(websocket.query_params.get("voice") or websocket.headers.get("x-iris-voice"))


class VoiceUnavailableError(AppError):
    status_code = 503
    code = "VOICE_UNAVAILABLE"


class VoiceRateLimitedError(AppError):
    status_code = 429
    code = "VOICE_RATE_LIMITED"


def _fail(exc: voice.VoiceError) -> AppError:
    return VoiceRateLimitedError(str(exc)) if exc.rate_limited else VoiceUnavailableError(str(exc))


class SpeakIn(BaseModel):
    text: str = Field(..., min_length=1, max_length=2000)
    voice: str | None = Field(default=None, max_length=64)


@router.get("/status")
def voice_status(_: User = Depends(current_user)) -> dict:
    """Which voice providers are configured (the client falls back when one is off)."""
    stt, tts = voice.get_speech_to_text(), voice.get_text_to_speech()
    return {
        "stt": {"enabled": stt is not None, "provider": stt.provider if stt else None, "model": stt.model if stt else None},
        "tts": {
            "enabled": tts is not None,
            "provider": tts.provider if tts else None,
            "model": tts.model if tts else None,
            "voice": _normalise_voice(settings.ai_tts_voice),
            "kokoro_available": voice.is_kokoro_available(),
        },
        "live": {
            "enabled": voice.is_live_enabled(),
            "model": settings.ai_live_model,
            "voice": _normalise_voice(settings.ai_tts_voice),
            "language": _normalise_language(settings.ai_voice_language),
            "supported_languages": list(SUPPORTED_LIVE_LANGUAGES),
            "supported_voices": list(SUPPORTED_LIVE_VOICES),
        },
    }


@router.post("/transcribe")
async def transcribe(request: Request, _: User = Depends(current_user)) -> dict:
    """Transcribe a recorded clip posted as the raw request body (Content-Type: audio/*)."""
    mime_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if not mime_type.startswith("audio/"):
        raise AppError("Send the recording as the request body with an audio/* Content-Type.")
    audio = await request.body()
    if not audio:
        raise AppError("The recording is empty.")
    if len(audio) > MAX_AUDIO_BYTES:
        raise AppError("The recording is too long. Keep it under about 4 minutes.")

    stt = voice.get_speech_to_text()
    if stt is None:
        raise VoiceUnavailableError("Speech recognition is not configured.")
    import time as _time

    t0 = _time.perf_counter()
    try:
        text = await stt.transcribe(audio, mime_type)
    except voice.VoiceError as exc:
        raise _fail(exc) from exc
    stt_ms = round((_time.perf_counter() - t0) * 1000.0, 1)
    logger.info(
        "[VOICE_TRACE] mode=TURN_CASCADE stage=stt provider=%s model=%s stt_ms=%s bytes=%s",
        stt.provider,
        stt.model,
        stt_ms,
        len(audio),
    )
    return {"text": text}


_VOICE_USER_CACHE: tuple[float, User] | None = None
_VOICE_USER_TTL_SECONDS = 60.0


def cached_voice_user(request: Request) -> User:
    """Resolve the local operator with a 60s TTL cache so /speak/stream never stalls on DB auth."""
    global _VOICE_USER_CACHE
    import time

    overrides = getattr(request.app, "dependency_overrides", None) or {}
    if current_user in overrides:
        return overrides[current_user]()

    now = time.monotonic()
    if _VOICE_USER_CACHE is not None:
        cached_at, cached_user = _VOICE_USER_CACHE
        if (now - cached_at) < _VOICE_USER_TTL_SECONDS:
            return cached_user

    from app.core.database import SessionLocal
    from app.core.security import get_current_user

    with SessionLocal() as db:
        user = get_current_user(db)
        db.expunge(user)
    _VOICE_USER_CACHE = (now, user)
    return user


@router.post("/speak")
async def speak(payload: SpeakIn, _: User = Depends(cached_voice_user)) -> Response:
    """Turn text into speech; returns the audio bytes."""
    import time as _time

    tts = voice.get_text_to_speech(voice_override=payload.voice) if payload.voice else voice.get_text_to_speech()
    if tts is None:
        raise VoiceUnavailableError("Text-to-speech is not configured.")
    t0 = _time.perf_counter()
    try:
        audio = await tts.synthesize(payload.text.strip())
    except voice.VoiceError as exc:
        raise _fail(exc) from exc
    tts_ms = round((_time.perf_counter() - t0) * 1000.0, 1)
    engine = getattr(tts, "last_engine", None) or ("LOCAL_KOKORO" if tts.provider == "local_kokoro" else "STREAM_TTS")
    model_used = getattr(tts, "last_model", None) or tts.model
    logger.info(
        "[VOICE_TRACE] mode=TTS_FALLBACK stage=speak provider=%s engine=%s model=%s voice_name=%s tts_ttfa_ms=%s bytes=%s",
        tts.provider,
        engine,
        model_used,
        payload.voice or settings.ai_tts_voice,
        tts_ms,
        len(audio.data),
    )
    return Response(
        content=audio.data,
        media_type=audio.mime_type,
        headers={
            "Cache-Control": "no-store",
            "X-Voice-Engine": engine,
            "X-Voice-Model": model_used,
            "X-TTS-TTFA-Ms": str(tts_ms),
        },
    )


@router.post("/speak/stream")
async def speak_stream(payload: SpeakIn, _: User = Depends(cached_voice_user)) -> Response:
    """Stream speech as raw 16-bit mono PCM (rate in ``X-Sample-Rate``) while it is generated.

    The first chunk is fetched before responding, so rate limits and outages
    still come back as 429/503 and the client can fall back.
    """
    import time as _time

    tts = voice.get_text_to_speech(voice_override=payload.voice) if payload.voice else voice.get_text_to_speech()
    if tts is None:
        raise VoiceUnavailableError("Text-to-speech is not configured.")
    if not tts.stream_rate:
        raise VoiceUnavailableError("This text-to-speech provider does not stream.")
    t0 = _time.perf_counter()
    chunks = tts.stream(payload.text.strip())
    try:
        first = await anext(chunks)
    except StopAsyncIteration as exc:
        raise VoiceUnavailableError("Speech synthesis returned no audio.") from exc
    except voice.VoiceError as exc:
        raise _fail(exc) from exc

    tts_ttfa_ms = round((_time.perf_counter() - t0) * 1000.0, 1)
    engine = getattr(tts, "last_engine", None) or ("LOCAL_KOKORO" if tts.provider == "local_kokoro" else "STREAM_TTS")
    model_used = getattr(tts, "last_model", None) or tts.model
    logger.info(
        "[VOICE_TRACE] mode=TTS_FALLBACK stage=speak_stream provider=%s engine=%s model=%s voice_name=%s tts_ttfa_ms=%s first_bytes=%s",
        tts.provider,
        engine,
        model_used,
        payload.voice or settings.ai_tts_voice,
        tts_ttfa_ms,
        len(first),
    )

    async def body():
        yield first
        try:
            async for chunk in chunks:
                yield chunk
        except voice.VoiceError:
            return  # the client plays what arrived

    return StreamingResponse(
        body(),
        media_type="application/octet-stream",
        headers={
            "X-Sample-Rate": str(tts.stream_rate),
            "X-Voice-Engine": engine,
            "X-Voice-Model": model_used,
            "X-TTS-TTFA-Ms": str(tts_ttfa_ms),
            "Cache-Control": "no-store",
        },
    )


def _resolve_live_model_chain() -> list[str]:
    """Return ordered Gemini Live models to try on WS handshake (primary -> fallbacks)."""
    from app.ai.providers.gemini import is_paid_only_gemini_model

    raw_primary = (settings.ai_live_model or "gemini-4-live").strip()
    raw_fallbacks = (getattr(settings, "ai_live_fallback_models", "gemini-3.8-live") or "").strip()
    candidates: list[str] = []
    for chunk in (raw_primary, raw_fallbacks):
        for item in chunk.split(","):
            m = item.strip()
            if m and not is_paid_only_gemini_model(m) and m not in candidates:
                candidates.append(m)
    if "gemini-3.8-live" not in candidates:
        candidates.append("gemini-3.8-live")
    return candidates or ["gemini-4-live", "gemini-3.8-live"]


def _classify_live_error(exc: Exception) -> tuple[str, int, str, int | None]:
    """Classify an upstream Gemini Live error into (status, ws_close_code, message, retry_after_s)."""
    import re as _re_err

    raw = f"{type(exc).__name__}: {exc}"
    low = raw.lower()
    status_code = getattr(exc, "code", None) or getattr(exc, "status_code", None)

    retry_after_s: int | None = None
    m_retry = _re_err.search(r"retry[\s_-]*(?:after|in)?[\s:=]*(\d+)\s*s?", low)
    if m_retry:
        try:
            retry_after_s = max(1, min(120, int(m_retry.group(1))))
        except ValueError:
            retry_after_s = None

    is_hard_quota = any(
        tok in low
        for tok in (
            "limit: 0",
            "daily limit",
            "free tier quota",
            "free_tier",
            "quota exceeded",
            "billing",
            "exhausted your quota",
            "quota_exhausted",
        )
    ) or (
        "resource_exhausted" in low
        and not any(tok in low for tok in ("per minute", "tpm", "rpm", "burst", "try again"))
    ) or (
        status_code == 1008 and any(tok in low for tok in ("quota", "billing", "exhausted"))
    )
    if is_hard_quota:
        return (
            "quota_exhausted",
            4402,
            "Free voice quota reached — continue in text chat.",
            None,
        )

    is_rate_limited = (
        status_code in (429, 1013)
        or any(
            tok in low
            for tok in (
                "429",
                "rate limit",
                "rate_limit",
                "too many requests",
                "tpm",
                "per minute",
                "1013",
                "try again later",
                "resource_exhausted",
            )
        )
    )
    if is_rate_limited:
        return (
            "rate_limited",
            4429,
            "Voice rate limit hit — cooling down briefly.",
            retry_after_s or 15,
        )

    return ("error", status.WS_1011_INTERNAL_ERROR, str(exc), None)


class _RollingTpmTracker:
    """Tracks rolling 60-second Gemini Live token usage against the 65,000 TPM free ceiling."""

    def __init__(self, *, limit: int = 65_000, window_seconds: float = 60.0) -> None:
        self.limit = limit
        self.window_seconds = window_seconds
        self._samples: list[tuple[float, int]] = []
        self._warned_this_window = False

    def add(self, tokens: int, now: float | None = None) -> tuple[int, bool]:
        import time as _t

        ts = now if now is not None else _t.monotonic()
        if tokens > 0:
            self._samples.append((ts, int(tokens)))
        cutoff = ts - self.window_seconds
        self._samples = [(t, c) for t, c in self._samples if t >= cutoff]
        total = sum(c for _, c in self._samples)
        threshold = int(self.limit * 0.85)
        should_warn = total >= threshold and not self._warned_this_window
        if total >= threshold:
            self._warned_this_window = True
        elif total < int(self.limit * 0.65):
            self._warned_this_window = False
        return total, should_warn


def _resolve_or_create_voice_conversation_sync(
    user_id: int,
    conversation_id: int | None,
    *,
    db_factory: Any = None,
) -> int | None:
    """Resolve an existing AIConversation or create one for Voice <-> Text continuity."""
    from app.core.database import SessionLocal
    from app.models.ai_conversation import AIConversation

    factory = db_factory or SessionLocal
    db = factory()
    try:
        if conversation_id:
            existing = (
                db.query(AIConversation)
                .filter(AIConversation.id == conversation_id, AIConversation.user_id == user_id)
                .first()
            )
            if existing is not None:
                return int(existing.id)
        conv = AIConversation(user_id=user_id, title="Voice conversation")
        db.add(conv)
        db.commit()
        db.refresh(conv)
        return int(conv.id)
    except Exception as exc:  # noqa: BLE001
        logger.debug("voice_conversation_init_skipped error=%s", type(exc).__name__)
        try:
            db.rollback()
        except Exception:
            pass
        return None
    finally:
        db.close()


def _load_recent_conversation_messages_sync(
    conversation_id: int | None,
    *,
    limit: int = 6,
    db_factory: Any = None,
) -> list[dict[str, str]]:
    """Fetch the most recent messages of an existing conversation in chronological order."""
    if not conversation_id:
        return []
    from app.core.database import SessionLocal
    from app.models.ai_conversation import AIMessage

    factory = db_factory or SessionLocal
    db = factory()
    try:
        rows = (
            db.query(AIMessage)
            .filter(AIMessage.conversation_id == conversation_id)
            .order_by(AIMessage.id.desc())
            .limit(max(1, int(limit)))
            .all()
        )
        rows.reverse()
        return [
            {
                "role": m.role.value if hasattr(m.role, "value") else str(m.role),
                "content": str(m.content or ""),
            }
            for m in rows
            if (m.content or "").strip()
        ]
    except Exception as exc:  # noqa: BLE001
        logger.debug("voice_history_load_skipped error=%s", type(exc).__name__)
        return []
    finally:
        db.close()


def schedule_voice_chat_mirror(
    conversation_id: int | None,
    user_text: str,
    assistant_text: str,
    pending_tasks: set[asyncio.Task[Any]],
    *,
    actions_taken: list[dict[str, Any]] | None = None,
    db_factory: Any = None,
) -> asyncio.Task[Any] | None:
    """Mirror finalized Live voice turns into AIConversation/AIMessage asynchronously."""
    u_clean = (user_text or "").strip()
    a_clean = (assistant_text or "").strip()
    actions_list = list(actions_taken or [])
    if not conversation_id or (not u_clean and not a_clean and not actions_list):
        return None

    def _persist_sync() -> None:
        from app.core.database import SessionLocal
        from app.core.egress_safety import egress_redact
        from app.models.ai_conversation import AIConversation, AIMessage
        from app.models.enums import AIRole
        from app.services.event_bus import domains_for_tool, emit_state_changed

        factory = db_factory or SessionLocal
        db = factory()
        try:
            conv = db.query(AIConversation).filter(AIConversation.id == conversation_id).first()
            if conv is None:
                return
            if u_clean:
                if conv.title == "Voice conversation":
                    conv.title = u_clean[:80]
                db.add(
                    AIMessage(
                        conversation_id=conversation_id,
                        role=AIRole.USER.value,
                        content=u_clean,
                        metadata_json={"source": "iris_voice_live"},
                    )
                )
            if a_clean or actions_list:
                meta: dict[str, Any] = {"source": "iris_voice_live"}
                if actions_list:
                    meta["actions_taken"] = egress_redact(actions_list)
                db.add(
                    AIMessage(
                        conversation_id=conversation_id,
                        role=AIRole.ASSISTANT.value,
                        content=a_clean,
                        metadata_json=meta,
                    )
                )
            db.commit()
            touched_domains = ["chat"]
            for act in actions_list:
                touched_domains.extend(domains_for_tool(str(act.get("tool_name") or "")))
            emit_state_changed(
                touched_domains,
                conversation_id=conversation_id,
                source="voice_live",
                summary=(a_clean or u_clean)[:160],
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("voice_chat_mirror_skipped error=%s", type(exc).__name__)
            try:
                db.rollback()
            except Exception:
                pass
        finally:
            db.close()

    async def _runner() -> None:
        await asyncio.to_thread(_persist_sync)

    task = asyncio.create_task(_runner())
    pending_tasks.add(task)
    task.add_done_callback(pending_tasks.discard)
    return task


def schedule_voice_telemetry(
    *,
    model_name: str,
    latency_ms: float,
    tokens_in: int | None,
    tokens_out: int | None,
    tool_schema_count: int,
    tpm_used: int,
    pending_tasks: set[asyncio.Task[Any]],
    vad_to_audio_end_ms: float | None = None,
    audio_end_to_first_audio_ms: float | None = None,
    tool_call_ms: float | None = None,
    db_factory: Any = None,
) -> asyncio.Task[Any] | None:
    """Record non-blocking 3-point voice_turn latency telemetry via TelemetryService."""

    def _record_sync() -> None:
        from app.core.database import SessionLocal
        from app.services.telemetry import default_telemetry_service

        factory = db_factory or SessionLocal
        db = factory()
        try:
            meta: dict[str, Any] = {
                "mode": "LIVE_WS",
                "tpm_used": int(tpm_used),
            }
            if vad_to_audio_end_ms is not None:
                meta["vad_to_audio_end_ms"] = round(max(0.0, float(vad_to_audio_end_ms)), 1)
            if audio_end_to_first_audio_ms is not None:
                meta["audio_end_to_first_audio_ms"] = round(max(0.0, float(audio_end_to_first_audio_ms)), 1)
            if tool_call_ms is not None:
                meta["tool_call_ms"] = round(max(0.0, float(tool_call_ms)), 1)
            default_telemetry_service.record_event(
                db,
                event_type="voice_turn",
                name=model_name,
                latency_ms=latency_ms,
                success=True,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                tool_schema_count=tool_schema_count,
                meta=meta,
            )
        except Exception:
            pass
        finally:
            db.close()

    async def _runner() -> None:
        await asyncio.to_thread(_record_sync)

    task = asyncio.create_task(_runner())
    pending_tasks.add(task)
    task.add_done_callback(pending_tasks.discard)
    return task


def _build_live_connect_config(
    *,
    language: str,
    voice_name: str,
    system_instruction: str,
    tools_list: list,
    model_name: str | None = None,
    resumption_handle: str | None = None,
):
    """Build Gemini Live config with Hybrid VAD, LOW thinking, 18k->9k compression, and session resumption."""
    from google.genai import types

    kwargs: dict = {
        "response_modalities": ["AUDIO"],
        "speech_config": types.SpeechConfig(
            language_code=language,
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice_name)
            ),
        ),
        "system_instruction": types.Content(parts=[types.Part.from_text(text=system_instruction)]),
        "tools": tools_list,
    }
    if hasattr(types, "RealtimeInputConfig") and hasattr(types, "AutomaticActivityDetection"):
        aad_kwargs: dict = {
            "silence_duration_ms": 350,
            "prefix_padding_ms": 100,
        }
        if hasattr(types, "StartSensitivity"):
            aad_kwargs["start_of_speech_sensitivity"] = types.StartSensitivity.START_SENSITIVITY_HIGH
        if hasattr(types, "EndSensitivity"):
            aad_kwargs["end_of_speech_sensitivity"] = types.EndSensitivity.END_SENSITIVITY_HIGH
        rt_kwargs: dict = {
            "automatic_activity_detection": types.AutomaticActivityDetection(**aad_kwargs),
        }
        if hasattr(types, "ActivityHandling"):
            rt_kwargs["activity_handling"] = types.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS
        kwargs["realtime_input_config"] = types.RealtimeInputConfig(**rt_kwargs)
    if hasattr(types, "AudioTranscriptionConfig"):
        kwargs["output_audio_transcription"] = types.AudioTranscriptionConfig()
        kwargs["input_audio_transcription"] = types.AudioTranscriptionConfig()
    if hasattr(types, "ContextWindowCompressionConfig") and hasattr(types, "SlidingWindow"):
        kwargs["context_window_compression"] = types.ContextWindowCompressionConfig(
            trigger_tokens=18_000,
            sliding_window=types.SlidingWindow(target_tokens=9_000),
        )
    if hasattr(types, "SessionResumptionConfig"):
        # Note: transparent=True and explicit_vad_signal=True are Vertex-only; omit on AI Studio.
        sr_kwargs = {"handle": resumption_handle} if resumption_handle else {}
        kwargs["session_resumption"] = types.SessionResumptionConfig(**sr_kwargs)

    # Default gemini-4-live to LOW thinking with include_thoughts=False for snappy TTFA + tool intelligence.
    live_tl = (getattr(settings, "ai_live_thinking_level", "low") or "").strip().lower()
    if (
        live_tl
        and model_name
        and "gemini-4-live" in model_name.lower()
        and hasattr(types, "ThinkingConfig")
    ):
        tl_map = {}
        if hasattr(types, "ThinkingLevel"):
            tl_map = {
                "minimal": types.ThinkingLevel.MINIMAL,
                "low": types.ThinkingLevel.LOW,
                "medium": types.ThinkingLevel.MEDIUM,
                "high": types.ThinkingLevel.HIGH,
            }
        resolved_tl = tl_map.get(live_tl, live_tl.upper())
        kwargs["thinking_config"] = types.ThinkingConfig(
            thinking_level=resolved_tl,
            include_thoughts=False,
        )
    return types.LiveConnectConfig(**kwargs)


_LIVE_CONTEXT_CACHE: tuple[float, tuple[User | None, str, str, str]] | None = None
_LIVE_CONTEXT_TTL_SECONDS = 60.0


def _load_live_voice_context(*, force_refresh: bool = False) -> tuple[User | None, str, str, str]:
    """Load user, Standing Operator Profile, personal model, and situation snapshot synchronously in a worker thread.

    Cached for 60s so opening WS /api/voice/live never stalls on remote Postgres queries.
    """
    global _LIVE_CONTEXT_CACHE
    import os
    import time

    in_pytest = "PYTEST_CURRENT_TEST" in os.environ
    now = time.monotonic()
    if not force_refresh and not in_pytest and _LIVE_CONTEXT_CACHE is not None:
        cached_at, cached_val = _LIVE_CONTEXT_CACHE
        if (now - cached_at) < _LIVE_CONTEXT_TTL_SECONDS and cached_val[0] is not None:
            return cached_val

    from app.core.database import SessionLocal
    from app.core.security import get_current_user
    from app.intelligence.personal_model import build_personal_model, render_personal_model
    from app.intelligence.situation import build_situation, render_situation
    from app.knowledge.profile import get_standing_operator_profile

    user_name = "Kirtan"
    situation_text = ""
    pm_text = ""
    user: User | None = None
    with SessionLocal() as db:
        user = get_current_user(db)
        if user:
            db.expunge(user)
            user_name = user.name or "Kirtan"
            standing_profile = ""
            try:
                standing_profile = get_standing_operator_profile(
                    db, user.id, principal="iris_core", max_tokens=400
                )
            except Exception:
                standing_profile = ""
            sit = build_situation(db, user)
            situation_text = render_situation(sit, detail="compact")
            pm = build_personal_model(db, user)
            compact_pm = render_personal_model(pm, detail="compact", include_standing_profile=False) or ""
            if len(compact_pm) > 1200:
                compact_pm = compact_pm[:1197].rstrip() + "..."
            brain_v2_context = ""
            try:
                from app.agent.tools.brain import render_brain_v2_context_pack

                brain_v2_context = render_brain_v2_context_pack(
                    db,
                    max_chars=1200,
                    include_preferences=True,
                )
            except Exception:
                brain_v2_context = ""
            pm_parts = [p for p in (brain_v2_context, standing_profile, compact_pm) if p]
            pm_text = "\n\n".join(pm_parts).strip()
            try:
                from app.computer.app_registry import get_top_apps_summary

                top_apps = get_top_apps_summary(limit=15)
                if top_apps:
                    situation_text = f"{situation_text}\n{top_apps}".strip() if situation_text else top_apps
            except Exception:
                pass
    result = (user, user_name, pm_text, situation_text)
    if user is not None:
        _LIVE_CONTEXT_CACHE = (now, result)
    return result


@router.websocket("/live")
async def voice_live_websocket(
    websocket: WebSocket,
):
    """Bidirectional full-duplex conversational audio streaming with Gemini 3.8 Live."""
    from app.core.security import accept_authenticated_websocket

    if not await accept_authenticated_websocket(websocket):
        return
    if not voice.is_live_enabled():
        await websocket.send_json({"type": "error", "message": "Gemini Live is not configured or disabled."})
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    active_brain_tasks: set[asyncio.Task[Any]] = set()
    try:
        import time as _time
        from google.genai import types
        from app.core.database import SessionLocal

        ws_start_ts = _time.perf_counter()
        language = _live_language(websocket)
        voice_name = _live_voice(websocket)
        raw_rate = websocket.query_params.get("input_rate") or "16000"
        input_rate = 16000 if str(raw_rate) not in ("16000", "24000") else int(raw_rate)
        language_label = "English (India)" if language == "en-IN" else f"English ({language})"

        user: User | None = None
        user_name = "Kirtan"
        situation_text = ""
        pm_text = ""
        t_ctx = _time.perf_counter()
        try:
            user, user_name, pm_text, situation_text = await asyncio.to_thread(_load_live_voice_context)
        except Exception as exc:
            logger.warning("Failed to render situation for voice live: %s", exc)
        context_load_ms = round((_time.perf_counter() - t_ctx) * 1000.0, 1)

        if user is None:
            await websocket.send_json({"type": "error", "message": "Unable to initialize operator session."})
            await websocket.close(code=status.WS_1011_INTERNAL_ERROR)
            return

        from app.agent.agent import IRIS_CORE_PERSONA

        client = voice.get_genai_client()
        system_instruction = (
            f"{IRIS_CORE_PERSONA.format(user_name=user_name)}\n"
            f"Language: {language_label}. Always reply in clear, natural English (Indian English for en-IN); never switch languages unless asked.\n"
            "Voice style: Speak naturally using contractions in 1-2 crisp sentences. Never read markdown, bullets, UUIDs, code symbols, or filler. Ground answers in the real context below.\n"
            "Spoken progress cues: For direct answers or instant tools (launch_app, resolve_pending_approval), reply immediately in 1-2 spoken sentences with zero preamble. "
            "ONLY when calling a slower or multi-step tool (query_brain, get_today_overview, web_research, capture_and_explain_screen, execute_action_batch, dispatch_autonomous_task), "
            "speak one 3-5 word progress cue (e.g. 'Checking your schedule...', 'Looking at your screen...') while the tool runs asynchronously.\n"
            "Tool rules:\n"
            "- Today's schedule, pending tasks, reminders, or briefing -> call get_today_overview() in ONE call.\n"
            "- Project plans, tech stacks, past decisions, or memory lookups -> call query_brain(query, project?). Saving/updating memory -> call curate_knowledge(title, summary, node_type, project?).\n"
            "- Explaining what is currently on the Windows screen -> call capture_and_explain_screen(question) on demand.\n"
            "- Single app launch (e.g. 'open YouTube', 'open Notepad', 'open VS Code') -> call run_iris_action(domain='device', action='launch_app', params_json='{\"app_name\": \"...\"}') directly.\n"
            "- Goals, projects, schedule writes, finance, diary, habits, workouts, Gmail, Drive, Brain status/archive preview, or ingest_link -> call run_iris_action(domain, action, params_json) directly with zero extra LLM delay.\n"
            "- Navigating the IRIS UI (e.g. 'open finance', 'show tasks', 'open 3D brain observatory', 'open agy drawer') -> call navigate_iris_ui(destination, tab?, focus?).\n"
            "- Complex or open-ended Windows laptop/desktop/browser/file work -> call dispatch_autonomous_task(goal, context) asynchronously.\n"
            "- [IRIS STATUS] or [Pending approval] prompts -> ask verbal yes/no confirmation, then call resolve_pending_approval(approval_token, approved).\n"
            "- Live web questions or reading a URL -> call web_research(mode='search'|'read_url', query=..., url=...).\n"
            "- Setting, listing, snoozing, or completing reminders -> call manage_reminders(action=..., title=..., in_minutes=... | due_at=...).\n"
            "- Creating, listing, or completing daily tasks -> call manage_daily_tasks(action=..., title=...).\n\n"
            f"{pm_text}\n\n"
            f"{situation_text}\n"
        )

        from app.ai.voice_bridge import UnifiedVoiceBridge
        from app.services.screen_perception_service import screen_perception_service

        bridge = UnifiedVoiceBridge(SessionLocal, user, websocket)
        tools_list = bridge.get_live_tools(client)
        tool_schema_count = len(tools_list[0].function_declarations) if tools_list and tools_list[0].function_declarations else 0

        raw_conv_id = websocket.query_params.get("conversation_id")
        requested_conv_id = int(raw_conv_id) if (raw_conv_id and raw_conv_id.isdigit()) else None
        active_conversation_id = await asyncio.to_thread(
            _resolve_or_create_voice_conversation_sync,
            user.id,
            requested_conv_id,
        )
        bridge.set_conversation_id(active_conversation_id)
        try:
            from app.services.approval_broker import approval_broker

            approval_broker.set_event_loop(asyncio.get_running_loop())
        except Exception:
            pass

        from contextlib import AsyncExitStack

        model_chain = _resolve_live_model_chain()
        resumption_state: dict[str, Any] = {
            "handle": None,
            "go_away_requested": False,
        }
        tpm_tracker = _RollingTpmTracker(limit=65_000, window_seconds=60.0)
        barge_in_state: dict[str, bool] = {"drop_stale_audio": False}
        ready_sent = False
        turn_trace: dict[str, float | int | None] = {
            "last_input_ts": None,
            "first_chunk_ts": None,
            "vad_to_audio_end_ms": None,
            "tool_call_ms": 0.0,
            "pcm_bytes_out": 0,
            "turn_num": 0,
            "last_tokens_in": None,
            "last_tokens_out": None,
        }

        while True:
            resumption_state["go_away_requested"] = False
            async with AsyncExitStack() as stack:
                session = None
                model_name = model_chain[0]
                gemini_connect_ms = 0.0
                last_connect_exc: Exception | None = None
                for idx, cand_model in enumerate(model_chain):
                    live_config = _build_live_connect_config(
                        language=language,
                        voice_name=voice_name,
                        system_instruction=system_instruction,
                        tools_list=tools_list,
                        model_name=cand_model,
                        resumption_handle=resumption_state.get("handle"),
                    )
                    t_live_conn = _time.perf_counter()
                    try:
                        session = await stack.enter_async_context(
                            client.aio.live.connect(model=cand_model, config=live_config)
                        )
                        model_name = cand_model
                        gemini_connect_ms = round((_time.perf_counter() - t_live_conn) * 1000.0, 1)
                        break
                    except Exception as conn_exc:
                        last_connect_exc = conn_exc
                        err_status, _, _, _ = _classify_live_error(conn_exc)
                        if err_status in ("rate_limited", "quota_exhausted"):
                            raise
                        if idx < len(model_chain) - 1:
                            next_model = model_chain[idx + 1]
                            logger.warning(
                                "[VOICE_TRACE] mode=LIVE_WS event=live_model_failover from=%s to=%s reason=%s",
                                cand_model,
                                next_model,
                                f"{type(conn_exc).__name__}: {conn_exc}",
                            )
                            continue
                        raise
                if session is None:
                    raise last_connect_exc or RuntimeError("Failed to establish Gemini Live session.")
                ws_connect_ms = round((_time.perf_counter() - ws_start_ts) * 1000.0, 1)
                bridge.attach_live_session(session)
                from app.services.live_session_registry import live_session_registry

                live_session_registry.register(
                    active_conversation_id,
                    session,
                    bridge._live_send_lock,
                    websocket,
                )
                if not resumption_state.get("handle") and active_conversation_id and not ready_sent:
                    prior_msgs = await asyncio.to_thread(
                        _load_recent_conversation_messages_sync,
                        active_conversation_id,
                        limit=6,
                    )
                    if prior_msgs:
                        await live_session_registry.seed_history_turns(
                            session,
                            bridge._live_send_lock,
                            prior_msgs,
                            max_chars=2000,
                        )
                logger.info(
                    "[VOICE_TRACE] mode=LIVE_WS event=ready model=%s voice_name=%s context_load_ms=%s gemini_connect_ms=%s ws_connect_ms=%s input_rate=%s resumed=%s",
                    model_name,
                    voice_name,
                    context_load_ms,
                    gemini_connect_ms,
                    ws_connect_ms,
                    input_rate,
                    bool(resumption_state.get("handle")),
                )
                if not ready_sent:
                    ready_sent = True
                    await websocket.send_json({
                        "type": "ready",
                        "model": model_name,
                        "voice": voice_name,
                        "language": language,
                        "sample_rate": 24000,
                        "input_rate": input_rate,
                        "engine": "LIVE",
                        "ws_connect_ms": ws_connect_ms,
                        "context_load_ms": context_load_ms,
                        "gemini_connect_ms": gemini_connect_ms,
                        "conversation_id": active_conversation_id,
                    })

                vision_state: dict[str, Any] = {
                    "last_hash": None,
                    "last_sent_ts": 0.0,
                    "watch_task": None,
                }

                async def _maybe_send_live_vision_frame(
                    *,
                    max_dim: int = 1024,
                    quality: int = 72,
                    force_after_seconds: float = 15.0,
                    source: str = "on_turn",
                ) -> bool:
                    from app.computer.screen_perception import capture_live_frame_jpeg

                    try:
                        jpeg_bytes, frame_hash, meta = await asyncio.to_thread(
                            capture_live_frame_jpeg,
                            max_dim=max_dim,
                            quality=quality,
                        )
                    except Exception as exc:
                        logger.debug("Smart vision capture skipped: %s", exc)
                        return False

                    if not jpeg_bytes:
                        return False

                    now_mono = _time.monotonic()
                    unchanged = (
                        frame_hash
                        and frame_hash == vision_state["last_hash"]
                        and (now_mono - float(vision_state["last_sent_ts"] or 0.0)) <= force_after_seconds
                    )
                    if unchanged:
                        return False

                    await session.send_realtime_input(
                        video=types.Blob(data=jpeg_bytes, mime_type="image/jpeg")
                    )
                    vision_state["last_hash"] = frame_hash
                    vision_state["last_sent_ts"] = now_mono
                    logger.info(
                        "[VOICE_TRACE] mode=LIVE_WS event=smart_vision source=%s vision_capture_ms=%s vision_frame_bytes=%s window=%s",
                        source,
                        meta.get("capture_ms"),
                        len(jpeg_bytes),
                        (meta.get("window_title") or "")[:60],
                    )
                    return True

                async def _screen_watch_loop() -> None:
                    try:
                        while True:
                            await _maybe_send_live_vision_frame(
                                max_dim=768,
                                quality=65,
                                force_after_seconds=15.0,
                                source="screen_watch",
                            )
                            await asyncio.sleep(1.0)
                    except asyncio.CancelledError:
                        return
                    except Exception as exc:
                        logger.debug("Screen watch loop stopped: %s", exc)

                async def _set_screen_watch(enabled: bool) -> None:
                    existing = vision_state.get("watch_task")
                    if not enabled:
                        if existing is not None and not existing.done():
                            existing.cancel()
                            await asyncio.gather(existing, return_exceptions=True)
                        vision_state["watch_task"] = None
                        return
                    if existing is None or existing.done():
                        vision_state["watch_task"] = asyncio.create_task(_screen_watch_loop())

                bridge._screen_watch_callback = _set_screen_watch

                async def client_to_gemini():
                    import json

                    while True:
                        msg = await websocket.receive()
                        if msg.get("type") == "websocket.disconnect":
                            logger.info("[VOICE_TRACE] mode=LIVE_WS event=disconnect code=%s", msg.get("code"))
                            break
                        if "bytes" in msg and msg["bytes"]:
                            turn_trace["last_input_ts"] = _time.perf_counter()
                            # Raw 16-bit mono PCM chunk from microphone
                            await session.send_realtime_input(
                                audio=types.Blob(data=msg["bytes"], mime_type=f"audio/pcm;rate={input_rate}")
                            )
                        elif "text" in msg and msg["text"]:
                            try:
                                payload = json.loads(msg["text"])
                            except Exception:
                                payload = {"type": "text", "text": msg["text"]}
                            p_type = payload.get("type", "text")
                            if p_type == "audio":
                                turn_trace["last_input_ts"] = _time.perf_counter()
                                raw = base64.b64decode(payload.get("data", ""))
                                rate = payload.get("rate", 24000)
                                await session.send_realtime_input(
                                    audio=types.Blob(data=raw, mime_type=f"audio/pcm;rate={rate}")
                                )
                            elif p_type in ("text", "text_input"):
                                text = payload.get("text", "").strip()
                                if text:
                                    barge_in_state["drop_stale_audio"] = False
                                    turn_trace["last_input_ts"] = _time.perf_counter()
                                    turn_trace["first_chunk_ts"] = None
                                    turn_trace["vad_to_audio_end_ms"] = None
                                    turn_trace["tool_call_ms"] = 0.0
                                    turn_trace["pcm_bytes_out"] = 0
                                    async with bridge._live_send_lock:
                                        await session.send_client_content(
                                            turns=[types.Content(role="user", parts=[types.Part.from_text(text=text)])],
                                            turn_complete=True,
                                        )
                            elif p_type == "audio_stream_end":
                                barge_in_state["drop_stale_audio"] = False
                                turn_trace["last_input_ts"] = _time.perf_counter()
                                raw_vad = payload.get("vad_to_audio_end_ms")
                                if isinstance(raw_vad, (int, float)) and raw_vad >= 0:
                                    turn_trace["vad_to_audio_end_ms"] = round(float(raw_vad), 1)
                                if getattr(settings, "ai_live_smart_vision", False):
                                    try:
                                        await _maybe_send_live_vision_frame(
                                            max_dim=1024,
                                            quality=72,
                                            force_after_seconds=15.0,
                                            source="on_turn",
                                        )
                                    except Exception as vision_exc:
                                        logger.debug("Smart On-Turn Vision send failed: %s", vision_exc)
                                try:
                                    await session.send_realtime_input(audio_stream_end=True)
                                except Exception:
                                    async with bridge._live_send_lock:
                                        await session.send_client_content(turns=[], turn_complete=True)
                            elif p_type == "end_of_turn":
                                barge_in_state["drop_stale_audio"] = False
                                turn_trace["last_input_ts"] = _time.perf_counter()
                                async with bridge._live_send_lock:
                                    await session.send_client_content(turns=[], turn_complete=True)
                            elif p_type == "screen_capture_response":
                                screen_perception_service.complete_capture_future(payload)
                            elif p_type == "interrupt":
                                # Native START_OF_ACTIVITY_INTERRUPTS handles server barge-in while AAD is active.
                                # Locally drop any in-flight stale audio chunks until server ack or next turn.
                                barge_in_state["drop_stale_audio"] = True
                            elif p_type == "ping":
                                await websocket.send_json({"type": "pong"})

                active_tool_tasks: set[asyncio.Task] = set()
                turn_user_chunks: list[str] = []
                turn_assistant_chunks: list[str] = []
                turn_actions: list[dict[str, Any]] = []

                _SILENT_INTERNAL_LIVE_TOOLS = frozenset({"set_screen_watch", "set_handsfree_mode"})

                async def _run_tool_and_respond(fc) -> None:
                    from app.core.egress_safety import egress_redact
                    from app.services.event_bus import domains_for_tool, emit_state_changed

                    logger.info("Gemini Live tool call received: %s with args: %s", fc.name, fc.args)
                    emit_tool_chip = fc.name not in _SILENT_INTERNAL_LIVE_TOOLS
                    call_id = str(getattr(fc, "id", None) or f"{fc.name}_{int(_time.time() * 1000)}")
                    if emit_tool_chip:
                        try:
                            await websocket.send_json({
                                "type": "tool_event",
                                "status": "start",
                                "tool": fc.name,
                                "call_id": call_id,
                            })
                        except Exception:
                            pass
                    t_tool = _time.perf_counter()
                    is_error = False
                    try:
                        res_val = await bridge.dispatch_tool_call(fc.name, fc.args or {})
                    except Exception as err:
                        is_error = True
                        logger.exception("Error executing Live tool %s: %s", fc.name, err)
                        res_val = f"Error executing {fc.name}: {err}"
                    tc_ms = round((_time.perf_counter() - t_tool) * 1000.0, 1)
                    turn_trace["tool_call_ms"] = float(turn_trace.get("tool_call_ms") or 0.0) + tc_ms
                    logger.info("[VOICE_TRACE] mode=LIVE_WS event=tool_call tool=%s tool_call_ms=%s", fc.name, tc_ms)

                    if isinstance(res_val, dict):
                        raw_summary = (
                            res_val.get("summary")
                            or res_val.get("message")
                            or res_val.get("result")
                            or res_val.get("error")
                            or fc.name
                        )
                    else:
                        raw_summary = str(res_val or fc.name)
                    short_summary = str(egress_redact(str(raw_summary))).strip()[:180]
                    if emit_tool_chip:
                        turn_actions.append({
                            "tool_name": fc.name,
                            "success": not is_error,
                            "summary": short_summary,
                        })
                        try:
                            await websocket.send_json({
                                "type": "tool_event",
                                "status": "done",
                                "tool": fc.name,
                                "call_id": call_id,
                                "ok": not is_error,
                                "summary": short_summary,
                            })
                        except Exception:
                            pass
                    if not is_error:
                        affected_domains = domains_for_tool(fc.name)
                        if affected_domains:
                            emit_state_changed(
                                affected_domains,
                                conversation_id=active_conversation_id,
                                source="voice_live",
                                summary=short_summary,
                            )

                    fr_kwargs: dict = {
                        "name": fc.name,
                        "id": fc.id,
                        "response": res_val if isinstance(res_val, dict) else {"result": res_val},
                    }
                    if fc.name in bridge.NON_BLOCKING_TOOLS and hasattr(types, "FunctionResponseScheduling"):
                        if is_error or (isinstance(res_val, str) and res_val.startswith("Error")):
                            fr_kwargs["scheduling"] = types.FunctionResponseScheduling.INTERRUPT
                        elif isinstance(res_val, dict) and res_val.get("silent"):
                            fr_kwargs["scheduling"] = types.FunctionResponseScheduling.SILENT
                        else:
                            fr_kwargs["scheduling"] = types.FunctionResponseScheduling.WHEN_IDLE
                    try:
                        await session.send_tool_response(function_responses=[types.FunctionResponse(**fr_kwargs)])
                    except Exception as e:
                        logger.exception("Failed to send tool response to Gemini Live: %s", e)

                async def gemini_to_client():
                    async for response in session.receive():
                        # 1. Session resumption handle capture
                        sru = getattr(response, "session_resumption_update", None)
                        if sru is not None:
                            new_handle = getattr(sru, "new_handle", None)
                            if new_handle:
                                resumption_state["handle"] = str(new_handle)

                        # 2. Rolling 60-second TPM tracking from usage_metadata
                        usage = getattr(response, "usage_metadata", None)
                        if usage is not None:
                            tok_in = getattr(usage, "prompt_token_count", None)
                            tok_out = getattr(usage, "response_token_count", None)
                            tok_total = getattr(usage, "total_token_count", None)
                            if tok_total is None and (tok_in is not None or tok_out is not None):
                                tok_total = int(tok_in or 0) + int(tok_out or 0)
                            if tok_in is not None:
                                turn_trace["last_tokens_in"] = int(tok_in)
                            if tok_out is not None:
                                turn_trace["last_tokens_out"] = int(tok_out)
                            if tok_total:
                                tpm_used, should_warn = tpm_tracker.add(int(tok_total))
                                if should_warn:
                                    await websocket.send_json({
                                        "type": "voice_status",
                                        "status": "tpm_warning",
                                        "tpm_used": tpm_used,
                                        "tpm_limit": tpm_tracker.limit,
                                        "message": "Approaching free voice rate limit (85% TPM).",
                                    })

                        # 3. Transparent upstream rollover on go_away (15-min boundary)
                        go_away = getattr(response, "go_away", None)
                        if go_away is not None:
                            logger.info(
                                "[VOICE_TRACE] mode=LIVE_WS event=go_away has_handle=%s time_left=%s",
                                bool(resumption_state.get("handle")),
                                getattr(go_away, "time_left", None),
                            )
                            resumption_state["go_away_requested"] = True
                            break

                        if response.tool_call and response.tool_call.function_calls:
                            for fc in response.tool_call.function_calls:
                                task = asyncio.create_task(_run_tool_and_respond(fc))
                                active_tool_tasks.add(task)
                                task.add_done_callback(active_tool_tasks.discard)

                        sc = response.server_content
                        if sc and sc.model_turn:
                            for part in sc.model_turn.parts:
                                if part.inline_data and part.inline_data.data:
                                    if barge_in_state["drop_stale_audio"]:
                                        continue
                                    if turn_trace["first_chunk_ts"] is None:
                                        turn_trace["first_chunk_ts"] = _time.perf_counter()
                                    turn_trace["pcm_bytes_out"] = int(turn_trace.get("pcm_bytes_out") or 0) + len(part.inline_data.data)
                                    await websocket.send_bytes(part.inline_data.data)
                                if getattr(part, "text", None):
                                    turn_assistant_chunks.append(part.text)
                                    await websocket.send_json({"type": "text", "text": part.text})
                        if sc:
                            interaction_status = getattr(sc, "interaction_status", None)
                            if interaction_status is not None:
                                status_val = getattr(interaction_status, "value", interaction_status)
                                logger.debug(
                                    "[VOICE_TRACE] mode=LIVE_WS event=interaction_status model=%s status=%s",
                                    model_name,
                                    status_val,
                                )
                                await websocket.send_json({
                                    "type": "interaction_status",
                                    "status": str(status_val),
                                })
                            out_tr = getattr(sc, "output_transcription", None)
                            if out_tr and getattr(out_tr, "text", None):
                                turn_assistant_chunks.append(out_tr.text)
                                await websocket.send_json({"type": "text", "text": out_tr.text})
                            in_tr = getattr(sc, "input_transcription", None)
                            if in_tr and getattr(in_tr, "text", None):
                                turn_user_chunks.append(in_tr.text)
                                await websocket.send_json({"type": "input_transcript", "text": in_tr.text})
                        if sc and sc.turn_complete:
                            barge_in_state["drop_stale_audio"] = False
                            now_ts = _time.perf_counter()
                            turn_trace["turn_num"] = int(turn_trace.get("turn_num") or 0) + 1
                            first_ts = turn_trace["first_chunk_ts"]
                            last_in = turn_trace["last_input_ts"]
                            ttfa_ms = round((first_ts - last_in) * 1000.0, 1) if (first_ts and last_in) else None
                            stream_ms = round((now_ts - first_ts) * 1000.0, 1) if first_ts else None
                            vad_ms = turn_trace.get("vad_to_audio_end_ms")
                            tool_ms = round(float(turn_trace.get("tool_call_ms") or 0.0), 1)
                            tpm_now, _ = tpm_tracker.add(0)
                            metrics = {
                                "type": "latency_metrics",
                                "mode": "LIVE_WS",
                                "turn": turn_trace["turn_num"],
                                "model": model_name,
                                "voice_name": voice_name,
                                "ws_connect_ms": ws_connect_ms,
                                "context_load_ms": context_load_ms,
                                "gemini_connect_ms": gemini_connect_ms,
                                "vad_to_audio_end_ms": vad_ms,
                                "audio_end_to_first_audio_ms": ttfa_ms,
                                "audio_end_to_first_chunk_ms": ttfa_ms,
                                "first_chunk_to_turn_complete_ms": stream_ms,
                                "tool_call_ms": tool_ms,
                                "pcm_bytes_out": int(turn_trace.get("pcm_bytes_out") or 0),
                                "tpm_used": tpm_now,
                                "tpm_limit": tpm_tracker.limit,
                            }
                            logger.info(
                                "[VOICE_TRACE] mode=LIVE_WS event=turn_complete turn=%s model=%s voice_name=%s vad_to_audio_end_ms=%s audio_end_to_first_audio_ms=%s first_chunk_to_turn_complete_ms=%s tool_call_ms=%s pcm_bytes_out=%s tpm_used=%s",
                                metrics["turn"],
                                model_name,
                                voice_name,
                                vad_ms,
                                ttfa_ms,
                                stream_ms,
                                tool_ms,
                                metrics["pcm_bytes_out"],
                                tpm_now,
                            )
                            await websocket.send_json(metrics)
                            await websocket.send_json({"type": "turn_complete"})
                            # Non-blocking post-turn Brain v2 ingest, Voice<->Text mirror, and 3-point Telemetry
                            u_turn = " ".join(turn_user_chunks).strip()
                            a_turn = " ".join(turn_assistant_chunks).strip()
                            actions_snapshot = list(turn_actions)
                            turn_user_chunks.clear()
                            turn_assistant_chunks.clear()
                            turn_actions.clear()
                            if u_turn or a_turn or actions_snapshot:
                                if u_turn or a_turn:
                                    schedule_voice_turn_ingest(u_turn, a_turn, active_brain_tasks)
                                schedule_voice_chat_mirror(
                                    active_conversation_id,
                                    u_turn,
                                    a_turn,
                                    active_brain_tasks,
                                    actions_taken=actions_snapshot,
                                )
                            schedule_voice_telemetry(
                                model_name=model_name,
                                latency_ms=float(ttfa_ms or 0.0),
                                tokens_in=turn_trace.get("last_tokens_in"),
                                tokens_out=turn_trace.get("last_tokens_out"),
                                tool_schema_count=tool_schema_count,
                                tpm_used=tpm_now,
                                vad_to_audio_end_ms=float(vad_ms) if isinstance(vad_ms, (int, float)) else None,
                                audio_end_to_first_audio_ms=ttfa_ms,
                                tool_call_ms=tool_ms,
                                pending_tasks=active_brain_tasks,
                            )
                            turn_trace["first_chunk_ts"] = None
                            turn_trace["vad_to_audio_end_ms"] = None
                            turn_trace["tool_call_ms"] = 0.0
                            turn_trace["pcm_bytes_out"] = 0
                            turn_trace["last_tokens_in"] = None
                            turn_trace["last_tokens_out"] = None
                        if sc and sc.interrupted:
                            barge_in_state["drop_stale_audio"] = False
                            turn_trace["first_chunk_ts"] = None
                            await websocket.send_json({"type": "interrupted"})

                t1 = asyncio.create_task(client_to_gemini())
                t2 = asyncio.create_task(gemini_to_client())
                try:
                    done, pending = await asyncio.wait([t1, t2], return_when=asyncio.FIRST_COMPLETED)
                    for task in pending:
                        task.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                    # V-01: Never swallow upstream 429/RESOURCE_EXHAUSTED exceptions from completed tasks
                    for task in done:
                        if task.cancelled():
                            continue
                        task_exc = task.exception()
                        if task_exc is not None and not isinstance(task_exc, WebSocketDisconnect):
                            raise task_exc
                finally:
                    watch_task = vision_state.get("watch_task")
                    if watch_task is not None and not watch_task.done():
                        watch_task.cancel()
                        await asyncio.gather(watch_task, return_exceptions=True)
                    vision_state["watch_task"] = None
                    for task in list(active_tool_tasks):
                        task.cancel()
                    if active_tool_tasks:
                        await asyncio.gather(*active_tool_tasks, return_exceptions=True)
                    live_session_registry.unregister(active_conversation_id, session)
                    bridge.detach_live_session()

            if resumption_state.get("go_away_requested") and resumption_state.get("handle"):
                continue
            break
    except (WebSocketDisconnect, asyncio.CancelledError) as exc:
        logger.info(
            "[VOICE_TRACE] mode=LIVE_WS event=close reason=client_disconnect code=%s",
            getattr(exc, "code", None),
        )
    except Exception as exc:
        err_status, close_code, user_msg, retry_after_s = _classify_live_error(exc)
        logger.warning(
            "[VOICE_TRACE] mode=LIVE_WS event=error status=%s close_code=%s fallback_reason=%s",
            err_status,
            close_code,
            f"{type(exc).__name__}: {exc}",
        )
        try:
            if err_status in ("rate_limited", "quota_exhausted"):
                await websocket.send_json({
                    "type": "voice_status",
                    "status": err_status,
                    "retry_after_s": retry_after_s,
                    "message": user_msg,
                })
            else:
                await websocket.send_json({"type": "error", "message": user_msg})
            await websocket.close(code=close_code)
        except Exception:
            pass
    finally:
        if active_brain_tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*list(active_brain_tasks), return_exceptions=True),
                    timeout=3.0,
                )
            except (Exception, asyncio.CancelledError):
                pass


# --- Local 'HEY IRIS' Wake-Word Endpoints ------------------------------------


class WakeWordConfigureIn(BaseModel):
    enabled: bool | None = None
    paused: bool | None = None
    sensitivity: float | None = Field(default=None, ge=0.25, le=0.99)
    microphone_id: str | None = None


class WakeWordTriggerIn(BaseModel):
    transcript: str = Field(default="hey iris")
    confidence: float = Field(default=0.95, ge=0.0, le=1.0)
    execute_command: bool = Field(default=True)


class WakeWordStateIn(BaseModel):
    state: str = Field(..., description="standby | listening | thinking | speaking | paused | disabled | error")
    reason: str | None = None


@router.get("/microphones")
def get_microphones(_: User = Depends(current_user)) -> dict:
    """List available Windows microphone input devices."""
    mics = list_input_microphones()
    return {"microphones": mics, "count": len(mics)}


@router.get("/wake-word/status")
def wake_word_status(_: User = Depends(current_user)) -> dict:
    """Return offline 'HEY IRIS' wake-word state, privacy indicators, mic selection, and telemetry."""
    return wake_word_service.get_status()


@router.post("/wake-word/configure")
def configure_wake_word(payload: WakeWordConfigureIn, _: User = Depends(current_user)) -> dict:
    """Configure wake-word enable/disable, pause/resume, sensitivity threshold, or microphone device."""
    return wake_word_service.configure(
        enabled=payload.enabled,
        paused=payload.paused,
        sensitivity=payload.sensitivity,
        microphone_id=payload.microphone_id,
        spawn_worker=True,
    )


@router.post("/wake-word/state")
def update_wake_word_state(payload: WakeWordStateIn, _: User = Depends(current_user)) -> dict:
    """Synchronize the voice interaction lifecycle state across companion, backend, and sphere UI."""
    try:
        return wake_word_service.set_interaction_state(payload.state, reason=payload.reason)
    except ValueError as exc:
        raise AppError(f"Unsupported wake-word state '{payload.state}'.") from exc


@router.post("/wake-word/trigger")
async def trigger_wake_word(
    payload: WakeWordTriggerIn,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Evaluate a local wake-word transcript ('HEY IRIS ...') and optionally route any trailing command through IRIS Core."""
    eval_res = wake_word_service.evaluate_and_trigger(
        transcript=payload.transcript,
        confidence=payload.confidence,
    )
    if not eval_res.get("triggered"):
        return {**eval_res, "executed": False}

    event = eval_res.get("event") or {}
    cmd_text = event.get("command_text")
    if cmd_text and payload.execute_command:
        wake_word_service.set_interaction_state("thinking", reason="executing_voice_command")
        try:
            from app.agent.supervisor import IrisSupervisor

            sup = IrisSupervisor()
            resp, actions = await sup.process(db=db, user=user, user_message=cmd_text)
            wake_word_service.set_interaction_state("speaking", reason="delivering_response")
            wake_word_service.set_interaction_state("standby", reason="turn_completed")
            return {
                **eval_res,
                "executed": True,
                "command": cmd_text,
                "response": resp.message,
                "actions": actions,
            }
        except Exception as exc:
            wake_word_service.set_interaction_state("standby", reason="execution_failed")
            return {**eval_res, "executed": False, "error": str(exc)}

    return {**eval_res, "executed": False}


@router.websocket("/wake-word/events")
async def wake_word_events_ws(websocket: WebSocket) -> None:
    """Stream real-time wake-word detections and state transitions to the UI/Electron shell."""
    from app.core.security import accept_authenticated_websocket

    if not await accept_authenticated_websocket(websocket):
        return
    loop = asyncio.get_running_loop()
    queue = wake_word_service.subscribe(loop)
    try:
        await websocket.send_json({"type": "snapshot", "status": wake_word_service.get_status()})
        while True:
            try:
                evt = await asyncio.wait_for(queue.get(), timeout=20.0)
                await websocket.send_json(evt)
            except TimeoutError:
                await websocket.send_json({"type": "heartbeat", "state": wake_word_service.get_status()["state"]})
    except WebSocketDisconnect:
        pass
    finally:
        wake_word_service.unsubscribe(queue)


@router.get("/wake-word/stream")
async def wake_word_events_sse(request: Request) -> StreamingResponse:
    """HTTP Server-Sent Events stream of wake-word transitions for Electron background companion."""
    import json

    loop = asyncio.get_running_loop()
    queue = wake_word_service.subscribe(loop)

    async def event_gen():
        idle_ticks = 0
        try:
            snap = {"type": "snapshot", "status": wake_word_service.get_status()}
            yield f"data: {json.dumps(snap)}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    evt = await asyncio.wait_for(queue.get(), timeout=1.0)
                    idle_ticks = 0
                    yield f"data: {json.dumps(evt)}\n\n"
                except TimeoutError:
                    idle_ticks += 1
                    if idle_ticks >= 15:
                        idle_ticks = 0
                        yield f"data: {json.dumps({'type': 'heartbeat', 'state': wake_word_service.get_status()['state']})}\n\n"
        finally:
            wake_word_service.unsubscribe(queue)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# --- Voice-Only Handsfree Mode (Zero-UI, Zero-TTS Autonomous Laptop Control) --

import re as _re

_HANDSFREE_ACTIVATE_RE = _re.compile(
    r"\b(?:activate|enable|turn\s+on|start|enter|switch\s+to)\s+(?:the\s+)?hands[\s-]?free(?:\s+mode)?\b",
    _re.IGNORECASE,
)
_HANDSFREE_DEACTIVATE_RE = _re.compile(
    r"\b(?:deactivate|disable|turn\s+off|stop|exit|leave|end)\s+(?:the\s+)?hands[\s-]?free(?:\s+mode)?\b",
    _re.IGNORECASE,
)
_APPROVE_WORDS_RE = _re.compile(r"^\s*(?:yes|yeah|yep|confirm|confirmed|approve|approved|go\s+ahead|proceed|do\s+it)\s*[.!]?\s*$", _re.IGNORECASE)
_DENY_WORDS_RE = _re.compile(r"^\s*(?:no|nope|cancel|deny|stop|abort|don'?t|never\s*mind)\s*[.!]?\s*$", _re.IGNORECASE)
_STOP_WORDS_RE = _re.compile(r"^\s*(?:stop|cancel|abort|halt)(?:\s+(?:that|it|now|task))?\s*[.!]?\s*$", _re.IGNORECASE)

HANDSFREE_ACTIVATED_PHRASE = "Handsfree mode is activated."
HANDSFREE_DEACTIVATED_PHRASE = "Handsfree mode deactivated."


def classify_handsfree_trigger(text: str) -> str | None:
    """Return 'activate', 'deactivate', or None for natural Handsfree voice phrases."""
    cleaned = (text or "").strip()
    if not cleaned:
        return None
    if _HANDSFREE_DEACTIVATE_RE.search(cleaned):
        return "deactivate"
    if _HANDSFREE_ACTIVATE_RE.search(cleaned):
        return "activate"
    return None


class HandsfreeCancelIn(BaseModel):
    task_id: str | None = None
    session_id: str | None = None


class HandsfreeCommandManager:
    """Manages invisible voice-only Handsfree tasks, SSE events, and verbal Class C/D approvals."""

    def __init__(self) -> None:
        self._tasks: dict[str, dict] = {}
        self._active_sessions: set[str] = set()
        self._session_latest_task: dict[str, str] = {}
        self.loop_factory = None  # Optional override for tests

    def is_session_active(self, session_id: str) -> bool:
        return session_id in self._active_sessions

    def activate_session(self, session_id: str) -> None:
        self._active_sessions.add(session_id)

    def deactivate_session(self, session_id: str) -> None:
        from app.computer.autonomous_loop import handsfree_session_store

        self._active_sessions.discard(session_id)
        latest = self._session_latest_task.pop(session_id, None)
        if latest:
            self.cancel_task(task_id=latest)
        handsfree_session_store.reset(session_id)

    def _emit(self, task_id: str, event: dict) -> None:
        entry = self._tasks.get(task_id)
        if not entry:
            return
        entry["events"].append(event)
        entry["status"] = event.get("stage", entry["status"])
        for q in list(entry["subscribers"]):
            try:
                q.put_nowait(event)
            except Exception:
                pass

    def get_pending_approval_task(self, session_id: str) -> dict | None:
        latest_id = self._session_latest_task.get(session_id)
        if latest_id:
            entry = self._tasks.get(latest_id)
            if entry and entry.get("pending_approval"):
                return entry
        for entry in reversed(list(self._tasks.values())):
            if entry.get("session_id") == session_id and entry.get("pending_approval"):
                return entry
        return None

    def get_running_task(self, session_id: str) -> dict | None:
        latest_id = self._session_latest_task.get(session_id)
        if not latest_id:
            return None
        entry = self._tasks.get(latest_id)
        if entry:
            t = entry.get("asyncio_task")
            if t and not t.done():
                return entry
        return None

    def resolve_approval(self, task_id: str, *, approved: bool) -> dict:
        entry = self._tasks.get(task_id)
        if not entry:
            return {"resolved": False, "task_id": task_id}
        box = entry.get("pending_approval")
        if not box:
            return {"resolved": False, "task_id": task_id}
        box["approved"] = bool(approved)
        box["event"].set()
        try:
            from app.services.approval_broker import approval_broker

            tok = str(box.get("token") or "")
            if tok:
                approval_broker.mark_resolved_external(
                    tok,
                    approved=bool(approved),
                    resolved_via="voice",
                    summary=f"{'Approved' if approved else 'Rejected'} handsfree action.",
                )
        except Exception:
            pass
        return {"resolved": True, "task_id": task_id, "approved": bool(approved)}

    def start_task(self, *, goal: str, session_id: str) -> dict:
        import uuid
        from app.computer.autonomous_loop import AutonomousLaptopLoop, handsfree_session_store

        self._active_sessions.add(session_id)
        task_id = f"hf_{uuid.uuid4().hex[:10]}"
        entry: dict = {
            "task_id": task_id,
            "session_id": session_id,
            "goal": goal,
            "status": "running",
            "events": [],
            "subscribers": set(),
            "pending_approval": None,
            "asyncio_task": None,
            "result": None,
        }
        self._tasks[task_id] = entry
        self._session_latest_task[session_id] = task_id
        self._emit(task_id, {"stage": "transcribed", "step": 0, "detail": goal, "task_id": task_id, "session_id": session_id})

        async def _on_event(evt: dict) -> None:
            payload = {"task_id": task_id, "session_id": session_id, **evt}
            self._emit(task_id, payload)

        async def _request_handsfree_approval(prompt: str, approval_token: str) -> bool:
            from app.services.approval_broker import approval_broker

            ev = asyncio.Event()
            approval_box = {"token": approval_token, "prompt": prompt, "event": ev, "approved": False}
            entry["pending_approval"] = approval_box
            short_prompt = (prompt or "this sensitive action").strip()[:140]

            def _resolve_hf_from_broker(approved: bool) -> dict[str, Any]:
                approval_box["approved"] = bool(approved)
                ev.set()
                return {"approved": bool(approved), "summary": short_prompt}

            approval_broker.register_approval(
                kind="desktop_class_cd",
                summary=short_prompt,
                approval_id=approval_token,
                expires_in_s=120.0,
                source="voice_live",
                resolver=_resolve_hf_from_broker,
            )

            self._emit(
                task_id,
                {
                    "stage": "waiting_approval",
                    "step": len(entry["events"]),
                    "detail": short_prompt,
                    "approval_token": approval_token,
                    "speak": f"Confirm: {short_prompt}. Say confirm or cancel.",
                    "task_id": task_id,
                    "session_id": session_id,
                },
            )
            try:
                await asyncio.wait_for(ev.wait(), timeout=120.0)
                return bool(approval_box.get("approved", False))
            except TimeoutError:
                return False
            finally:
                if entry.get("pending_approval") is approval_box:
                    entry["pending_approval"] = None

        async def _runner() -> None:
            try:
                if self.loop_factory is not None:
                    loop = self.loop_factory(
                        handsfree_mode=True,
                        max_steps=40,
                        session_id=session_id,
                        session_store=handsfree_session_store,
                        on_event=_on_event,
                        request_voice_approval=_request_handsfree_approval,
                    )
                else:
                    loop = AutonomousLaptopLoop(
                        handsfree_mode=True,
                        max_steps=40,
                        session_id=session_id,
                        session_store=handsfree_session_store,
                        on_event=_on_event,
                        request_voice_approval=_request_handsfree_approval,
                    )
                res = await loop.run(goal=goal)
                entry["result"] = res.model_dump()
                last_stage = entry["events"][-1].get("stage") if entry["events"] else ""
                if last_stage not in {"completed", "aborted", "error"}:
                    stage = "completed" if res.status == "done" else ("aborted" if res.status == "cancelled" else "error")
                    self._emit(task_id, {"stage": stage, "step": res.steps_executed, "detail": res.spoken_summary, "task_id": task_id, "session_id": session_id})
            except asyncio.CancelledError:
                self._emit(task_id, {"stage": "aborted", "step": 0, "detail": "Cancelled.", "task_id": task_id, "session_id": session_id})
            except Exception as exc:
                logger.warning("Handsfree task %s failed: %s", task_id, exc)
                self._emit(task_id, {"stage": "error", "step": 0, "detail": str(exc), "task_id": task_id, "session_id": session_id})

        entry["asyncio_task"] = asyncio.create_task(_runner())
        return {
            "handsfree": True,
            "speak": None,
            "task_id": task_id,
            "session_id": session_id,
            "text": goal,
            "status": "running",
        }

    def get_task(self, task_id: str) -> dict | None:
        return self._tasks.get(task_id)

    def cancel_task(self, *, task_id: str | None = None, session_id: str | None = None) -> dict:
        tid = task_id or (self._session_latest_task.get(session_id) if session_id else None)
        entry = self._tasks.get(tid) if tid else None
        if not entry:
            return {"cancelled": False, "task_id": tid}
        box = entry.get("pending_approval")
        if box:
            box["approved"] = False
            box["event"].set()
        t = entry.get("asyncio_task")
        if t and not t.done():
            t.cancel()
        else:
            self._emit(entry["task_id"], {"stage": "aborted", "step": 0, "detail": "Cancelled.", "task_id": entry["task_id"], "session_id": entry["session_id"]})
        return {"cancelled": True, "task_id": entry["task_id"]}


handsfree_command_manager = HandsfreeCommandManager()


@router.post("/handsfree/command")
async def execute_handsfree_command(request: Request, _: User = Depends(current_user)) -> dict:
    """Voice-only Handsfree Mode endpoint (zero TTS during tasks; exact one-shot confirmation on activate/deactivate)."""
    import json as _json

    content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    session_id = (request.query_params.get("session_id") or "").strip() or "default"
    text = ""

    if content_type.startswith("audio/"):
        audio = await request.body()
        if not audio:
            raise AppError("The recording is empty.")
        if len(audio) > MAX_AUDIO_BYTES:
            raise AppError("The recording is too long.")
        stt = voice.get_speech_to_text()
        if stt is None:
            raise VoiceUnavailableError("Speech recognition is not configured.")
        try:
            text = (await stt.transcribe(audio, content_type)).strip()
        except voice.VoiceError as exc:
            raise _fail(exc) from exc
    else:
        raw = await request.body()
        try:
            body = _json.loads(raw.decode("utf-8")) if raw else {}
        except Exception as exc:
            raise AppError("Send JSON {text, session_id?} or raw audio/* body.") from exc
        text = str(body.get("text") or "").strip()
        if body.get("session_id"):
            session_id = str(body["session_id"]).strip() or "default"

    if not text:
        return {"handsfree": handsfree_command_manager.is_session_active(session_id), "speak": None, "text": ""}

    # 1. Deterministic voice activation / deactivation triggers
    trigger = classify_handsfree_trigger(text)
    if trigger == "activate":
        handsfree_command_manager.activate_session(session_id)
        return {
            "handsfree": True,
            "speak": HANDSFREE_ACTIVATED_PHRASE,
            "session_id": session_id,
            "text": text,
        }
    if trigger == "deactivate":
        handsfree_command_manager.deactivate_session(session_id)
        return {
            "handsfree": False,
            "speak": HANDSFREE_DEACTIVATED_PHRASE,
            "session_id": session_id,
            "text": text,
        }

    # 2. Verbal resolution of pending Class C/D safety approval
    pending = handsfree_command_manager.get_pending_approval_task(session_id)
    if pending is not None:
        if _APPROVE_WORDS_RE.match(text):
            res = handsfree_command_manager.resolve_approval(pending["task_id"], approved=True)
            return {"handsfree": True, "speak": None, "approval_resolved": True, **res}
        if _DENY_WORDS_RE.match(text):
            res = handsfree_command_manager.resolve_approval(pending["task_id"], approved=False)
            return {"handsfree": True, "speak": None, "approval_resolved": True, **res}

    # 3. Verbal stop while a task is actively running
    running = handsfree_command_manager.get_running_task(session_id)
    if running is not None and _STOP_WORDS_RE.match(text):
        res = handsfree_command_manager.cancel_task(task_id=running["task_id"])
        return {"handsfree": True, "speak": None, **res}

    # 4. Execute arbitrary laptop command silently via AutonomousLaptopLoop(handsfree_mode=True)
    return handsfree_command_manager.start_task(goal=text, session_id=session_id)


@router.get("/handsfree/{task_id}/stream")
async def stream_handsfree_task(task_id: str, request: Request, _: User = Depends(current_user)) -> StreamingResponse:
    """Headless SSE stream for Handsfree task completion & Class C/D verbal approval prompts."""
    import json as _json

    entry = handsfree_command_manager.get_task(task_id)
    if entry is None:
        raise AppError("Handsfree task not found.", status_code=404)

    queue: asyncio.Queue = asyncio.Queue()
    entry["subscribers"].add(queue)
    replayed = list(entry["events"])

    async def event_gen():
        terminal = {"completed", "aborted", "error"}
        try:
            for ev in replayed:
                yield f"data: {_json.dumps(ev)}\n\n"
                if ev.get("stage") in terminal:
                    return
            while True:
                if await request.is_disconnected():
                    break
                try:
                    ev = await asyncio.wait_for(queue.get(), timeout=1.0)
                    yield f"data: {_json.dumps(ev)}\n\n"
                    if ev.get("stage") in terminal:
                        return
                except TimeoutError:
                    if entry.get("status") in terminal:
                        return
        finally:
            entry["subscribers"].discard(queue)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/handsfree/cancel")
async def cancel_handsfree_task(
    payload: HandsfreeCancelIn | None = None,
    _: User = Depends(current_user),
) -> dict:
    """Cancel an active Handsfree task immediately."""
    return handsfree_command_manager.cancel_task(
        task_id=payload.task_id if payload else None,
        session_id=payload.session_id if payload else None,
    )
