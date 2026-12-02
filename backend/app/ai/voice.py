"""Voice I/O: speech-to-text and text-to-speech behind swappable providers.

Like the chat models, voice is configuration only (``AI_STT_*`` / ``AI_TTS_*``):

- ``gemini``: Gemini's transcribe and TTS models over the native REST API.
- ``openai_compatible``: any ``/audio/transcriptions`` + ``/audio/speech`` API
  (Groq, OpenAI, a local Whisper server, ...) via ``AI_VOICE_BASE_URL``.
- ``none``: disabled; the app falls back to the phone's own speech engines.

Failures raise :class:`VoiceError` so the API can tell the client to fall back.
"""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass

import httpx

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger("iris.ai.voice")

GEMINI_API_URL = "https://generativelanguage.googleapis.com/v1beta"

SUPPORTED_VOICE_LANGUAGES = ("en-IN", "en-US", "en-GB")


def normalise_voice_language(raw: str | None) -> str:
    """Spoken replies default to English (India) and never silently become Spanish."""
    tag = (raw or "").strip().replace("_", "-")
    for candidate in SUPPORTED_VOICE_LANGUAGES:
        if tag.lower() == candidate.lower():
            return candidate
    return "en-IN"


class VoiceError(Exception):
    """A voice provider failed; ``rate_limited`` means try again later."""

    def __init__(self, message: str, *, rate_limited: bool = False) -> None:
        super().__init__(message)
        self.rate_limited = rate_limited


@dataclass(frozen=True)
class SpeechAudio:
    data: bytes
    mime_type: str


def _raise_for(response: httpx.Response, what: str) -> None:
    if response.status_code < 400:
        return
    detail = response.text[:300]
    logger.warning("%s failed: HTTP %s %s", what, response.status_code, detail)
    raise VoiceError(
        f"{what} failed (HTTP {response.status_code}).",
        rate_limited=response.status_code == 429,
    )


_SHARED_HTTP_CLIENT: httpx.AsyncClient | None = None
_SHARED_HTTP_LOOP_ID: int | None = None


def get_shared_http_client() -> httpx.AsyncClient:
    """Return a keep-alive pooled AsyncClient bound to the current running event loop."""
    global _SHARED_HTTP_CLIENT, _SHARED_HTTP_LOOP_ID
    import asyncio

    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        loop_id = None

    if (
        _SHARED_HTTP_CLIENT is None
        or _SHARED_HTTP_CLIENT.is_closed
        or _SHARED_HTTP_LOOP_ID != loop_id
    ):
        _SHARED_HTTP_CLIENT = httpx.AsyncClient(
            timeout=settings.ai_voice_timeout_seconds,
            limits=httpx.Limits(max_keepalive_connections=10, max_connections=20, keepalive_expiry=60.0),
        )
        _SHARED_HTTP_LOOP_ID = loop_id
    return _SHARED_HTTP_CLIENT


async def close_shared_http_client() -> None:
    """Close the pooled AsyncClient cleanly on FastAPI shutdown."""
    global _SHARED_HTTP_CLIENT, _SHARED_HTTP_LOOP_ID
    if _SHARED_HTTP_CLIENT is not None and not _SHARED_HTTP_CLIENT.is_closed:
        try:
            await _SHARED_HTTP_CLIENT.aclose()
        except Exception:
            pass
    _SHARED_HTTP_CLIENT = None
    _SHARED_HTTP_LOOP_ID = None


async def _post(what: str, url: str, **kwargs) -> httpx.Response:
    try:
        client = get_shared_http_client()
        response = await client.post(url, **kwargs)
    except httpx.HTTPError as exc:
        raise VoiceError(f"{what} is unreachable: {type(exc).__name__}") from exc
    _raise_for(response, what)
    return response


# --- Speech-to-text --------------------------------------------------------------


class SpeechToText:
    provider: str
    model: str

    async def transcribe(self, audio: bytes, mime_type: str) -> str:
        raise NotImplementedError


