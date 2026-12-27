"""Voice endpoints and providers (all network calls are faked)."""

from __future__ import annotations

import base64

import httpx
import pytest

from app.ai import voice


class FakeSTT(voice.SpeechToText):
    provider, model = "fake", "fake-stt"

    def __init__(self, text: str = "", error: voice.VoiceError | None = None) -> None:
        self.text, self.error, self.calls = text, error, []

    async def transcribe(self, audio: bytes, mime_type: str) -> str:
        self.calls.append((audio, mime_type))
        if self.error:
            raise self.error
        return self.text


class FakeTTS(voice.TextToSpeech):
    provider, model = "fake", "fake-tts"

    def __init__(self, error: voice.VoiceError | None = None) -> None:
        self.error, self.calls = error, []

    async def synthesize(self, text: str) -> voice.SpeechAudio:
        self.calls.append(text)
        if self.error:
            raise self.error
        return voice.SpeechAudio(data=b"RIFFfake", mime_type="audio/wav")


def test_status_reports_disabled_without_keys(client):
    body = client.get("/api/voice/status").json()
    assert body["stt"]["enabled"] is False and body["tts"]["enabled"] is False


def test_transcribe_returns_text(client, monkeypatch):
    stt = FakeSTT("kal subah 10 baje meeting add karo")
    monkeypatch.setattr(voice, "get_speech_to_text", lambda: stt)
    r = client.post("/api/voice/transcribe", content=b"\x1a\x45audio", headers={"Content-Type": "audio/webm;codecs=opus"})
    assert r.status_code == 200
    assert r.json() == {"text": "kal subah 10 baje meeting add karo"}
    assert stt.calls == [(b"\x1a\x45audio", "audio/webm")]


@pytest.mark.parametrize(
    ("content", "content_type"),
    [(b"", "audio/webm"), (b"abc", "application/json")],
)
def test_transcribe_rejects_bad_input(client, monkeypatch, content, content_type):
    monkeypatch.setattr(voice, "get_speech_to_text", lambda: FakeSTT("x"))
    r = client.post("/api/voice/transcribe", content=content, headers={"Content-Type": content_type})
    assert r.status_code == 400


def test_transcribe_rejects_oversized_audio(client, monkeypatch):
    monkeypatch.setattr(voice, "get_speech_to_text", lambda: FakeSTT("x"))
    from app.api.routes.voice import MAX_AUDIO_BYTES

    r = client.post("/api/voice/transcribe", content=b"0" * (MAX_AUDIO_BYTES + 1), headers={"Content-Type": "audio/webm"})
    assert r.status_code == 400


def test_transcribe_unconfigured_is_503(client):
    r = client.post("/api/voice/transcribe", content=b"abc", headers={"Content-Type": "audio/webm"})
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "VOICE_UNAVAILABLE"


def test_provider_rate_limit_is_429(client, monkeypatch):
    monkeypatch.setattr(
        voice, "get_speech_to_text", lambda: FakeSTT(error=voice.VoiceError("quota", rate_limited=True))
    )
    r = client.post("/api/voice/transcribe", content=b"abc", headers={"Content-Type": "audio/webm"})
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "VOICE_RATE_LIMITED"


def test_speak_returns_audio(client, monkeypatch):
    tts = FakeTTS()
    monkeypatch.setattr(voice, "get_text_to_speech", lambda: tts)
    r = client.post("/api/voice/speak", json={"text": "  Done, added it.  "})
    assert r.status_code == 200
    assert r.headers["content-type"] == "audio/wav"
    assert r.content == b"RIFFfake"
    assert tts.calls == ["Done, added it."]


def test_speak_provider_failure_is_503(client, monkeypatch):
    monkeypatch.setattr(voice, "get_text_to_speech", lambda: FakeTTS(error=voice.VoiceError("down")))
    assert client.post("/api/voice/speak", json={"text": "hi"}).status_code == 503


