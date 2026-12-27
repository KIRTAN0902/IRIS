"""IRIS Unified Voice Bridge: Connects real-time voice channels to P1 Supervisor and P2 Device Intelligence.

Eliminates the previous restricted 9-function voice silo.
Routes all speech commands, device actions, task queries, and screen perceptions
through the shared P1/P2 capability and reasoning infrastructure.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Callable
import uuid

from sqlalchemy.orm import Session

from app.agent.supervisor import IrisSupervisor
from app.computer.autonomous_loop import AutonomousLaptopLoop
from app.devices.android.executor import android_device_executor
from app.devices.contracts import DeviceExecutionRequest, DeviceType
from app.devices.registry import default_registry
from app.devices.target_resolver import default_target_resolver
from app.devices.windows.executor import WindowsDeviceExecutor
from app.models.user import User
from app.services.screen_perception_service import screen_perception_service

logger = logging.getLogger("iris.ai.voice_bridge")

_windows_executor = WindowsDeviceExecutor()

_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_URL_RE = re.compile(r"https?://\S+")
_MD_LINK_RE = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_MD_CODE_RE = re.compile(r"```[\s\S]*?```|`([^`]*)`")
_ISO_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}T(\d{2}:\d{2})(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?\b")


def format_voice_tool_result(payload: Any, max_chars: int = 550) -> str:
    """Convert any tool output into concise, spoken-ready plain text scrubbed of secrets & UUIDs."""
    if payload is None:
        return "Done."

    def _flatten(obj: Any) -> str:
        if isinstance(obj, str):
            return obj
        if isinstance(obj, (int, float, bool)):
            return str(obj)
        if isinstance(obj, list):
            parts = [_flatten(item) for item in obj[:5]]
            return "; ".join(p for p in parts if p)
        if isinstance(obj, dict):
            for key in ("spoken_summary", "summary", "message", "confirmation", "result", "error"):
                val = obj.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
            pairs = []
            for k, v in obj.items():
                if k in {"id", "uuid", "task_id", "reminder_id", "episode_id", "handoff_id", "canonical_key", "url"}:
                    continue
                if v is None or v == "" or v == [] or v == {}:
                    continue
                flat_v = _flatten(v)
                if flat_v:
                    pairs.append(f"{k.replace('_', ' ')}: {flat_v}")
            return "; ".join(pairs[:6]) if pairs else "Done."
        return str(obj)

    text = _flatten(payload)
    text = _MD_CODE_RE.sub(lambda m: m.group(1) or " ", text)
    text = _MD_LINK_RE.sub(r"\1", text)
    text = _URL_RE.sub("", text)
    text = _UUID_RE.sub("", text)
    text = _ISO_TS_RE.sub(r"\1", text)
    text = re.sub(r"[{}[\]*_~#`<>|]", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" ;,")

    try:
        from app.mcp.policy import ContextPolicyEngine

        scrubbed, _ = ContextPolicyEngine().scrub_outbound_payload(text)
        text = str(scrubbed).strip()
    except Exception:
        pass

    try:
        from app.core.egress_safety import egress_redact

        text = str(egress_redact(text)).strip()
    except Exception:
        pass

    if not text:
        return "Done."
    if len(text) <= max_chars:
        return text
    cut = text[: max(1, max_chars - 1)].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return f"{cut}." if cut else text[:max_chars]


class UnifiedVoiceBridge:
    """Bridges Gemini Live function calls and turn-based voice to IRIS Core."""

    def __init__(
        self,
        db_factory: Callable[[], Session],
        user: User,
        client_ws: Any | None = None,
        correlation_id: str = "",
        live_session: Any | None = None,
        silent_mode: bool = False,
        active_conversation_id: int | None = None,
    ) -> None:
        self.db_factory = db_factory
        self.user = user
        self.client_ws = client_ws
        self.correlation_id = correlation_id or f"voice_corr_{int(time.time() * 1000)}"
        self._live_session = live_session
        self.silent_mode = bool(silent_mode)
        self.active_conversation_id = active_conversation_id
        self._live_send_lock = asyncio.Lock()
        self._pending_approvals: dict[str, dict[str, Any]] = {}
        self._autonomous_tasks: dict[str, asyncio.Task[Any]] = {}
        self._loop_factory: Callable[..., AutonomousLaptopLoop] | None = None
        self._web_research_service: Any | None = None
        self._reminder_service: Any | None = None
        self._vision_analyzer: Callable[[bytes, str], Any] | None = None

    def set_conversation_id(self, conversation_id: int | None) -> None:
        """Bind the active conversation thread ID so voice tools and fallbacks share thread state."""
        self.active_conversation_id = int(conversation_id) if conversation_id else None

    def attach_live_session(self, session: Any) -> None:
        """Attach an active Gemini Live session for mid-session status and approval prompts."""
        self._live_session = session

    def detach_live_session(self) -> None:
        """Detach Gemini Live session and cancel active background tasks/pending approvals."""
        self._live_session = None
        for task in list(self._autonomous_tasks.values()):
            if not task.done():
                task.cancel()
        self._autonomous_tasks.clear()
        for entry in list(self._pending_approvals.values()):
            entry["approved"] = False
            ev = entry.get("event")
            if isinstance(ev, asyncio.Event):
                ev.set()
        self._pending_approvals.clear()

    async def voice_notify(self, msg: str) -> None:
        """Inject concise progress or completion updates into the active Gemini Live session."""
        text = (msg or "").strip()
        if not text:
            return
        if not self.silent_mode and self._live_session is not None:
            try:
                from google.genai import types

                async with self._live_send_lock:
                    await self._live_session.send_client_content(
                        turns=[
                            types.Content(
                                role="user",
                                parts=[types.Part.from_text(text=f"[IRIS STATUS] {text}")],
                            )
                        ],
                        turn_complete=True,
                    )
            except Exception as exc:
                logger.debug("Failed sending live session notification: %s", exc)
        if self.client_ws is not None:
            try:
                await self.client_ws.send_json({"type": "autonomous_status", "message": text})
            except Exception:
                pass

    async def request_voice_approval(
        self,
        prompt: str,
        approval_token: str,
        timeout_seconds: float = 120.0,
    ) -> bool:
        """Pause autonomous execution until approved/declined via voice OR clickable Studio UI card."""
        from app.services.approval_broker import approval_broker

        event = asyncio.Event()
        entry: dict[str, Any] = {"event": event, "approved": False, "prompt": prompt}
        self._pending_approvals[approval_token] = entry

        def _resolve_from_broker(approved: bool) -> dict[str, Any]:
            entry["approved"] = bool(approved)
            event.set()
            return {
                "approved": bool(approved),
                "summary": f"{'Approved' if approved else 'Rejected'} desktop action: {prompt[:160]}",
            }

        approval_broker.register_approval(
            kind="desktop_class_cd",
            summary=prompt,
            approval_id=approval_token,
            conversation_id=self.active_conversation_id,
            expires_in_s=timeout_seconds,
            source="voice_live",
            resolver=_resolve_from_broker,
        )

        await self.voice_notify(
            f"Approval required (token: {approval_token}). {prompt} "
            "Ask the user for verbal yes or no confirmation and then call resolve_pending_approval."
        )
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout_seconds)
            return bool(entry.get("approved", False))
        except TimeoutError:
            logger.warning("Timed out waiting for voice approval token %s", approval_token)
            approval_broker.mark_resolved_external(
                approval_token,
                approved=False,
                resolved_via="voice",
                summary="Approval request timed out.",
            )
            return False
        finally:
            self._pending_approvals.pop(approval_token, None)

    async def dispatch_autonomous_task(self, goal: str, context: str = "") -> dict[str, Any]:
        """Start an autonomous Windows laptop control loop asynchronously without blocking audio."""
        clean_goal = (goal or "").strip()
        if not clean_goal:
            return {"status": "error", "error": "Goal must not be empty."}

        if self._loop_factory is not None:
            loop = self._loop_factory(
                voice_notify=self.voice_notify,
                request_voice_approval=self.request_voice_approval,
            )
        else:
            loop = AutonomousLaptopLoop(
                voice_notify=self.voice_notify,
                request_voice_approval=self.request_voice_approval,
            )

        task_id = f"auto_{uuid.uuid4().hex[:10]}"
        task = asyncio.create_task(loop.run(goal=clean_goal, context=context or ""))
        self._autonomous_tasks[task_id] = task

        def _on_done(done_task: asyncio.Task[Any]) -> None:
            self._autonomous_tasks.pop(task_id, None)
            if done_task.cancelled():
                return
            exc = done_task.exception()
            if exc is not None:
                logger.exception("Autonomous task %s crashed: %s", task_id, exc)

        task.add_done_callback(_on_done)
        return {"status": "started", "task_id": task_id, "goal": clean_goal}

    async def launch_app(self, app_name: str) -> dict[str, Any]:
        """Fast-path launch of any installed Windows app, Store app, or native PWA (e.g. YouTube) in <200ms."""
        from app.computer.app_registry import system_app_registry

        return await asyncio.to_thread(system_app_registry.launch_app, app_name)

    async def execute_action_batch(self, actions: list[dict[str, Any]]) -> str:
        """Execute a deterministic sequence of desktop steps (launch_app, wait_for_window, focus_window, type_text, hotkey, press_key, click, scroll, wait) in ONE tool call."""
        loop = (
            self._loop_factory(
                voice_notify=self.voice_notify,
                request_voice_approval=self.request_voice_approval,
            )
            if self._loop_factory is not None
            else AutonomousLaptopLoop(
                voice_notify=self.voice_notify,
                request_voice_approval=self.request_voice_approval,
            )
        )
        res = await loop.execute_action_batch(actions)
        if isinstance(res, dict):
            ok = res.get("success", res.get("status") == "done")
            steps = res.get("steps_executed") or len(actions)
            summary = res.get("spoken_summary") or res.get("summary") or (
                f"Completed {steps} desktop action(s)." if ok else f"Desktop action failed: {res.get('error', 'unknown error')}."
            )
            return format_voice_tool_result(summary, max_chars=300)
        return format_voice_tool_result(res, max_chars=300)

    async def set_screen_watch(self, enabled: bool) -> dict[str, Any]:
        """Start or stop continuous 1 FPS live screen watching during a Gemini Live voice session."""
        flag = bool(enabled)
        callback = getattr(self, "_screen_watch_callback", None)
        if callable(callback):
            await callback(flag)
        return {
            "screen_watch": flag,
            "message": "Live screen watch started at 1 FPS." if flag else "Live screen watch stopped.",
        }

    async def resolve_pending_approval(
        self,
        approval_token: str = "",
        approved: bool = True,
    ) -> dict[str, Any]:
        """Resolve any pending approval (desktop Class C/D, /memory archive plan, or coworker) from voice."""
        from app.services.approval_broker import approval_broker

        token = (approval_token or "").strip()

        def _open_and_resolve_sync():
            with self.db_factory() as db:
                return asyncio.run(
                    approval_broker.resolve_approval(
                        token or None,
                        approved=bool(approved),
                        resolved_via="voice",
                        db=db,
                        conversation_id=self.active_conversation_id,
                    )
                )

        broker_res = await asyncio.to_thread(_open_and_resolve_sync)
        if broker_res.get("status") != "not_found":
            resolved_id = str(broker_res.get("approval_id") or token)
            # Clean up local entry if present
            local_entry = self._pending_approvals.get(resolved_id)
            if local_entry is not None:
                local_entry["approved"] = bool(approved)
                ev = local_entry.get("event")
                if isinstance(ev, asyncio.Event):
                    ev.set()
            return {
                "status": broker_res.get("status", "resolved"),
                "approval_token": resolved_id,
                "approved": bool(approved),
            }

        # Fallback for direct unit-test entries placed in self._pending_approvals
        entry = self._pending_approvals.get(token)
        if not entry and not token and self._pending_approvals:
            token, entry = next(reversed(self._pending_approvals.items()))
        if not entry:
            return {"status": "not_found", "approval_token": token, "approved": False}
        entry["approved"] = bool(approved)
        ev = entry.get("event")
        if isinstance(ev, asyncio.Event):
            ev.set()
        return {"status": "resolved", "approval_token": token, "approved": bool(approved)}

    # --- Core Universal & Brain v2 Voice Capabilities ------------------------

    async def get_today_overview(self, include_briefing: bool = True) -> str:
        """Get today's schedule, top pending tasks, reminders, unclaimed handoffs, and morning briefing in one fast call."""
        def _run_sync() -> str:
            from app.intelligence.situation import build_situation
            from app.mcp.policy import ContextPolicyEngine
            from app.models.enums import TaskStatus
            from app.models.knowledge_brain import KBNode
            from app.models.task import Task
            from app.services.reminders import default_reminder_service

            parts: list[str] = []
            policy = ContextPolicyEngine()
            with self.db_factory() as db:
                try:
                    sit = build_situation(db, self.user)
                    cur_block = sit.get("current_block") or sit.get("active_block")
                    if isinstance(cur_block, dict) and cur_block.get("title"):
                        parts.append(f"Current block: {cur_block['title']}")
                    next_block = sit.get("next_block")
                    if isinstance(next_block, dict) and next_block.get("title"):
                        start = next_block.get("start_time") or ""
                        parts.append(f"Next: {next_block['title']}" + (f" at {start}" if start else ""))
                except Exception:
                    pass

                try:
                    open_tasks = (
                        db.query(Task)
                        .filter(
                            Task.user_id == self.user.id,
                            Task.status.in_([TaskStatus.TODO.value, TaskStatus.IN_PROGRESS.value]),
                        )
                        .order_by(Task.deadline.asc().nullslast(), Task.priority.desc())
                        .limit(3)
                        .all()
                    )
                    if open_tasks:
                        t_list = ", ".join(t.title for t in open_tasks)
                        parts.append(f"Top tasks: {t_list}")
                    else:
                        parts.append("No open tasks")
                except Exception:
                    pass

                try:
                    svc = self._reminder_service or default_reminder_service
                    rems = svc.list_reminders(db)
                    pending_rems = [r for r in (rems or []) if str(r.get("status", "")).lower() in ("pending", "snoozed", "active")][:2]
                    if pending_rems:
                        r_list = ", ".join(str(r.get("title") or "Reminder") for r in pending_rems)
                        parts.append(f"Upcoming reminders: {r_list}")
                except Exception:
                    pass

                try:
                    pending_handoffs = (
                        db.query(KBNode)
                        .filter(
                            KBNode.node_type == "handoff",
                            KBNode.status == "pending",
                            KBNode.sensitivity != "secret",
                        )
                        .order_by(KBNode.created_at.asc())
                        .limit(3)
                        .all()
                    )
                    if pending_handoffs:
                        ho_titles = ", ".join(str(h.title or "Handoff").strip()[:60] for h in pending_handoffs)
                        parts.append(f"Unclaimed handoffs ({len(pending_handoffs)}): {ho_titles}")
                except Exception:
                    pass

                if include_briefing:
                    try:
                        from app.services.proactive_briefing import ProactiveBriefingService

                        briefing = ProactiveBriefingService(policy=policy).generate_briefing(db, kind="morning")
                        payload = briefing.get("payload") if isinstance(briefing, dict) else None
                        if isinstance(payload, dict):
                            active_projs = payload.get("active_projects") or []
                            if active_projs:
                                p_names = ", ".join(
                                    str(p.get("title") if isinstance(p, dict) else p).strip()[:40]
                                    for p in active_projs[:3]
                                    if p
                                )
                                if p_names:
                                    parts.append(f"Active projects: {p_names}")
                            overdue = payload.get("overdue_tasks") or []
                            if overdue:
                                parts.append(f"{len(overdue)} overdue task" + ("s" if len(overdue) != 1 else ""))
                        elif isinstance(briefing, dict) and briefing.get("body"):
                            first_line = str(briefing["body"]).splitlines()[0][:120]
                            if first_line:
                                parts.append(first_line)
                    except Exception:
                        pass

            raw_summary = ". ".join(parts) if parts else "Your schedule and task list are clear."
            scrubbed, _ = policy.scrub_outbound_payload(raw_summary)
            return format_voice_tool_result(str(scrubbed), max_chars=550)

        return await asyncio.to_thread(_run_sync)

    async def query_brain(self, query: str, project: str = "", include_sleeping: bool = True) -> str:
        """Query IRIS Brain v2 for project plans, tech stacks, past decisions, preferences, or handoffs."""
        from app.agent.action_bus import default_action_bus

        res = await default_action_bus.execute(
            user=self.user,
            domain="brain",
            action="query",
            params={
                "query": (query or "").strip() or "active projects",
                "project": (project or "").strip() or None,
                "limit": 5,
                "include_sleeping": bool(include_sleeping),
            },
            db_factory=self.db_factory,
            source="voice_live",
            conversation_id=self.active_conversation_id,
            spoken_mode=True,
        )
        nodes = (res.data or {}).get("nodes") if isinstance(res.data, dict) else []
        if not nodes:
            return format_voice_tool_result(f"No Brain records matched {query}.", max_chars=240)
        snippets = []
        for n in nodes[:4]:
            title = str(n.get("title") or "").strip()
            summary = str(n.get("summary") or "").strip()
            snippets.append(f"{title}: {summary[:100]}" if summary and summary.lower() != title.lower() else title)
        return format_voice_tool_result("; ".join(snippets), max_chars=500)

    async def curate_knowledge(
        self,
        title: str,
        summary: str,
        node_type: str = "fact",
        project: str = "",
    ) -> str:
        """Save or update a durable fact, decision, preference, or project note in IRIS Brain v2."""
        def _run_sync() -> str:
            from app.core.database import begin_immediate_write
            from app.mcp.gateway import BrainGateway
            from app.mcp.ingestion import IngestEnvelope
            from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
            from app.mcp.policy import ContextPolicyEngine
            from app.services.event_bus import emit_state_changed

            clean_title = (title or "").strip()[:120]
            clean_summary = (summary or "").strip()[:400]
            if not clean_title:
                return "I need a title or fact to save to memory."
            allowed_types = {"fact", "decision", "preference", "project", "note", "goal", "checkpoint"}
            ntype = (node_type or "fact").strip().lower()
            if ntype not in allowed_types:
                ntype = "fact"

            policy = ContextPolicyEngine()
            gateway = BrainGateway(
                organizer=KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False)),
                policy=policy,
            )
            with self.db_factory() as db:
                with begin_immediate_write(db):
                    gateway.ingest(
                        db,
                        IngestEnvelope(
                            source_type="iris_voice_curate",
                            source_client="iris_voice",
                            raw_content=f"{clean_title}: {clean_summary}",
                            project_hint=(project or "").strip() or None,
                            structured_nodes=[
                                {
                                    "node_type": ntype,
                                    "title": clean_title,
                                    "summary": clean_summary or clean_title,
                                    "status": "active",
                                    "importance": 0.75,
                                }
                            ],
                            record_episode=True,
                        ),
                    )
            spoken = format_voice_tool_result(f"Saved to IRIS Brain: {clean_title}.", max_chars=240)
            emit_state_changed(
                ["brain", "memory"],
                source="voice_live",
                conversation_id=self.active_conversation_id,
                summary=spoken,
            )
            return spoken

        return await asyncio.to_thread(_run_sync)

    async def capture_and_explain_screen(self, question: str = "What is currently on my screen?") -> str:
        """Capture a single on-demand screenshot and explain what is on the Windows screen without burning Live video quota."""
        from app.computer.screen_perception import capture_live_frame_jpeg
        from app.computer.security import (
            SENSITIVE_VISION_REFUSAL,
            analyze_image_with_local_ollama,
            check_sensitive_window,
        )
        from app.core.config import settings

        jpeg_bytes, _frame_hash, meta = await asyncio.to_thread(
            capture_live_frame_jpeg,
            max_dim=1280,
            quality=75,
        )
        if not jpeg_bytes:
            err = meta.get("error") if isinstance(meta, dict) else "Screen capture unavailable"
            return format_voice_tool_result(f"Could not capture the screen: {err}.", max_chars=240)

        win_title = str(meta.get("window_title") or "") if isinstance(meta, dict) else ""
        proc_name = str(meta.get("process_name") or "") if isinstance(meta, dict) else ""
        prompt = (
            f"Answer the user's question about this Windows desktop screenshot in 2-4 crisp, natural spoken sentences. "
            f"No markdown, no bullet lists, no UUIDs. Active window: {win_title or 'unknown'}. "
            f"Question: {(question or 'What is on my screen?').strip()}"
        )

        # Sensitive Window Vision Guard: NEVER upload sensitive windows to cloud vision.
        is_sensitive, reason = check_sensitive_window(win_title, proc_name)
        if is_sensitive:
            logger.warning(
                "Sensitive window detected for screen vision (reason=%s); blocking cloud upload.",
                reason,
            )
            local_text = await asyncio.to_thread(analyze_image_with_local_ollama, jpeg_bytes, prompt)
            if local_text:
                return format_voice_tool_result(local_text, max_chars=520)
            return SENSITIVE_VISION_REFUSAL

        if self._vision_analyzer is not None:
            res = self._vision_analyzer(jpeg_bytes, prompt)
            if asyncio.iscoroutine(res):
                res = await res
            return format_voice_tool_result(str(res), max_chars=520)

        def _call_vision_sync() -> str:
            from google.genai import types
            from app.ai import voice as voice_mod

            raw_model = (getattr(settings, "ai_vision_model", None) or "gemini-3.1-flash-lite").strip()
            model_id = raw_model.split(":", 1)[1] if ":" in raw_model else raw_model
            client = voice_mod.get_genai_client()
            resp = client.models.generate_content(
                model=model_id,
                contents=[
                    types.Part.from_bytes(data=jpeg_bytes, mime_type="image/jpeg"),
                    prompt,
                ],
            )
            return getattr(resp, "text", None) or "I captured your screen but could not extract a summary."

        try:
            text = await asyncio.to_thread(_call_vision_sync)
            return format_voice_tool_result(text, max_chars=520)
        except Exception as exc:
            logger.warning("Out-of-band screen explanation failed: %s", exc)
            win = (meta.get("window_title") or "your desktop") if isinstance(meta, dict) else "your desktop"
            return format_voice_tool_result(
                f"I see {win} is active, but the vision analyzer hit an error: {type(exc).__name__}.",
                max_chars=260,
            )

    async def run_iris_action(
        self,
        domain: str,
        action: str,
        params_json: str = "{}",
    ) -> str:
        """Execute any IRIS domain tool directly via UnifiedActionBus with zero extra LLM calls.

        Supports domains: tasks, goals, projects, reminders, schedule, finance, diary,
        habits, workouts, gmail, drive, brain (set_status/update/preview_archive),
        web (search/read_url/ingest_link), device (launch_app/battery/lock), startup, focus, ui.
        """
        from app.agent.action_bus import default_action_bus

        res = await default_action_bus.execute(
            user=self.user,
            domain=domain,
            action=action,
            params=params_json,
            db_factory=self.db_factory,
            source="voice_live",
            conversation_id=self.active_conversation_id,
            spoken_mode=True,
        )
        return res.spoken_text

    async def navigate_iris_ui(
        self,
        destination: str,
        tab: str = "",
        focus: str = "",
    ) -> str:
        """Navigate the live IRIS UI to any lens, tab, route, drawer, or 3D Brain Observatory."""
        from app.agent.action_bus import default_action_bus

        res = await default_action_bus.execute(
            user=self.user,
            domain="ui",
            action="navigate",
            params={
                "destination": destination,
                "tab": tab or None,
                "conversation_id": self.active_conversation_id,
                "focus": focus or None,
                "source": "voice_live",
            },
            db_factory=self.db_factory,
            source="voice_live",
            conversation_id=self.active_conversation_id,
            spoken_mode=True,
        )
        return res.spoken_text

    async def execute_iris_command(self, command: str) -> str:
        """Execute any natural language request, complex query, or task through the unified P1 IRIS Supervisor."""
        with self.db_factory() as db:
            response, _ = await IrisSupervisor.process(
                db=db,
                user=self.user,
                user_message=command,
                conversation_id=self.active_conversation_id,
                voice=True,
            )
            return format_voice_tool_result(response.message, max_chars=550)

    async def open_application(
        self, app_name: str, target_device: str = "", arguments: str = ""
    ) -> str:
        """Launch or open an application on the Windows laptop or Android phone, with dynamic discovery and browser fallback."""
        clean_app = app_name.strip()
        if not clean_app:
            return "Please specify the application you would like to open."

        # Dynamic Target Device Resolution via P2 Resolver
        query = f"Open {clean_app} on {target_device}" if target_device else f"Open {clean_app}"
        resolution = default_target_resolver.resolve(query, client_device=target_device or None)
        target_dev = resolution.target_device

        # Explicit target device override
        if target_device:
            low_dev = target_device.lower()
            if any(k in low_dev for k in ["phone", "mobile", "android", "realme"]):
                target_dev = DeviceType.ANDROID_PHONE
            elif any(k in low_dev for k in ["laptop", "pc", "workstation", "windows"]):
                target_dev = DeviceType.WINDOWS_LAPTOP

        # 1. Android Phone Execution via Sovereign Mesh
        if target_dev == DeviceType.ANDROID_PHONE:
            req = DeviceExecutionRequest(
                target_device_id="phone_android",
                target_device_type=DeviceType.ANDROID_PHONE,
                capability_id="android.app.launch",
                parameters={"app_name": clean_app, "package_name": None},
                correlation_id=self.correlation_id,
            )
            with self.db_factory() as db:
                res = await android_device_executor.execute_async(req, db=db, user_id=str(self.user.id))
                if res.success:
                    # Also notify client websocket if direct
                    if self.client_ws:
                        try:
                            await self.client_ws.send_json({"type": "launch_mobile_app", "app": clean_app})
                        except Exception:
                            pass
                    return f"Opening {clean_app.title()} on your Android phone."
                return f"I couldn't open {clean_app} on your phone: {res.error}"

        # 2. Windows Laptop Execution via Dynamic Windows Engine
        def _run_win_open() -> str:
            with self.db_factory() as db:
                from app.services import mesh_relay_service as mrs
                if not mrs.is_local_windows_host():
                    if not default_registry.is_device_online(DeviceType.WINDOWS_LAPTOP, db=db, user_id=str(self.user.id)):
                        return "Your Windows laptop is currently offline or unreachable on the Sovereign Mesh."

                req = DeviceExecutionRequest(
                    target_device_id="laptop_windows",
                    target_device_type=DeviceType.WINDOWS_LAPTOP,
                    capability_id="windows.app.launch",
                    parameters={"app_name": clean_app, "argument": arguments},
                    correlation_id=self.correlation_id,
                )
                res = _windows_executor.execute(req)
                if res.success:
                    data = res.data or {}
                    if "browser" in data:
                        return f"Opened {clean_app.title()} in {data.get('browser')} at {data.get('url')} on your Windows laptop."
                    return f"Opened {data.get('app_name', clean_app.title())} on your Windows laptop."
                return f"Could not open {clean_app} on your laptop: {res.error}"

        return await asyncio.to_thread(_run_win_open)

    async def get_battery_status(self, target_device: str = "") -> str:
        """Check the live battery percentage, charging state, and power telemetry of the laptop or phone."""
        low = target_device.lower()
        lines = []

        # Check Laptop Battery
        if not target_device or any(k in low for k in ["laptop", "pc", "windows", "workstation"]):
            req_win = DeviceExecutionRequest(
                target_device_id="laptop_windows",
                target_device_type=DeviceType.WINDOWS_LAPTOP,
                capability_id="windows.system.battery",
            )
            res_win = await asyncio.to_thread(_windows_executor.execute, req_win)
            if res_win.success and res_win.data:
                pct = res_win.data.get("battery_level_percent")
                chg = res_win.data.get("is_charging")
                state = "charging" if chg else "on battery"
                lines.append(f"Laptop battery is at {pct}% ({state})." if pct is not None else "Laptop is plugged into AC power.")

        # Check Phone Battery
        if not target_device or any(k in low for k in ["phone", "mobile", "android"]):
            req_phone = DeviceExecutionRequest(
                target_device_id="phone_android",
                target_device_type=DeviceType.ANDROID_PHONE,
                capability_id="android.system.battery",
            )
            with self.db_factory() as db:
                res_phone = await android_device_executor.execute_async(req_phone, db=db, user_id=str(self.user.id))
            if res_phone.success and res_phone.data:
                pct = res_phone.data.get("battery_level")
                chg = res_phone.data.get("is_charging")
                state = "charging" if chg else "on battery"
                lines.append(f"Phone battery is at {pct}% ({state})." if pct is not None else "Phone battery status is available.")

        return " ".join(lines) if lines else "Battery telemetry could not be retrieved."

    async def lock_workstation(self) -> str:
        """Immediately lock the Windows laptop workstation display for security and privacy."""
        req = DeviceExecutionRequest(
            target_device_id="laptop_windows",
            target_device_type=DeviceType.WINDOWS_LAPTOP,
            capability_id="windows.system.lock",
        )
        res = await asyncio.to_thread(_windows_executor.execute, req)
        return "Windows workstation locked." if res.success else f"Could not lock workstation: {res.error}"

    async def manage_daily_tasks(
        self,
        action: str,
        title: str = "",
        task_id: int = 0,
        priority: str = "MEDIUM",
        estimated_minutes: int = 30,
    ) -> str:
        """Create, inspect, or complete tasks in IRIS core via UnifiedActionBus (action: 'create', 'list', 'complete')."""
        from app.agent.action_bus import default_action_bus

        act = (action or "list").lower().strip()
        if act == "create":
            if not (title or "").strip():
                return "Task title is required to create a task."
            res = await default_action_bus.execute(
                user=self.user,
                domain="tasks",
                action="create",
                params={
                    "title": title.strip(),
                    "area": "PERSONAL",
                    "priority": (priority or "MEDIUM").upper(),
                    "estimated_duration": int(estimated_minutes or 30),
                },
                db_factory=self.db_factory,
                source="voice_live",
                conversation_id=self.active_conversation_id,
                spoken_mode=True,
            )
            if res.ok and isinstance(res.data, dict):
                tid = res.data.get("id") or res.data.get("task_id")
                t_title = format_voice_tool_result(res.data.get("title") or title.strip(), max_chars=140)
                t_prio = str(res.data.get("priority") or priority or "MEDIUM").title()
                if tid is not None:
                    return f"Created task #{tid}: '{t_title}' with {t_prio} priority."
            return res.spoken_text

        if act in ("list", "get", "today"):
            res = await default_action_bus.execute(
                user=self.user,
                domain="tasks",
                action="list",
                params={"open_only": True, "limit": 10},
                db_factory=self.db_factory,
                source="voice_live",
                conversation_id=self.active_conversation_id,
                spoken_mode=True,
            )
            rows = res.data if isinstance(res.data, list) else (res.data or {}).get("tasks", []) if isinstance(res.data, dict) else []
            if not rows:
                return "You have no open tasks scheduled for today."
            items = [f"{r.get('title', 'Task')} ({str(r.get('priority', 'medium')).title()} priority)" for r in rows[:5]]
            return format_voice_tool_result(
                f"You have {len(rows)} open task(s): " + "; ".join(items) + ".",
                max_chars=450,
            )

        if act in ("complete", "done", "finish"):
            resolved_id = int(task_id or 0)
            if not resolved_id and (title or "").strip():
                def _find_task_id() -> int:
                    from app.models.task import Task

                    with self.db_factory() as db:
                        t = db.query(Task).filter(Task.user_id == self.user.id, Task.title.ilike(f"%{title.strip()}%")).first()
                        return int(t.id) if t else 0

                resolved_id = await asyncio.to_thread(_find_task_id)
            if not resolved_id:
                return f"Could not find a task matching {title or task_id}."
            res = await default_action_bus.execute(
                user=self.user,
                domain="tasks",
                action="complete",
                params={"task_id": resolved_id},
                db_factory=self.db_factory,
                source="voice_live",
                conversation_id=self.active_conversation_id,
                spoken_mode=True,
            )
            if res.ok:
                t_title = (
                    format_voice_tool_result(res.data.get("title"), max_chars=140)
                    if isinstance(res.data, dict) and res.data.get("title")
                    else format_voice_tool_result(title or str(resolved_id), max_chars=140)
                )
                return f"Marked task #{resolved_id} '{t_title}' as completed."
            return res.spoken_text

        return f"Unrecognized task action {action}."

    async def inspect_current_screen(
        self, target_device: str = "", question: str = ""
    ) -> str:
        """Capture and inspect what is currently visible on the user's laptop or phone screen to answer visual questions."""
        with self.db_factory() as db:
            success, message, vision_res = await screen_perception_service.capture_and_analyze(
                db=db,
                user=self.user,
                target_device_hint=target_device,
                question=question,
                client_ws=self.client_ws,
                timeout_seconds=15.0,
            )
            if success and vision_res:
                return f"Screen observation: {vision_res.summary}"
            return message

    async def query_screen_followup(self, question: str) -> str:
        """Answer follow-up questions referencing the screen (e.g. 'Which button should I click?')."""
        with self.db_factory() as db:
            return await screen_perception_service.answer_visual_followup(
                question=question,
                db=db,
                user=self.user,
                client_ws=self.client_ws,
            )

    # --- Backwards Compatibility Wrappers for Gemini Live -------------------

    async def launch_laptop_app(self, app_name: str, directory: str = "") -> str:
        return await self.open_application(app_name=app_name, target_device="laptop", arguments=directory)

    async def launch_mobile_app(self, app_name: str) -> str:
        return await self.open_application(app_name=app_name, target_device="phone")

    async def execute_terminal_command(self, command: str) -> str:
        return await self.execute_iris_command(f"run command {command}")

    async def get_laptop_status(self) -> str:
        return await self.get_battery_status("laptop")

    async def lock_laptop(self) -> str:
        return await self.lock_workstation()

    async def create_daily_task(
        self, title: str, area: str = "PERSONAL", priority: str = "MEDIUM", estimated_minutes: int = 30
    ) -> str:
        return await self.manage_daily_tasks("create", title=title, priority=priority, estimated_minutes=estimated_minutes)

    async def get_today_tasks(self) -> str:
        return await self.manage_daily_tasks("list")

    async def complete_task(self, task_title_or_id: str) -> str:
        task_id = int(task_title_or_id) if task_title_or_id.isdigit() else 0
        return await self.manage_daily_tasks("complete", title=task_title_or_id, task_id=task_id)

    async def set_handsfree_mode(self, enabled: bool) -> dict[str, Any]:
        """Activate or deactivate invisible voice-only Handsfree Mode for silent laptop control."""
        flag = bool(enabled)
        confirmation = "Handsfree mode is activated." if flag else "Handsfree mode deactivated."
        if not flag:
            from app.computer.autonomous_loop import handsfree_session_store
            handsfree_session_store.reset()
        if self.client_ws is not None:
            try:
                await self.client_ws.send_json({
                    "type": "handsfree_state",
                    "enabled": flag,
                    "speak": confirmation,
                })
            except Exception as exc:
                logger.debug("Failed to send handsfree_state to client WS: %s", exc)
        return {
            "handsfree": flag,
            "confirmation": confirmation,
            "instruction": f"Reply aloud with ONLY this exact sentence: {confirmation}",
        }

    async def approve_secret_share(
        self,
        client_id: str,
        scope_hint: str = "*",
        ttl_seconds: int = 300,
    ) -> dict[str, Any]:
        """Mint a single-use Tier-2 secret approval ticket for an external AI client."""
        from app.agent.tools.brain import approve_secret_share_action

        def _run_sync() -> dict[str, Any]:
            db = self.db_factory()
            try:
                return approve_secret_share_action(
                    db,
                    client_id=client_id,
                    scope_hint=scope_hint,
                    ttl_seconds=ttl_seconds,
                )
            finally:
                db.close()

        return await asyncio.to_thread(_run_sync)

    async def ingest_clipboard_handoff(
        self,
        project: str,
        title: str = "Clipboard Handoff",
        target_client: str = "antigravity",
    ) -> dict[str, Any]:
        """Capture current Windows clipboard text verbatim into IRIS Brain as a pending handoff."""
        from app.agent.tools.brain import ingest_clipboard_handoff_action

        def _run_sync() -> dict[str, Any]:
            db = self.db_factory()
            try:
                return ingest_clipboard_handoff_action(
                    db,
                    project=project,
                    title=title,
                    target_client=target_client,
                )
            finally:
                db.close()

        return await asyncio.to_thread(_run_sync)

    async def web_research(
        self,
        mode: str = "search",
        query: str = "",
        url: str = "",
        max_results: int = 5,
    ) -> dict[str, Any]:
        """Search the live web (mode='search') or read a public webpage (mode='read_url') via UnifiedActionBus."""
        from app.agent.action_bus import UnifiedActionBus, default_action_bus
        from app.agent.registry import ToolRegistry
        from app.agent.tools.connectors import WebResearchTool

        clean_mode = (mode or "search").strip().lower()
        bus = default_action_bus
        if self._web_research_service is not None:
            scoped = ToolRegistry()
            scoped.register(WebResearchTool(service=self._web_research_service))
            bus = UnifiedActionBus(registry=scoped)

        res = await bus.execute(
            user=self.user,
            domain="web",
            action="read_url" if clean_mode == "read_url" else "search",
            params={
                "mode": "read_url" if clean_mode == "read_url" else "search",
                "query": query or None,
                "url": url or None,
                "max_results": int(max_results or 5),
            },
            db_factory=self.db_factory,
            source="voice_live",
            conversation_id=self.active_conversation_id,
            spoken_mode=True,
        )
        raw = res.data if isinstance(res.data, dict) else {}
        if clean_mode == "read_url":
            title = raw.get("title") or ""
            body = raw.get("excerpt") or raw.get("content") or raw.get("summary") or res.error or res.summary or ""
            summary = format_voice_tool_result(f"{title}: {body}" if title else body, max_chars=520)
            return {"ok": bool(res.ok), "summary": summary}

        results = raw.get("results") or []
        facts = []
        for item in results[:3]:
            t = str(item.get("title") or "").strip()
            s = str(item.get("snippet") or item.get("summary") or "").strip()
            facts.append(f"{t}: {s[:110]}" if s else t)
        summary = format_voice_tool_result("; ".join(facts) if facts else (res.spoken_text or res.summary), max_chars=520)
        return {
            "ok": bool(res.ok),
            "count": int(raw.get("count", len(results))),
            "summary": summary,
        }

    async def manage_reminders(
        self,
        action: str = "list",
        title: str = "",
        due_at: str = "",
        in_minutes: int = 0,
        reminder_id: str = "",
        minutes: int = 15,
        recurrence: str = "none",
        notes: str = "",
        project_slug: str = "",
    ) -> dict[str, Any]:
        """Create, list, snooze, complete, or cancel timezone-aware reminders via UnifiedActionBus."""
        from app.agent.action_bus import UnifiedActionBus, default_action_bus
        from app.agent.registry import ToolRegistry
        from app.agent.tools.connectors import ManageRemindersTool

        act = (action or "list").strip().lower()
        bus = default_action_bus
        if self._reminder_service is not None:
            scoped = ToolRegistry()
            scoped.register(ManageRemindersTool(service=self._reminder_service))
            bus = UnifiedActionBus(registry=scoped)

        params: dict[str, Any] = {
            "action": act if act in {"create", "list", "snooze", "complete", "cancel"} else "list",
            "title": title or None,
            "due_at": due_at or None,
            "in_minutes": int(in_minutes) if in_minutes and int(in_minutes) > 0 else None,
            "reminder_id": reminder_id or None,
            "notes": notes or "",
            "recurrence": recurrence or "none",
            "project_slug": project_slug or None,
        }
        if act == "snooze" and not params["in_minutes"]:
            params["in_minutes"] = int(minutes or 15)

        res = await bus.execute(
            user=self.user,
            domain="reminders",
            action=params["action"],
            params=params,
            db_factory=self.db_factory,
            source="voice_live",
            conversation_id=self.active_conversation_id,
            spoken_mode=True,
        )
        raw = res.data if isinstance(res.data, dict) else {}
        if act == "create":
            when = f"in {in_minutes} minutes" if in_minutes > 0 else (raw.get("due_at") or due_at or "soon")
            spoken = format_voice_tool_result(f"Reminder set: {raw.get('title', title)} for {when}.", max_chars=240)
            return {
                "ok": bool(res.ok),
                "title": raw.get("title", title),
                "timezone": raw.get("timezone", "Asia/Kolkata"),
                "summary": spoken,
            }
        if act == "list":
            items = raw.get("reminders") if isinstance(raw.get("reminders"), list) else (res.data if isinstance(res.data, list) else [])
            if not items:
                return {"ok": bool(res.ok), "count": 0, "summary": "You have no active reminders."}
            spoken = [f"{r.get('title', 'Reminder')} ({r.get('status', 'pending')})" for r in items[:5]]
            return {
                "ok": bool(res.ok),
                "count": len(items),
                "summary": format_voice_tool_result(
                    f"You have {len(items)} reminder(s): " + "; ".join(spoken) + ".",
                    max_chars=450,
                ),
            }
        return {"ok": bool(res.ok), "summary": res.spoken_text}

    # --- Tool Registration for LiveConnectConfig -----------------------------

    NON_BLOCKING_TOOLS: frozenset[str] = frozenset({
        "get_today_overview",
        "query_brain",
        "curate_knowledge",
        "capture_and_explain_screen",
        "manage_daily_tasks",
        "manage_reminders",
        "web_research",
        "run_iris_action",
        "navigate_iris_ui",
        "launch_app",
        "execute_action_batch",
        "dispatch_autonomous_task",
        # Legacy aliases kept non-blocking if called
        "set_screen_watch",
        "execute_iris_command",
        "inspect_current_screen",
        "approve_secret_share",
        "ingest_clipboard_handoff",
    })

    def get_callable_tools(self) -> list[Callable[..., Any]]:
        """Returns the lean 12-tool set passed into Google GenAI LiveConnectConfig."""
        return [
            self.get_today_overview,
            self.query_brain,
            self.curate_knowledge,
            self.capture_and_explain_screen,
            self.manage_daily_tasks,
            self.manage_reminders,
            self.web_research,
            self.run_iris_action,
            self.navigate_iris_ui,
            self.dispatch_autonomous_task,
            self.execute_iris_command,
            self.resolve_pending_approval,
        ]

    def get_live_tools(self, client: Any = None) -> list[Any]:
        """Build Gemini Live Tool declarations with Behavior.NON_BLOCKING on slow tools."""
        from types import SimpleNamespace
        from google.genai import types

        api_client = getattr(client, "_api_client", None) or SimpleNamespace(vertexai=False)
        decls = []
        for fn in self.get_callable_tools():
            fn_name = getattr(fn, "__name__", "")
            behavior = (
                types.Behavior.NON_BLOCKING
                if (fn_name in self.NON_BLOCKING_TOOLS and hasattr(types, "Behavior"))
                else None
            )
            decl = types.FunctionDeclaration.from_callable(
                client=api_client,
                callable=fn,
                behavior=behavior,
            )
            decls.append(decl)
        return [types.Tool(function_declarations=decls)]

    async def dispatch_tool_call(self, name: str, args: dict[str, Any]) -> Any:
        """Dispatches an intercepted tool call by name to the unified capability method."""
        import time as _time

        t0 = _time.perf_counter()
        tool_map: dict[str, Callable[..., Any]] = {
            "get_today_overview": self.get_today_overview,
            "query_brain": self.query_brain,
            "curate_knowledge": self.curate_knowledge,
            "capture_and_explain_screen": self.capture_and_explain_screen,
            "run_iris_action": self.run_iris_action,
            "navigate_iris_ui": self.navigate_iris_ui,
            "set_handsfree_mode": self.set_handsfree_mode,
            "launch_app": self.launch_app,
            "execute_action_batch": self.execute_action_batch,
            "set_screen_watch": self.set_screen_watch,
            "dispatch_autonomous_task": self.dispatch_autonomous_task,
            "resolve_pending_approval": self.resolve_pending_approval,
            "execute_iris_command": self.execute_iris_command,
            "open_application": self.open_application,
            "get_battery_status": self.get_battery_status,
            "lock_workstation": self.lock_workstation,
            "manage_daily_tasks": self.manage_daily_tasks,
            "inspect_current_screen": self.inspect_current_screen,
            "query_screen_followup": self.query_screen_followup,
            "approve_secret_share": self.approve_secret_share,
            "ingest_clipboard_handoff": self.ingest_clipboard_handoff,
            "web_research": self.web_research,
            "manage_reminders": self.manage_reminders,
            # Legacy aliases
            "launch_laptop_app": self.launch_laptop_app,
            "launch_mobile_app": self.launch_mobile_app,
            "execute_terminal_command": self.execute_terminal_command,
            "get_laptop_status": self.get_laptop_status,
            "lock_laptop": self.lock_laptop,
            "create_daily_task": self.create_daily_task,
            "get_today_tasks": self.get_today_tasks,
            "complete_task": self.complete_task,
        }
        fn = tool_map.get(name)
        if not fn:
            logger.warning("Voice tool '%s' not recognized; falling back to unified supervisor", name)
            res = await self.execute_iris_command(f"{name} {args}")
            logger.info(
                "[VOICE_TRACE] mode=LIVE_WS event=bridge_tool tool=%s fallback=supervisor tool_call_ms=%s",
                name,
                round((_time.perf_counter() - t0) * 1000.0, 1),
            )
            return res

        try:
            res = await fn(**args)
            logger.info(
                "[VOICE_TRACE] mode=LIVE_WS event=bridge_tool tool=%s status=ok tool_call_ms=%s",
                name,
                round((_time.perf_counter() - t0) * 1000.0, 1),
            )
            return res
        except Exception as exc:
            logger.exception("Error executing voice tool %s: %s", name, exc)
            logger.info(
                "[VOICE_TRACE] mode=LIVE_WS event=bridge_tool tool=%s status=error tool_call_ms=%s",
                name,
                round((_time.perf_counter() - t0) * 1000.0, 1),
            )
            return f"Error executing {name}: {exc}"