class GeminiSpeechToText(SpeechToText):
    provider = "gemini"

    def __init__(self, model: str, api_key: str) -> None:
        self.model = model
        self._key = api_key

    async def transcribe(self, audio: bytes, mime_type: str) -> str:
        response = await _post(
            "Speech recognition",
            f"{GEMINI_API_URL}/models/{self.model}:generateContent",
            headers={"x-goog-api-key": self._key},
            json={
                "contents": [
                    {"parts": [{"inlineData": {"mimeType": mime_type, "data": base64.b64encode(audio).decode()}}]}
                ]
            },
        )
        parts = (response.json().get("candidates") or [{}])[0].get("content", {}).get("parts", [])
        # Transcribe models answer in `audioTranscription`; general models in `text`.
        return " ".join(
            (p.get("audioTranscription") or {}).get("text") or p.get("text") or "" for p in parts
        ).strip()


class OpenAICompatibleSpeechToText(SpeechToText):
    provider = "openai_compatible"

    def __init__(self, model: str, base_url: str, api_key: str | None) -> None:
        self.model = model
        self._url = base_url.rstrip("/")
        self._key = api_key

    async def transcribe(self, audio: bytes, mime_type: str) -> str:
        ext = mime_type.split("/")[-1].split(";")[0] or "webm"
        response = await _post(
            "Speech recognition",
            f"{self._url}/audio/transcriptions",
            headers={"Authorization": f"Bearer {self._key}"} if self._key else {},
            files={"file": (f"speech.{ext}", audio, mime_type)},
            data={"model": self.model},
        )
        return (response.json().get("text") or "").strip()


class GroqSpeechToText(OpenAICompatibleSpeechToText):
    provider = "groq"

    def __init__(self, api_key: str, model: str = "whisper-large-v3-turbo") -> None:
        super().__init__(
            model=model,
            base_url="https://api.groq.com/openai/v1",
            api_key=api_key,
        )


class ResilientSpeechToText(SpeechToText):
    provider = "resilient_fast"

    def __init__(self, primary: SpeechToText, fallback: SpeechToText | None = None) -> None:
        self.primary = primary
        self.fallback = fallback
        self.provider = primary.provider
        self.model = primary.model

    async def transcribe(self, audio: bytes, mime_type: str) -> str:
        try:
            return await self.primary.transcribe(audio, mime_type)
        except Exception as exc:
            if self.fallback:
                logger.warning(
                    "Primary STT (%s) failed: %s; falling back to %s",
                    self.primary.provider,
                    exc,
                    self.fallback.provider,
                )
                return await self.fallback.transcribe(audio, mime_type)
            raise


# --- Text-to-speech ---------------------------------------------------------------


class TextToSpeech:
    provider: str
    model: str
    #: Sample rate of :meth:`stream`'s raw 16-bit mono PCM, or None if unsupported.
    stream_rate: int | None = None
    last_engine: str | None = None
    last_model: str | None = None

    async def synthesize(self, text: str) -> SpeechAudio:
        raise NotImplementedError

    def stream(self, text: str) -> AsyncIterator[bytes]:
        """Raw 16-bit little-endian mono PCM at ``stream_rate``, as it is generated."""
        raise NotImplementedError


