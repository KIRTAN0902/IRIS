"""Unit tests for response_sanitizer, Gemini-only failover chain, and natural chat harness."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from app.agent.harness import AgentHarness
from app.agent.registry import ToolRegistry
from app.ai import voice
from app.ai.capabilities import ModelCapabilities
from app.ai.provider import AIProvider, ChatMessage, ChatResult
from app.ai.providers.gemini import GeminiProvider, active_turn_backend
from app.ai.response_sanitizer import StreamingMarkupSanitizer, sanitize_model_response


def test_sanitizer_unwraps_closed_and_unclosed_final_answer_tool_call():
    closed = (
        '<tool_call>\n<function=final_answer>\n'
        '{"answer": "Here are your priorities:\\n\\n1. Ship IRIS\\n2. Review PR", '
        '"evidence": ["task_1", "task_2"]}\n</function>\n</tool_call>'
    )
    res = sanitize_model_response(closed)
    assert res.recovered_markup is True
    assert "<tool_call>" not in res.text
    assert "final_answer" not in res.text
    assert '"evidence"' not in res.text
    assert res.text == "Here are your priorities:\n\n1. Ship IRIS\n2. Review PR"
    assert res.evidence == ["task_1", "task_2"]

    # Truncated / unclosed tag & missing closing brace
    unclosed = (
        '<tool_call>\n<function=final_answer>\n'
        '{"answer": "Top task today:\\n\\nFinish report.", "evidence": ["db:tasks"]'
    )
    res2 = sanitize_model_response(unclosed)
    assert res2.recovered_markup is True
    assert res2.text == "Top task today:\n\nFinish report."
    assert res2.evidence == ["db:tasks"]


def test_sanitizer_unwraps_raw_json_answer_without_xml():
    raw = '{"answer": "Good morning!\\n\\nYou have 2 meetings.", "evidence": ["cal:1"]}'
    res = sanitize_model_response(raw)
    assert res.recovered_markup is True
    assert res.text == "Good morning!\n\nYou have 2 meetings."
    assert res.evidence == ["cal:1"]


def test_sanitizer_recovers_non_final_tool_call_for_execution():
    raw = '<tool_call>\n<function=search_knowledge>\n{"query": "top priorities", "limit": 5}\n</function>\n</tool_call>'
    res = sanitize_model_response(raw)
    assert res.recovered_markup is True
    assert len(res.recovered_tool_calls) == 1
    tc = res.recovered_tool_calls[0]
    assert tc.name == "search_knowledge"
    assert tc.arguments == {"query": "top priorities", "limit": 5}


def test_sanitizer_strips_think_and_streaming_handles_split_tags():
    raw = "<think>internal reasoning about user</think>\nHello Kirtan! Ready to go."
    res = sanitize_model_response(raw)
    assert res.recovered_markup is True
    assert res.text == "Hello Kirtan! Ready to go."

    # Streaming chunks split right across "<think>" and "<tool_call>"
    stream = StreamingMarkupSanitizer()
    chunks = ["Hi ", "<th", "ink>secret", " plan</th", "ink>there! ", "Value: x < 500."]
    emitted = "".join(stream.feed(c) for c in chunks) + stream.flush()
    assert emitted == "Hi there! Value: x < 500."


def test_sanitizer_preserves_angle_brackets_and_code_blocks_and_never_blanks():
    prose = "Check `x < 500` and `y > 10`.\n\n```python\nif a < b:\n    print(a)\n```"
    res = sanitize_model_response(prose)
    assert res.recovered_markup is False
    assert res.text == prose

    only_think = "<think>only thoughts, forgot to answer</think>"
    res_empty = sanitize_model_response(only_think)
    assert res_empty.text.strip() != ""


@pytest.mark.asyncio
async def test_gemini_only_failover_chain_excludes_groq_and_preserves_groq_stt(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "gemini_api_key", "fake-gemini-key")
    monkeypatch.setattr(settings, "groq_api_key", "gsk_fake_for_stt_only")
    monkeypatch.setattr(settings, "ai_stt_provider", "groq")

    # 1. Groq STT remains active and untouched
    stt = voice.get_speech_to_text()
    assert isinstance(stt, voice.ResilientSpeechToText)
    assert isinstance(stt.primary, voice.GroqSpeechToText)

    # 2. GeminiProvider failover chain contains zero Groq/Qwen models
    provider = GeminiProvider(
        api_key="fake-gemini-key",
        model="gemini-4-hydrogen",
        fallback_model="gemini-3.8-flash",
        max_retries=0,
    )
    all_backends = [provider._chat_backend]
    if provider._fallback_chat_backend:
        all_backends.append(provider._fallback_chat_backend)
    all_backends.extend(provider._secondary_fallbacks)

    assert [b.name for b in all_backends] == ["gemini", "gemini", "gemini"]
    assert [b.model for b in all_backends] == [
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-3.5-flash-lite",
    ]

    # 3. 503 on Hydrogen -> 429 on 3.8-flash -> succeeds on 3.5-flash-lite
    called: list[str] = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            m = json["model"]
            called.append(m)
            if m == "gemini-4-hydrogen":
                return httpx.Response(503, request=httpx.Request("POST", url), text="high demand")
            if m == "gemini-3.8-flash":
                return httpx.Response(429, request=httpx.Request("POST", url), text="quota")
            return httpx.Response(
                200,
                request=httpx.Request("POST", url),
                json={"choices": [{"message": {"content": "Clean markdown reply."}}]},
            )

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    active_turn_backend.set(None)
    res = await provider.chat([ChatMessage(role="user", content="hello")])
    assert res.content == "Clean markdown reply."
    assert called == ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite"]


@pytest.mark.asyncio
async def test_harness_native_chat_returns_clean_markdown_without_final_answer_tool():
    seen_tool_names: list[list[str]] = []

    class FakeProseProvider(AIProvider):
        name = "gemini"
        model = "gemini-4-hydrogen"
        enabled = True
        capabilities = ModelCapabilities(native_tools=True)

        async def chat(self, messages, *, tools=None, **kwargs):
            seen_tool_names.append([t.name for t in (tools or [])])
            return ChatResult(content="**Today's Priorities**\n\n1. Finish IRIS chat fix\n2. Test voice")

        async def generate_structured(self, *, system, prompt, schema):
            raise NotImplementedError

    harness = AgentHarness(ToolRegistry())
    res = await harness.run(
        provider=FakeProseProvider(),
        db=SimpleNamespace(),
        user=SimpleNamespace(id=1, name="Kirtan"),
        system_prompt="You are IRIS.",
        history=[],
        user_message="What are my priorities?",
    )
    assert "final_answer" not in seen_tool_names[0]
    assert res.response.message == "**Today's Priorities**\n\n1. Finish IRIS chat fix\n2. Test voice"
    assert '"evidence"' not in res.response.message
