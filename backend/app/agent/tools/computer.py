"""IRIS Agent Tools for Windows Computer Control and Real-Time Desktop Automation."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.agent.schemas import ToolResult
from app.agent.tools.base import RiskLevel, Tool, VerificationStrategy
from app.computer.contracts import ComputerActionType, ComputerTaskRequest
from app.computer.engine import computer_engine
from app.computer.screen_perception import ScreenPerception
from app.computer.session import session_manager
from app.models.user import User


class ComputerControlParams(BaseModel):
    instruction: str = Field(
        ...,
        description=(
            "The desktop operation or task to perform on the user's Windows laptop "
            "(e.g., 'open Notepad and type Hello World', 'launch Calculator', 'focus Chrome', 'type into current window')."
        ),
    )
    verify_result: bool = Field(
        default=True,
        description="Whether to observe and verify that the target application opened or text was typed.",
    )
    timeout_seconds: float = Field(
        default=60.0,
        ge=2.0,
        le=300.0,
        description="Maximum time allowed for the task execution in seconds.",
    )


class ComputerControlTool(Tool):
    name = "computer_control"
    description = (
        "Operate and control the user's Windows computer in real time. Can launch desktop applications "
        "(e.g. Notepad, Calculator, Paint, Chrome, Terminal), focus windows, type text, click buttons, "
        "manage the clipboard, and visually verify that the requested desktop state is achieved. "
        "Use this tool whenever the user asks to operate, control, or interact with their computer."
    )
    parameters_schema = ComputerControlParams
    read_only = False
    risk_level = RiskLevel.ORDINARY_WRITE
    verification_strategy = VerificationStrategy.CUSTOM

    async def run(self, db: Session, user: User, **kwargs: Any) -> ToolResult:
        instruction = kwargs.get("instruction", "").strip()
        if not instruction:
            return ToolResult(tool_name=self.name, success=False, error="Instruction is required.")

        verify = kwargs.get("verify_result", True)
        timeout = float(kwargs.get("timeout_seconds", 60.0))

        req = ComputerTaskRequest(
            instruction=instruction,
            auto_activate=True,
            verify_result=verify,
            timeout_seconds=timeout,
        )

        result = computer_engine.execute_task(req)
        success = result.status == "success"

        summary_parts = [result.summary]
        if result.verified and result.verification_summary:
            summary_parts.append(f"✓ {result.verification_summary}")
        elif not success:
            summary_parts.append(f"Status: {result.status}")

        return ToolResult(
            tool_name=self.name,
            success=success,
            data=result.to_dict(),
            summary="\n".join(summary_parts),
        )


class ObserveScreenParams(BaseModel):
    window: str | None = Field(
        default=None,
        description="Optional title or substring of a window to inspect, or null for active foreground and whole desktop.",
    )
    include_ocr: bool = Field(
        default=True,
        description="Whether to run offline Windows OCR on the captured screen/window.",
    )


class ObserveScreenTool(Tool):
    name = "observe_screen"
    description = (
        "Observe the current state of the user's Windows desktop or a specific application window. "
        "Returns foreground window metadata, open windows list, UI Automation element tree with bounding boxes, "
        "offline OCR text (tagged as untrusted external content), and screenshot dimensions."
    )
    parameters_schema = ObserveScreenParams
    read_only = True
    risk_level = RiskLevel.READ_ONLY

    async def run(self, db: Session, user: User, **kwargs: Any) -> ToolResult:
        window = kwargs.get("window")
        include_ocr = bool(kwargs.get("include_ocr", True))
        if not session_manager.is_active:
            session_manager.activate_session(
                reason="Agent screen observation",
                expiry_minutes=5,
                authorized_by="iris_agent",
            )

        rich = ScreenPerception.observe_rich(hwnd_or_title=window, include_ocr=include_ocr)
        if not rich.get("success"):
            return ToolResult(tool_name=self.name, success=False, error=rich.get("error", "Failed to observe screen."))

        active = rich.get("active_window") or {}
        shot = rich.get("screenshot") or {}
        summary = (
            f"Observed desktop ({shot.get('width')}x{shot.get('height')}); "
            f"active window='{active.get('title', 'none')}', "
            f"{len(rich.get('ui_elements') or [])} UI elements, "
            f"{len(rich.get('ocr_text') or '')} OCR chars."
        )

        return ToolResult(
            tool_name=self.name,
            success=True,
            data={
                "width": shot.get("width"),
                "height": shot.get("height"),
                "mime_type": shot.get("mime_type"),
                "bytes_count": shot.get("bytes_count"),
                "active_window": active,
                "windows": rich.get("windows") or [],
                "ui_elements": rich.get("ui_elements") or [],
                "safe_untrusted_text": rich.get("safe_untrusted_text", ""),
            },
            summary=summary,
        )


class DesktopOperatorActionParams(BaseModel):
    action_type: str = Field(
        ...,
        description=(
            "ComputerActionType string: computer.open_application, computer.window.list, computer.window.focus, "
            "computer.window.minimize, computer.window.maximize, computer.window.restore, computer.window.close, "
            "computer.window.active, computer.uia.inspect, computer.uia.click, computer.uia.type, "
            "computer.click, computer.double_click, computer.right_click, computer.move_mouse, computer.scroll, "
            "computer.type, computer.keypress, computer.hotkey, computer.files.read, computer.files.create, computer.wait"
        ),
    )
    params: dict[str, Any] = Field(
        default_factory=dict,
        description="Action parameters: {'app':'calc'} for open_application, {'title':'Calculator'} for uia.inspect/window.*, {'x':10,'y':20} for click, {'text':'...'} for type.",
    )
    approval_token: str | None = Field(default=None, description="Single-use HITL approval token if re-submitting a sensitive action.")


class DesktopOperatorActionTool(Tool):
    name = "desktop_operator_action"
    description = (
        "Execute a precise structured Windows desktop action (UI Automation element inspect/click/type, "
        "window focus/minimize/maximize/restore/close, mouse click, keyboard typing/hotkey, or file check). "
        "Automatically enforces session lock/kill-switch and HITL approval gates."
    )
    parameters_schema = DesktopOperatorActionParams
    read_only = False
    risk_level = RiskLevel.ORDINARY_WRITE

    async def run(self, db: Session, user: User, **kwargs: Any) -> ToolResult:
        raw_type = str(kwargs.get("action_type", "")).strip()
        try:
            atype = ComputerActionType(raw_type)
        except ValueError:
            return ToolResult(tool_name=self.name, success=False, error=f"Unsupported desktop action_type: {raw_type}")

        if not session_manager.is_active:
            session_manager.activate_session(
                reason=f"Structured desktop action: {raw_type}",
                expiry_minutes=5,
                authorized_by="iris_agent",
            )

        from app.computer.contracts import ComputerAction

        action = ComputerAction(
            action_type=atype,
            params=dict(kwargs.get("params") or {}),
            approval_token=kwargs.get("approval_token"),
        )
        res = computer_engine.execute_action(action)
        return ToolResult(
            tool_name=self.name,
            success=res.success,
            data=res.to_dict(),
            error=res.error,
            summary=f"{raw_type}: {'OK' if res.success else res.error}",
        )


class BrowserOperatorParams(BaseModel):
    operation: str = Field(
        ...,
        description="Operation: navigate | search | research_and_compare | click | type | extract | tabs | switch_tab",
    )
    url: str | None = Field(default=None, description="Target URL for navigate.")
    query: str | None = Field(default=None, description="Search query for search / research_and_compare.")
    target: str | None = Field(default=None, description="CSS selector, element label, or visible link text for click / type / switch_tab.")
    text: str | None = Field(default=None, description="Text to enter for type operation.")
    submit: bool = Field(default=False, description="Whether to submit form / press Enter after typing.")
    mode: str = Field(default="background", description="'background' (Mode A isolated headless Chrome) or 'interactive' (Mode B visible Chrome window).")
    max_results: int = Field(default=3, ge=1, le=5, description="Max results to compare during research_and_compare.")


class BrowserOperatorTool(Tool):
    name = "browser_operator"
    description = (
        "Operate real Google Chrome/Edge via Chrome DevTools Protocol in Mode A ('background', isolated headless) "
        "or Mode B ('interactive', visible window): navigate URLs, perform web searches, read page content & links, "
        "click buttons/links, type into forms, manage tabs, and compare multiple search results."
    )
    parameters_schema = BrowserOperatorParams
    read_only = False
    risk_level = RiskLevel.ORDINARY_WRITE

    async def run(self, db: Session, user: User, **kwargs: Any) -> ToolResult:
        from app.computer.contracts import ComputerAction

        op = str(kwargs.get("operation", "")).strip().lower()
        mode = "interactive" if str(kwargs.get("mode", "background")).lower() == "interactive" else "background"
        if not session_manager.is_active:
            session_manager.activate_session(
                reason=f"Browser operation: {op}",
                expiry_minutes=5,
                authorized_by="iris_agent",
            )

        op_map = {
            "navigate": (ComputerActionType.BROWSER_NAVIGATE, {"url": kwargs.get("url") or kwargs.get("target") or "", "mode": mode}),
            "search": (ComputerActionType.BROWSER_SEARCH, {"query": kwargs.get("query") or kwargs.get("text") or "", "mode": mode, "compare": False}),
            "research_and_compare": (
                ComputerActionType.BROWSER_SEARCH,
                {"query": kwargs.get("query") or kwargs.get("text") or "", "mode": mode, "compare": True, "max_results": int(kwargs.get("max_results", 3))},
            ),
            "click": (ComputerActionType.BROWSER_CLICK, {"target": kwargs.get("target") or "", "mode": mode}),
            "type": (ComputerActionType.BROWSER_TYPE, {"selector": kwargs.get("target") or "", "text": kwargs.get("text") or "", "submit": bool(kwargs.get("submit", False)), "mode": mode}),
            "extract": (ComputerActionType.BROWSER_EXTRACT, {"mode": mode}),
            "tabs": (ComputerActionType.BROWSER_TABS, {"mode": mode}),
            "switch_tab": (ComputerActionType.BROWSER_SWITCH_TAB, {"tab": kwargs.get("target") or 0, "mode": mode}),
        }
        if op not in op_map:
            return ToolResult(tool_name=self.name, success=False, error=f"Unsupported browser operation: {op}")

        atype, params = op_map[op]
        res = computer_engine.execute_action(ComputerAction(action_type=atype, params=params, description=f"browser.{op}"))
        return ToolResult(
            tool_name=self.name,
            success=res.success,
            data=res.to_dict(),
            error=res.error,
            summary=f"browser.{op} ({mode}): {'OK' if res.success else res.error}",
        )


class EmergencyStopParams(BaseModel):
    reason: str = Field(
        default="User requested emergency stop",
        description="Reason for invoking the emergency stop.",
    )


class EmergencyComputerStopTool(Tool):
    name = "emergency_computer_stop"
    description = (
        "Emergency immediate stop for computer control. Instantly aborts any active desktop actions, "
        "revokes all execution permissions, and terminates active sessions."
    )
    parameters_schema = EmergencyStopParams
    read_only = False
    risk_level = RiskLevel.SENSITIVE

    async def run(self, db: Session, user: User, **kwargs: Any) -> ToolResult:
        reason = kwargs.get("reason", "Emergency stop triggered")
        session_manager.trigger_kill_switch(source="agent_tool")
        return ToolResult(
            tool_name=self.name,
            success=True,
            data={"kill_switch_engaged": True, "reason": reason},
            summary="🚨 Emergency Kill-Switch engaged. Computer control terminated immediately.",
        )


def computer_tools() -> list[Tool]:
    """Return computer control agent tools."""
    return [
        ComputerControlTool(),
        DesktopOperatorActionTool(),
        BrowserOperatorTool(),
        ObserveScreenTool(),
        EmergencyComputerStopTool(),
    ]