class GeminiTextToSpeech(TextToSpeech):
    provider = "gemini"
    stream_rate = 24000

    def __init__(
        self,
        model: str,
        voice: str,
        api_key: str,
        language: str | None = None,
        *,
        kokoro_fallback: TextToSpeech | None = None,
        prefer_kokoro_first: bool = False,
    ) -> None:
        # "a,b": try b when a is rate-limited or unavailable.
        # Never use gemini-*-live models as unary/REST TTS; reserve Live for bidirectional WS.
        parsed = [m.strip() for m in model.split(",") if m.strip() and not self._is_live_model(m)]
        self.models = parsed or ["gemini-3.8-flash-lite-tts", "gemini-3.8-flash-tts"]
        self.model = self.models[0]
        self.voice = voice
        self.language = normalise_voice_language(language or settings.ai_voice_language)
        self._key = api_key
        self._kokoro_fallback = kokoro_fallback
        self._prefer_kokoro_first = bool(prefer_kokoro_first and kokoro_fallback is not None)
        self.last_engine = "LOCAL_KOKORO" if self._prefer_kokoro_first else "STREAM_TTS"
        self.last_model = kokoro_fallback.model if self._prefer_kokoro_first and kokoro_fallback else self.model

    @staticmethod
    def _is_live_model(model: str) -> bool:
        return "live" in model.lower()

    @staticmethod
    def _is_fallback_worthy(exc: VoiceError) -> bool:
        if exc.rate_limited:
            return True
        msg = str(exc)
        return any(code in msg for code in ("HTTP 404", "HTTP 503", "HTTP 502", "HTTP 500", "unreachable"))

    async def synthesize(self, text: str) -> SpeechAudio:
        if self._prefer_kokoro_first and self._kokoro_fallback is not None:
            try:
                audio = await self._kokoro_fallback.synthesize(text)
                self.last_engine = "LOCAL_KOKORO"
                self.last_model = self._kokoro_fallback.model
                return audio
            except VoiceError as exc:
                logger.warning(
                    "[VOICE_TRACE] mode=TTS_FALLBACK event=kokoro_primary_failed to_model=%s fallback_reason=%s",
                    self.models[0],
                    exc,
                )

        last_exc: VoiceError | None = None
        for i, model in enumerate(self.models):
            try:
                audio = await self._synthesize_rest(model, text)
                self.last_engine = "STREAM_TTS"
                self.last_model = model
                return audio
            except VoiceError as exc:
                last_exc = exc
                if self._is_fallback_worthy(exc) and i < len(self.models) - 1:
                    logger.info(
                        "[VOICE_TRACE] mode=TTS_FALLBACK event=model_failover from_model=%s to_model=%s fallback_reason=%s",
                        model,
                        self.models[i + 1],
                        exc,
                    )
                    continue
                if self._kokoro_fallback is not None and not self._prefer_kokoro_first:
                    logger.warning(
                        "[VOICE_TRACE] mode=TTS_FALLBACK event=kokoro_failover from_model=%s to_model=%s fallback_reason=%s",
                        model,
                        self._kokoro_fallback.model,
                        exc,
                    )
                    audio = await self._kokoro_fallback.synthesize(text)
                    self.last_engine = "LOCAL_KOKORO"
                    self.last_model = self._kokoro_fallback.model
                    return audio
                raise
        raise last_exc or VoiceError("No TTS model configured.")

    async def stream(self, text: str) -> AsyncIterator[bytes]:
        import asyncio

        if self._prefer_kokoro_first and self._kokoro_fallback is not None:
            started_local = False
            try:
                async for chunk in self._kokoro_fallback.stream(text):
                    self.last_engine = "LOCAL_KOKORO"
                    self.last_model = self._kokoro_fallback.model
                    started_local = True
                    yield chunk
                if started_local:
                    return
            except VoiceError as exc:
                if started_local:
                    raise
                logger.warning(
                    "[VOICE_TRACE] mode=TTS_FALLBACK event=stream_kokoro_primary_failed to_model=%s fallback_reason=%s",
                    self.models[0],
                    exc,
                )

        # When local Kokoro-82M is already warm in RAM, cap cloud REST TTS wait to 2.5s
        # so free-tier Gemini REST stalls (9-15s) immediately fail over to ~300ms local neural speech.
        fast_cloud_timeout = (
            2.5
            if (self._kokoro_fallback is not None and not self._prefer_kokoro_first and _kokoro_singleton is not None)
            else None
        )

        for i, model in enumerate(self.models):
            started = False
            try:
                gen = self._stream(model, text)
                if fast_cloud_timeout is not None:
                    try:
                        first_chunk = await asyncio.wait_for(anext(gen), timeout=fast_cloud_timeout)
                    except TimeoutError as exc:
                        raise VoiceError(f"Cloud TTS {model} exceeded {fast_cloud_timeout}s first-audio budget.") from exc
                    except StopAsyncIteration as exc:
                        raise VoiceError(f"Speech synthesis returned no audio from {model}.") from exc
                    self.last_engine = "STREAM_TTS"
                    self.last_model = model
                    started = True
                    yield first_chunk
                    async for chunk in gen:
                        yield chunk
                    return

                async for chunk in gen:
                    if not started:
                        self.last_engine = "STREAM_TTS"
                        self.last_model = model
                    started = True
                    yield chunk
                if started:
                    return
                raise VoiceError(f"Speech synthesis returned no audio from {model}.")
            except VoiceError as exc:
                # Once audio has gone out, switching voices mid-sentence is worse than stopping.
                if started:
                    raise
                if self._is_fallback_worthy(exc) and i < len(self.models) - 1:
                    logger.info(
                        "[VOICE_TRACE] mode=TTS_FALLBACK event=stream_model_failover from_model=%s to_model=%s fallback_reason=%s",
                        model,
                        self.models[i + 1],
                        exc,
                    )
                    continue
                if self._kokoro_fallback is not None:
                    logger.warning(
                        "[VOICE_TRACE] mode=TTS_FALLBACK event=stream_kokoro_failover from_model=%s to_model=%s fallback_reason=%s",
                        model,
                        self._kokoro_fallback.model,
                        exc,
                    )
                    async for chunk in self._kokoro_fallback.stream(text):
                        self.last_engine = "LOCAL_KOKORO"
                        self.last_model = self._kokoro_fallback.model
                        yield chunk
                    return
                raise

    async def _stream(self, model: str, text: str) -> AsyncIterator[bytes]:
        async for chunk in self._stream_rest(model, text):
            yield chunk

    async def _stream_rest(self, model: str, text: str) -> AsyncIterator[bytes]:
        try:
            client = get_shared_http_client()
            async with client.stream(
                "POST",
                f"{GEMINI_API_URL}/models/{model}:streamGenerateContent?alt=sse",
                headers={"x-goog-api-key": self._key},
                json=self._request(text),
            ) as response:
                if response.status_code >= 400:
                    await response.aread()
                    _raise_for(response, "Speech synthesis")
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    event = json.loads(line[5:])
                    for part in (event.get("candidates") or [{}])[0].get("content", {}).get("parts", []):
                        inline = part.get("inlineData")
                        if inline and inline.get("data"):
                            yield base64.b64decode(inline["data"])
        except httpx.HTTPError as exc:
            raise VoiceError(f"Speech synthesis is unreachable: {type(exc).__name__}") from exc

    def _request(self, text: str) -> dict:
        return {
            "contents": [{"parts": [{"text": text}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "languageCode": self.language,
                    "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": self.voice}},
                },
            },
        }

    async def _synthesize_rest(self, model: str, text: str) -> SpeechAudio:
        response = await _post(
            "Speech synthesis",
            f"{GEMINI_API_URL}/models/{model}:generateContent",
            headers={"x-goog-api-key": self._key},
            json=self._request(text),
        )
        for part in (response.json().get("candidates") or [{}])[0].get("content", {}).get("parts", []):
            inline = part.get("inlineData")
            if inline and inline.get("data"):
                data = base64.b64decode(inline["data"])
                mime = inline.get("mimeType") or "audio/wav"
                # Some models return raw 16-bit PCM; wrap it so browsers can play it.
                if mime.startswith("audio/l16") or "pcm" in mime:
                    data, mime = _pcm_to_wav(data, _rate_from_mime(mime)), "audio/wav"
                return SpeechAudio(data=data, mime_type=mime)
        raise VoiceError("Speech synthesis returned no audio.")


