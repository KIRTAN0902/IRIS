"""Universal egress secret redaction for cloud LLM boundaries, tool outputs, and logs.

Egress-only: NEVER used to mutate local SQLite writes. Scrubs PEM keys, API keys/tokens,
JWTs, labeled passwords/PINs, contextual OTPs, Luhn-validated payment card numbers,
and filtered host secret environment variables (length >= 8) before data leaves localhost.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

_ENV_SECRET_NAME_RE = re.compile(
    r"(KEY|SECRET|TOKEN|PASSWORD|PASS|AUTH|PRIVATE|CREDENTIAL|COOKIE|DSN)",
    re.IGNORECASE,
)

_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.IGNORECASE,
)

_TOKEN_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-proj-[A-Za-z0-9_-]{16,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_-]{16,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"\bgh[po]_[A-Za-z0-9_]{20,}\b"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"), "[REDACTED_SLACK_TOKEN]"),
    (re.compile(r"\bgsk_[A-Za-z0-9]{20,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bnvapi-[A-Za-z0-9_-]{20,}\b"), "[REDACTED_API_KEY]"),
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
        "[REDACTED_JWT]",
    ),
)

_LABELED_SECRET_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|passphrase|pin|mpin|cvv|secret|api[_-]?key|access[_-]?token)"
    r"(\s*[:=]\s*['\"]?)([^\s'\",;}{]{4,})(['\"]?)"
)

_OTP_FORWARD_RE = re.compile(
    r"(?i)(\b(?:otp|one[- ]?time[- ]?pass(?:word|code)?|verification\s+code|security\s+code|"
    r"upi\s+pin|auth(?:entication)?\s+code|2fa\s+code|mfa\s+code|bank\s+code)\b"
    r"[^0-9]{0,28})(\b\d{4,8}\b)"
)

_OTP_REVERSE_RE = re.compile(
    r"(?i)(\b\d{4,8}\b)([^0-9]{0,28}\b(?:is\s+your\s+(?:otp|verification\s+code|security\s+code)|"
    r"otp\b|verification\s+code\b|upi\s+pin\b))"
)

# Candidate 13-19 digit card sequences separated optionally by spaces or hyphens.
_CARD_CANDIDATE_RE = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")


def is_luhn_valid(digits: str) -> bool:
    """Return True if ``digits`` (length 13-19) satisfies the Luhn checksum."""
    if not digits.isdigit() or not (13 <= len(digits) <= 19):
        return False
    # Reject trivial all-same-digit sequences (e.g. 0000000000000000)
    if len(set(digits)) == 1:
        return False
    total = 0
    parity = len(digits) % 2
    for idx, ch in enumerate(digits):
        d = ord(ch) - 48
        if idx % 2 == parity:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return (total % 10) == 0


def _redact_luhn_cards(text: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        raw = match.group(0)
        digits = re.sub(r"[ -]", "", raw)
        if is_luhn_valid(digits):
            return "[REDACTED_CARD]"
        return raw

    return _CARD_CANDIDATE_RE.sub(_replace, text)


def _collect_host_env_secrets() -> list[str]:
    """Snapshot sensitive host environment values whose key matches secret names and len >= 8."""
    secrets_found: list[str] = []
    seen: set[str] = set()
    for key, val in os.environ.items():
        if not key or not val:
            continue
        if not _ENV_SECRET_NAME_RE.search(key):
            continue
        clean = val.strip()
        if len(clean) < 8 or clean in seen:
            continue
        seen.add(clean)
        secrets_found.append(clean)
    # Replace longer secrets first to avoid partial-prefix leaks
    secrets_found.sort(key=len, reverse=True)
    return secrets_found


class EgressRedactor:
    """Universal egress redactor for cloud LLM prompts, tool outputs, and logs."""

    def redact_text(self, text: str) -> str:
        if not text or not isinstance(text, str):
            return text

        out = _PEM_PRIVATE_KEY_RE.sub("[REDACTED_PRIVATE_KEY]", text)

        for pattern, replacement in _TOKEN_PATTERNS:
            out = pattern.sub(replacement, out)

        out = _LABELED_SECRET_RE.sub(r"\1\2[REDACTED_SECRET]\4", out)
        out = _OTP_FORWARD_RE.sub(r"\1[REDACTED_OTP]", out)
        out = _OTP_REVERSE_RE.sub(r"[REDACTED_OTP]\2", out)
        out = _redact_luhn_cards(out)

        for secret_val in _collect_host_env_secrets():
            if secret_val in out:
                out = out.replace(secret_val, "[REDACTED_ENV_SECRET]")

        return out

    def redact_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, list):
            return [self.redact_value(item) for item in value]
        if isinstance(value, tuple):
            return tuple(self.redact_value(item) for item in value)
        if isinstance(value, dict):
            return {k: self.redact_value(v) for k, v in value.items()}
        return value


egress_redactor = EgressRedactor()


def egress_redact(value: Any) -> Any:
    """Redact secrets from strings or nested JSON-like structures prior to cloud egress or logging."""
    return egress_redactor.redact_value(value)


class EgressSecretLogFilter(logging.Filter):
    """Logging filter that scrubs secrets from log messages and args before emission."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.msg, str):
                record.msg = egress_redactor.redact_text(record.msg)
            if record.args:
                if isinstance(record.args, tuple):
                    record.args = tuple(
                        egress_redactor.redact_text(a) if isinstance(a, str) else a
                        for a in record.args
                    )
                elif isinstance(record.args, dict):
                    record.args = {
                        k: (egress_redactor.redact_text(v) if isinstance(v, str) else v)
                        for k, v in record.args.items()
                    }
        except Exception:
            pass
        return True


__all__ = [
    "EgressRedactor",
    "EgressSecretLogFilter",
    "egress_redact",
    "egress_redactor",
    "is_luhn_valid",
]
