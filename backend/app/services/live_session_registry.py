"""Registry of active Gemini Live sessions keyed by `conversation_id` for Voice <-> Text sync."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Sequence

from app.core.egress_safety import egress_redact
from app.core.logging import get_logger

logger = get_logger("iris.services.live_session_registry")


@dataclass
class LiveSessionEntry:
    conversation_id: int
    session: Any
    send_lock: asyncio.Lock
    client_ws: Any | None = None
    registered_at: float = field(default_factory=time.time)


class LiveSessionRegistry:
    """Tracks active Gemini Live `AsyncSession` instances by `conversation_id`."""

    def __init__(self) -> None:
        self._entries: dict[int, LiveSessionEntry] = {}

    def register(
        self,
        conversation_id: int | None,
        session: Any,
        send_lock: asyncio.Lock,
        client_ws: Any | None = None,
    ) -> None:
        if not conversation_id or session is None:
            return
        self._entries[int(conversation_id)] = LiveSessionEntry(
            conversation_id=int(conversation_id),
            session=session,
            send_lock=send_lock,
            client_ws=client_ws,
        )

    def unregister(self, conversation_id: int | None, session: Any | None = None) -> None:
        if not conversation_id:
            return
        cid = int(conversation_id)
        existing = self._entries.get(cid)
        if existing is None:
            return
        if session is None or existing.session is session:
            self._entries.pop(cid, None)

    def get(self, conversation_id: int | None) -> LiveSessionEntry | None:
        if not conversation_id:
            return None
        return self._entries.get(int(conversation_id))

    def clear(self) -> None:
        self._entries.clear()

    async def seed_history_turns(
        self,
        session: Any,
        send_lock: asyncio.Lock,
        messages: Sequence[dict[str, str]],
        *,
        max_chars: int = 2000,
    ) -> bool:
        """Seed recent text-thread history into a freshly connected Gemini Live session.

        Calls `session.send_client_content(turns=..., turn_complete=False)` inside `send_lock`,
        scrubbing every message through `egress_redact()` and capping total text cleanly.
        Never raises to callers.
        """
        if session is None or not messages:
            return False

        try:
            from google.genai import types
        except Exception as exc:
            logger.debug("live_history_seed_import_skipped error=%s", type(exc).__name__)
            return False

        # Keep the most recent turns that fit inside max_chars while preserving chronological order.
        kept: list[tuple[str, str]] = []
        used_chars = 0
        for msg in reversed(list(messages)):
            raw_role = str(msg.get("role") or "").strip().lower()
            role = "user" if raw_role == "user" else "model"
            raw_text = str(msg.get("content") or "").strip()
            if not raw_text:
                continue
            safe_text = str(egress_redact(raw_text)).strip()
            if not safe_text:
                continue
            remaining = max_chars - used_chars
            if remaining <= 0:
                break
            if len(safe_text) > remaining:
                if remaining < 40 and kept:
                    break
                safe_text = safe_text[: max(1, remaining - 1)].rstrip() + "…"
            kept.append((role, safe_text))
            used_chars += len(safe_text)

        if not kept:
            return False

        kept.reverse()
        turns = [
            types.Content(role=role, parts=[types.Part(text=text)])
            for role, text in kept
        ]
        try:
            async with send_lock:
                await session.send_client_content(turns=turns, turn_complete=False)
            return True
        except Exception as exc:
            logger.warning("live_history_seed_failed error=%s", type(exc).__name__)
            return False

    async def inject_text_turn(
        self,
        conversation_id: int | None,
        user_text: str,
        assistant_text: str,
        *,
        max_chars: int = 800,
    ) -> bool:
        """Silently inject a typed chat turn into an open Live session on ``conversation_id``.

        Uses `turn_complete=False` so Gemini Live absorbs the context without interrupting
        or speaking unsolicited audio. Never raises to callers.
        """
        entry = self.get(conversation_id)
        if entry is None:
            return False

        u_raw = (user_text or "").strip()
        a_raw = (assistant_text or "").strip()
        if not u_raw and not a_raw:
            return False

        try:
            from google.genai import types
        except Exception:
            return False

        prefix = "[Typed in chat] "
        safe_user = str(egress_redact(u_raw)).strip() if u_raw else ""
        safe_assistant = str(egress_redact(a_raw)).strip() if a_raw else ""

        # Enforce combined <= max_chars budget cleanly.
        budget = max(80, int(max_chars) - len(prefix))
        user_budget = min(len(safe_user), budget // 2) if safe_assistant else min(len(safe_user), budget)
        asst_budget = budget - user_budget
        if len(safe_user) > user_budget:
            safe_user = safe_user[: max(1, user_budget - 1)].rstrip() + "…"
        if len(safe_assistant) > asst_budget:
            safe_assistant = safe_assistant[: max(1, asst_budget - 1)].rstrip() + "…"

        turns = []
        if safe_user:
            turns.append(types.Content(role="user", parts=[types.Part(text=f"{prefix}{safe_user}")]))
        if safe_assistant:
            turns.append(types.Content(role="model", parts=[types.Part(text=safe_assistant)]))
        if not turns:
            return False

        try:
            async with entry.send_lock:
                await entry.session.send_client_content(turns=turns, turn_complete=False)
            return True
        except Exception as exc:
            logger.warning(
                "live_text_turn_inject_failed conversation_id=%s error=%s",
                conversation_id,
                type(exc).__name__,
            )
            return False


live_session_registry = LiveSessionRegistry()