_kokoro_singleton = None


def _kokoro_model_paths() -> tuple[str, str] | None:
    import os
    from pathlib import Path

    candidates = [
        Path(os.environ.get("LOCALAPPDATA", Path.home())) / "IRIS" / "models" / "kokoro",
        Path.home() / ".iris" / "models" / "kokoro",
    ]
    for folder in candidates:
        voices_path = folder / "voices-v1.0.bin"
        if not voices_path.exists():
            continue
        for model_name in ("kokoro-v1.0.int8.onnx", "kokoro-v1.0.onnx"):
            model_path = folder / model_name
            if model_path.exists():
                return str(model_path), str(voices_path)
    return None


def is_kokoro_available() -> bool:
    if not getattr(settings, "ai_tts_kokoro_enabled", True):
        return False
    if _kokoro_model_paths() is None:
        return False
    try:
        import kokoro_onnx  # noqa: F401
        return True
    except Exception:
        return False


def _get_kokoro_engine():
    global _kokoro_singleton
    if _kokoro_singleton is not None:
        return _kokoro_singleton
    paths = _kokoro_model_paths()
    if not paths:
        raise VoiceError("Kokoro ONNX model files are not installed locally.")
    import os
    from kokoro_onnx import Kokoro

    if hasattr(Kokoro, "from_session"):
        try:
            import onnxruntime as ort

            opts = ort.SessionOptions()
            opts.intra_op_num_threads = min(4, os.cpu_count() or 4)
            opts.inter_op_num_threads = 1
            opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            session = ort.InferenceSession(
                paths[0],
                sess_options=opts,
                providers=["CPUExecutionProvider"],
            )
            _kokoro_singleton = Kokoro.from_session(session, paths[1])
            return _kokoro_singleton
        except Exception as exc:
            logger.debug("Kokoro tuned ORT session fallback to default constructor: %s", exc)

    _kokoro_singleton = Kokoro(paths[0], paths[1])
    return _kokoro_singleton


