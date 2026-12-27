"""Zero-hardcoding autonomous closed-loop Windows laptop control engine."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import re
import shutil
import threading
import time
from typing import Any, Awaitable, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.ai.factory import create_ai_provider
from app.ai.provider import AIProvider, ChatMessage
from app.ai.structured import parse_structured, schema_instruction
from app.computer.app_registry import get_top_apps_summary, system_app_registry
from app.computer.browser_ops import BrowserOperator, browser_operator
from app.computer.contracts import ActionRiskLevel, ComputerAction, ComputerActionType
from app.computer.gui_ops import GuiOps
from app.computer.native_ops import (
    NativeOps,
    focus_window,
    get_cached_uia_node,
    get_compact_uia_tree,
    list_open_windows,
    wait_for_window,
)
from app.computer.screen_perception import ScreenPerception
from app.computer.security import security_policy
from app.core.logging import get_logger
from app.devices.windows.app_discovery import WindowsAppDiscovery, windows_app_discovery
from app.execution.contracts import ExecutionRequest, ExecutionStatus, PermissionClass
from app.execution.registry import DesktopExecutionRegistry, desktop_executor

logger = get_logger("iris.computer.autonomous_loop")

_MAX_RETAINED_SCREENSHOTS = 2

_START_PROCESS_RE = re.compile(
    r"^\s*(?:Start-Process|launch)\s+(?:-FilePath\s+)?['\"]?([^'\"\s;]+)['\"]?(.*)$",
    re.IGNORECASE,
)

_SYSTEM_PROMPT = """You are IRIS's human-like autonomous Windows 11 laptop operator.
Solve ANY arbitrary, multi-turn, or long-horizon workstation task using these universal primitives (never invent task-specific tools):
1. launch_app: args = {app_name}
   - Fast-path (<200ms) launcher for any installed Windows app, Store/UWP app, or PWA in `installed_apps` (prefer native apps over browser URLs!).
2. action_batch: args = {actions: [{action: "launch_app"|"wait_for_window"|"focus_window"|"type_text"|"hotkey"|"press_key"|"click"|"scroll"|"wait", ...}]}
   - Execute deterministic multi-step sequences in ONE turn (e.g. launch_app -> wait_for_window -> focus_window -> type_text, or focus_window -> hotkey win+left).
   - `type_text` is self-contained (supports `text` and optional `press_enter: true`; never call a separate clipboard tool).
3. os_shell: args = {command, reason, working_dir?, mode?: "run"|"interactive_terminal"}
   - mode="run" (default): PowerShell discovery, finding folders/files, checking processes/services.
   - mode="interactive_terminal": opens a VISIBLE Windows Terminal (or PowerShell) window in working_dir and optionally runs an initial interactive command (e.g. "agy") without closing the window (-NoExit).
   - Use command "__discover_apps__" to list installed Windows apps without spawning a shell.
4. uia_action: args = {op: "inspect"|"click"|"type"|"focus"|"hotkey", target_id?, hwnd?, value?, keys?}
   - Use op="focus" with hwnd or value (window title substring) to bring any window from open_windows to the foreground (restores minimized windows).
   - Prefer clicking/typing by compact UIA node id (e.g. target_id="u3") when nodes are visible.
   - For hotkey, set keys=["win","left"] or value="win+left" (e.g. win+left, win+right, win+up, alt+tab, ctrl+l, ctrl+s).
5. browser_cdp: args = {op: "navigate"|"search"|"click"|"type"|"type_submit"|"extract"|"tabs"|"new_tab"|"switch_tab", selector?, value?}
   - Use for browser navigation, DOM interaction, or reading open tabs.
6. vision_gui: args = {op: "observe"|"click"|"double_click"|"right_click"|"move"|"drag_and_drop"|"type"|"press"|"hotkey"|"scroll"|"wait", x?, y?, to_x?, to_y?, text?, keys?, seconds?}
   - Universal human mouse/keyboard/visual control. x, y, to_x, to_y are normalized 0..999 coordinates on the primary monitor.
   - Use op="wait" with seconds (e.g. 0.5-2.0) when an app or window animation needs a moment to appear.