def test_factory_uses_gemini_key_and_config(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "gemini_api_key", "k")
    monkeypatch.setattr(settings, "ai_stt_provider", "gemini")
    monkeypatch.setattr(settings, "ai_tts_model", "some-tts")
    monkeypatch.setattr(settings, "ai_tts_voice", "Puck")
    stt, tts = voice.get_speech_to_text(), voice.get_text_to_speech()
    assert isinstance(stt, voice.GeminiSpeechToText) and stt.model == settings.ai_stt_model
    assert isinstance(tts, voice.GeminiTextToSpeech) and (tts.model, tts.voice) == ("some-tts", "Puck")
    assert tts.models == ["some-tts"]

    monkeypatch.setattr(settings, "ai_stt_provider", "openai_compatible")
    monkeypatch.setattr(settings, "ai_voice_base_url", "https://api.groq.com/openai/v1")
    assert isinstance(voice.get_speech_to_text(), voice.OpenAICompatibleSpeechToText)

    monkeypatch.setattr(settings, "ai_tts_provider", "none")
    assert voice.get_text_to_speech() is None


def _fake_post(payload: dict, captured: list):
    async def post(what, url, **kwargs):
        captured.append((url, kwargs))
        return httpx.Response(200, json=payload)

    return post


async def test_gemini_transcribe_reads_audio_transcription(monkeypatch):
    captured: list = []
    payload = {"candidates": [{"content": {"parts": [{"audioTranscription": {"text": "Maine task add kar diya."}}]}}]}
    monkeypatch.setattr(voice, "_post", _fake_post(payload, captured))
    text = await voice.GeminiSpeechToText("gemini-3.5-transcribe", "k").transcribe(b"abc", "audio/webm")
    assert text == "Maine task add kar diya."
    url, kwargs = captured[0]
    assert url.endswith("/models/gemini-3.5-transcribe:generateContent")
    inline = kwargs["json"]["contents"][0]["parts"][0]["inlineData"]
    assert inline == {"mimeType": "audio/webm", "data": base64.b64encode(b"abc").decode()}


async def test_gemini_tts_wraps_raw_pcm_as_wav(monkeypatch):
    pcm = b"\x00\x00" * 240
    payload = {"candidates": [{"content": {"parts": [{"inlineData": {
        "mimeType": "audio/L16;codec=pcm;rate=24000", "data": base64.b64encode(pcm).decode()}}]}}]}
    monkeypatch.setattr(voice, "_post", _fake_post(payload, []))
    audio = await voice.GeminiTextToSpeech("tts", "Kore", "k").synthesize("hello")
    assert audio.mime_type == "audio/wav"
    assert audio.data[:4] == b"RIFF" and audio.data.endswith(pcm)


def test_chat_passes_voice_flag_to_agent(client, monkeypatch):
    from app.agent.agent import default_agent

    seen = {}

    async def fake_run_turn(**kwargs):
        seen.update(kwargs)
        raise RuntimeError("stop here")

    monkeypatch.setattr(default_agent, "run_turn", fake_run_turn)
    conv = client.post("/api/chat/conversations").json()
    with pytest.raises(RuntimeError, match="stop here"):
        client.post(f"/api/chat/conversations/{conv['id']}/messages", json={"content": "hi", "voice": True})
    assert seen["voice"] is True


async def test_gemini_tts_falls_back_to_next_model_when_rate_limited(monkeypatch):
    tried = []

    async def post(what, url, **kwargs):
        tried.append(url.rsplit("/", 1)[-1])
        if "lite" in url:
            raise voice.VoiceError("quota", rate_limited=True)
        data = base64.b64encode(b"RIFFok").decode()
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [
            {"inlineData": {"mimeType": "audio/wav", "data": data}}]}}]})

    monkeypatch.setattr(voice, "_post", post)
    tts = voice.GeminiTextToSpeech("tts-lite, tts-full", "Kore", "k")
    audio = await tts.synthesize("hi")
    assert audio.data == b"RIFFok"
    assert tried == ["tts-lite:generateContent", "tts-full:generateContent"]


async def test_gemini_tts_other_errors_do_not_fall_back(monkeypatch):
    tried = []

    async def post(what, url, **kwargs):
        tried.append(url)
        raise voice.VoiceError("bad request")

    monkeypatch.setattr(voice, "_post", post)
    with pytest.raises(voice.VoiceError):
        await voice.GeminiTextToSpeech("a,b", "Kore", "k").synthesize("hi")
    assert len(tried) == 1