def prewarm_kokoro() -> bool:
    """Warm Kokoro-82M ONNX session into RAM in a background thread so fallback is ~300ms."""
    if not is_kokoro_available():
        return False
    try:
        engine = _get_kokoro_engine()
        engine.create("Ready.", voice=getattr(settings, "ai_tts_kokoro_voice", "af_heart") or "af_heart", speed=1.0, lang="en-us")
        logger.info("Local Kokoro-82M neural TTS pre-warmed and ready.")
        return True
    except Exception as exc:
        logger.debug("Kokoro pre-warm skipped: %s", exc)
        return False


def _split_sentences(text: str) -> list[str]:
    """Split text into short speakable clauses/sentences for low-TTFA streaming.

    Splits on sentence terminators (. ! ? ;) and splits the opening clause early
    on a comma once >= 25 characters have accumulated so chunk 1 starts playing fast.
    """
    import re

    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if not cleaned:
        return []
    raw_parts = [p.strip() for p in re.split(r"(?<=[.!?;])\s+", cleaned) if p.strip()]
    if not raw_parts:
        return [cleaned]

    chunks: list[str] = []
    for idx, part in enumerate(raw_parts):
        if idx == 0 and len(part) >= 35 and "," in part:
            comma_pos = part.find(",", 24)
            if comma_pos != -1 and comma_pos < len(part) - 5:
                head = part[: comma_pos + 1].strip()
                tail = part[comma_pos + 1 :].strip()
                if head:
                    chunks.append(head)
                if tail:
                    chunks.append(tail)
                continue
        chunks.append(part)
    return chunks or [cleaned]


