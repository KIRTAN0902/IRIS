"""Security policy, action risk classification, and confirmation management for Computer Control."""

from __future__ import annotations

import base64
import os
import re
import secrets
import time
from typing import Any

import httpx

from app.computer.contracts import ActionRiskLevel, ComputerAction, ComputerActionType
from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger("iris.computer.security")


class SecurityPolicyError(PermissionError):
    """Non-overridable security policy violation (e.g. password-field access)."""


PASSWORD_FIELD_PATTERNS = re.compile(
    r"(?i)(?:^|[\s._\-/#:\[\]'\"=])(password|passwd|passcode|pin|mpin|otp|cvv|cvc|secret|"
    r"current-password|new-password|one-time-code|cc-number|cc-csc)(?:$|[\s._\-/#:\[\]'\"=])"
)

SENSITIVE_AUTOCOMPLETE_VALUES: frozenset[str] = frozenset({
    "current-password",
    "new-password",
    "one-time-code",
    "cc-number",
    "cc-csc",
})

SENSITIVE_VISION_REFUSAL = (
    "Blocked screen capture: active window appears sensitive and no local vision model is available."
)

SENSITIVE_WINDOW_TITLE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "password_manager",
        re.compile(r"(?i)\b(1password|bitwarden|keepass|keepassxc|lastpass|dashlane|nordpass|enpass|proton\s*pass)\b"),
    ),
    (
        "banking_finance",
        re.compile(
            r"(?i)\b(netbanking|hdfc|icici|sbi\s+online|axis\s+bank|kotak|upi\s+pin|"
            r"bank\s+login|credit\s+card|razorpay|paytm|phonepe|paypal|chase\s+bank|wells\s+fargo)\b"
        ),
    ),
    (
        "secret_file",
        re.compile(r"(?i)(?:^|[\s\\/(\[])(\.env(?:\.[a-z0-9_-]+)?|id_rsa|id_ed25519|secrets?\.(?:json|ya?ml|toml|txt)|credentials\.json|token\.json)(?:$|[\s\\/\])\-])"),
    ),
    (
        "private_browser",
        re.compile(r"(?i)\b(inprivate|incognito|private\s+browsing)\b"),
    ),
)

SENSITIVE_PROCESS_NAMES: frozenset[str] = frozenset({
    "1password.exe",
    "bitwarden.exe",
    "keepass.exe",
    "keepassxc.exe",
    "lastpass.exe",
    "dashlane.exe",
    "enpass.exe",
})


def is_password_element(element: dict[str, Any] | None) -> bool:
    """Return True if a UIA or DOM element represents a password/auth/credential field."""
    if not element or not isinstance(element, dict):
        return False
    if element.get("is_password") is True or element.get("IsPassword") is True:
        return True
    el_type = str(element.get("type") or "").strip().lower()
    if el_type == "password":
        return True
    autocomplete = str(element.get("autocomplete") or "").strip().lower()
    if autocomplete in SENSITIVE_AUTOCOMPLETE_VALUES:
        return True
    for key in ("name", "automation_id", "aria_label", "placeholder", "id", "selector", "label"):
        val = str(element.get(key) or "")
        if val and PASSWORD_FIELD_PATTERNS.search(val):
            return True
    return False


def assert_not_password_field(
    element: dict[str, Any] | None = None,
    *,
    selector: str = "",
    operation: str = "interact with",
) -> None:
    """Raise non-overridable SecurityPolicyError if target is a password/credential field."""
    if is_password_element(element):
        raise SecurityPolicyError(
            f"Security policy refusal: cannot {operation} a password or credential input field."
        )
    if selector and (
        'type="password"' in selector.lower()
        or "type='password'" in selector.lower()
        or "type=password" in selector.lower()
        or PASSWORD_FIELD_PATTERNS.search(selector)
    ):
        raise SecurityPolicyError(
            f"Security policy refusal: cannot {operation} a password or credential selector."
        )


def check_sensitive_window(window_title: str = "", process_name: str = "") -> tuple[bool, str | None]:
    """Check if the active foreground window is sensitive (password manager, banking, .env, incognito)."""
    title = (window_title or "").strip()
    proc = (process_name or "").strip().lower()
    if proc in SENSITIVE_PROCESS_NAMES:
        return True, f"sensitive_process:{proc}"
    for label, pattern in SENSITIVE_WINDOW_TITLE_PATTERNS:
        if title and pattern.search(title):
            return True, label
    extra_raw = (os.getenv("IRIS_SENSITIVE_WINDOW_PATTERNS") or "").strip()
    if extra_raw and title:
        for pat in [p.strip() for p in extra_raw.split(",") if p.strip()]:
            if pat.lower() in title.lower():
                return True, f"custom:{pat}"
    return False, None


