"""Zero-hardcoding autonomous closed-loop Windows laptop control engine."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Awaitable, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.ai.factory import create_ai_provider
from app.ai.provider import AIProvider, ChatMessage
from app.ai.structured import parse_structured, schema_instruction
from app.computer.browser_ops import BrowserOperator, browser_operator
from app.computer.contracts import ActionRiskLevel, ComputerAction, ComputerActionType
from app.computer.gui_ops import GuiOps
from app.computer.native_ops import NativeOps, get_cached_uia_node, get_compact_uia_tree
from app.computer.screen_perception import ScreenPerception
from app.computer.security import security_policy
from app.core.logging import get_logger
from app.devices.windows.app_discovery import WindowsAppDiscovery, windows_app_discovery
from app.execution.contracts import ExecutionRequest, ExecutionStatus
from app.execution.registry import DesktopExecutionRegistry, desktop_executor

logger = get_logger("iris.computer.autonomous_loop")

_START_PROCESS_RE = re.compile(
    r"^\s*(?:Start-Process|launch)\s+(?:-FilePath\s+)?['\"]?([^'\"\s;]+)['\"]?(.*)$",
    re.IGNORECASE,
)

_SYSTEM_PROMPT = """You are IRIS's autonomous Windows laptop execution planner.
Control the workstation strictly through the 4 universal primitives (never invent app-specific tools):
1. os_shell: args = {command, reason, working_dir?}
   - Use for PowerShell/OS discovery, launching discovered apps, checking processes/files/services, or system queries.
   - Use command "__discover_apps__" to list installed Windows apps without spawning a shell.
2. uia_action: args = {op: "inspect"|"click"|"type"|"focus"|"hotkey", target_id?, value?}
   - Prefer clicking/typing by compact UIA node id (e.g. target_id="u3") when nodes are visible.
   - For hotkey, set value like "ctrl+s" or "alt+tab".
3. browser_cdp: args = {op: "navigate"|"search"|"click"|"type"|"type_submit"|"extract"|"tabs"|"new_tab"|"switch_tab", selector?, value?}
   - Use for browser navigation, DOM interaction, or reading open tabs.
4. vision_gui: args = {op: "observe"|"click"|"double_click"|"right_click"|"move"|"type"|"press"|"hotkey"|"scroll", x?, y?, text?}
   - Last resort when UIA/shell/CDP cannot reach the target. x and y are normalized 0..1000 coordinates.