Rules:
- For single app launches, use `launch_app` directly (prefer native installed apps/PWAs in `installed_apps` over browser URLs).
- For deterministic open+type or open+snap sequences (e.g. "open Notepad and type hello"), ALWAYS use `action_batch` in ONE turn instead of 1-step-per-turn loops.
- Think like a real human operator: inspect open_windows and session_context first so follow-up commands ("put both in split screen", "open agy there") resolve prior apps and folders naturally.
- Maintain plan_state (current_subgoal, completed_steps, remaining_steps) across multi-step workflows.
- Set request_screenshot=true whenever you need to visually inspect the screen layout or click an element not in UIA.
- Never retry any action listed in eliminated_actions.
- Verify post-action desktop/window state before returning status="done".
- Keep human_description ultra-concise (3-8 words, e.g. "Focusing Chrome -> Win+Left").
"""


class CommandSessionStore:
    """In-memory rolling multi-turn command session store (15-min TTL, resettable)."""

    def __init__(self, ttl_seconds: float = 900.0, max_items: int = 10) -> None:
        self._ttl = float(ttl_seconds)
        self._max_items = int(max_items)
        self._lock = threading.Lock()
        self._sessions: dict[str, dict[str, Any]] = {}

    def _get_or_create_locked(self, session_id: str) -> dict[str, Any]:
        now = time.monotonic()
        entry = self._sessions.get(session_id)
        if entry is not None and (now - entry["updated_at"]) > self._ttl:
            entry = None
            self._sessions.pop(session_id, None)
        if entry is None:
            entry = {
                "recent_commands": [],
                "recent_windows": [],
                "resolved_directories": [],
                "updated_at": now,
            }
            self._sessions[session_id] = entry
        return entry

    def get_context(self, session_id: str | None) -> dict[str, Any]:
        sid = (session_id or "default").strip() or "default"
        with self._lock:
            entry = self._get_or_create_locked(sid)
            return {
                "session_id": sid,
                "recent_commands": list(entry["recent_commands"]),
                "recent_windows": list(entry["recent_windows"]),
                "resolved_directories": list(entry["resolved_directories"]),
            }

    def record_command(self, session_id: str | None, command: str, status: str = "done") -> None:
        sid = (session_id or "default").strip() or "default"
        cmd = (command or "").strip()
        if not cmd:
            return
        with self._lock:
            entry = self._get_or_create_locked(sid)
            entry["recent_commands"].append({"command": cmd[:240], "status": status, "ts": int(time.time())})
            entry["recent_commands"] = entry["recent_commands"][-self._max_items:]
            entry["updated_at"] = time.monotonic()

    def record_window(self, session_id: str | None, window: dict[str, Any]) -> None:
        sid = (session_id or "default").strip() or "default"
        title = str(window.get("title") or "").strip()
        if not title:
            return
        compact = {
            "hwnd": window.get("hwnd"),
            "title": title[:120],
            "process": str(window.get("process") or window.get("process_name") or ""),
        }
        with self._lock:
            entry = self._get_or_create_locked(sid)
            existing = [w for w in entry["recent_windows"] if w.get("title") != compact["title"]]
            existing.append(compact)
            entry["recent_windows"] = existing[-self._max_items:]
            entry["updated_at"] = time.monotonic()

    def record_directory(self, session_id: str | None, directory: str | None) -> None:
        sid = (session_id or "default").strip() or "default"
        d = (directory or "").strip()
        if not d:
            return
        with self._lock:
            entry = self._get_or_create_locked(sid)
            existing = [p for p in entry["resolved_directories"] if p.lower() != d.lower()]
            existing.append(d)
            entry["resolved_directories"] = existing[-self._max_items:]
            entry["updated_at"] = time.monotonic()

    def reset(self, session_id: str | None = None) -> None:
        with self._lock:
            if session_id is None:
                self._sessions.clear()
            else:
                self._sessions.pop((session_id or "default").strip() or "default", None)


command_session_store = CommandSessionStore()
HandsfreeSessionStore = CommandSessionStore
handsfree_session_store = command_session_store


class PlanState(BaseModel):
    """Compact living subgoal tracker for long-horizon workflows."""

    model_config = ConfigDict(extra="ignore")

    current_subgoal: str = ""
    completed_steps: list[str] = Field(default_factory=list)
    remaining_steps: list[str] = Field(default_factory=list)


class PrimitiveArgs(BaseModel):
    """Typed argument container compatible with Gemini structured JSON schemas."""

    model_config = ConfigDict(extra="ignore")

    command: str | None = None
    reason: str | None = None
    working_dir: str | None = None
    mode: Literal["run", "interactive_terminal"] | None = None
    op: str | None = None
    target_id: str | None = None
    hwnd: int | None = None
    selector: str | None = None
    value: str | None = None
    keys: list[str] | None = None
    x: int | None = None
    y: int | None = None
    to_x: int | None = None
    to_y: int | None = None
    text: str | None = None
    seconds: float | None = None
    app_name: str | None = None
    actions: list[dict[str, Any]] | None = None

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)

    def to_clean_dict(self) -> dict[str, Any]:
        return self.model_dump(exclude_none=True)


class AutonomousPlanStep(BaseModel):
    """Single-step decision returned by the planner model."""

    status: Literal["continue", "done", "failed"]
    primitive: Literal["os_shell", "uia_action", "browser_cdp", "vision_gui", "launch_app", "action_batch"] | None = None
    args: PrimitiveArgs = Field(default_factory=PrimitiveArgs)
    plan_state: PlanState | None = None
    request_screenshot: bool = False
    human_description: str = ""
    narration: str = ""
    spoken_summary: str = ""


class AutonomousLoopResult(BaseModel):
    """Final outcome of an autonomous laptop control loop run."""

    status: Literal["done", "failed", "cancelled"]
    goal: str
    spoken_summary: str
    steps_executed: int = 0
    vision_calls: int = 0
    aborted_by_kill_switch: bool = False
    eliminated_actions: list[str] = Field(default_factory=list)
    history: list[dict[str, Any]] = Field(default_factory=list)


def _action_signature(primitive: str | None, args: dict[str, Any]) -> str:
    payload = json.dumps({"primitive": primitive or "", "args": args}, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16] + f":{primitive}:" + json.dumps(args, sort_keys=True, default=str)


class AutonomousLaptopLoop:
    """Observe -> Plan -> Act -> Verify closed-loop Windows laptop controller."""

    def __init__(
        self,
        *,
        max_steps: int = 40,
        planner_model: str = "gemini-4-hydrogen",
        planner_provider: AIProvider | None = None,
        execution_registry: DesktopExecutionRegistry | None = None,
        app_discovery: WindowsAppDiscovery | None = None,
        browser_op: BrowserOperator | None = None,
        browser_mode: str = "interactive",
        voice_notify: Callable[[str], Awaitable[None]] | None = None,
        request_voice_approval: Callable[[str, str], Awaitable[bool]] | None = None,
        kill_signal_path: Path | None = None,
        uia_inspector: Callable[[int], dict[str, Any]] | None = None,
        window_lister: Callable[[int], list[dict[str, Any]]] | None = None,
        screenshot_capturer: Callable[..., dict[str, Any]] | None = None,
        silent_mode: bool = False,
        handsfree_mode: bool = False,
        session_id: str | None = None,
        session_store: CommandSessionStore | None = None,
        on_event: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        self.max_steps = max(1, int(max_steps))
        self.planner_model = planner_model
        self.planner_provider = planner_provider
        self.execution_registry = execution_registry or desktop_executor
        self.app_discovery = app_discovery or windows_app_discovery
        self.browser_op = browser_op or browser_operator
        self.browser_mode = browser_mode
        self.voice_notify = voice_notify
        self.request_voice_approval = request_voice_approval
        self.kill_signal_path = kill_signal_path
        self.uia_inspector = uia_inspector or get_compact_uia_tree
        self.window_lister = window_lister or list_open_windows
        self.screenshot_capturer = screenshot_capturer or ScreenPerception.capture_screenshot
        self.silent_mode = bool(silent_mode or handsfree_mode)
        self.handsfree_mode = self.silent_mode
        self.session_id = session_id
        self.session_store = session_store or command_session_store
        self.on_event = on_event
        self.eliminated_actions: set[str] = set()
        self._pending_observe_b64: str | None = None
        self._screenshot_history: list[dict[str, Any]] = []
        self.thinking_level_history: list[str] = []

    def _get_planner(self) -> AIProvider:
        if self.planner_provider is None:
            self.planner_provider = create_ai_provider("gemini", model=self.planner_model)
        return self.planner_provider

    async def _emit_event(self, stage: str, *, step: int = 0, detail: str = "", **extra: Any) -> None:
        if self.on_event is None:
            return
        payload: dict[str, Any] = {"stage": stage, "step": step, "detail": detail}
        payload.update(extra)
        try:
            await self.on_event(payload)
        except Exception as exc:
            logger.debug("on_event callback failed: %s", exc)

    def _is_emergency_stopped(self) -> bool:
        """Check sentinel file existence and session kill-switch state before every step."""
        from app.computer import session as session_mod

        if self.kill_signal_path is not None:
            if self.kill_signal_path.exists():
                return True
        else:
            sentinel = getattr(session_mod, "EMERGENCY_KILL_SIGNAL_FILE", None)
            if sentinel is not None and Path(sentinel).exists():
                return True
            cwd_signal = Path.cwd() / "iris_emergency_stop.signal"
            if cwd_signal.exists():
                return True

        return bool(session_mod.session_manager.is_kill_switch_engaged)

    async def _notify(self, message: str) -> None:
        if self.silent_mode:
            return
        text = (message or "").strip()
        if not text or self.voice_notify is None:
            return
        try:
            await self.voice_notify(text)
        except Exception as exc:
            logger.debug("voice_notify callback failed: %s", exc)

    def _get_open_cdp_tabs(self) -> list[dict[str, str]]:
        """Passively inspect already-alive CDP browser sessions without launching Chrome."""
        sessions = getattr(self.browser_op, "_sessions", None)
        if not isinstance(sessions, dict):
            return []
        tabs: list[dict[str, str]] = []
        for sess in sessions.values():
            try:
                if sess.is_alive():
                    for t in sess.list_targets():
                        tabs.append(
                            {
                                "title": str(t.get("title") or "")[:100],
                                "url": str(t.get("url") or "")[:160],
                            }
                        )
            except Exception:
                continue
        return tabs[:10]

    @staticmethod
    def _compute_state_hash(observation: dict[str, Any]) -> str:
        serialized = json.dumps(observation, sort_keys=True, default=str)
        return hashlib.sha256(serialized.encode("utf-8")).hexdigest()

    async def _gate_sensitive_computer_action(
        self,
        action: ComputerAction,
        description: str,
    ) -> dict[str, Any] | None:
        """Enforce ComputerSecurityPolicy risk checks for UIA/browser/GUI primitives."""
        risk, reason = security_policy.classify_action(action)
        if risk == ActionRiskLevel.DESTRUCTIVE:
            return {"success": False, "error": reason or "Destructive action blocked.", "denied": True}
        if risk == ActionRiskLevel.SENSITIVE:
            if self.request_voice_approval is None:
                return {
                    "success": False,
                    "error": reason or "Sensitive action requires voice confirmation.",
                    "approval_denied": True,
                }
            token = security_policy.issue_approval_token(action, reason or description)
            approved = await self.request_voice_approval(reason or description, token)
            if self._is_emergency_stopped():
                return {"success": False, "aborted_by_kill_switch": True, "error": "Emergency stop triggered."}
            if not approved or not security_policy.verify_and_consume_token(token, action):
                return {"success": False, "error": "User declined or invalid approval.", "approval_denied": True}
        return None

    # --- 4 Universal Primitives ------------------------------------------------

    def _build_interactive_terminal_command(self, working_dir: str | None, initial_command: str = "") -> str:
        """Build a visible Windows Terminal (wt.exe) or PowerShell (-NoExit) launch command."""
        cwd = (working_dir or str(Path.cwd())).strip().strip('"')
        cmd = (initial_command or "").strip()
        safe_cwd = cwd.replace('"', '`"')
        safe_cmd = cmd.replace('"', '`"')
        if shutil.which("wt") or shutil.which("wt.exe"):
            if safe_cmd:
                return f'Start-Process wt.exe -ArgumentList \'-d\', \'"{safe_cwd}"\', \'powershell\', \'-NoExit\', \'-Command\', \'"{safe_cmd}"\''
            return f'Start-Process wt.exe -ArgumentList \'-d\', \'"{safe_cwd}"\''
        if safe_cmd:
            return f'Start-Process powershell.exe -WorkingDirectory "{safe_cwd}" -ArgumentList \'-NoExit\', \'-Command\', \'{safe_cmd}\''
        return f'Start-Process powershell.exe -WorkingDirectory "{safe_cwd}" -ArgumentList \'-NoExit\''

    async def os_shell(
        self,
        command: str,
        reason: str = "",
        working_dir: str | None = None,
        mode: str = "run",
    ) -> dict[str, Any]:
        """Tier 1 primitive: Execute shell/OS discovery or open a visible interactive terminal via DesktopExecutionRegistry."""
        if self._is_emergency_stopped():
            return {"success": False, "aborted_by_kill_switch": True, "error": "Emergency stop engaged."}

        cmd = (command or "").strip()
        shell_mode = (mode or "run").strip().lower()

        if shell_mode == "interactive_terminal":
            # Enforce DesktopExecutionRegistry policy on working_dir AND any initial command
            policy = getattr(self.execution_registry, "policy", None)
            if working_dir and policy is not None:
                ok_path, path_err = policy.validate_path(working_dir, write=False)
                if not ok_path:
                    return {"success": False, "error": path_err or "Working directory outside allowed roots.", "denied": True}
            if cmd and policy is not None:
                p_class, p_reason = policy.classify_command(cmd, capability="shell_command")
                if p_class == PermissionClass.CLASS_D_DESTRUCTIVE and getattr(policy, "block_class_d", True):
                    return {"success": False, "error": p_reason or "Destructive terminal command denied by policy.", "denied": True}
                if p_class == PermissionClass.CLASS_C_SENSITIVE and getattr(policy, "require_approval_for_class_c", True):
                    if self.request_voice_approval is None:
                        return {"success": False, "error": "Approval required for interactive terminal command.", "approval_denied": True}
                    token, prompt = policy.issue_approval_token(cmd, p_reason or f"Open terminal and run: {cmd}", p_class)
                    approved = await self.request_voice_approval(prompt or p_reason or f"Open terminal and run: {cmd}", token)
                    if self._is_emergency_stopped():
                        return {"success": False, "aborted_by_kill_switch": True, "error": "Emergency stop engaged."}
                    if not approved:
                        return {"success": False, "error": "User declined approval.", "approval_denied": True}
            resolved_cmd = self._build_interactive_terminal_command(working_dir, cmd)
            if working_dir:
                self.session_store.record_directory(self.session_id, working_dir)
        else:
            if not cmd:
                return {"success": False, "error": "Empty command."}

            if cmd in {"__discover_apps__", "Get-IrisApps"}:
                apps = await asyncio.to_thread(self.app_discovery.list_all_apps)
                return {"success": True, "apps": apps[:80], "count": len(apps)}

            resolved_cmd = cmd
            m_start = _START_PROCESS_RE.match(cmd)
            if m_start:
                raw_target = m_start.group(1).strip()
                tail = m_start.group(2) or ""
                if ":" not in raw_target and "\\" not in raw_target and "/" not in raw_target:
                    found = await asyncio.to_thread(self.app_discovery.find_app, raw_target)
                    if found and found.target:
                        resolved_cmd = f'Start-Process "{found.target}"{tail}'
            if working_dir:
                self.session_store.record_directory(self.session_id, working_dir)

        req = ExecutionRequest(
            capability="shell_command",
            command=resolved_cmd,
            working_dir=working_dir if shell_mode != "interactive_terminal" else None,
            metadata={"reason": reason, "mode": shell_mode},
        )
        res = await asyncio.to_thread(self.execution_registry.execute, req)

        if res.status == ExecutionStatus.APPROVAL_REQUIRED and res.approval_token:
            if self.request_voice_approval is None:
                return {
                    "success": False,
                    "error": "Approval required but no approval channel is connected.",
                    "approval_denied": True,
                }
            prompt = res.approval_prompt or f"Approve command: {resolved_cmd}"
            approved = await self.request_voice_approval(prompt, res.approval_token)
            if self._is_emergency_stopped():
                return {"success": False, "aborted_by_kill_switch": True, "error": "Emergency stop engaged."}
            if not approved:
                return {"success": False, "error": "User declined approval.", "approval_denied": True}

            approved_req = ExecutionRequest(
                capability="shell_command",
                command=resolved_cmd,
                working_dir=working_dir if shell_mode != "interactive_terminal" else None,
                approval_token=res.approval_token,
                metadata={"reason": reason, "mode": shell_mode},
            )
            res = await asyncio.to_thread(self.execution_registry.execute, approved_req)

        if res.status == ExecutionStatus.DENIED:
            return {"success": False, "error": res.stderr or "Command denied by policy.", "denied": True}

        return {
            "success": res.is_success,
            "exit_code": res.exit_code,
            "mode": shell_mode,
            "stdout": (res.stdout or "")[:4000],
            "stderr": (res.stderr or "")[:1500],
        }

    async def uia_action(
        self,
        op: str,
        target_id: str | None = None,
        value: str | None = None,
        *,
        hwnd: int | None = None,
        keys: list[str] | None = None,
    ) -> dict[str, Any]:
        """Tier 2 primitive: Inspect and interact with Windows controls via UIA."""
        if self._is_emergency_stopped():
            return {"success": False, "aborted_by_kill_switch": True, "error": "Emergency stop engaged."}

        operation = (op or "").strip().lower()
        if operation == "inspect":
            return await asyncio.to_thread(self.uia_inspector, 80)

        if operation == "focus":
            if hwnd is not None:
                res = await asyncio.to_thread(focus_window, hwnd=int(hwnd))
            else:
                target = (target_id or value or "").strip()
                if not target:
                    return {"success": False, "error": "focus requires hwnd, target_id, or value (window title)."}
                res = await asyncio.to_thread(focus_window, title_contains=target)
            if res.get("success") and res.get("title"):
                self.session_store.record_window(self.session_id, res)
            return res

        if operation == "hotkey":
            key_list = [k.strip().lower() for k in (keys or []) if k and k.strip()]
            if not key_list:
                raw = (value or target_id or "").strip()
                key_list = [k.strip().lower() for k in raw.split("+") if k.strip()]
            if not key_list:
                return {"success": False, "error": "hotkey requires keys list or '+' separated value (e.g. 'win+left')."}
            if len(key_list) == 1:
                return await asyncio.to_thread(GuiOps.press_key, key_list[0])
            return await asyncio.to_thread(GuiOps.hotkey, *key_list)

        if operation in {"click", "type"}:
            from app.computer.security import assert_not_password_field

            if target_id:
                assert_not_password_field(selector=target_id, operation=f"UIA {operation}")

            gate = await self._gate_sensitive_computer_action(
                ComputerAction(
                    action_type=(
                        ComputerActionType.UIA_CLICK if operation == "click" else ComputerActionType.UIA_TYPE
                    ),
                    params={"target": target_id or "", "text": value or ""},
                ),
                f"UIA {operation} on {target_id or 'focused control'}",
            )
            if gate is not None:
                return gate

            if target_id:
                node = get_cached_uia_node(target_id)
                if node:
                    assert_not_password_field(node, operation=f"UIA {operation}")
                cx = node.get("center_x") if node else None
                cy = node.get("center_y") if node else None
                if cx is None or cy is None:
                    tree = await asyncio.to_thread(ScreenPerception.inspect_ui_tree, None, 60, target_id)
                    elements = tree.get("elements") or []
                    if elements:
                        assert_not_password_field(elements[0], operation=f"UIA {operation}")
                        rect = elements[0].get("rect") or {}
                        cx, cy = rect.get("center_x"), rect.get("center_y")
                if cx is None or cy is None:
                    return {"success": False, "error": f"UIA control '{target_id}' not found or has no bounds."}
                click_res = await asyncio.to_thread(GuiOps.click, int(cx), int(cy))
                if operation == "click":
                    return click_res

            if operation == "type":
                return await asyncio.to_thread(GuiOps.type_text, value or "")

        return {"success": False, "error": f"Unsupported uia_action op '{op}'."}

    async def browser_cdp(
        self,
        op: str,
        selector: str | None = None,
        value: str | None = None,
    ) -> dict[str, Any]:
        """Tier 2/3 primitive: Control Chrome/Edge via Chrome DevTools Protocol."""
        if self._is_emergency_stopped():
            return {"success": False, "aborted_by_kill_switch": True, "error": "Emergency stop engaged."}

        operation = (op or "").strip().lower()
        mode = self.browser_mode

        if operation in {"navigate", "new_tab", "click", "type", "type_submit"}:
            atype = {
                "navigate": ComputerActionType.BROWSER_NAVIGATE,
                "new_tab": ComputerActionType.BROWSER_NAVIGATE,
                "click": ComputerActionType.BROWSER_CLICK,
                "type": ComputerActionType.BROWSER_TYPE,
                "type_submit": ComputerActionType.BROWSER_TYPE,
            }[operation]
            gate = await self._gate_sensitive_computer_action(
                ComputerAction(
                    action_type=atype,
                    params={"selector": selector or "", "target": selector or "", "text": value or "", "url": value or ""},
                ),
                f"Browser {operation} ({selector or value or ''})",
            )
            if gate is not None:
                return gate

        if operation == "navigate":
            return await asyncio.to_thread(self.browser_op.navigate, value or selector or "", mode)
        if operation == "search":
            return await asyncio.to_thread(self.browser_op.search, value or selector or "", "bing", mode)
        if operation == "click":
            return await asyncio.to_thread(self.browser_op.click_element, selector or value or "", mode)
        if operation in {"type", "type_submit"}:
            return await asyncio.to_thread(
                self.browser_op.type_into,
                selector or "",
                value or "",
                operation == "type_submit",
                mode,
            )
        if operation == "extract":
            return await asyncio.to_thread(self.browser_op.extract_page_content, 20, 4000, mode)
        if operation == "tabs":
            return await asyncio.to_thread(self.browser_op.list_tabs, mode)
        if operation == "new_tab":
            return await asyncio.to_thread(self.browser_op.new_tab, value or selector or "about:blank", mode)
        if operation == "switch_tab":
            return await asyncio.to_thread(self.browser_op.switch_tab, value or selector or 0, mode)

        return {"success": False, "error": f"Unsupported browser_cdp op '{op}'."}

    async def vision_gui(
        self,
        op: str,
        x: int | None = None,
        y: int | None = None,
        text: str | None = None,
        *,
        to_x: int | None = None,
        to_y: int | None = None,
        keys: list[str] | None = None,
        seconds: float | None = None,
    ) -> dict[str, Any]:
        """Tier 4 primitive: RAM-only screenshot observation and normalized 0-999 GUI input."""
        if self._is_emergency_stopped():
            return {"success": False, "aborted_by_kill_switch": True, "error": "Emergency stop engaged."}

        operation = (op or "").strip().lower()
        if operation == "observe":
            shot = await asyncio.to_thread(
                self.screenshot_capturer,
                output_path=None,
                max_width=1280,
                quality=75,
            )
            b64 = shot.get("image_base64")
            if shot.get("success") and b64:
                self._pending_observe_b64 = str(b64)
            return {
                "success": bool(shot.get("success")),
                "observed": bool(shot.get("success")),
                "width": shot.get("width"),
                "height": shot.get("height"),
                "error": shot.get("error"),
            }

        if operation == "wait":
            return await asyncio.to_thread(GuiOps.wait, seconds if seconds is not None else 0.7)

        def _scale_xy(nx: int | None, ny: int | None) -> tuple[int | None, int | None]:
            if nx is None or ny is None:
                return None, None
            return GuiOps.scale_normalized_point(nx, ny)

        if operation in {"click", "double_click", "right_click", "move"}:
            px, py = _scale_xy(x, y)
            if px is None or py is None:
                return {"success": False, "error": f"vision_gui.{operation} requires normalized x and y (0..999)."}
            if operation == "move":
                return await asyncio.to_thread(GuiOps.move_mouse, px, py)
            if operation == "double_click":
                return await asyncio.to_thread(GuiOps.double_click, px, py)
            if operation == "right_click":
                return await asyncio.to_thread(GuiOps.right_click, px, py)
            return await asyncio.to_thread(GuiOps.click, px, py)

        if operation in {"drag", "drag_and_drop"}:
            fx, fy = _scale_xy(x, y)
            tx, ty = _scale_xy(to_x, to_y)
            if fx is None or fy is None or tx is None or ty is None:
                return {"success": False, "error": "drag_and_drop requires x, y, to_x, to_y (0..999)."}
            return await asyncio.to_thread(GuiOps.drag_and_drop, fx, fy, tx, ty)

        if operation == "type":
            gate = await self._gate_sensitive_computer_action(
                ComputerAction(action_type=ComputerActionType.KEYBOARD_TYPE, params={"text": text or ""}),
                "Type text into active GUI control",
            )
            if gate is not None:
                return gate
            if x is not None and y is not None:
                px, py = _scale_xy(x, y)
                if px is not None and py is not None:
                    await asyncio.to_thread(GuiOps.click, px, py)
            return await asyncio.to_thread(GuiOps.type_text, text or "")

        if operation == "press":
            return await asyncio.to_thread(GuiOps.press_key, text or "enter")

        if operation == "hotkey":
            key_list = [k.strip().lower() for k in (keys or []) if k and k.strip()]
            if not key_list:
                key_list = [k.strip().lower() for k in (text or "").split("+") if k.strip()]
            if not key_list:
                return {"success": False, "error": "hotkey requires keys list or '+' separated keys in text."}
            return await asyncio.to_thread(GuiOps.hotkey, *key_list)

        if operation == "scroll":
            direction = "up" if (text or "").strip().lower() == "up" else "down"
            return await asyncio.to_thread(GuiOps.scroll, 3, direction)

        return {"success": False, "error": f"Unsupported vision_gui op '{op}'."}

    # --- Fast-Path Native App Launch & Action Micro-Batching -------------------

    async def launch_app(self, app_name: str) -> dict[str, Any]:
        """Fast-path native app/PWA launch via SystemAppRegistry + DesktopExecutionRegistry."""
        if self._is_emergency_stopped():
            return {"success": False, "aborted_by_kill_switch": True, "error": "Emergency stop engaged."}
        return await asyncio.to_thread(
            system_app_registry.launch_app,
            app_name,
            execution_registry=self.execution_registry,
        )

    async def execute_action_batch(self, actions: list[dict[str, Any]]) -> dict[str, Any]:
        """Execute a deterministic sequence of atomic desktop steps in a single tool call.

        Supported actions: launch_app, wait_for_window, focus_window, type_text,
        hotkey, press_key, click, scroll, wait.

        Checks emergency kill-switch and safety classification before EVERY step.
        Halts immediately on failure, kill-switch, or Class C/D approval gate.
        """
        if not isinstance(actions, list) or not actions:
            return {
                "success": False,
                "completed_steps": 0,
                "failed_step_index": 0,
                "results": [],
                "error": "actions must be a non-empty list of step objects.",
            }

        step_results: list[dict[str, Any]] = []
        last_hwnd: int | None = None

        for idx, raw_step in enumerate(actions):
            # 1. Hard kill-switch check before EVERY step
            if self._is_emergency_stopped():
                return {
                    "success": False,
                    "completed_steps": len(step_results),
                    "failed_step_index": idx,
                    "failed_action": str((raw_step or {}).get("action") or (raw_step or {}).get("type") or ""),
                    "aborted_by_kill_switch": True,
                    "results": step_results,
                    "error": "Emergency stop signal detected; halted action batch immediately.",
                }

            if not isinstance(raw_step, dict):
                return {
                    "success": False,
                    "completed_steps": len(step_results),
                    "failed_step_index": idx,
                    "failed_action": "invalid",
                    "results": step_results,
                    "error": f"Batch step {idx} is not a dict.",
                }

            action_name = str(raw_step.get("action") or raw_step.get("type") or raw_step.get("op") or "").strip().lower()
            params = dict(raw_step.get("params") or {})
            for k, v in raw_step.items():
                if k not in {"action", "type", "op", "params"} and k not in params:
                    params[k] = v

            # 2. DesktopExecutionRegistry / ComputerSecurityPolicy safety check before EVERY step
            policy = getattr(self.execution_registry, "policy", None)
            if policy is not None and action_name in {"os_shell", "shell", "command"}:
                cmd_str = str(params.get("command") or params.get("cmd") or "")
                p_class, p_reason = policy.classify_command(cmd_str, capability="shell_command")
                if p_class == PermissionClass.CLASS_D_DESTRUCTIVE and getattr(policy, "block_class_d", True):
                    return {
                        "success": False,
                        "completed_steps": len(step_results),
                        "failed_step_index": idx,
                        "failed_action": action_name,
                        "denied": True,
                        "results": step_results,
                        "error": p_reason or "Class D command denied in action batch.",
                    }
                if p_class == PermissionClass.CLASS_C_SENSITIVE and getattr(policy, "require_approval_for_class_c", True):
                    return {
                        "success": False,
                        "completed_steps": len(step_results),
                        "failed_step_index": idx,
                        "failed_action": action_name,
                        "approval_required": True,
                        "results": step_results,
                        "error": p_reason or "Class C action requires approval before continuing.",
                    }

            # 3. Execute atomic step
            step_res: dict[str, Any]
            if action_name == "launch_app":
                target_app = str(params.get("app_name") or params.get("app") or params.get("name") or "").strip()
                step_res = await self.launch_app(target_app)
            elif action_name == "wait_for_window":
                query = str(
                    params.get("title_or_process")
                    or params.get("title")
                    or params.get("window")
                    or params.get("query")
                    or ""
                ).strip()
                timeout_ms = int(params.get("timeout_ms") or 3000)
                step_res = await asyncio.to_thread(wait_for_window, query, timeout_ms)
                if step_res.get("success") and step_res.get("hwnd"):
                    last_hwnd = int(step_res["hwnd"])
            elif action_name == "focus_window":
                hwnd_val = params.get("hwnd")
                title_val = params.get("title_contains") or params.get("title") or params.get("window")
                if hwnd_val is None and not title_val and last_hwnd:
                    hwnd_val = last_hwnd
                if hwnd_val is not None:
                    step_res = await asyncio.to_thread(focus_window, hwnd=int(hwnd_val))
                else:
                    step_res = await asyncio.to_thread(focus_window, title_contains=str(title_val or ""))
                if step_res.get("success") and step_res.get("title"):
                    self.session_store.record_window(self.session_id, step_res)
            elif action_name == "type_text":
                text_val = str(params.get("text") if params.get("text") is not None else (params.get("value") or ""))
                press_enter = bool(params.get("press_enter", False))
                gate = await self._gate_sensitive_computer_action(
                    ComputerAction(action_type=ComputerActionType.KEYBOARD_TYPE, params={"text": text_val}),
                    f"Type text in batch step {idx}",
                )
                if gate is not None:
                    step_res = {**gate, "approval_required": bool(gate.get("approval_denied"))}
                else:
                    step_res = await asyncio.to_thread(GuiOps.type_text, text_val, press_enter)
            elif action_name == "hotkey":
                raw_keys = params.get("keys")
                if isinstance(raw_keys, list):
                    key_list = [str(k).strip().lower() for k in raw_keys if str(k).strip()]
                else:
                    raw_str = str(params.get("key") or params.get("value") or params.get("text") or "")
                    key_list = [k.strip().lower() for k in raw_str.split("+") if k.strip()]
                gate = await self._gate_sensitive_computer_action(
                    ComputerAction(action_type=ComputerActionType.HOTKEY, params={"keys": key_list}),
                    f"Hotkey {'+'.join(key_list)} in batch step {idx}",
                )
                if gate is not None:
                    step_res = {**gate, "approval_required": bool(gate.get("approval_denied"))}
                elif not key_list:
                    step_res = {"success": False, "error": "hotkey requires non-empty keys."}
                else:
                    step_res = await asyncio.to_thread(GuiOps.hotkey, *key_list)
            elif action_name == "press_key":
                key_val = str(params.get("key") or params.get("text") or params.get("value") or "").strip()
                if not key_val:
                    step_res = {"success": False, "error": "press_key requires key."}
                else:
                    step_res = await asyncio.to_thread(GuiOps.press_key, key_val)
            elif action_name == "click":
                x_val = params.get("x")
                y_val = params.get("y")
                if params.get("normalized") and x_val is not None and y_val is not None:
                    x_val, y_val = GuiOps.scale_normalized_point(x_val, y_val)
                gate = await self._gate_sensitive_computer_action(
                    ComputerAction(
                        action_type=ComputerActionType.MOUSE_CLICK,
                        params={"x": x_val, "y": y_val, "target": str(params.get("target") or "")},
                    ),
                    f"Click at ({x_val}, {y_val}) in batch step {idx}",
                )
                if gate is not None:
                    step_res = {**gate, "approval_required": bool(gate.get("approval_denied"))}
                else:
                    step_res = await asyncio.to_thread(
                        GuiOps.click,
                        int(x_val) if x_val is not None else None,
                        int(y_val) if y_val is not None else None,
                        str(params.get("button") or "left"),
                        int(params.get("clicks") or 1),
                    )
            elif action_name == "scroll":
                clicks_val = int(params.get("clicks") or 3)
                direction = str(params.get("direction") or "down")
                step_res = await asyncio.to_thread(GuiOps.scroll, clicks_val, direction)
            elif action_name == "wait":
                if params.get("ms") is not None:
                    secs = float(params["ms"]) / 1000.0
                else:
                    secs = float(params.get("seconds") if params.get("seconds") is not None else 0.5)
                step_res = await asyncio.to_thread(GuiOps.wait, secs)
            else:
                step_res = {"success": False, "error": f"Unsupported batch action '{action_name}'."}

            step_entry = {"step_index": idx, "action": action_name, "result": step_res}
            step_results.append(step_entry)

            if not step_res.get("success"):
                return {
                    "success": False,
                    "completed_steps": idx,
                    "failed_step_index": idx,
                    "failed_action": action_name,
                    "aborted_by_kill_switch": bool(step_res.get("aborted_by_kill_switch")),
                    "approval_required": bool(step_res.get("approval_required") or step_res.get("approval_denied")),
                    "denied": bool(step_res.get("denied")),
                    "results": step_results,
                    "error": step_res.get("error") or f"Batch step {idx} ({action_name}) failed.",
                }

        return {
            "success": True,
            "completed_steps": len(step_results),
            "failed_step_index": None,
            "results": step_results,
        }

    # --- Screenshot Pruning & Planner Call -------------------------------------

    def _record_ram_screenshot(self, step: int, summary: str, image_b64: str) -> None:
        """Retain at most _MAX_RETAINED_SCREENSHOTS (2) RAM-only images; prune older ones to 1-line text."""
        self._screenshot_history.append(
            {"step": step, "summary": summary[:180], "image_b64": image_b64}
        )
        # Prune older screenshots: keep image_b64 ONLY for the latest 2 entries
        live_indices = [i for i, e in enumerate(self._screenshot_history) if e.get("image_b64")]
        if len(live_indices) > _MAX_RETAINED_SCREENSHOTS:
            for idx in live_indices[:-_MAX_RETAINED_SCREENSHOTS]:
                self._screenshot_history[idx]["image_b64"] = None

    def _active_screenshots(self) -> tuple[list[str], list[dict[str, Any]]]:
        """Return (pruned data-URI images <= 2, 1-line text summaries of older pruned screenshots)."""
        images: list[str] = []
        pruned_summaries: list[dict[str, Any]] = []
        for entry in self._screenshot_history:
            b64 = entry.get("image_b64")
            if b64:
                images.append(f"data:image/jpeg;base64,{b64}")
            else:
                pruned_summaries.append({"step": entry["step"], "summary": entry["summary"]})
        return images[-_MAX_RETAINED_SCREENSHOTS:], pruned_summaries[-10:]

    async def _plan_next_step(
        self,
        *,
        goal: str,
        context: str,
        observation: dict[str, Any],
        history: list[dict[str, Any]],
        plan_state: PlanState | None = None,
        session_context: dict[str, Any] | None = None,
        screenshot_b64: str | None = None,
        thinking_level: str | None = None,
    ) -> AutonomousPlanStep:
        from app.ai.providers.gemini import thinking_level_override
        from app.core.config import settings

        resolved_level = (
            thinking_level
            or getattr(settings, "ai_handsfree_thinking_level", "low")
            or "low"
        )
        self.thinking_level_history.append(resolved_level)
        provider = self._get_planner()
        if screenshot_b64:
            step_num = int(observation.get("step") or len(history) + 1)
            summary = f"Step {step_num} screenshot: window={observation.get('window_title', '')!r} ({observation.get('process_name', '')})"
            self._record_ram_screenshot(step_num, summary, screenshot_b64)

        active_images, pruned_screenshot_summaries = self._active_screenshots()
        top_apps_summary = ""
        try:
            top_apps_summary = get_top_apps_summary(limit=25)
        except Exception:
            top_apps_summary = ""
        prompt_payload = {
            "goal": goal,
            "context": context,
            "installed_apps": top_apps_summary,
            "session_context": session_context or {},
            "plan_state": plan_state.model_dump() if plan_state else None,
            "observation": observation,
            "pruned_screenshots": pruned_screenshot_summaries,
            "recent_history": history[-10:],
            "eliminated_actions": sorted(self.eliminated_actions),
        }
        user_prompt = json.dumps(prompt_payload, ensure_ascii=False)

        token = thinking_level_override.set(resolved_level)
        try:
            if active_images:
                system_msg = f"{_SYSTEM_PROMPT}{schema_instruction(AutonomousPlanStep)}"
                messages = [
                    ChatMessage(role="system", content=system_msg),
                    ChatMessage(
                        role="user",
                        content=user_prompt,
                        images=active_images,
                    ),
                ]
                chat_res = await provider.chat(
                    messages,
                    response_format={"type": "json_object"},
                    temperature=0.1,
                )
                return parse_structured(chat_res.content, AutonomousPlanStep, provider=provider.name)

            return await provider.generate_structured(
                system=_SYSTEM_PROMPT,
                prompt=user_prompt,
                schema=AutonomousPlanStep,
            )
        finally:
            thinking_level_override.reset(token)

    # --- Closed Loop Execution -------------------------------------------------

    async def run(self, goal: str, context: str = "") -> AutonomousLoopResult:
        """Execute Observe -> Plan -> Act -> Verify loop until done, failed, or aborted."""
        history: list[dict[str, Any]] = []
        last_state_hash: str | None = None
        steps_executed = 0
        vision_calls = 0
        current_plan_state: PlanState | None = None
        force_next_screenshot = False
        self._screenshot_history.clear()

        try:
            for step_idx in range(self.max_steps):
                # 1. Hard kill-switch check at top of every iteration
                if self._is_emergency_stopped():
                    msg = "Emergency stop signal detected. Aborted autonomous laptop control immediately."
                    await self._notify(msg)
                    await self._emit_event("aborted", step=step_idx + 1, detail=msg)
                    return AutonomousLoopResult(
                        status="cancelled",
                        goal=goal,
                        spoken_summary=msg,
                        steps_executed=steps_executed,
                        vision_calls=vision_calls,
                        aborted_by_kill_switch=True,
                        eliminated_actions=sorted(self.eliminated_actions),
                        history=history,
                    )

                # 2. Observe desktop-wide state: open_windows + focused UIA + CDP tabs + session context
                uia_tree = await asyncio.to_thread(self.uia_inspector, 80)
                open_windows = await asyncio.to_thread(self.window_lister, 25)
                cdp_tabs = self._get_open_cdp_tabs()
                session_context = self.session_store.get_context(self.session_id)
                observation = {
                    "step": step_idx + 1,
                    "window_title": uia_tree.get("window_title", ""),
                    "process_name": uia_tree.get("process_name", ""),
                    "needs_vision": bool(uia_tree.get("needs_vision", False)),
                    "open_windows": open_windows[:25],
                    "nodes": (uia_tree.get("nodes") or [])[:80],
                    "cdp_tabs": cdp_tabs,
                }
                if observation["window_title"]:
                    self.session_store.record_window(
                        self.session_id,
                        {
                            "hwnd": uia_tree.get("hwnd"),
                            "title": observation["window_title"],
                            "process": observation["process_name"],
                        },
                    )
                state_hash = self._compute_state_hash(
                    {
                        "window_title": observation["window_title"],
                        "process_name": observation["process_name"],
                        "open_windows": [
                            (w.get("hwnd"), w.get("title"), w.get("rect"), w.get("is_focused"))
                            for w in open_windows[:15]
                        ],
                        "nodes": observation["nodes"],
                        "cdp_tabs": observation["cdp_tabs"],
                    }
                )

                # 3. Quota-disciplined Tier 4 vision gate (RAM-only, never stored on disk/DB/logs)
                screenshot_b64: str | None = None
                last_entry = history[-1] if history else None
                last_was_productive_shell = bool(
                    last_entry
                    and last_entry.get("primitive") == "os_shell"
                    and (last_entry.get("result") or {}).get("success")
                )
                stalled = (
                    last_state_hash is not None
                    and state_hash == last_state_hash
                    and not last_was_productive_shell
                )
                if self._pending_observe_b64 is not None:
                    screenshot_b64 = self._pending_observe_b64
                    self._pending_observe_b64 = None
                    vision_calls += 1
                elif force_next_screenshot or observation["needs_vision"] or stalled:
                    force_next_screenshot = False
                    shot = await asyncio.to_thread(
                        self.screenshot_capturer,
                        output_path=None,
                        max_width=1280,
                        quality=75,
                    )
                    if shot.get("success") and shot.get("image_base64"):
                        screenshot_b64 = str(shot["image_base64"])
                        vision_calls += 1

                # 4. Plan next step (clear local ref immediately; history prunes to <= 2 RAM screenshots)
                # Use fast "low" thinking on normal Handsfree steps; escalate to "medium" on stalled/recovery steps.
                last_failed = bool(last_entry and not (last_entry.get("result") or {}).get("success"))
                step_thinking_level = "medium" if (stalled or last_failed) else None
                try:
                    plan = await self._plan_next_step(
                        goal=goal,
                        context=context,
                        observation=observation,
                        history=history,
                        plan_state=current_plan_state,
                        session_context=session_context,
                        screenshot_b64=screenshot_b64,
                        thinking_level=step_thinking_level,
                    )
                except Exception as exc:
                    logger.warning("Autonomous planner failed at step %d: %s", step_idx + 1, exc)
                    msg = f"I could not complete the task because planning failed: {exc}"
                    await self._notify(msg)
                    await self._emit_event("error", step=step_idx + 1, detail=msg)
                    return AutonomousLoopResult(
                        status="failed",
                        goal=goal,
                        spoken_summary=msg,
                        steps_executed=steps_executed,
                        vision_calls=vision_calls,
                        eliminated_actions=sorted(self.eliminated_actions),
                        history=history,
                    )
                finally:
                    screenshot_b64 = None

                if plan.plan_state is not None:
                    current_plan_state = plan.plan_state
                if plan.request_screenshot:
                    force_next_screenshot = True

                if plan.status == "done":
                    summary = plan.spoken_summary.strip() or plan.human_description.strip() or f"Done: {goal}"
                    self.session_store.record_command(self.session_id, goal, status="done")
                    await self._notify(summary)
                    await self._emit_event("completed", step=steps_executed, detail=summary)
                    return AutonomousLoopResult(
                        status="done",
                        goal=goal,
                        spoken_summary=summary,
                        steps_executed=steps_executed,
                        vision_calls=vision_calls,
                        eliminated_actions=sorted(self.eliminated_actions),
                        history=history,
                    )

                if plan.status == "failed":
                    summary = plan.spoken_summary.strip() or plan.human_description.strip() or f"Could not complete: {goal}"
                    self.session_store.record_command(self.session_id, goal, status="failed")
                    await self._notify(summary)
                    await self._emit_event("error", step=steps_executed, detail=summary)
                    return AutonomousLoopResult(
                        status="failed",
                        goal=goal,
                        spoken_summary=summary,
                        steps_executed=steps_executed,
                        vision_calls=vision_calls,
                        eliminated_actions=sorted(self.eliminated_actions),
                        history=history,
                    )

                # 5. Negative-space pruning guard
                clean_args = plan.args.to_clean_dict()
                sig = _action_signature(plan.primitive, clean_args)
                if sig in self.eliminated_actions:
                    history.append(
                        {
                            "step": step_idx + 1,
                            "primitive": plan.primitive,
                            "args": clean_args,
                            "success": False,
                            "error": "Blocked duplicate retry of previously eliminated action.",
                        }
                    )
                    last_state_hash = None
                    continue

                # 6. Re-verify kill-switch immediately prior to executing primitive
                if self._is_emergency_stopped():
                    msg = "Emergency stop signal detected. Aborted before executing next action."
                    await self._notify(msg)
                    await self._emit_event("aborted", step=step_idx + 1, detail=msg)
                    return AutonomousLoopResult(
                        status="cancelled",
                        goal=goal,
                        spoken_summary=msg,
                        steps_executed=steps_executed,
                        vision_calls=vision_calls,
                        aborted_by_kill_switch=True,
                        eliminated_actions=sorted(self.eliminated_actions),
                        history=history,
                    )

                step_label = plan.human_description.strip() or f"{plan.primitive}: {clean_args.get('op') or clean_args.get('command') or ''}".strip()
                await self._emit_event(
                    "step",
                    step=step_idx + 1,
                    detail=step_label,
                    primitive=plan.primitive,
                    plan_state=current_plan_state.model_dump() if current_plan_state else None,
                )
                if plan.narration:
                    await self._notify(plan.narration)

                # 7. Dispatch primitive
                if plan.primitive == "launch_app":
                    exec_res = await self.launch_app(
                        app_name=str(clean_args.get("app_name") or clean_args.get("value") or clean_args.get("command") or ""),
                    )
                elif plan.primitive == "action_batch":
                    exec_res = await self.execute_action_batch(
                        actions=list(clean_args.get("actions") or []),
                    )
                elif plan.primitive == "os_shell":
                    exec_res = await self.os_shell(
                        command=str(clean_args.get("command") or ""),
                        reason=str(clean_args.get("reason") or plan.human_description or goal),
                        working_dir=clean_args.get("working_dir"),
                        mode=str(clean_args.get("mode") or "run"),
                    )
                elif plan.primitive == "uia_action":
                    exec_res = await self.uia_action(
                        op=str(clean_args.get("op") or "inspect"),
                        target_id=clean_args.get("target_id"),
                        value=clean_args.get("value") if clean_args.get("value") is not None else clean_args.get("text"),
                        hwnd=clean_args.get("hwnd"),
                        keys=clean_args.get("keys"),
                    )
                elif plan.primitive == "browser_cdp":
                    exec_res = await self.browser_cdp(
                        op=str(clean_args.get("op") or "extract"),
                        selector=clean_args.get("selector"),
                        value=clean_args.get("value") if clean_args.get("value") is not None else clean_args.get("text"),
                    )
                elif plan.primitive == "vision_gui":
                    exec_res = await self.vision_gui(
                        op=str(clean_args.get("op") or "observe"),
                        x=clean_args.get("x"),
                        y=clean_args.get("y"),
                        text=clean_args.get("text") if clean_args.get("text") is not None else clean_args.get("value"),
                        to_x=clean_args.get("to_x"),
                        to_y=clean_args.get("to_y"),
                        keys=clean_args.get("keys"),
                        seconds=clean_args.get("seconds"),
                    )
                else:
                    exec_res = {"success": False, "error": f"Unknown primitive '{plan.primitive}'"}

                steps_executed += 1

                if exec_res.get("aborted_by_kill_switch"):
                    msg = "Emergency stop signal detected. Aborted autonomous laptop control immediately."
                    await self._notify(msg)
                    await self._emit_event("aborted", step=steps_executed, detail=msg)
                    return AutonomousLoopResult(
                        status="cancelled",
                        goal=goal,
                        spoken_summary=msg,
                        steps_executed=steps_executed,
                        vision_calls=vision_calls,
                        aborted_by_kill_switch=True,
                        eliminated_actions=sorted(self.eliminated_actions),
                        history=history,
                    )

                if not exec_res.get("success"):
                    self.eliminated_actions.add(sig)

                safe_result = {
                    k: v
                    for k, v in exec_res.items()
                    if k not in {"image_base64", "image_bytes", "screenshot"}
                }
                history.append(
                    {
                        "step": step_idx + 1,
                        "primitive": plan.primitive,
                        "args": clean_args,
                        "description": plan.human_description,
                        "result": safe_result,
                    }
                )
                last_state_hash = state_hash

            msg = f"Stopped after reaching the {self.max_steps}-step limit without completing: {goal}"
            self.session_store.record_command(self.session_id, goal, status="failed")
            await self._notify(msg)
            await self._emit_event("error", step=steps_executed, detail=msg)
            return AutonomousLoopResult(
                status="failed",
                goal=goal,
                spoken_summary=msg,
                steps_executed=steps_executed,
                vision_calls=vision_calls,
                eliminated_actions=sorted(self.eliminated_actions),
                history=history,
            )
        finally:
            # Zero-image-storage guarantee: drop all RAM screenshot references on exit
            self._screenshot_history.clear()
            self._pending_observe_b64 = None
