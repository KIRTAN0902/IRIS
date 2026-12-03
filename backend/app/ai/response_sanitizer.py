"""Response sanitizer for IRIS chat & agent outputs.

Prevents leaked reasoning tags (<think>), raw XML tool calls (<tool_call>,
<function=final_answer>), double-escaped newlines, and raw JSON {"answer": ...,
"evidence": [...]} wrappers from ever reaching user-visible chat bubbles while
preserving legitimate Markdown, code blocks, and angle-bracket comparisons
(e.g. ``x < 500``).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from app.ai.provider import ToolCallRequest
from app.core.logging import get_logger

logger = get_logger("iris.ai.response_sanitizer")

_THINK_CLOSED_RE = re.compile(r"<think\b[^>]*>[\s\S]*?</think\s*>", re.IGNORECASE)
_THINK_UNCLOSED_RE = re.compile(r"<think\b[^>]*>[\s\S]*$", re.IGNORECASE)

# Matches <tool_call>...<function=NAME>...payload...(optional </function></tool_call>)
_TOOL_CALL_BLOCK_RE = re.compile(
    r"<tool_call\b[^>]*>\s*(?:<function=([A-Za-z0-9_.\-]+)\s*>)?([\s\S]*?)(?:</function\s*>\s*)?(?:</tool_call\s*>|$)",
    re.IGNORECASE,
)
# Matches bare <function=NAME>{...} without wrapping <tool_call>
_BARE_FUNCTION_RE = re.compile(
    r"<function=([A-Za-z0-9_.\-]+)\s*>([\s\S]*?)(?:</function\s*>|$)",
    re.IGNORECASE,
)
_STREAM_OPEN_TAG_PREFIXES = ("<tool_call", "<function=", "<think")


@dataclass
class SanitizedResponse:
    text: str
    evidence: list[str] = field(default_factory=list)
    recommended_action: dict[str, Any] | None = None
    missing_information: str | None = None
    recovered_tool_calls: list[ToolCallRequest] = field(default_factory=list)
    recovered_markup: bool = False


def _unescape_double_escaped(text: str) -> str:
    """Turn literal ``\\n`` / ``\\t`` sequences from doubly-escaped JSON strings into real whitespace."""
    if not text:
        return ""
    if "\\n" in text and "\n" not in text:
        text = text.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\t", "\t")
    elif "\\n\\n" in text:
        text = text.replace("\\r\\n", "\n").replace("\\n", "\n")
    return text.strip()


def _parse_lenient_json_object(raw: str) -> dict[str, Any] | None:
    """Parse a JSON object, tolerating trailing junk, unclosed braces, or parameter tags."""
    s = (raw or "").strip()
    if not s:
        return None

    # Handle <parameter=key>value</parameter> XML-style tool args if emitted
    param_matches = re.findall(
        r"<parameter=([A-Za-z0-9_.\-]+)\s*>([\s\S]*?)</parameter\s*>", s, re.IGNORECASE
    )
    if param_matches:
        parsed_params: dict[str, Any] = {}
        for k, v in param_matches:
            val = v.strip()
            try:
                parsed_params[k] = json.loads(val)
            except Exception:
                parsed_params[k] = _unescape_double_escaped(val)
        return parsed_params

    # Strip leading markdown fences if present
    s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s*```$", "", s)

    start = s.find("{")
    if start == -1:
        return None
    candidate = s[start:]

    # 1. Exact parse
    try:
        obj = json.loads(candidate)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass

    # 2. Trim to last balanced '}'
    end = candidate.rfind("}")
    if end > 0:
        try:
            obj = json.loads(candidate[: end + 1])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass

    # 3. Attempt closing truncated braces/quotes for partial final_answer payloads
    for suffix in ("}", '"}', '"]}', '"}]}'):
        try:
            obj = json.loads(candidate + suffix)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue

    # 4. Regex fallback for truncated {"answer": "..." or {"message": "..."}
    m_ans = re.search(r'"(?:answer|message)"\s*:\s*"((?:\\.|[^"\\])*)"?', candidate)
    if m_ans:
        raw_str = m_ans.group(1)
        try:
            decoded = json.loads(f'"{raw_str}"')
        except Exception:
            decoded = _unescape_double_escaped(raw_str)
        out: dict[str, Any] = {"answer": decoded}
        m_ev = re.search(r'"evidence"\s*:\s*\[([^\]]*)\]', candidate)
        if m_ev:
            ev_items = re.findall(r'"((?:\\.|[^"\\])*)"', m_ev.group(1))
            out["evidence"] = [e.replace('\\"', '"') for e in ev_items]
        return out

    return None


def _extract_final_payload(obj: dict[str, Any]) -> tuple[str, list[str], dict[str, Any] | None, str | None]:
    raw_msg = obj.get("answer") if obj.get("answer") is not None else obj.get("message")
    text = _unescape_double_escaped(str(raw_msg or ""))
    raw_ev = obj.get("evidence")
    evidence = [str(e) for e in raw_ev] if isinstance(raw_ev, list) else []
    rec = obj.get("recommended_action") if isinstance(obj.get("recommended_action"), dict) else None
    missing = str(obj["missing_information"]) if obj.get("missing_information") else None
    return text, evidence, rec, missing


def sanitize_model_response(raw_text: str | None) -> SanitizedResponse:
    """Clean leaked reasoning/tool markup and recover structured tool calls or final answers."""
    if not raw_text:
        return SanitizedResponse(text="")

    text = raw_text
    recovered_markup = False
    evidence: list[str] = []
    recommended_action: dict[str, Any] | None = None
    missing_information: str | None = None
    recovered_tool_calls: list[ToolCallRequest] = []

    # 1. Strip <think>...</think> blocks (closed and unclosed)
    if "<think" in text.lower():
        new_text = _THINK_CLOSED_RE.sub("", text)
        new_text = _THINK_UNCLOSED_RE.sub("", new_text)
        if new_text != text:
            recovered_markup = True
            text = new_text

    # 2. Recover <tool_call>...<function=NAME>...</tool_call> or bare <function=NAME>...
    extracted_final_text: str | None = None

    def _consume_tool_blocks(pattern: re.Pattern[str], source: str) -> str:
        nonlocal recovered_markup, extracted_final_text, recommended_action, missing_information
        pieces: list[str] = []
        last_end = 0
        for match in pattern.finditer(source):
            recovered_markup = True
            pieces.append(source[last_end : match.start()])
            last_end = match.end()
            fn_name = (match.group(1) or "").strip()
            body = (match.group(2) or "").strip()
            parsed = _parse_lenient_json_object(body)

            # Support JSON {"name": "...", "arguments": {...}} inside <tool_call>{...}</tool_call>
            if not fn_name and isinstance(parsed, dict) and isinstance(parsed.get("name"), str):
                fn_name = parsed["name"].strip()
                args_val = parsed.get("arguments") or parsed.get("parameters") or {}
                parsed = args_val if isinstance(args_val, dict) else _parse_lenient_json_object(str(args_val)) or {}

            if fn_name.lower() in {"final_answer", "final"} and isinstance(parsed, dict):
                f_text, f_ev, f_rec, f_miss = _extract_final_payload(parsed)
                if f_text:
                    extracted_final_text = f_text
                evidence.extend(f_ev)
                if f_rec:
                    recommended_action = f_rec
                if f_miss:
                    missing_information = f_miss
            elif fn_name:
                recovered_tool_calls.append(
                    ToolCallRequest(
                        id=f"recovered_{uuid4().hex[:8]}",
                        name=fn_name,
                        arguments=parsed if isinstance(parsed, dict) else {},
                    )
                )
            elif isinstance(parsed, dict) and ("answer" in parsed or "message" in parsed):
                f_text, f_ev, f_rec, f_miss = _extract_final_payload(parsed)
                if f_text:
                    extracted_final_text = f_text
                evidence.extend(f_ev)
                if f_rec:
                    recommended_action = f_rec
                if f_miss:
                    missing_information = f_miss
        pieces.append(source[last_end:])
        return "".join(pieces)

    if "<tool_call" in text.lower():
        text = _consume_tool_blocks(_TOOL_CALL_BLOCK_RE, text)
    if "<function=" in text.lower():
        text = _consume_tool_blocks(_BARE_FUNCTION_RE, text)

    # Remove any leftover stray closing XML tool tags
    if re.search(r"</(?:tool_call|function|think)\s*>", text, re.IGNORECASE):
        recovered_markup = True
        text = re.sub(r"</(?:tool_call|function|think)\s*>", "", text, flags=re.IGNORECASE)

    text = text.strip()

    # 3. Recover raw JSON {"answer": "...", "evidence": [...]} emitted without XML tags
    if not extracted_final_text and text.startswith("{") and ('"answer"' in text or '"message"' in text):
        parsed_raw = _parse_lenient_json_object(text)
        if isinstance(parsed_raw, dict) and (
            "answer" in parsed_raw or ("message" in parsed_raw and "evidence" in parsed_raw)
        ):
            f_text, f_ev, f_rec, f_miss = _extract_final_payload(parsed_raw)
            if f_text:
                recovered_markup = True
                extracted_final_text = f_text
                evidence.extend(f_ev)
                if f_rec:
                    recommended_action = f_rec
                if f_miss:
                    missing_information = f_miss
                text = ""

    if extracted_final_text:
        text = extracted_final_text
    else:
        text = _unescape_double_escaped(text)

    # 4. Never produce a blank bubble when raw_text had content and no tool calls were recovered
    if not text and raw_text.strip() and not recovered_tool_calls:
        text = "I processed your request, though the response needed cleanup. Please ask again if anything is missing."

    return SanitizedResponse(
        text=text,
        evidence=evidence,
        recommended_action=recommended_action,
        missing_information=missing_information,
        recovered_tool_calls=recovered_tool_calls,
        recovered_markup=recovered_markup,
    )


class StreamingMarkupSanitizer:
    """Chunk-boundary-safe SSE sanitizer that suppresses <think> and <tool_call> tags."""

    def __init__(self) -> None:
        self._buf = ""
        self._in_suppressed_tag: str | None = None
        self._suppressed_buf = ""

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        self._buf += chunk
        out: list[str] = []

        while self._buf:
            if self._in_suppressed_tag:
                close_tag = f"</{self._in_suppressed_tag}>"
                combined = self._suppressed_buf + self._buf
                idx = combined.lower().find(close_tag)
                if idx != -1:
                    closed_block = combined[: idx + len(close_tag)]
                    self._buf = combined[idx + len(close_tag) :]
                    if self._in_suppressed_tag == "tool_call":
                        rec = sanitize_model_response(closed_block)
                        if rec.text and not rec.recovered_tool_calls:
                            out.append(rec.text)
                    self._in_suppressed_tag = None
                    self._suppressed_buf = ""
                    continue
                self._suppressed_buf = combined
                self._buf = ""
                break

            lt_idx = self._buf.find("<")
            if lt_idx == -1:
                out.append(self._buf)
                self._buf = ""
                break

            if lt_idx > 0:
                out.append(self._buf[:lt_idx])
                self._buf = self._buf[lt_idx:]

            low = self._buf.lower()
            matched_tag: str | None = None
            for prefix, tag_name in (("<think>", "think"), ("<think ", "think"), ("<tool_call>", "tool_call"), ("<tool_call ", "tool_call"), ("<tool_call\n", "tool_call"), ("<tool_call\r", "tool_call")):
                if low.startswith(prefix):
                    matched_tag = tag_name
                    break
            if matched_tag:
                self._in_suppressed_tag = matched_tag
                self._suppressed_buf = ""
                continue

            # Could this '<' be the start of a partial opening tag split across chunks?
            if any(p.startswith(low) for p in _STREAM_OPEN_TAG_PREFIXES):
                break

            # Legitimate '<' (e.g. "x < 500"): emit '<' and continue scanning
            out.append(self._buf[0])
            self._buf = self._buf[1:]

        return "".join(out)

    def flush(self) -> str:
        out: list[str] = []
        if self._in_suppressed_tag == "tool_call" and self._suppressed_buf:
            rec = sanitize_model_response(self._suppressed_buf + self._buf)
            if rec.text and not rec.recovered_tool_calls:
                out.append(rec.text)
        elif not self._in_suppressed_tag and self._buf:
            out.append(self._buf)
        self._buf = ""
        self._suppressed_buf = ""
        self._in_suppressed_tag = None
        return "".join(out)