class StreamingTTS(FakeTTS):
    stream_rate = 24000

    def __init__(self, chunks=(b"\x01\x00", b"\x02\x00"), error=None):
        super().__init__(error)
        self.chunks = chunks

    async def stream(self, text):
        if self.error:
            raise self.error
        for c in self.chunks:
            yield c


def test_speak_stream_returns_pcm_with_rate(client, monkeypatch):
    monkeypatch.setattr(voice, "get_text_to_speech", lambda: StreamingTTS())
    r = client.post("/api/voice/speak/stream", json={"text": "hi"})
    assert r.status_code == 200
    assert r.headers["x-sample-rate"] == "24000"
    assert r.content == b"\x01\x00\x02\x00"


def test_speak_stream_rate_limit_before_audio_is_429(client, monkeypatch):
    monkeypatch.setattr(
        voice, "get_text_to_speech", lambda: StreamingTTS(error=voice.VoiceError("quota", rate_limited=True))
    )
    assert client.post("/api/voice/speak/stream", json={"text": "hi"}).status_code == 429


def test_speak_stream_unsupported_provider_is_503(client, monkeypatch):
    monkeypatch.setattr(voice, "get_text_to_speech", lambda: FakeTTS())
    assert client.post("/api/voice/speak/stream", json={"text": "hi"}).status_code == 503


async def test_gemini_stream_falls_back_before_first_chunk(monkeypatch):
    tts = voice.GeminiTextToSpeech("lite,full", "Kore", "k")
    tried = []

    async def fake_stream(model, text):
        tried.append(model)
        if model == "lite":
            raise voice.VoiceError("quota", rate_limited=True)
        yield b"ab"

    monkeypatch.setattr(tts, "_stream", fake_stream)
    assert [c async for c in tts.stream("hi")] == [b"ab"]
    assert tried == ["lite", "full"]


