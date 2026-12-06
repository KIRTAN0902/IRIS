"""Deterministic Egress-Only 2-Tier Context Policy Engine for IRIS Brain.

Guarantees:
1. Inbound capture is NEVER blocked or mutated by this module.
2. Zero LLM involvement: 100% deterministic Python + regex + YAML rules.
3. Tier 1 (`operational`): Auto-allow immediately; inline-scrub accidental keys
   on a deep copy of the outbound payload ONLY without mutating SQLite.
4. Tier 2 (`secrets`): Triggered by credential-fishing queries or any
   `sensitivity="secret"` node. Requires an active unconsumed single-use ticket
   in `mcp_secret_approvals` (or optional local interactive confirmation with
   60s timeout). Leaks 0 bytes on denial/timeout.
"""

from __future__ import annotations

import copy
import json
import os
import re
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy.orm import Session

from app.models.knowledge_brain import MCPPolicyAudit, MCPSecretApproval
from app.utils.datetime import utcnow

_DEFAULT_POLICY_PATH = Path(__file__).with_name("policy.yaml")

# Ordered from most specific to most generic so specific token labels win.
_SCRUB_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "PRIVATE_KEY",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED:PRIVATE_KEY]",
    ),
    (
        "DATABASE_URI",
        re.compile(
            r"(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqp)://[^:\s/@]+:[^@\s/]+@[^\s\"'<>]+"
        ),
        "[REDACTED:DATABASE_URI]",
    ),
    (
        "GOOGLE_API_KEY",
        re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
        "[REDACTED:GOOGLE_API_KEY]",
    ),
    (
        "GROQ_API_KEY",
        re.compile(r"\bgsk_[0-9A-Za-z]{20,}\b"),
        "[REDACTED:GROQ_API_KEY]",
    ),
    (
        "GITHUB_TOKEN",
        re.compile(r"\b(?:ghp_|github_pat_)[0-9A-Za-z_]{20,}\b"),
        "[REDACTED:GITHUB_TOKEN]",
    ),
    (
        "SLACK_TOKEN",
        re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"),
        "[REDACTED:SLACK_TOKEN]",
    ),
    (
        "AWS_ACCESS_KEY",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        "[REDACTED:AWS_ACCESS_KEY]",
    ),
    (
        "API_KEY",
        re.compile(r"\bsk-(?:proj-|live-|test-)?[0-9A-Za-z_-]{20,}\b"),
        "[REDACTED:API_KEY]",
    ),
    (
        "JWT",
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
        "[REDACTED:JWT]",
    ),
    (
        "BEARER_TOKEN",
        re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}"),
        "Bearer [REDACTED:BEARER_TOKEN]",
    ),
    (
        "SECRET_ASSIGNMENT",
        re.compile(
            r"(?i)\b(password|passwd|pwd|api_key|apikey|secret_key|client_secret|access_token|db_password)\s*([:=])\s*(['\"]?)([^\s'\",;]{4,})\3"
        ),
        r"\1\2[REDACTED:SECRET_VALUE]",
    ),
)


@dataclass
class PolicyDecision:
    allowed: bool
    tier: str
    decision: str
    redacted_count: int
    payload: Any
    reason: str


