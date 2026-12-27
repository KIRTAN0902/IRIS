"""UnifiedApprovalBroker: Single cross-modal approval store bridging Voice, Studio UI, /memory, and Class C/D."""

from __future__ import annotations

import asyncio
import inspect
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from sqlalchemy.orm import Session

from app.core.egress_safety import egress_redact
from app.core.logging import get_logger
from app.services.event_bus import emit_state_changed, event_bus
from app.services.live_session_registry import live_session_registry

logger = get_logger("iris.services.approval_broker")

VALID_APPROVAL_KINDS = frozenset({"desktop_class_cd", "memory_plan", "coworker"})


@dataclass
class PendingApproval:
    approval_id: str
    kind: str
    summary: str
    conversation_id: int | None = None
    proposed_actions: list[dict[str, Any]] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    expires_at: float = field(default_factory=lambda: time.time() + 300.0)
    source: str = "voice_live"
    metadata: dict[str, Any] = field(default_factory=dict)
    resolver: Callable[..., Any] | None = None

    def is_expired(self, now: float | None = None) -> bool:
        return (now if now is not None else time.time()) > self.expires_at

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "approval_id": self.approval_id,
            "kind": self.kind,
            "conversation_id": self.conversation_id,
            "summary": self.summary,
            "proposed_actions": list(self.proposed_actions),
            "created_at": round(self.created_at, 3),
            "expires_at": round(self.expires_at, 3),
            "source": self.source,
        }