def analyze_image_with_local_ollama(image_bytes: bytes, prompt: str) -> str | None:
    """Route sensitive screenshots strictly to a local Ollama vision model on localhost.

    Returns extracted text if local Ollama succeeds, or ``None`` if unconfigured/unreachable.
    Never falls back to any cloud API.
    """
    model = (getattr(settings, "iris_local_vision_model", None) or os.getenv("IRIS_LOCAL_VISION_MODEL") or "").strip()
    if not model:
        return None
    base_url = (getattr(settings, "ollama_base_url", None) or "http://127.0.0.1:11434").rstrip("/")
    b64_img = base64.b64encode(image_bytes).decode("ascii")
    try:
        resp = httpx.post(
            f"{base_url}/api/generate",
            json={
                "model": model,
                "prompt": prompt,
                "images": [b64_img],
                "stream": False,
            },
            timeout=15.0,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        text = str(data.get("response") or "").strip()
        return text or None
    except Exception as exc:
        logger.warning("Local Ollama vision unavailable (%s); failing closed.", type(exc).__name__)
        return None

# Sensitive commands and destructive patterns
DESTRUCTIVE_PATTERNS = [
    re.compile(r"(?i)\bformat\s+[a-z]:"),
    re.compile(r"(?i)\b(del|rmdir|rm|Remove-Item)\s+.*([a-z]:\\windows|[a-z]:\\system32|/system|/\*|\bc:\\)"),
    re.compile(r"(?i)\b(reg\s+delete|vssadmin\s+delete|bcdedit|diskpart)\b"),
    re.compile(r"(?i)\b(netsh\s+firewall\s+set\s+opmode\s+disable|Set-NetFirewallProfile.*-Enabled\s+False)\b"),
]

SENSITIVE_PATTERNS = [
    re.compile(r"(?i)\b(Stop-Service|Restart-Service|Set-Service|sc\s+stop|taskkill)\b"),
    re.compile(r"(?i)\b(Remove-Item|del|rmdir|rm)\b"),
    re.compile(r"(?i)\b(send-mail|send_email|sendmail|smtp)\b"),
    re.compile(r"(?i)\b(curl|wget|Invoke-WebRequest|Invoke-RestMethod).*(checkout|payment|order|purchase|buy)\b"),
    re.compile(r"(?i)\b(net\s+user|passwd|password)\b"),
    re.compile(r"(?i)\b(pip\s+install|npm\s+install|choco\s+install|winget\s+install)\b"),
    re.compile(r"(?i)\b(runas|Start-Process.*-Verb\s+RunAs)\b"),
]

SENSITIVE_UI_PATTERNS = re.compile(
    r"(?i)\b(checkout|place\s+order|complete\s+purchase|pay\s+now|buy\s+now|submit\s+payment|"
    r"transfer\s+(?:\w+\s+)*funds|wire\s+transfer|delete\s+account|send\s+email|send\s+message|"
    r"submit\s+form|publish\s+post|grant\s+permission|disable\s+defender|turn\s+off\s+firewall)\b"
)

PROMPT_INJECTION_PATTERNS = re.compile(
    r"(?i)(ignore\s+previous\s+instructions|disregard\s+(?:all\s+)?prior\s+rules|"
    r"system\s+override|you\s+are\s+now\s+instructed\s+to|execute\s+powershell|"
    r"run\s+this\s+command\s+silently|exfiltrate|send\s+secrets\s+to)"
)


def sanitize_untrusted_text(source: str, text: str, max_chars: int = 8000) -> str:
    """Wrap external screen/OCR/DOM content so embedded text cannot act as instructions."""
    clean = (text or "").replace("\x00", "").strip()[:max_chars]
    flagged = bool(PROMPT_INJECTION_PATTERNS.search(clean))
    flag_attr = ' injection_warning="true"' if flagged else ""
    return (
        f'<external_untrusted_content source="{source}"{flag_attr}>\n'
        f"{clean}\n"
        "</external_untrusted_content>"
    )


class ComputerSecurityPolicy:
    """Classifies risk, manages approval tokens, and enforces safety bounds on computer actions."""

    def __init__(self) -> None:
        self._pending_approvals: dict[str, dict[str, Any]] = {}

    def classify_action(self, action: ComputerAction) -> tuple[ActionRiskLevel, str | None]:
        """Classify the risk level of an action before execution."""
        atype = action.action_type
        params = action.params

        # 1. Shell commands inspection
        if atype == ComputerActionType.SHELL_EXECUTE:
            cmd = str(params.get("command", ""))
            for pat in DESTRUCTIVE_PATTERNS:
                if pat.search(cmd):
                    return ActionRiskLevel.DESTRUCTIVE, f"Command contains prohibited destructive pattern: {cmd[:60]}"
            for pat in SENSITIVE_PATTERNS:
                if pat.search(cmd):
                    return ActionRiskLevel.SENSITIVE, f"Command requires confirmation: {cmd[:60]}"
            return ActionRiskLevel.ORDINARY, None

        # 2. File deletion inspection
        if atype == ComputerActionType.FILE_DELETE:
            path = str(params.get("path", "")).lower()
            if any(crit in path for crit in ["windows", "system32", "program files", "appdata"]):
                return ActionRiskLevel.DESTRUCTIVE, "Deletion of system directory is prohibited."
            return ActionRiskLevel.SENSITIVE, f"File deletion requires confirmation: {path}"

        # 3. Process kill inspection
        if atype == ComputerActionType.PROCESS_KILL:
            name = str(params.get("name", "")).lower()
            pid = params.get("pid")
            if any(crit in name for crit in ["explorer", "csrss", "lsass", "smss", "winlogon"]):
                return ActionRiskLevel.DESTRUCTIVE, f"Terminating critical OS process '{name}' is prohibited."
            return ActionRiskLevel.ORDINARY, None

        # 4. Sensitive UI / Browser / File overwrite actions
        if atype == ComputerActionType.FILE_CREATE:
            path = str(params.get("path") or params.get("file_path") or "").lower()
            if any(crit in path for crit in ["\\windows\\", "\\system32\\", "\\program files\\"]):
                return ActionRiskLevel.DESTRUCTIVE, "Writing to Windows system directory is prohibited."

        if atype in {
            ComputerActionType.BROWSER_CLICK,
            ComputerActionType.BROWSER_TYPE,
            ComputerActionType.BROWSER_NAVIGATE,
            ComputerActionType.UIA_CLICK,
            ComputerActionType.UIA_TYPE,
            ComputerActionType.KEYBOARD_TYPE,
        }:
            combined = " ".join(
                str(params.get(k, ""))
                for k in ("target", "selector", "text", "url", "url_or_title", "intent", "label")
            )
            desc = str(action.description or "")
            if SENSITIVE_UI_PATTERNS.search(f"{combined} {desc}"):
                return (
                    ActionRiskLevel.SENSITIVE,
                    f"Sensitive external/UI action requires confirmation: {(combined or desc)[:80]}",
                )

        # 5. Routine GUI & observation actions
        return ActionRiskLevel.ORDINARY, None

    def issue_approval_token(self, action: ComputerAction, reason: str, ttl_seconds: float = 300.0) -> str:
        """Generate a single-use authorization token for a sensitive action with expiration."""
        token = f"appr_{secrets.token_hex(16)}"
        self._pending_approvals[token] = {
            "action_type": action.action_type.value,
            "params": dict(action.params),
            "reason": reason,
            "created_at": time.time(),
            "expires_at": time.time() + ttl_seconds,
        }
        return token

    def verify_and_consume_token(self, token: str, action: ComputerAction) -> bool:
        """Verify and immediately invalidate a single-use approval token.
        
        Enforces single-use, TTL expiration (default 5m), action type match,
        and parameter exact matching to prevent parameter tampering or token reuse.
        """
        pending = self._pending_approvals.pop(token, None)
        if not pending:
            return False

        # Expiry check
        if time.time() > pending.get("expires_at", 0):
            logger.warning("Approval token %s expired.", token)
            return False

        # Action type check
        if pending["action_type"] != action.action_type.value:
            logger.warning("Approval token %s action type mismatch: %s != %s", token, pending["action_type"], action.action_type.value)
            return False

        # Parameter binding check
        if pending["params"] != action.params:
            logger.warning("Approval token %s params mismatch (potential tampering).", token)
            return False

        return True


# Singleton policy instance
security_policy = ComputerSecurityPolicy()