class ContextPolicyEngine:
    """Deterministic egress-only 2-tier policy evaluator and inline secret scrubber."""

    def __init__(self, policy_path: Path | None = None) -> None:
        self.policy_path = policy_path or _DEFAULT_POLICY_PATH
        self.config = self._load_policy(self.policy_path)
        self.enforcement_point: str = self.config.get("enforcement_point", "outbound_only")
        self.credential_keywords: tuple[str, ...] = tuple(
            str(k).lower() for k in self.config.get("credential_query_keywords", [])
        )
        self.interactive_timeout_seconds: int = int(
            self.config.get("tiers", {})
            .get("secrets", {})
            .get("interactive_timeout_seconds", 60)
        )

    @staticmethod
    def _load_policy(path: Path) -> dict[str, Any]:
        if path.exists():
            with path.open("r", encoding="utf-8") as fh:
                return yaml.safe_load(fh) or {}
        return {
            "version": 1,
            "enforcement_point": "outbound_only",
            "credential_query_keywords": [
                "password",
                "api key",
                "api_key",
                ".env",
                "private key",
                "bearer token",
                "secret",
                "db password",
                "credentials",
            ],
        }

    def classify_outbound_request(
        self,
        query: str = "",
        nodes: list[Any] | None = None,
    ) -> str:
        """Return 'secrets' if query fishes for credentials or any requested node is secret."""
        q_lower = (query or "").lower()
        for kw in self.credential_keywords:
            if kw and kw in q_lower:
                return "secrets"

        for node in nodes or []:
            sens = (
                node.get("sensitivity")
                if isinstance(node, dict)
                else getattr(node, "sensitivity", None)
            )
            if str(sens or "").lower() == "secret":
                return "secrets"

        return "operational"

    def scrub_outbound_payload(self, payload: Any) -> tuple[Any, int]:
        """Deep-copy payload and redact accidental inline secrets without mutating originals."""
        cloned = copy.deepcopy(payload)
        scrubbed, count = self._scrub_value(cloned)
        return scrubbed, count

    def _scrub_string(self, text_val: str) -> tuple[str, int]:
        total = 0
        out = text_val
        for _name, pattern, replacement in _SCRUB_PATTERNS:
            out, n = pattern.subn(replacement, out)
            total += n
        return out, total

    def _scrub_value(self, value: Any) -> tuple[Any, int]:
        if isinstance(value, str):
            return self._scrub_string(value)
        if isinstance(value, list):
            total = 0
            new_list = []
            for item in value:
                s_item, n = self._scrub_value(item)
                new_list.append(s_item)
                total += n
            return new_list, total
        if isinstance(value, tuple):
            total = 0
            new_items = []
            for item in value:
                s_item, n = self._scrub_value(item)
                new_items.append(s_item)
                total += n
            return tuple(new_items), total
        if isinstance(value, dict):
            total = 0
            new_dict = {}
            for k, v in value.items():
                s_val, n = self._scrub_value(v)
                new_dict[k] = s_val
                total += n
            return new_dict, total
        return value, 0

    def authorize_outbound_secret(
        self,
        db: Session,
        client_id: str,
        operation: str,
        scope_hint: str = "*",
        *,
        interactive: bool = False,
    ) -> bool:
        """Check active single-use approval ticket first, then optional local interactive prompt."""
        now = utcnow()
        tickets = (
            db.query(MCPSecretApproval)
            .filter(
                MCPSecretApproval.client_id.in_([client_id, "*"]),
                MCPSecretApproval.expires_at > now,
            )
            .order_by(MCPSecretApproval.created_at.asc())
            .all()
        )
        for ticket in tickets:
            if ticket.reads_used >= ticket.max_reads:
                continue
            if self._scope_matches(ticket.scope_hint, scope_hint):
                ticket.reads_used += 1
                db.flush()
                return True

        if interactive:
            return self._prompt_local_windows_approval(
                client_id=client_id,
                operation=operation,
                scope_hint=scope_hint,
                timeout_seconds=self.interactive_timeout_seconds,
            )
        return False

    @staticmethod
    def _scope_matches(ticket_scope: str, requested_scope: str) -> bool:
        t_scope = (ticket_scope or "*").strip().lower()
        r_scope = (requested_scope or "*").strip().lower()
        if t_scope == "*" or not t_scope:
            return True
        return r_scope == t_scope or r_scope.startswith(t_scope)

    @staticmethod
    def _prompt_local_windows_approval(
        *,
        client_id: str,
        operation: str,
        scope_hint: str,
        timeout_seconds: int = 60,
    ) -> bool:
        """Optional local Windows confirmation dialog with hard timeout; False when headless."""
        if sys.platform != "win32" or os.environ.get("PYTEST_CURRENT_TEST"):
            return False
        result = {"approved": False}

        def _ask() -> None:
            try:
                import ctypes

                MB_YESNO = 0x04
                MB_ICONWARNING = 0x30
                MB_TOPMOST = 0x40000
                IDYES = 6
                msg = (
                    f"IRIS Brain Tier-2 Secret Request\n\n"
                    f"Client: {client_id}\n"
                    f"Operation: {operation}\n"
                    f"Scope: {scope_hint}\n\n"
                    f"Allow this single-use secret read?"
                )
                ret = ctypes.windll.user32.MessageBoxW(
                    0, msg, "IRIS Brain Security Approval", MB_YESNO | MB_ICONWARNING | MB_TOPMOST
                )
                result["approved"] = ret == IDYES
            except Exception:
                result["approved"] = False

        t = threading.Thread(target=_ask, daemon=True)
        t.start()
        t.join(timeout=max(1, timeout_seconds))
        return bool(result["approved"]) if not t.is_alive() else False

    def enforce_outbound(
        self,
        db: Session,
        client_id: str,
        operation: str,
        payload: Any,
        *,
        query: str = "",
        nodes: list[Any] | None = None,
        scope_hint: str = "*",
        interactive: bool = False,
    ) -> PolicyDecision:
        """Evaluate outbound egress policy, scrub operational payloads, and write audit log."""
        tier = self.classify_outbound_request(query=query, nodes=nodes)

        if tier == "operational":
            scrubbed, redacted_count = self.scrub_outbound_payload(payload)
            decision_label = "allow_redacted" if redacted_count > 0 else "allow"
            self._log_audit(
                db,
                client_id=client_id,
                operation=operation,
                tier="operational",
                decision=decision_label,
                redacted_count=redacted_count,
                details={"scope_hint": scope_hint, "node_count": len(nodes or [])},
            )
            return PolicyDecision(
                allowed=True,
                tier="operational",
                decision=decision_label,
                redacted_count=redacted_count,
                payload=scrubbed,
                reason="operational_auto_allow",
            )

        # Tier 2: secrets
        approved = self.authorize_outbound_secret(
            db,
            client_id=client_id,
            operation=operation,
            scope_hint=scope_hint,
            interactive=interactive,
        )
        if approved:
            self._log_audit(
                db,
                client_id=client_id,
                operation=operation,
                tier="secrets",
                decision="allow_secret_approved",
                redacted_count=0,
                details={"scope_hint": scope_hint, "node_count": len(nodes or [])},
            )
            return PolicyDecision(
                allowed=True,
                tier="secrets",
                decision="allow_secret_approved",
                redacted_count=0,
                payload=copy.deepcopy(payload),
                reason="secret_ticket_approved",
            )

        self._log_audit(
            db,
            client_id=client_id,
            operation=operation,
            tier="secrets",
            decision="deny_secret_unapproved",
            redacted_count=0,
            details={"scope_hint": scope_hint, "node_count": len(nodes or [])},
        )
        # Leak 0 bytes of payload on denial/timeout.
        return PolicyDecision(
            allowed=False,
            tier="secrets",
            decision="deny_secret_unapproved",
            redacted_count=0,
            payload={
                "error": "secret_approval_required",
                "tier": "secrets",
                "decision": "deny_secret_unapproved",
                "message": "Tier 2 secret access denied. Mint a single-use approval ticket or approve locally.",
            },
            reason="secret_approval_denied",
        )

    @staticmethod
    def _log_audit(
        db: Session,
        *,
        client_id: str,
        operation: str,
        tier: str,
        decision: str,
        redacted_count: int,
        details: dict[str, Any],
    ) -> None:
        """Write metadata-only egress audit entry (never logs secret values)."""
        entry = MCPPolicyAudit(
            client_id=client_id,
            operation=operation,
            tier=tier,
            decision=decision,
            redacted_count=redacted_count,
            details_json=json.dumps(details, default=str),
            created_at=utcnow(),
        )
        db.add(entry)
        db.flush()