class UnifiedApprovalBroker:
    """Thread-safe cross-modal approval broker syncing Voice, Studio UI, /memory, and Class C/D."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._pending: dict[str, PendingApproval] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    def set_event_loop(self, loop: asyncio.AbstractEventLoop | None) -> None:
        """Record the active ASGI event loop so sync routes can mirror approvals into Live voice."""
        self._loop = loop

    def _purge_expired_locked(self) -> None:
        now = time.time()
        expired = [aid for aid, item in self._pending.items() if item.is_expired(now)]
        for aid in expired:
            self._pending.pop(aid, None)

    def _mirror_to_live_voice(self, item: PendingApproval) -> None:
        """Silently mirror text/memory approvals into an active Gemini Live session."""
        if item.source == "voice_live":
            return

        target_entry = live_session_registry.get(item.conversation_id)
        if target_entry is None:
            entries = list(getattr(live_session_registry, "_entries", {}).values())
            if len(entries) == 1:
                target_entry = entries[0]
        if target_entry is None:
            return

        note = str(
            egress_redact(
                f"[Pending approval {item.approval_id} ({item.kind}): {item.summary}. "
                "If the user verbally confirms or cancels, call resolve_pending_approval.]"
            )
        )[:480]

        async def _send() -> None:
            try:
                from google.genai import types

                async with target_entry.send_lock:
                    await target_entry.session.send_client_content(
                        turns=[types.Content(role="user", parts=[types.Part(text=note)])],
                        turn_complete=False,
                    )
            except Exception as exc:
                logger.debug("approval_live_mirror_failed id=%s error=%s", item.approval_id, type(exc).__name__)

        try:
            loop = asyncio.get_running_loop()
            loop.create_task(_send())
        except RuntimeError:
            # Sync caller (e.g. FastAPI threadpool route): schedule on recorded loop if running
            session_loop = getattr(target_entry, "loop", None) or self._loop
            if session_loop is not None and not session_loop.is_closed() and session_loop.is_running():
                try:
                    asyncio.run_coroutine_threadsafe(_send(), session_loop)
                except Exception:
                    pass

    def register_approval(
        self,
        kind: str,
        summary: str,
        *,
        approval_id: str | None = None,
        conversation_id: int | None = None,
        proposed_actions: list[dict[str, Any]] | None = None,
        expires_in_s: float = 300.0,
        source: str = "voice_live",
        resolver: Callable[..., Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> PendingApproval:
        """Register a pending approval, broadcast `approval_requested`, and mirror to active Live voice."""
        clean_kind = kind if kind in VALID_APPROVAL_KINDS else "desktop_class_cd"
        aid = (approval_id or "").strip() or f"appr_{secrets.token_hex(8)}"
        now = time.time()
        safe_summary = str(egress_redact((summary or "Approval required.").strip()))[:400]
        safe_actions = egress_redact(list(proposed_actions or []))
        if not isinstance(safe_actions, list):
            safe_actions = []

        item = PendingApproval(
            approval_id=aid,
            kind=clean_kind,
            summary=safe_summary,
            conversation_id=conversation_id,
            proposed_actions=safe_actions,
            created_at=now,
            expires_at=now + max(10.0, float(expires_in_s)),
            source=(source or "voice_live").strip(),
            metadata=dict(metadata or {}),
            resolver=resolver,
        )

        with self._lock:
            self._purge_expired_locked()
            self._pending[aid] = item

        event_bus.publish(
            {
                "type": "approval_requested",
                "approval_id": item.approval_id,
                "kind": item.kind,
                "conversation_id": item.conversation_id,
                "summary": item.summary,
                "proposed_actions": item.proposed_actions,
                "expires_at": round(item.expires_at, 3),
                "source": item.source,
            }
        )

        self._mirror_to_live_voice(item)
        return item

    def list_pending(self, conversation_id: int | None = None) -> list[dict[str, Any]]:
        """List active non-expired pending approvals (optionally scoped to a conversation + global)."""
        with self._lock:
            self._purge_expired_locked()
            items = list(self._pending.values())

        if conversation_id is not None:
            items = [i for i in items if i.conversation_id in (None, conversation_id)]

        items.sort(key=lambda i: i.created_at, reverse=True)
        return [i.to_public_dict() for i in items]

    def get(self, approval_id: str) -> PendingApproval | None:
        with self._lock:
            self._purge_expired_locked()
            return self._pending.get((approval_id or "").strip())

    def get_latest_pending(self, conversation_id: int | None = None) -> PendingApproval | None:
        with self._lock:
            self._purge_expired_locked()
            items = list(self._pending.values())
        if conversation_id is not None:
            matching = [i for i in items if i.conversation_id in (None, conversation_id)]
            if matching:
                items = matching
        if not items:
            return None
        items.sort(key=lambda i: i.created_at, reverse=True)
        return items[0]

    @staticmethod
    def _domains_for_kind(kind: str, conversation_id: int | None) -> list[str]:
        domains: list[str] = []
        if kind == "memory_plan":
            domains.extend(["brain", "memory"])
        elif kind == "coworker":
            domains.append("coworkers")
        elif kind == "desktop_class_cd":
            domains.append("computer")
        if conversation_id:
            domains.append("chat")
        return domains

    def _emit_resolved(
        self,
        *,
        approval_id: str,
        kind: str,
        approved: bool,
        resolved_via: str,
        summary: str,
        conversation_id: int | None,
    ) -> None:
        safe_summary = str(egress_redact(summary))[:300]
        event_bus.publish(
            {
                "type": "approval_resolved",
                "approval_id": approval_id,
                "kind": kind,
                "conversation_id": conversation_id,
                "approved": bool(approved),
                "resolved_via": (resolved_via or "ui").strip(),
                "summary": safe_summary,
            }
        )
        domains = self._domains_for_kind(kind, conversation_id)
        if domains:
            emit_state_changed(
                domains,
                source="voice_live" if resolved_via == "voice" else "rest",
                conversation_id=conversation_id,
                summary=safe_summary,
            )

    def mark_resolved_external(
        self,
        approval_id: str,
        *,
        approved: bool,
        resolved_via: str = "ui",
        summary: str = "",
    ) -> bool:
        """Remove a pending approval already resolved by an external REST handler and broadcast sync."""
        with self._lock:
            self._purge_expired_locked()
            item = self._pending.pop((approval_id or "").strip(), None)
        if item is None:
            return False
        self._emit_resolved(
            approval_id=item.approval_id,
            kind=item.kind,
            approved=approved,
            resolved_via=resolved_via,
            summary=summary or ("Approved." if approved else "Rejected."),
            conversation_id=item.conversation_id,
        )
        return True

    async def resolve_approval(
        self,
        approval_id: str | None,
        approved: bool,
        *,
        resolved_via: str = "ui",
        db: Session | None = None,
        conversation_id: int | None = None,
    ) -> dict[str, Any]:
        """Resolve a pending approval from either UI click or spoken voice confirmation."""
        aid = (approval_id or "").strip()
        item: PendingApproval | None = None

        with self._lock:
            self._purge_expired_locked()
            if aid:
                item = self._pending.pop(aid, None)
            else:
                latest = self.get_latest_pending(conversation_id=conversation_id)
                if latest is not None:
                    aid = latest.approval_id
                    item = self._pending.pop(aid, None)

        # Fallback: allow resolving persisted SQLite `/memory` plan IDs even if broker was restarted
        if item is None and aid and db is not None:
            try:
                from sqlalchemy import text

                row = db.execute(
                    text("SELECT token_id FROM kb_memory_plans WHERE token_id = :tid AND kind = 'plan'"),
                    {"tid": aid},
                ).fetchone()
                if row is not None:
                    item = PendingApproval(
                        approval_id=aid,
                        kind="memory_plan",
                        summary=f"Memory plan {aid}",
                        conversation_id=conversation_id,
                        source="memory_cmd",
                    )
            except Exception:
                pass

        if item is None:
            return {
                "ok": False,
                "status": "not_found",
                "approval_id": aid,
                "approved": False,
                "resolved_via": resolved_via,
                "summary": "No matching pending approval found.",
            }

        resolution_data: Any = None
        summary = f"Approved: {item.summary}" if approved else f"Rejected: {item.summary}"

        try:
            if item.resolver is not None:
                sig = inspect.signature(item.resolver)
                if "db" in sig.parameters:
                    res = item.resolver(bool(approved), db=db)
                else:
                    res = item.resolver(bool(approved))
                if inspect.isawaitable(res):
                    res = await res
                resolution_data = res
                if isinstance(res, dict) and res.get("summary"):
                    summary = str(res["summary"])
                elif isinstance(res, str) and res.strip():
                    summary = res.strip()
            elif item.kind == "memory_plan" and db is not None:
                from app.mcp.memory_commands import default_memory_command_engine

                if approved:
                    res = default_memory_command_engine.confirm_memory_plan(
                        db,
                        item.approval_id,
                        source_client="iris_voice" if resolved_via == "voice" else "iris_chat",
                    )
                else:
                    res = default_memory_command_engine.cancel_memory_plan(item.approval_id, db=db)
                resolution_data = res
                if isinstance(res, dict) and res.get("summary"):
                    summary = str(res["summary"])
        except Exception as exc:
            safe_err = str(egress_redact(str(exc)))
            logger.warning("approval_resolver_failed id=%s error=%s", item.approval_id, type(exc).__name__)
            return {
                "ok": False,
                "status": "error",
                "approval_id": item.approval_id,
                "kind": item.kind,
                "approved": bool(approved),
                "resolved_via": resolved_via,
                "error": safe_err,
                "summary": f"Failed to resolve approval: {safe_err}",
            }

        safe_summary = str(egress_redact(summary))[:300]
        self._emit_resolved(
            approval_id=item.approval_id,
            kind=item.kind,
            approved=bool(approved),
            resolved_via=resolved_via,
            summary=safe_summary,
            conversation_id=item.conversation_id,
        )

        return {
            "ok": True,
            "status": "resolved",
            "approval_id": item.approval_id,
            "kind": item.kind,
            "approved": bool(approved),
            "resolved_via": resolved_via,
            "summary": safe_summary,
            "result": egress_redact(resolution_data) if resolution_data is not None else None,
        }

    def clear(self) -> None:
        """Clear all pending approvals (for test isolation)."""
        with self._lock:
            self._pending.clear()


approval_broker = UnifiedApprovalBroker()