Rules:
- Tier discipline: Always prefer Tier 1 (os_shell) -> Tier 2 (uia_action / browser_cdp) -> Tier 4 (vision_gui).
- Never retry any action listed in eliminated_actions.
- Keep narration short (<= 1 sentence) and only emit spoken_summary when status is "done" or "failed".
"""


class PrimitiveArgs(BaseModel):
    """Typed argument container compatible with Gemini structured JSON schemas."""

    model_config = ConfigDict(extra="ignore")

    command: str | None = None
    reason: str | None = None
    working_dir: str | None = None
    op: str | None = None
    target_id: str | None = None
    selector: str | None = None
    value: str | None = None
    x: int | None = None
    y: int | None = None
    text: str | None = None

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)

    def to_clean_dict(self) -> dict[str, Any]:
        return self.model_dump(exclude_none=True)


class AutonomousPlanStep(BaseModel):
    """Single-step decision returned by the planner model."""

    status: Literal["continue", "done", "failed"]
    primitive: Literal["os_shell", "uia_action", "browser_cdp", "vision_gui"] | None = None
    args: PrimitiveArgs = Field(default_factory=PrimitiveArgs)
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
        max_steps: int = 18,
        planner_model: str = "gemini-3.5-flash",
        planner_provider: AIProvider | None = None,
        execution_registry: DesktopExecutionRegistry | None = None,
        app_discovery: WindowsAppDiscovery | None = None,
        browser_op: BrowserOperator | None = None,
        browser_mode: str = "interactive",
        voice_notify: Callable[[str], Awaitable[None]] | None = None,
        request_voice_approval: Callable[[str, str], Awaitable[bool]] | None = None,
        kill_signal_path: Path | None = None,
        uia_inspector: Callable[[int], dict[str, Any]] | None = None,
        screenshot_capturer: Callable[..., dict[str, Any]] | None = None,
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
        self.screenshot_capturer = screenshot_capturer or ScreenPerception.capture_screenshot
        self.eliminated_actions: set[str] = set()
        self._pending_observe_b64: str | None = None

    def _get_planner(self) -> AIProvider:
        if self.planner_provider is None:
            self.planner_provider = create_ai_provider("gemini", model=self.planner_model)
        return self.planner_provider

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

    async def os_shell(
        self,
        command: str,
        reason: str = "",
        working_dir: str | None = None,
    ) -> dict[str, Any]:
        """Tier 1 primitive: Execute shell/OS discovery routed through DesktopExecutionRegistry."""
        if self._is_emergency_stopped():
            return {"success": False, "aborted_by_kill_switch": True, "error": "Emergency stop engaged."}

        cmd = (command or "").strip()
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

        req = ExecutionRequest(
            capability="shell_command",
            command=resolved_cmd,
            working_dir=working_dir,
            metadata={"reason": reason},
        )
        res = await asyncio.to_thread(self.execution_registry.execute, req)

        if res.status == ExecutionStatus.APPROVAL_REQUIRED and res.approval_token:
            if self.request_voice_approval is None:
                return {
                    "success": False,
                    "error": "Approval required but no voice approval channel is connected.",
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
                working_dir=working_dir,
                approval_token=res.approval_token,
                metadata={"reason": reason},
            )
            res = await asyncio.to_thread(self.execution_registry.execute, approved_req)

        if res.status == ExecutionStatus.DENIED:
            return {"success": False, "error": res.stderr or "Command denied by policy.", "denied": True}

        return {
            "success": res.is_success,
            "exit_code": res.exit_code,
            "stdout": (res.stdout or "")[:4000],
            "stderr": (res.stderr or "")[:1500],
        }

    async def uia_action(
        self,
        op: str,
        target_id: str | None = None,
        value: str | None = None,
    ) -> dict[str, Any]:
        """Tier 2 primitive: Inspect and interact with Windows controls via UIA."""
        if self._is_emergency_stopped():
            return {"success": False, "aborted_by_kill_switch": True, "error": "Emergency stop engaged."}

        operation = (op or "").strip().lower()
        if operation == "inspect":
            return await asyncio.to_thread(self.uia_inspector, 80)

        if operation == "focus":
            target = (target_id or value or "").strip()
            if not target:
                return {"success": False, "error": "focus requires target_id or value (window title)."}
            return await asyncio.to_thread(NativeOps.focus_window, target)

        if operation == "hotkey":
            raw = (value or target_id or "").strip()
            keys = [k.strip().lower() for k in raw.split("+") if k.strip()]
            if not keys:
                return {"success": False, "error": "hotkey requires key combination in value (e.g. 'ctrl+s')."}
            if len(keys) == 1:
                return await asyncio.to_thread(GuiOps.press_key, keys[0])
            return await asyncio.to_thread(GuiOps.hotkey, *keys)

        if operation in {"click", "type"}:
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
                cx = node.get("center_x") if node else None
                cy = node.get("center_y") if node else None
                if cx is None or cy is None:
                    tree = await asyncio.to_thread(ScreenPerception.inspect_ui_tree, None, 60, target_id)
                    elements = tree.get("elements") or []
                    if elements:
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
    ) -> dict[str, Any]:
        """Tier 4 primitive: RAM-only screenshot observation and normalized 0-1000 GUI input."""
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

        def _scale_xy(nx: int | None, ny: int | None) -> tuple[int | None, int | None]:
            if nx is None or ny is None:
                return None, None
            sw, sh = GuiOps.get_screen_size()
            cx = max(0, min(1000, int(nx)))
            cy = max(0, min(1000, int(ny)))
            return int(round(cx * sw / 1000.0)), int(round(cy * sh / 1000.0))

        if operation in {"click", "double_click", "right_click", "move"}:
            px, py = _scale_xy(x, y)
            if px is None or py is None:
                return {"success": False, "error": f"vision_gui.{operation} requires normalized x and y (0..1000)."}
            if operation == "move":
                return await asyncio.to_thread(GuiOps.move_mouse, px, py)
            if operation == "double_click":
                return await asyncio.to_thread(GuiOps.double_click, px, py)
            if operation == "right_click":
                return await asyncio.to_thread(GuiOps.right_click, px, py)
            return await asyncio.to_thread(GuiOps.click, px, py)

        if operation == "type":
            gate = await self._gate_sensitive_computer_action(
                ComputerAction(action_type=ComputerActionType.KEYBOARD_TYPE, params={"text": text or ""}),
                f"Type text into active GUI control",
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
            keys = [k.strip().lower() for k in (text or "").split("+") if k.strip()]
            if not keys:
                return {"success": False, "error": "hotkey requires '+' separated keys in text."}
            return await asyncio.to_thread(GuiOps.hotkey, *keys)

        if operation == "scroll":
            direction = "up" if (text or "").strip().lower() == "up" else "down"
            return await asyncio.to_thread(GuiOps.scroll, 3, direction)

        return {"success": False, "error": f"Unsupported vision_gui op '{op}'."}

    # --- Planner Call ----------------------------------------------------------

    async def _plan_next_step(
        self,
        *,
        goal: str,
        context: str,
        observation: dict[str, Any],
        history: list[dict[str, Any]],
        screenshot_b64: str | None = None,
    ) -> AutonomousPlanStep:
        provider = self._get_planner()
        prompt_payload = {
            "goal": goal,
            "context": context,
            "observation": observation,
            "recent_history": history[-8:],
            "eliminated_actions": sorted(self.eliminated_actions),
        }
        user_prompt = json.dumps(prompt_payload, ensure_ascii=False)

        if screenshot_b64:
            system_msg = f"{_SYSTEM_PROMPT}{schema_instruction(AutonomousPlanStep)}"
            messages = [
                ChatMessage(role="system", content=system_msg),
                ChatMessage(
                    role="user",
                    content=user_prompt,
                    images=[f"data:image/jpeg;base64,{screenshot_b64}"],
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

    # --- Closed Loop Execution -------------------------------------------------

    async def run(self, goal: str, context: str = "") -> AutonomousLoopResult:
        """Execute Observe -> Plan -> Act -> Verify loop until done, failed, or aborted."""
        history: list[dict[str, Any]] = []
        last_state_hash: str | None = None
        steps_executed = 0
        vision_calls = 0

        for step_idx in range(self.max_steps):
            # 1. Hard kill-switch check at top of every iteration
            if self._is_emergency_stopped():
                msg = "Emergency stop signal detected. Aborted autonomous laptop control immediately."
                await self._notify(msg)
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

            # 2. Observe lightweight Tier 2/3 state first (0 screenshot cost)
            uia_tree = await asyncio.to_thread(self.uia_inspector, 80)
            cdp_tabs = self._get_open_cdp_tabs()
            observation = {
                "step": step_idx + 1,
                "window_title": uia_tree.get("window_title", ""),
                "process_name": uia_tree.get("process_name", ""),
                "needs_vision": bool(uia_tree.get("needs_vision", False)),
                "nodes": (uia_tree.get("nodes") or [])[:80],
                "cdp_tabs": cdp_tabs,
            }
            state_hash = self._compute_state_hash(
                {
                    "window_title": observation["window_title"],
                    "process_name": observation["process_name"],
                    "nodes": observation["nodes"],
                    "cdp_tabs": observation["cdp_tabs"],
                }
            )

            # 3. Quota-disciplined Tier 4 vision gate (RAM-only, never stored)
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
            elif observation["needs_vision"] or stalled:
                shot = await asyncio.to_thread(
                    self.screenshot_capturer,
                    output_path=None,
                    max_width=1280,
                    quality=75,
                )
                if shot.get("success") and shot.get("image_base64"):
                    screenshot_b64 = str(shot["image_base64"])
                    vision_calls += 1

            # 4. Plan next step (clear RAM screenshot immediately afterward)
            try:
                plan = await self._plan_next_step(
                    goal=goal,
                    context=context,
                    observation=observation,
                    history=history,
                    screenshot_b64=screenshot_b64,
                )
            except Exception as exc:
                logger.warning("Autonomous planner failed at step %d: %s", step_idx + 1, exc)
                msg = f"I could not complete the task because planning failed: {exc}"
                await self._notify(msg)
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

            if plan.status == "done":
                summary = plan.spoken_summary.strip() or plan.human_description.strip() or f"Completed: {goal}"
                await self._notify(summary)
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
                await self._notify(summary)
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

            if plan.narration:
                await self._notify(plan.narration)

            # 7. Dispatch primitive
            if plan.primitive == "os_shell":
                exec_res = await self.os_shell(
                    command=str(clean_args.get("command") or ""),
                    reason=str(clean_args.get("reason") or plan.human_description or goal),
                    working_dir=clean_args.get("working_dir"),
                )
            elif plan.primitive == "uia_action":
                exec_res = await self.uia_action(
                    op=str(clean_args.get("op") or "inspect"),
                    target_id=clean_args.get("target_id"),
                    value=clean_args.get("value") if clean_args.get("value") is not None else clean_args.get("text"),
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
                )
            else:
                exec_res = {"success": False, "error": f"Unknown primitive '{plan.primitive}'"}

            steps_executed += 1

            if exec_res.get("aborted_by_kill_switch"):
                msg = "Emergency stop signal detected. Aborted autonomous laptop control immediately."
                await self._notify(msg)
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
        await self._notify(msg)
        return AutonomousLoopResult(
            status="failed",
            goal=goal,
            spoken_summary=msg,
            steps_executed=steps_executed,
            vision_calls=vision_calls,
            eliminated_actions=sorted(self.eliminated_actions),
            history=history,
        )