def test_voice_status_includes_live(client, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(voice, "is_live_enabled", lambda: True)
    monkeypatch.setattr(settings, "ai_live_model", "gemini-3.8-live")
    monkeypatch.setattr(settings, "ai_tts_voice", "Kore")
    monkeypatch.setattr(settings, "ai_voice_language", "en-IN")

    r = client.get("/api/voice/status")
    assert r.status_code == 200
    body = r.json()
    assert "live" in body
    assert body["live"]["enabled"] is True
    assert body["live"]["model"] == "gemini-3.8-live"
    assert body["live"]["voice"] == "Kore"
    assert body["live"]["language"] == "en-IN"


def test_live_language_defaults_to_english_india():
    from app.api.routes.voice import _normalise_language

    assert _normalise_language(None) == "en-IN"
    assert _normalise_language("") == "en-IN"
    assert _normalise_language("es-ES") == "en-IN"
    assert _normalise_language("en_US") == "en-US"
    assert _normalise_language("en-GB") == "en-GB"


def test_live_voice_ignores_unknown_names(monkeypatch):
    from app.api.routes.voice import _normalise_voice
    from app.core.config import settings

    monkeypatch.setattr(settings, "ai_tts_voice", "Puck")
    assert _normalise_voice("Kore") == "Kore"
    assert _normalise_voice("not-a-voice") == "Puck"
    assert _normalise_voice(None) == "Puck"


async def test_gemini_tts_sends_english_language_code(monkeypatch):
    captured: list = []
    payload = {"candidates": [{"content": {"parts": [
        {"inlineData": {"mimeType": "audio/wav", "data": base64.b64encode(b"RIFFok").decode()}}]}}]}
    monkeypatch.setattr(voice, "_post", _fake_post(payload, captured))
    tts = voice.GeminiTextToSpeech("tts", "Kore", "k", "en-IN")
    await tts.synthesize("hello")
    speech = captured[0][1]["json"]["generationConfig"]["speechConfig"]
    assert speech["languageCode"] == "en-IN"

    tts_es = voice.GeminiTextToSpeech("tts", "Kore", "k", "es-ES")
    assert tts_es.language == "en-IN"


def test_voice_live_websocket_disabled_rejects(client, monkeypatch):
    monkeypatch.setattr(voice, "is_live_enabled", lambda: False)
    from app.core.config import settings as _s
    with client.websocket_connect("/api/voice/live", subprotocols=["iris-auth", _s.get_effective_api_token()]) as ws:
        msg = ws.receive_json()
        assert msg["type"] == "error"
        assert "not configured" in msg["message"]


@pytest.mark.asyncio
async def test_gemini_tts_is_live_model_detection():
    tts = voice.GeminiTextToSpeech("gemini-3.8-live, gemini-3.8-flash-tts", "Kore", "fake-key")
    assert tts._is_live_model("gemini-3.8-live") is True
    assert tts._is_live_model("gemini-3.8-flash-tts") is False


@pytest.mark.asyncio
async def test_groq_stt_transcribes_via_openai_endpoint(monkeypatch):
    captured: list = []
    payload = {"text": "Meeting scheduled for 4 PM."}
    monkeypatch.setattr(voice, "_post", _fake_post(payload, captured))
    groq = voice.GroqSpeechToText("gsk_fake", "whisper-large-v3-turbo")
    text = await groq.transcribe(b"riffaudio", "audio/wav")
    assert text == "Meeting scheduled for 4 PM."
    assert captured[0][0] == "https://api.groq.com/openai/v1/audio/transcriptions"


@pytest.mark.asyncio
async def test_resilient_stt_falls_back_when_primary_fails():
    failing_primary = FakeSTT(error=voice.VoiceError("Groq 429 rate limit", rate_limited=True))
    healthy_fallback = FakeSTT("Fallback transcription succeeded.")
    resilient = voice.ResilientSpeechToText(primary=failing_primary, fallback=healthy_fallback)
    result = await resilient.transcribe(b"audio", "audio/webm")
    assert result == "Fallback transcription succeeded."


def test_factory_uses_groq_when_key_and_provider_configured(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "groq_api_key", "gsk_test")
    monkeypatch.setattr(settings, "ai_stt_provider", "groq")
    stt = voice.get_speech_to_text()
    assert isinstance(stt, voice.ResilientSpeechToText)
    assert isinstance(stt.primary, voice.GroqSpeechToText)


def test_live_connect_config_sets_hybrid_vad_and_omits_thinking_config():
    from google.genai import types
    from app.api.routes.voice import _build_live_connect_config

    cfg = _build_live_connect_config(
        language="en-IN",
        voice_name="Aoede",
        system_instruction="Be concise.",
        tools_list=[],
    )
    assert cfg.realtime_input_config is not None
    aad = cfg.realtime_input_config.automatic_activity_detection
    assert aad is not None
    assert aad.silence_duration_ms == 350
    assert aad.prefix_padding_ms == 100
    assert aad.end_of_speech_sensitivity == types.EndSensitivity.END_SENSITIVITY_HIGH
    assert getattr(cfg, "thinking_config", None) is None
    assert cfg.session_resumption is not None
    assert getattr(cfg.session_resumption, "transparent", None) is None


def test_voice_bridge_marks_slow_tools_non_blocking():
    from types import SimpleNamespace
    from google.genai import types
    from app.ai.voice_bridge import UnifiedVoiceBridge

    bridge = UnifiedVoiceBridge(lambda: None, SimpleNamespace(id="u1", name="Kirtan"))
    tools = bridge.get_live_tools()
    assert len(tools) == 1
    decls = {d.name: d for d in tools[0].function_declarations}
    for slow_name in ("dispatch_autonomous_task", "execute_iris_command", "manage_daily_tasks", "capture_and_explain_screen", "query_brain", "get_today_overview"):
        assert decls[slow_name].behavior == types.Behavior.NON_BLOCKING
    assert decls["resolve_pending_approval"].behavior != types.Behavior.NON_BLOCKING


@pytest.mark.asyncio
async def test_local_first_kokoro_used_before_cloud_tts_and_falls_back_on_error(monkeypatch):
    class FakeLocalKokoro(voice.TextToSpeech):
        provider = "local_kokoro"
        model = "kokoro-v1.0.int8"
        stream_rate = 24000

        def __init__(self, fail: bool = False) -> None:
            self.fail = fail
            self.calls = 0

        async def stream(self, text: str):
            self.calls += 1
            if self.fail:
                raise voice.VoiceError("kokoro error")
            yield b"\x01\x02" * 64

    cloud_calls = 0

    async def fake_stream_rest(self, model: str, text: str):
        nonlocal cloud_calls
        cloud_calls += 1
        yield b"\x03\x04" * 64

    monkeypatch.setattr(voice.GeminiTextToSpeech, "_stream_rest", fake_stream_rest)

    # 1. Healthy Kokoro runs first with 0 cloud calls
    kokoro_ok = FakeLocalKokoro(fail=False)
    tts = voice.GeminiTextToSpeech(
        "gemini-3.8-flash-lite-tts",
        "Aoede",
        "fake-key",
        kokoro_fallback=kokoro_ok,
        prefer_kokoro_first=True,
    )
    chunks = [c async for c in tts.stream("Hello")]
    assert len(chunks) == 1
    assert kokoro_ok.calls == 1
    assert cloud_calls == 0
    assert tts.last_engine == "LOCAL_KOKORO"

    # 2. Failing Kokoro seamlessly falls back to Gemini cloud TTS
    kokoro_bad = FakeLocalKokoro(fail=True)
    tts2 = voice.GeminiTextToSpeech(
        "gemini-3.8-flash-lite-tts",
        "Aoede",
        "fake-key",
        kokoro_fallback=kokoro_bad,
        prefer_kokoro_first=True,
    )
    chunks2 = [c async for c in tts2.stream("Hello")]
    assert len(chunks2) == 1
    assert kokoro_bad.calls == 1
    assert cloud_calls == 1
    assert tts2.last_engine == "STREAM_TTS"


@pytest.mark.asyncio
async def test_default_cascade_is_cloud_first_and_keeps_kokoro_unloaded(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "gemini_api_key", "fake-key")
    monkeypatch.setattr(settings, "ai_tts_provider", "gemini")
    monkeypatch.setattr(settings, "ai_tts_model", "gemini-3.8-flash-lite-tts,gemini-3.8-flash-tts")
    monkeypatch.setattr(settings, "ai_prefer_kokoro_first", False)
    monkeypatch.setattr(voice, "_kokoro_singleton", None)

    cloud_models_tried: list[str] = []

    async def fake_stream_rest(self, model: str, text: str):
        cloud_models_tried.append(model)
        yield b"\x05\x06" * 64

    monkeypatch.setattr(voice.GeminiTextToSpeech, "_stream_rest", fake_stream_rest)

    tts = voice.get_text_to_speech()
    assert isinstance(tts, voice.GeminiTextToSpeech)
    assert tts._prefer_kokoro_first is False

    chunks = [c async for c in tts.stream("Hello Kirtan, IRIS is ready.")]
    assert len(chunks) == 1
    assert cloud_models_tried == ["gemini-3.8-flash-lite-tts"]
    assert tts.last_engine == "STREAM_TTS"
    assert voice._kokoro_singleton is None


@pytest.mark.asyncio
async def test_cloud_429_fails_over_to_chunked_kokoro_stream(monkeypatch):
    class FakeChunkedKokoro(voice.LocalKokoroTTS):
        def __init__(self) -> None:
            super().__init__(voice="af_heart")
            self.clauses: list[str] = []

        def _synth_sentence_pcm(self, sentence: str) -> bytes:
            self.clauses.append(sentence)
            return b"\x01\x02" * 32

    async def always_429(self, model: str, text: str):
        raise voice.VoiceError("Speech synthesis failed (HTTP 429).", rate_limited=True)
        yield b""  # pragma: no cover

    monkeypatch.setattr(voice.GeminiTextToSpeech, "_stream_rest", always_429)

    kokoro = FakeChunkedKokoro()
    tts = voice.GeminiTextToSpeech(
        "gemini-3.8-flash-lite-tts,gemini-3.8-flash-tts",
        "Aoede",
        "fake-key",
        kokoro_fallback=kokoro,
        prefer_kokoro_first=False,
    )
    text = "Good evening Kirtan, everything is synced and ready. What should we focus on next?"
    chunks = [c async for c in tts.stream(text)]
    assert tts.last_engine == "LOCAL_KOKORO"
    assert len(chunks) >= 2
    assert len(kokoro.clauses) >= 2
    assert kokoro.clauses[0].endswith((".", "!", "?", ";", ","))


def test_live_model_chain_defaults_to_gemini_4_live_with_3_8_failover(monkeypatch):
    from app.ai.providers.gemini import is_paid_only_gemini_model
    from app.api.routes.voice import _build_live_connect_config, _resolve_live_model_chain
    from app.core.config import Settings, settings

    fresh = Settings(_env_file=None)
    assert fresh.ai_live_model == "gemini-4-live"
    assert fresh.ai_live_fallback_models == "gemini-3.8-live"
    assert fresh.ai_live_thinking_level == "low"
    assert is_paid_only_gemini_model("gemini-4-live") is False

    monkeypatch.setattr(settings, "ai_live_model", "gemini-4-live")
    monkeypatch.setattr(settings, "ai_live_fallback_models", "gemini-3.8-live")
    monkeypatch.setattr(settings, "ai_live_thinking_level", "low")
    assert _resolve_live_model_chain() == ["gemini-4-live", "gemini-3.8-live"]

    cfg = _build_live_connect_config(
        language="en-IN",
        voice_name="Aoede",
        system_instruction="Be concise.",
        tools_list=[],
        model_name="gemini-4-live",
    )
    assert getattr(cfg, "thinking_config", None) is not None
    assert cfg.thinking_config.include_thoughts is False


def test_live_websocket_fails_over_from_gemini_4_live_to_3_8_and_forwards_interaction_status(client, monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from app.api.routes import voice as voice_routes
    from app.core.config import settings

    monkeypatch.setattr(voice, "is_live_enabled", lambda: True)
    monkeypatch.setattr(settings, "ai_live_model", "gemini-4-live")
    monkeypatch.setattr(settings, "ai_live_fallback_models", "gemini-3.8-live")
    monkeypatch.setattr(
        voice_routes,
        "_load_live_voice_context",
        lambda **kw: (SimpleNamespace(id=1, name="Kirtan"), "Kirtan", "", ""),
    )

    attempted_models: list[str] = []

    class FakeSession:
        async def send_client_content(self, **kwargs):
            pass

        async def send_realtime_input(self, **kwargs):
            pass

        async def receive(self):
            yield SimpleNamespace(
                tool_call=None,
                server_content=SimpleNamespace(
                    model_turn=None,
                    output_transcription=None,
                    input_transcription=None,
                    interaction_status="PROCESSING",
                    turn_complete=True,
                    interrupted=False,
                ),
            )

    class FakeLive:
        @asynccontextmanager
        async def connect(self, *, model, config):
            attempted_models.append(model)
            if model == "gemini-4-live":
                raise RuntimeError("503 UNAVAILABLE on gemini-4-live")
            yield FakeSession()

    fake_client = SimpleNamespace(
        _api_client=SimpleNamespace(vertexai=False),
        aio=SimpleNamespace(live=FakeLive()),
    )
    monkeypatch.setattr(voice, "get_genai_client", lambda: fake_client)

    from app.core.config import settings as _s
    with client.websocket_connect("/api/voice/live?input_rate=16000", subprotocols=["iris-auth", _s.get_effective_api_token()]) as ws:
        ready = ws.receive_json()
        assert ready["type"] == "ready"
        assert ready["model"] == "gemini-3.8-live"

        # Receive interaction_status, latency_metrics, and turn_complete without crashing
        seen_types = []
        for _ in range(3):
            msg = ws.receive_json()
            seen_types.append(msg["type"])
            if msg["type"] == "interaction_status":
                assert msg["status"] == "PROCESSING"
        assert "interaction_status" in seen_types
        assert "turn_complete" in seen_types

    assert attempted_models == ["gemini-4-live", "gemini-3.8-live"]
