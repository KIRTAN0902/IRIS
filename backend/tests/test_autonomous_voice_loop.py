"""Automated tests for zero-hardcoding autonomous voice laptop control."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.orm import Session

from app.ai.provider import AIProvider, ChatMessage, ChatResult
from app.ai.voice_bridge import UnifiedVoiceBridge
from app.computer.autonomous_loop import (
    AutonomousLaptopLoop,
    AutonomousPlanStep,
    PrimitiveArgs,
)
from app.computer.gui_ops import GuiOps
from app.computer.native_ops import NativeOps, get_compact_uia_tree
from app.computer.session import session_manager
from app.core.security import get_current_user
from app.execution.contracts import ExecutionResult, ExecutionStatus, PermissionClass
from app.execution.policy import ExecutionPolicy
from app.execution.registry import DesktopExecutionRegistry


class _FakePlannerProvider(AIProvider):
    """Scripted AIProvider supporting both text-only structured steps and multimodal chat."""

    def __init__(self, steps: list[AutonomousPlanStep | dict[str, Any]]) -> None:
        self._steps = list(steps)
        self.text_prompts: list[dict[str, Any]] = []
        self.vision_calls: list[list[str]] = []

    @property
    def name(self) -> str:
        return "gemini"

    @property
    def model(self) -> str:
        return "gemini-3.5-flash"

    @property
    def enabled(self) -> bool:
        return True

    def _next_step(self, prompt_text: str) -> AutonomousPlanStep:
        try:
            self.text_prompts.append(json.loads(prompt_text))
        except Exception:
            self.text_prompts.append({"raw": prompt_text})
        raw = self._steps.pop(0)
        if isinstance(raw, AutonomousPlanStep):
            return raw
        return AutonomousPlanStep.model_validate(raw)

    async def generate_structured(self, *, system: str, prompt: str, schema):  # type: ignore[override]
        return self._next_step(prompt)

    async def chat(  # type: ignore[override]
        self,
        messages: list[ChatMessage],
        *,
        tools=None,
        response_format=None,
        temperature=None,
        max_tokens=None,
    ) -> ChatResult:
        user_msg = next(m for m in messages if m.role == "user")
        if user_msg.images:
            self.vision_calls.append(list(user_msg.images))
        step = self._next_step(user_msg.content or "{}")
        return ChatResult(content=step.model_dump_json())


@pytest.mark.asyncio
async def test_tier1_shell_completes_with_zero_vision_calls() -> None:
    """Tier-1-first shell execution completes without capturing or sending screenshots."""
    session_manager.reset_kill_switch()

    planner = _FakePlannerProvider(
        [
            AutonomousPlanStep(
                status="continue",
                primitive="os_shell",
                args=PrimitiveArgs(command="Get-Date", reason="Check current host time"),
                human_description="Check current system date and time",
                narration="Checking your system time.",
            ),
            AutonomousPlanStep(
                status="done",
                spoken_summary="The current date and time has been checked.",
            ),
        ]
    )

    mock_registry = MagicMock(spec=DesktopExecutionRegistry)
    mock_registry.execute.return_value = ExecutionResult(
        request_id="req1",
        status=ExecutionStatus.SUCCESS,
        exit_code=0,
        stdout="Thursday, 26 November 2026",
        permission_class=PermissionClass.CLASS_A_READ_ONLY,
    )

    screenshot_calls: list[dict[str, Any]] = []

    def fake_screenshot(**kwargs: Any) -> dict[str, Any]:
        screenshot_calls.append(kwargs)
        return {"success": True, "image_base64": "ZmFrZQ==", "width": 1280, "height": 720}

    notifications: list[str] = []

    async def notify(msg: str) -> None:
        notifications.append(msg)

    loop = AutonomousLaptopLoop(
        planner_provider=planner,
        execution_registry=mock_registry,
        uia_inspector=lambda _max: {
            "window_title": "Terminal",
            "process_name": "WindowsTerminal.exe",
            "needs_vision": False,
            "nodes": [{"id": "u0", "role": "Document", "name": "PowerShell", "value": "", "enabled": True}],
        },
        screenshot_capturer=fake_screenshot,
        voice_notify=notify,
    )

    result = await loop.run("Tell me the system date")
    assert result.status == "done"
    assert result.steps_executed == 1
    assert result.vision_calls == 0
    assert len(screenshot_calls) == 0
    assert len(planner.vision_calls) == 0
    assert mock_registry.execute.call_count == 1
    assert any("checked" in msg.lower() for msg in notifications)


@pytest.mark.asyncio
async def test_vision_escalation_on_needs_vision_and_state_hash_stall(monkeypatch) -> None:
    """Escalate to RAM-only screenshots ONLY when UIA needs_vision=True or state_hash stalls."""
    session_manager.reset_kill_switch()

    # Case A: needs_vision=True -> immediate RAM-only screenshot + normalized 0..1000 scaling
    fake_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAAB"
    captured_kwargs: list[dict[str, Any]] = []
    clicks: list[tuple[int, int]] = []

    def fake_screenshot(**kwargs: Any) -> dict[str, Any]:
        captured_kwargs.append(kwargs)
        return {"success": True, "image_base64": fake_b64, "width": 1280, "height": 720}

    monkeypatch.setattr(GuiOps, "get_screen_size", staticmethod(lambda: (2000, 1000)))
    monkeypatch.setattr(
        GuiOps,
        "click",
        staticmethod(lambda x=None, y=None, **kw: clicks.append((int(x), int(y))) or {"success": True}),
    )

    planner_a = _FakePlannerProvider(
        [
            AutonomousPlanStep(
                status="continue",
                primitive="vision_gui",
                args=PrimitiveArgs(op="click", x=500, y=250),
                human_description="Click canvas button at center-top",
            ),
            AutonomousPlanStep(
                status="done",
                spoken_summary="Clicked the canvas button.",
            ),
        ]
    )

    loop_a = AutonomousLaptopLoop(
        planner_provider=planner_a,
        uia_inspector=lambda _max: {
            "window_title": "CanvasGame",
            "process_name": "game.exe",
            "needs_vision": True,
            "nodes": [],
        },
        screenshot_capturer=fake_screenshot,
    )

    res_a = await loop_a.run("Click the canvas button")
    assert res_a.status == "done"
    assert res_a.vision_calls == 2
    assert all(kw.get("output_path") is None for kw in captured_kwargs)
    assert len(planner_a.vision_calls) == 2
    assert planner_a.vision_calls[0] == [f"data:image/jpeg;base64,{fake_b64}"]
    assert clicks == [(1000, 250)]
    assert fake_b64 not in res_a.model_dump_json()

    # Case B: UIA available (needs_vision=False), state_hash unchanged after step 1 -> step 2 escalates
    captured_kwargs.clear()
    planner_b = _FakePlannerProvider(
        [
            AutonomousPlanStep(
                status="continue",
                primitive="uia_action",
                args=PrimitiveArgs(op="hotkey", value="ctrl+r"),
                human_description="Send refresh hotkey",
            ),
            AutonomousPlanStep(
                status="done",
                spoken_summary="Verified screen after stall.",
            ),
        ]
    )
    monkeypatch.setattr(GuiOps, "hotkey", staticmethod(lambda *keys: {"success": True, "hotkey": "+".join(keys)}))

    loop_b = AutonomousLaptopLoop(
        planner_provider=planner_b,
        uia_inspector=lambda _max: {
            "window_title": "Editor",
            "process_name": "editor.exe",
            "needs_vision": False,
            "nodes": [{"id": "u0", "role": "Button", "name": "Save", "value": "", "enabled": True}],
        },
        screenshot_capturer=fake_screenshot,
    )

    res_b = await loop_b.run("Refresh editor")
    assert res_b.status == "done"
    # Step 1 had no vision call (0), Step 2 detected state_hash == last_state_hash and escalated (1)
    assert res_b.vision_calls == 1
    assert len(captured_kwargs) == 1
    assert len(planner_b.vision_calls) == 1


@pytest.mark.asyncio
async def test_negative_space_pruning_prevents_identical_failed_retries() -> None:
    """Failed primitive+args signatures are added to eliminated_actions and never re-executed."""
    session_manager.reset_kill_switch()

    bad_cmd = "Get-Process nonexistent_app_xyz"
    good_cmd = "Get-Process python"

    planner = _FakePlannerProvider(
        [
            AutonomousPlanStep(
                status="continue",
                primitive="os_shell",
                args=PrimitiveArgs(command=bad_cmd, reason="Find app"),
            ),
            # Planner ignores history and tries exact same primitive+args again
            AutonomousPlanStep(
                status="continue",
                primitive="os_shell",
                args=PrimitiveArgs(command=bad_cmd, reason="Find app"),
            ),
            AutonomousPlanStep(
                status="continue",
                primitive="os_shell",
                args=PrimitiveArgs(command=good_cmd, reason="Find python process"),
            ),
            AutonomousPlanStep(status="done", spoken_summary="Found python process."),
        ]
    )

    executed_cmds: list[str] = []
    mock_registry = MagicMock(spec=DesktopExecutionRegistry)

    def fake_execute(req):
        executed_cmds.append(str(req.command))
        if req.command == bad_cmd:
            return ExecutionResult(
                request_id=req.request_id,
                status=ExecutionStatus.FAILURE,
                exit_code=1,
                stderr="Cannot find a process with the name 'nonexistent_app_xyz'.",
            )
        return ExecutionResult(
            request_id=req.request_id,
            status=ExecutionStatus.SUCCESS,
            exit_code=0,
            stdout="python",
        )

    mock_registry.execute.side_effect = fake_execute

    loop = AutonomousLaptopLoop(
        planner_provider=planner,
        execution_registry=mock_registry,
        uia_inspector=lambda _max: {
            "window_title": "Shell",
            "process_name": "pwsh.exe",
            "needs_vision": False,
            "nodes": [{"id": "u0", "role": "Edit", "name": "Prompt", "value": "", "enabled": True}],
        },
        screenshot_capturer=lambda **kw: {"success": False},
    )

    result = await loop.run("Find running python process")
    assert result.status == "done"
    assert executed_cmds == [bad_cmd, good_cmd]
    assert len(result.eliminated_actions) == 1
    assert bad_cmd in result.eliminated_actions[0]
    # Second planner prompt received the eliminated signature
    assert planner.text_prompts[1]["eliminated_actions"] == result.eliminated_actions


@pytest.mark.asyncio
async def test_class_c_approval_pauses_and_resumes_via_voice_bridge(db: Session, monkeypatch) -> None:
    """Class C shell execution pauses on APPROVAL_REQUIRED and resumes on spoken confirmation."""
    session_manager.reset_kill_switch()
    user = get_current_user(db)

    policy = ExecutionPolicy(require_approval_for_class_c=True, block_class_d=True)
    registry = DesktopExecutionRegistry(policy=policy)

    shell_calls: list[str] = []

    def fake_execute_sync(command, cwd=None, timeout_seconds=30.0, env=None):
        shell_calls.append(str(command))
        return 0, "Successfully installed requests", "", 15

    monkeypatch.setattr("app.execution.registry.windows_shell.execute_sync", fake_execute_sync)

    planner = _FakePlannerProvider(
        [
            AutonomousPlanStep(
                status="continue",
                primitive="os_shell",
                args=PrimitiveArgs(command="pip install requests", reason="Install requests package"),
                human_description="Install Python requests library",
            ),
            AutonomousPlanStep(
                status="done",
                spoken_summary="Installed requests after your confirmation.",
            ),
        ]
    )

    sent_live_messages: list[str] = []
    approval_token_seen = asyncio.Event()

    class _FakeLiveSession:
        async def send_client_content(self, *, turns, turn_complete=True):
            for turn in turns:
                for part in turn.parts:
                    if getattr(part, "text", None):
                        sent_live_messages.append(part.text)
                        if "appr_" in part.text:
                            approval_token_seen.set()

    bridge = UnifiedVoiceBridge(lambda: db, user, live_session=_FakeLiveSession())
    bridge._loop_factory = lambda **kw: AutonomousLaptopLoop(
        planner_provider=planner,
        execution_registry=registry,
        uia_inspector=lambda _max: {
            "window_title": "Shell",
            "process_name": "pwsh.exe",
            "needs_vision": False,
            "nodes": [{"id": "u0", "role": "Edit", "name": "Cmd", "value": "", "enabled": True}],
        },
        screenshot_capturer=lambda **kw: {"success": False},
        **kw,
    )

    dispatch_res = await bridge.dispatch_autonomous_task("Install requests with pip")
    assert dispatch_res["status"] == "started"
    task_id = dispatch_res["task_id"]
    bg_task = bridge._autonomous_tasks[task_id]

    await asyncio.wait_for(approval_token_seen.wait(), timeout=2.0)
    assert shell_calls == []  # Must NOT execute before verbal confirmation

    token_match = re.search(r"(appr_[a-f0-9]{32})", "\n".join(sent_live_messages))
    assert token_match is not None
    token = token_match.group(1)

    resolve_res = await bridge.resolve_pending_approval(token, True)
    assert resolve_res == {"status": "resolved", "approval_token": token, "approved": True}

    loop_result = await asyncio.wait_for(bg_task, timeout=2.0)
    assert loop_result.status == "done"
    assert shell_calls == ["pip install requests"]
    assert any("Installed requests" in m for m in sent_live_messages)


@pytest.mark.asyncio
async def test_emergency_stop_signal_aborts_immediately(tmp_path: Path) -> None:
    """Presence of iris_emergency_stop.signal immediately aborts before executing any primitive."""
    session_manager.reset_kill_switch()

    signal_file = tmp_path / "iris_emergency_stop.signal"
    signal_file.write_text("STOP", encoding="utf-8")

    mock_registry = MagicMock(spec=DesktopExecutionRegistry)
    notifications: list[str] = []

    async def notify(msg: str) -> None:
        notifications.append(msg)

    planner = _FakePlannerProvider(
        [
            AutonomousPlanStep(
                status="continue",
                primitive="os_shell",
                args=PrimitiveArgs(command="echo should_never_run", reason="Test"),
            )
        ]
    )

    loop = AutonomousLaptopLoop(
        planner_provider=planner,
        execution_registry=mock_registry,
        kill_signal_path=signal_file,
        voice_notify=notify,
        uia_inspector=lambda _max: {"window_title": "X", "process_name": "x.exe", "needs_vision": False, "nodes": [{"id": "u0", "role": "Button", "name": "OK", "value": "", "enabled": True}]},
    )

    res = await loop.run("Run any task")
    assert res.status == "cancelled"
    assert res.aborted_by_kill_switch is True
    assert res.steps_executed == 0
    assert mock_registry.execute.call_count == 0
    assert any("emergency stop" in m.lower() for m in notifications)

    # Also verify mid-loop abort: signal created during step 1 stops step 2
    signal_file.unlink()
    mid_signal_planner = _FakePlannerProvider(
        [
            AutonomousPlanStep(
                status="continue",
                primitive="os_shell",
                args=PrimitiveArgs(command="echo step1", reason="Step 1"),
            ),
            AutonomousPlanStep(
                status="continue",
                primitive="os_shell",
                args=PrimitiveArgs(command="echo step2", reason="Step 2"),
            ),
        ]
    )

    def create_signal_on_step1(req):
        signal_file.write_text("MID_STOP", encoding="utf-8")
        return ExecutionResult(request_id=req.request_id, status=ExecutionStatus.SUCCESS, exit_code=0, stdout="step1")

    mock_registry.execute.side_effect = create_signal_on_step1
    loop2 = AutonomousLaptopLoop(
        planner_provider=mid_signal_planner,
        execution_registry=mock_registry,
        kill_signal_path=signal_file,
        voice_notify=notify,
        uia_inspector=lambda _max: {"window_title": "X", "process_name": "x.exe", "needs_vision": False, "nodes": [{"id": "u0", "role": "Button", "name": "OK", "value": "", "enabled": True}]},
        screenshot_capturer=lambda **kw: {"success": False},
    )
    res2 = await loop2.run("Two-step task")
    assert res2.status == "cancelled"
    assert res2.aborted_by_kill_switch is True
    assert res2.steps_executed == 1


def test_compact_uia_tree_fallback_and_voice_bridge_tool_surface(db: Session, monkeypatch) -> None:
    """Verify compact UIA tree fallback and zero-hardcoding Live tool surface."""
    user = get_current_user(db)
    bridge = UnifiedVoiceBridge(lambda: db, user)

    tool_names = {fn.__name__ for fn in bridge.get_callable_tools()}
    assert "dispatch_autonomous_task" in tool_names
    assert "resolve_pending_approval" in tool_names
    # Lean Brain v2 & on-demand vision capabilities exposed on Live tool surface
    assert "capture_and_explain_screen" in tool_names
    assert "query_brain" in tool_names
    # Hardcoded Windows laptop tools removed from Live tool declarations
    for forbidden in ("lock_workstation", "lock_laptop", "launch_laptop_app", "get_laptop_status", "open_application", "execute_terminal_command"):
        assert forbidden not in tool_names

    # Compact UIA fallback on empty/chrome-only windows
    monkeypatch.setattr("app.computer.native_ops.os.name", "nt")
    monkeypatch.setattr("app.computer.native_ops.is_desktop_locked", lambda: False)
    monkeypatch.setattr(
        NativeOps,
        "get_active_window",
        staticmethod(lambda: {"success": True, "hwnd": 101, "title": "GameWindow", "process_name": "game.exe"}),
    )
    monkeypatch.setattr(
        "app.computer.screen_perception.ScreenPerception.inspect_ui_tree",
        staticmethod(lambda **_kw: {"success": True, "elements": [{"name": "Close", "control_type": "ControlType.Button", "is_enabled": True}]}),
    )
    fallback_tree = get_compact_uia_tree(max_nodes=80)
    assert fallback_tree["needs_vision"] is True
    assert fallback_tree["nodes"] == []

    # Compact UIA returns token-efficient nodes when interactive controls exist
    monkeypatch.setattr(
        "app.computer.screen_perception.ScreenPerception.inspect_ui_tree",
        staticmethod(
            lambda **_kw: {
                "success": True,
                "elements": [
                    {
                        "name": "Save",
                        "automation_id": "btnSave",
                        "control_type": "ControlType.Button",
                        "is_enabled": True,
                        "value": "",
                        "rect": {"center_x": 100, "center_y": 200},
                    }
                ],
            }
        ),
    )
    ok_tree = get_compact_uia_tree(max_nodes=80)
    assert ok_tree["needs_vision"] is False
    assert ok_tree["window_title"] == "GameWindow"
    assert ok_tree["nodes"] == [
        {"id": "u0", "role": "Button", "name": "Save", "value": "", "enabled": True}
    ]
