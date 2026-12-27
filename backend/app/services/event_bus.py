"""In-process real-time UI event bus (`WS /api/events`) with Security Pass 1 egress scrubbing."""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any, Iterable

from app.core.egress_safety import egress_redact
from app.core.logging import get_logger

logger = get_logger("iris.services.event_bus")

_SKIP_HTTP_PREFIXES: tuple[str, ...] = (
    "/api/auth",
    "/api/health",
    "/api/system",
    "/api/voice/speak",
    "/api/voice/transcribe",
    "/api/voice/wake-word",
    "/api/brain/telemetry",
    "/api/brain/backups",
    "/api/brain/inject-context",
    "/api/telemetry",
)

_HTTP_PATH_DOMAIN_MAP: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("/api/brain/reminders", ("reminders", "schedule")),
    ("/api/brain/nudges", ("nudges", "brain")),
    ("/api/brain/maintenance", ("brain", "memory")),
    ("/api/brain/graph", ("brain", "memory")),
    ("/api/brain/capture-chat", ("brain", "memory")),
    ("/api/brain/intake", ("brain", "memory")),
    ("/api/brain", ("brain", "memory")),
    ("/api/knowledge", ("brain", "memory")),
    ("/api/memory", ("brain", "memory")),
    ("/api/chat/memories", ("memory", "brain")),
    ("/api/chat", ("chat",)),
    ("/api/tasks", ("tasks",)),
    ("/api/goals", ("goals",)),
    ("/api/projects", ("projects",)),
    ("/api/schedule", ("schedule",)),
    ("/api/focus", ("focus", "tasks")),
    ("/api/reviews", ("reviews",)),
    ("/api/startup", ("startup",)),
    ("/api/finance", ("finance",)),
    ("/api/diary", ("diary",)),
    ("/api/habits", ("habits",)),
    ("/api/workouts", ("workouts", "habits")),
    ("/api/coworkers", ("coworkers",)),
    ("/api/computer", ("computer",)),
)


def domains_for_http_path(path: str) -> list[str]:
    """Map a mutating REST path to affected UI domains, or [] for non-UI/noisy endpoints."""
    low = (path or "").strip().lower()
    if not low.startswith("/api/"):
        return []
    for skip in _SKIP_HTTP_PREFIXES:
        if low.startswith(skip):
            return []
    for prefix, domains in _HTTP_PATH_DOMAIN_MAP:
        if low == prefix or low.startswith(f"{prefix}/"):
            return list(domains)
    return []


def domains_for_tool(tool_name: str) -> list[str]:
    """Map a ToolRegistry or VoiceBridge tool name to affected UI invalidation domains."""
    name = (tool_name or "").strip().lower()
    if not name:
        return []
    if "reminder" in name:
        return ["reminders", "schedule"]
    if "task" in name:
        return ["tasks"]
    if "goal" in name:
        return ["goals"]
    if "project" in name:
        return ["projects"]
    if any(k in name for k in ("time_block", "schedule", "recurring")):
        return ["schedule"]
    if any(k in name for k in ("transaction", "budget", "bill", "savings", "finance")):
        return ["finance"]
    if any(k in name for k in ("diary", "vault_note")):
        return ["diary"]
    if any(k in name for k in ("routine", "habit")):
        return ["habits"]
    if any(k in name for k in ("workout", "exercise")):
        return ["workouts", "habits"]
    if any(k in name for k in ("brain", "knowledge", "memory", "curate", "handoff", "ingest_link", "secret_share")):
        return ["brain", "memory"]
    if any(k in name for k in ("lead", "outreach", "experiment", "startup")):
        return ["startup"]
    if "focus" in name:
        return ["focus", "tasks"]
    if "review" in name:
        return ["reviews"]
    if "coworker" in name:
        return ["coworkers"]
    if any(k in name for k in ("computer", "desktop", "laptop", "app", "screen", "action_batch", "autonomous")):
        return ["computer"]
    return []


def _enqueue_drop_oldest(queue: asyncio.Queue[dict[str, Any]], item: dict[str, Any]) -> None:
    """Enqueue an event without blocking; drop the oldest entry if the client is slow."""
    try:
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        queue.put_nowait(item)
    except Exception:
        pass


class IrisEventBus:
    """Thread-safe, bounded asyncio pub/sub bus for real-time IRIS UI reactivity."""

    def __init__(self, *, max_queue_size: int = 128) -> None:
        self._max_queue_size = max(8, int(max_queue_size))
        self._lock = threading.Lock()
        self._subscribers: dict[asyncio.Queue[dict[str, Any]], asyncio.AbstractEventLoop] = {}

    def subscribe(
        self,
        loop: asyncio.AbstractEventLoop | None = None,
        *,
        maxsize: int | None = None,
    ) -> asyncio.Queue[dict[str, Any]]:
        """Register a subscriber queue bound to its owning event loop."""
        target_loop = loop or asyncio.get_running_loop()
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=maxsize or self._max_queue_size)
        with self._lock:
            self._subscribers[q] = target_loop
        return q

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        """Remove a subscriber queue cleanly."""
        with self._lock:
            self._subscribers.pop(queue, None)

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    def publish(self, event: dict[str, Any]) -> int:
        """Scrub via egress_redact() and fan out ``event`` to every active subscriber."""
        if not isinstance(event, dict):
            return 0
        payload = dict(event)
        payload.setdefault("ts", round(time.time(), 3))
        try:
            safe_event = egress_redact(payload)
        except Exception:
            safe_event = payload

        with self._lock:
            targets = list(self._subscribers.items())

        if not targets:
            return 0

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        delivered = 0
        dead: list[asyncio.Queue[dict[str, Any]]] = []
        for q, sub_loop in targets:
            if sub_loop.is_closed():
                dead.append(q)
                continue
            try:
                if running_loop is sub_loop:
                    _enqueue_drop_oldest(q, safe_event)
                    delivered += 1
                elif sub_loop.is_running():
                    sub_loop.call_soon_threadsafe(_enqueue_drop_oldest, q, safe_event)
                    delivered += 1
            except RuntimeError:
                dead.append(q)
            except Exception as exc:
                logger.debug("event_bus_publish_skipped error=%s", type(exc).__name__)

        if dead:
            with self._lock:
                for q in dead:
                    self._subscribers.pop(q, None)

        return delivered

    def publish_from_thread(self, event: dict[str, Any]) -> int:
        """Thread-safe alias for worker threads and synchronous FastAPI routes."""
        return self.publish(event)

    def clear_subscribers(self) -> None:
        """Remove all subscribers (intended for test isolation)."""
        with self._lock:
            self._subscribers.clear()


event_bus = IrisEventBus()


def emit_state_changed(
    domains: Iterable[str],
    *,
    source: str,
    conversation_id: int | None = None,
    summary: str = "",
) -> dict[str, Any]:
    """Publish a standardized ``iris_state_changed`` invalidation event."""
    clean_domains: list[str] = []
    seen: set[str] = set()
    for raw in domains or ():
        dom = str(raw or "").strip().lower()
        if dom and dom not in seen:
            seen.add(dom)
            clean_domains.append(dom)

    if not clean_domains:
        return {}

    payload: dict[str, Any] = {
        "type": "iris_state_changed",
        "domains": clean_domains,
        "conversation_id": conversation_id,
        "summary": (summary or "").strip()[:240],
        "source": (source or "system").strip(),
        "ts": round(time.time(), 3),
    }
    safe_payload = egress_redact(payload)
    event_bus.publish(safe_payload)
    return safe_payload