class LocalKokoroTTS(TextToSpeech):
    """Offline neural TTS fallback using Kokoro-82M ONNX (24 kHz 16-bit mono PCM)."""

    provider = "local_kokoro"
    model = "kokoro-82m-onnx"
    stream_rate = 24000

    def __init__(self, voice: str | None = None) -> None:
        self.voice = (voice or getattr(settings, "ai_tts_kokoro_voice", "af_heart") or "af_heart").strip()
        self.last_engine = "LOCAL_KOKORO"
        self.last_model = self.model

    def _synth_sentence_pcm(self, sentence: str) -> bytes:
        import numpy as np

        engine = _get_kokoro_engine()
        samples, _sr = engine.create(sentence, voice=self.voice, speed=1.0, lang="en-us")
        clipped = np.clip(samples, -1.0, 1.0)
        pcm16 = (clipped * 32767.0).astype("<i2")
        return pcm16.tobytes()

    async def stream(self, text: str) -> AsyncIterator[bytes]:
        import asyncio

        sentences = _split_sentences(text)
        if not sentences:
            return
        self.last_engine = "LOCAL_KOKORO"
        self.last_model = self.model
        for sentence in sentences:
            try:
                pcm = await asyncio.to_thread(self._synth_sentence_pcm, sentence)
            except Exception as exc:
                raise VoiceError(f"Local Kokoro TTS failed: {exc}") from exc
            if pcm:
                yield pcm

    async def synthesize(self, text: str) -> SpeechAudio:
        chunks = [chunk async for chunk in self.stream(text)]
        if not chunks:
            raise VoiceError("Local Kokoro TTS returned no audio.")
        return SpeechAudio(data=_pcm_to_wav(b"".join(chunks), self.stream_rate), mime_type="audio/wav")


class ResilientTextToSpeech(TextToSpeech):
    """Cloud neural TTS primary with automatic offline Kokoro-82M neural fallback."""

    def __init__(self, primary: TextToSpeech, fallback: TextToSpeech | None = None) -> None:
        self.primary = primary
        self.fallback = fallback
        self.provider = primary.provider
        self.model = primary.model
        self.stream_rate = primary.stream_rate or (fallback.stream_rate if fallback else None)
        self.last_engine = "STREAM_TTS"
        self.last_model = primary.model

    async def synthesize(self, text: str) -> SpeechAudio:
        try:
            audio = await self.primary.synthesize(text)
            self.last_engine = self.primary.last_engine or "STREAM_TTS"
            self.last_model = self.primary.last_model or self.primary.model
            return audio
        except VoiceError as exc:
            if self.fallback is None:
                raise
            logger.warning("Primary TTS (%s) failed: %s; failing over to %s", self.primary.provider, exc, self.fallback.provider)
            audio = await self.fallback.synthesize(text)
            self.last_engine = self.fallback.last_engine or "LOCAL_KOKORO"
            self.last_model = self.fallback.last_model or self.fallback.model
            return audio

    async def stream(self, text: str) -> AsyncIterator[bytes]:
        started = False
        try:
            async for chunk in self.primary.stream(text):
                if not started:
                    self.last_engine = self.primary.last_engine or "STREAM_TTS"
                    self.last_model = self.primary.last_model or self.primary.model
                started = True
                yield chunk
            if started:
                return
        except VoiceError as exc:
            if started or self.fallback is None:
                raise
            logger.warning("Primary stream TTS (%s) failed: %s; failing over to %s", self.primary.provider, exc, self.fallback.provider)
        if self.fallback is not None:
            async for chunk in self.fallback.stream(text):
                self.last_engine = self.fallback.last_engine or "LOCAL_KOKORO"
                self.last_model = self.fallback.last_model or self.fallback.model
                yield chunk


class OpenAICompatibleTextToSpeech(TextToSpeech):
    provider = "openai_compatible"

    def __init__(self, model: str, voice: str, base_url: str, api_key: str | None) -> None:
        self.model = model
        self.voice = voice
        self._url = base_url.rstrip("/")
        self._key = api_key

    async def synthesize(self, text: str) -> SpeechAudio:
        response = await _post(
            "Speech synthesis",
            f"{self._url}/audio/speech",
            headers={"Authorization": f"Bearer {self._key}"} if self._key else {},
            json={"model": self.model, "voice": self.voice, "input": text, "response_format": "mp3"},
        )
        return SpeechAudio(data=response.content, mime_type="audio/mpeg")


