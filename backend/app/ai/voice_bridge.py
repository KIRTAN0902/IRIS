"""IRIS Unified Voice Bridge: Connects real-time voice channels to P1 Supervisor and P2 Device Intelligence.

Eliminates the previous restricted 9-function voice silo.
Routes all speech commands, device actions, task queries, and screen perceptions
through the shared P1/P2 capability and reasoning infrastructure.
"""

from __future__ import annotations

import asyncio
import logging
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
    ) -> None:
        self.db_factory = db_factory
        self.user = user
        self.client_ws = client_ws
        self.correlation_id = correlation_id or f"voice_corr_{int(time.time() * 1000)}"
        self._live_session = live_session
        self.silent_mode = bool(silent_mode)
        self._live_send_lock = asyncio.Lock()
        self._pending_approvals: dict[str, dict[str, Any]] = {}
        self._autonomous_tasks: dict[str, asyncio.Task[Any]] = {}
        self._loop_factory: Callable[..., AutonomousLaptopLoop] | None = None
        self._web_research_service: Any | None = None
        self._reminder_service: Any | None = None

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
        """Pause autonomous execution until the user verbally approves/declines the token."""
        event = asyncio.Event()
        entry: dict[str, Any] = {"event": event, "approved": False, "prompt": prompt}
        self._pending_approvals[approval_token] = entry
        await self.voice_notify(
            f"Approval required (token: {approval_token}). {prompt} "
            "Ask the user for verbal yes or no confirmation and then call resolve_pending_approval."
        )
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout_seconds)
            return bool(entry.get("approved", False))
        except TimeoutError:
            logger.warning("Timed out waiting for voice approval token %s", approval_token)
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

    async def execute_action_batch(self, actions: list[dict[str, Any]]) -> dict[str, Any]:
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
        return await loop.execute_action_batch(actions)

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

    async def resolve_pending_approval(self, approval_token: str, approved: bool) -> dict[str, Any]:
        """Resolve a paused Class C/D approval request from the user's spoken confirmation."""
        token = (approval_token or "").strip()
        entry = self._pending_approvals.get(token)
        if not entry:
            return {"status": "not_found", "approval_token": token, "approved": False}
        entry["approved"] = bool(approved)
        ev = entry.get("event")
        if isinstance(ev, asyncio.Event):
            ev.set()
        return {"status": "resolved", "approval_token": token, "approved": bool(approved)}

    # --- Core Universal Capabilities -----------------------------------------

    async def execute_iris_command(self, command: str) -> str:
        """Execute any natural language request, complex query, or task through the unified P1 IRIS Supervisor."""
        with self.db_factory() as db:
            response, _ = await IrisSupervisor.process(
                db=db,
                user=self.user,
                user_message=command,
            )
            return response.message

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

    async def get_battery_status(self, target_device: str = "") -> str:
        """Check the live battery percentage, charging state, and power telemetry of the laptop or phone."""
        with self.db_factory() as db:
            low = target_device.lower()
            lines = []

            # Check Laptop Battery
            if not target_device or any(k in low for k in ["laptop", "pc", "windows", "workstation"]):
                req_win = DeviceExecutionRequest(
                    target_device_id="laptop_windows",
                    target_device_type=DeviceType.WINDOWS_LAPTOP,
                    capability_id="windows.system.battery",
                )
                res_win = _windows_executor.execute(req_win)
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
        res = _windows_executor.execute(req)
        return "Windows workstation locked." if res.success else f"Could not lock workstation: {res.error}"

    async def manage_daily_tasks(
        self,
        action: str,
        title: str = "",
        task_id: int = 0,
        priority: str = "MEDIUM",
        estimated_minutes: int = 30,
    ) -> str:
        """Create, inspect, or complete tasks in IRIS core (action: 'create', 'list', 'complete')."""
        with self.db_factory() as db:
            act = action.lower().strip()
            if act == "create":
                if not title:
                    return "Task title is required to create a task."
                from app.models.enums import LifeArea, TaskPriority
                from app.schemas.task import TaskCreate
                from app.services import task_service

                t_in = TaskCreate(
                    title=title,
                    area=LifeArea.PERSONAL,
                    priority=getattr(TaskPriority, priority.upper(), TaskPriority.MEDIUM),
                    estimated_duration=estimated_minutes,
                )
                t = task_service.create_task(db, self.user.id, t_in)
                return f"Created task #{t.id}: '{t.title}' with {t.priority.title()} priority."

            elif act in ("list", "get", "today"):
                from app.models.enums import TaskStatus
                from app.models.task import Task

                open_tasks = (
                    db.query(Task)
                    .filter(Task.user_id == self.user.id, Task.status.in_([TaskStatus.TODO.value, TaskStatus.IN_PROGRESS.value]))
                    .order_by(Task.deadline.asc().nullslast(), Task.priority.desc())
                    .all()
                )
                if not open_tasks:
                    return "You have no open tasks scheduled for today."
                task_items = [f"{t.title} ({t.priority.title()} priority)" for t in open_tasks[:5]]
                return f"You have {len(open_tasks)} open task(s): " + "; ".join(task_items) + "."

            elif act in ("complete", "done", "finish"):
                from app.models.task import Task
                from app.services import task_service

                t = None
                if task_id:
                    t = db.query(Task).filter(Task.user_id == self.user.id, Task.id == task_id).first()
                elif title:
                    t = db.query(Task).filter(Task.user_id == self.user.id, Task.title.ilike(f"%{title}%")).first()
                if not t:
                    return f"Could not find a task matching '{title or task_id}'."
                task_service.complete_task(db, self.user.id, t.id, None)
                return f"Marked task #{t.id} '{t.title}' as completed."

            return f"Unrecognized task action '{action}'."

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

    async def ingest_clipboard_handoff(
        self,
        project: str,
        title: str = "Clipboard Handoff",
        target_client: str = "antigravity",
    ) -> dict[str, Any]:
        """Capture current Windows clipboard text verbatim into IRIS Brain as a pending handoff."""
        from app.agent.tools.brain import ingest_clipboard_handoff_action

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

    async def web_research(
        self,
        mode: str = "search",
        query: str = "",
        url: str = "",
        max_results: int = 5,
    ) -> dict[str, Any]:
        """Search the live web (mode='search') or read a public webpage (mode='read_url') safely."""
        from app.services.web_research import default_web_research_service

        svc = self._web_research_service or default_web_research_service
        db = self.db_factory()
        try:
            if (mode or "search").strip().lower() == "read_url":
                return await svc.read_url(url, db=db)
            return await svc.search(query, max_results=max_results, db=db)
        finally:
            db.close()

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
        """Create, list, snooze, complete, or cancel timezone-aware reminders (Asia/Kolkata default)."""
        from app.services.reminders import default_reminder_service

        svc = self._reminder_service or default_reminder_service
        act = (action or "list").strip().lower()

        def _run_sync() -> dict[str, Any]:
            db = self.db_factory()
            try:
                if act == "create":
                    return svc.create_reminder(
                        db,
                        title=title,
                        due_at=due_at or None,
                        in_minutes=in_minutes if in_minutes > 0 else None,
                        notes=notes,
                        recurrence=recurrence or "none",
                        project_slug=project_slug or None,
                    )
                if act == "snooze":
                    return svc.snooze_reminder(db, reminder_id, minutes=minutes, until=due_at or None)
                if act == "complete":
                    return svc.complete_reminder(db, reminder_id)
                if act == "cancel":
                    return svc.cancel_reminder(db, reminder_id)
                items = svc.list_reminders(db)
                return {"reminders": items, "count": len(items)}
            finally:
                db.close()

        return await asyncio.to_thread(_run_sync)

    # --- Tool Registration for LiveConnectConfig -----------------------------

    NON_BLOCKING_TOOLS: frozenset[str] = frozenset({
        "launch_app",
        "execute_action_batch",
        "set_screen_watch",
        "dispatch_autonomous_task",
        "execute_iris_command",
        "manage_daily_tasks",
        "inspect_current_screen",
        "approve_secret_share",
        "ingest_clipboard_handoff",
        "web_research",
        "manage_reminders",
    })

    def get_callable_tools(self) -> list[Callable[..., Any]]:
        """Returns the list of typed functions to pass into Google GenAI LiveConnectConfig."""
        return [
            self.set_handsfree_mode,
            self.launch_app,
            self.execute_action_batch,
            self.set_screen_watch,
            self.dispatch_autonomous_task,
            self.resolve_pending_approval,
            self.launch_mobile_app,
            self.inspect_current_screen,
            self.query_screen_followup,
            self.manage_daily_tasks,
            self.execute_iris_command,
            self.approve_secret_share,
            self.ingest_clipboard_handoff,
            self.web_research,
            self.manage_reminders,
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