def _rate_from_mime(mime: str) -> int:
    for piece in mime.split(";"):
        key, _, value = piece.strip().partition("=")
        if key == "rate" and value.isdigit():
            return int(value)
    return 24000


def _pcm_to_wav(pcm: bytes, rate: int) -> bytes:
    import io
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(pcm)
    return buf.getvalue()


# --- Factory ----------------------------------------------------------------------


def _gemini_key() -> str | None:
    return settings.ai_voice_api_key or settings.gemini_api_key or None


def get_speech_to_text() -> SpeechToText | None:
    """The configured speech-to-text provider, or None when disabled/unconfigured.

    Prefers ultra-fast Groq Whisper LPU (~80-120ms) when configured, with automatic
    resilient fallback to Gemini transcribe.
    """
    name = (settings.ai_stt_provider or "none").lower()
    if name == "none":
        return None

    key = _gemini_key()
    gemini_fallback_stt = GeminiSpeechToText("gemini-3.5-transcribe", key) if key else None

    if name == "groq" and settings.groq_api_key:
        groq_model = (
            settings.ai_stt_model
            if settings.ai_stt_model and "whisper" in settings.ai_stt_model.lower()
            else "whisper-large-v3-turbo"
        )
        return ResilientSpeechToText(
            primary=GroqSpeechToText(api_key=settings.groq_api_key, model=groq_model),
            fallback=gemini_fallback_stt,
        )

    if name == "gemini" and key:
        return GeminiSpeechToText(settings.ai_stt_model or "gemini-3.5-transcribe", key)

    if name == "openai_compatible" and settings.ai_voice_base_url:
        return OpenAICompatibleSpeechToText(
            settings.ai_stt_model, settings.ai_voice_base_url, settings.ai_voice_api_key
        )

    # Auto fallback if groq key is available
    if settings.groq_api_key and name in {"auto", "default", ""}:
        return ResilientSpeechToText(
            primary=GroqSpeechToText(api_key=settings.groq_api_key, model="whisper-large-v3-turbo"),
            fallback=gemini_fallback_stt,
        )

    return gemini_fallback_stt


def get_text_to_speech(voice_override: str | None = None) -> TextToSpeech | None:
    """The configured text-to-speech provider, with offline Kokoro-82M neural fallback."""
    name = (settings.ai_tts_provider or "none").lower()
    if name == "none":
        return None
    chosen_voice = (voice_override or settings.ai_tts_voice or "Aoede").strip()
    kokoro_fallback = LocalKokoroTTS() if is_kokoro_available() else None

    if name == "local_kokoro":
        return kokoro_fallback

    if name == "gemini" and _gemini_key():
        return GeminiTextToSpeech(
            settings.ai_tts_model,
            chosen_voice,
            _gemini_key(),
            settings.ai_voice_language,
            kokoro_fallback=kokoro_fallback,
            prefer_kokoro_first=bool(getattr(settings, "ai_prefer_kokoro_first", False) and kokoro_fallback is not None),
        )
    if name == "openai_compatible" and settings.ai_voice_base_url:
        primary = OpenAICompatibleTextToSpeech(
            settings.ai_tts_model, chosen_voice, settings.ai_voice_base_url, settings.ai_voice_api_key
        )
        return ResilientTextToSpeech(primary=primary, fallback=kokoro_fallback) if kokoro_fallback else primary
    return None


def is_live_enabled() -> bool:
    """Whether Gemini Live conversational model is enabled."""
    return bool(_gemini_key() and getattr(settings, "ai_live_enabled", True))


def get_genai_client():
    """Returns an authenticated google.genai.Client instance."""
    key = _gemini_key()
    if not key:
        raise VoiceError("Gemini API key is not configured.")
    from google import genai

    return genai.Client(api_key=key)
