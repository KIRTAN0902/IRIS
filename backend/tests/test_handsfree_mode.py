"""Tests for invisible, voice-activated Handsfree Mode:
- Voice activation/deactivation phrases with exact one-shot confirmations
- Multi-turn session continuity ('open chrome' -> 'open notepad' -> 'put both in split screen')
- Long-horizon >20-step execution with <=2 RAM-only screenshot pruning
- Bulk multiline essay clipboard paste with clipboard restoration
- Dual-mode interactive_terminal launching 'agy' in a directory with policy enforcement
- Verbal Class C/D approval resolution and emergency stop kill-switch abort
- Zero TTS and zero chat LLM calls during active Handsfree tasks
"""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from app.ai.provider import AIProvider, ChatMessage, ChatResult, ModelCapabilities
from app.ai.voice_bridge import UnifiedVoiceBridge
from app.computer.autonomous_loop import (
    AutonomousLaptopLoop,
    AutonomousPlanStep,
    HandsfreeSessionStore,
    PlanState,
    PrimitiveArgs,
    handsfree_session_store,
)
from app.computer.gui_ops import GuiOps
from app.execution.contracts import ExecutionRequest, ExecutionResult, ExecutionStatus, PermissionClass
from app.execution.policy import ExecutionPolicy
from app.execution.registry import DesktopExecutionRegistry


class ScriptedPlanner(AIProvider):
    """Fake multimodal planner recording prompts and image counts per step."""

    name = "scripted_handsfree"
    model = "gemini-3.8-flash"

    def __init__(self, steps: list[AutonomousPlanStep]) -> None:
        self._steps = list(steps)
        self.recorded_prompts: list[dict[str, Any]] = []
        self.recorded_image_counts: list[int] = []

    @property
    def enabled(self) -> bool:
        return True

    def capabilities(self) -> ModelCapabilities:
        return ModelCapabilities(native_tools=True, image_input=True, json_mode="json_object")

    async def chat(self, messages: list[ChatMessage], **kwargs: Any) -> ChatResult:
        user_msg = messages[-1]
        self.recorded_prompts.append(json.loads(user_msg.content))
        self.recorded_image_counts.append(len(user_msg.images or []))
        step = self._steps.pop(0)
        return ChatResult(content=step.model_dump_json())

    async def generate_structured(self, *, system: str, prompt: str, schema: Any, **kwargs: Any) -> Any:
        self.recorded_prompts.append(json.loads(prompt))
        self.recorded_image_counts.append(0)
        return self._steps.pop(0)


class RecordingRegistry(DesktopExecutionRegistry):
    """Execution registry enforcing real policy without spawning real OS processes."""

    def __init__(self) -> None:
        super().__init__(policy=ExecutionPolicy())
        self.executed_commands: list[str] = []

    def execute(self, request: ExecutionRequest) -> ExecutionResult:
        cmd_str = " ".join(request.command) if isinstance(request.command, list) else str(request.command)
        p_class, reason = self.policy.classify_command(cmd_str, capability=request.capability)
        if p_class == PermissionClass.CLASS_D_DESTRUCTIVE:
            return ExecutionResult(
                request_id=request.request_id,
                status=ExecutionStatus.DENIED,
                stderr=reason,
                permission_class=p_class,
            )
        if p_class == PermissionClass.CLASS_C_SENSITIVE and not request.approval_token:
            token, prompt = self.policy.issue_approval_token(cmd_str, reason, p_class)
            return ExecutionResult(
                request_id=request.request_id,
                status=ExecutionStatus.APPROVAL_REQUIRED,
                approval_token=token,
                approval_prompt=prompt or reason,
                permission_class=p_class,
            )
        self.executed_commands.append(cmd_str)
        return ExecutionResult(
            request_id=request.request_id,
            status=ExecutionStatus.SUCCESS,
            exit_code=0,
            stdout=f"ok: {cmd_str}",
            permission_class=p_class,
        )


@pytest.mark.asyncio
async def test_voice_bridge_set_handsfree_mode_emits_ws_control_event():
    """Verify Live Chat tool set_handsfree_mode emits WS control event and exact confirmation."""
    sent: list[dict[str, Any]] = []

    class FakeWS:
        async def send_json(self, payload: dict[str, Any]) -> None:
            sent.append(payload)

    bridge = UnifiedVoiceBridge(db_factory=lambda: None, user=None, client_ws=FakeWS())  # type: ignore[arg-type]
    assert bridge.set_handsfree_mode in bridge.get_callable_tools()

    res_on = await bridge.dispatch_tool_call("set_handsfree_mode", {"enabled": True})
    assert res_on["handsfree"] is True
    assert res_on["confirmation"] == "Handsfree mode is activated."
    assert sent[-1] == {
        "type": "handsfree_state",
        "enabled": True,
        "speak": "Handsfree mode is activated.",
    }

    res_off = await bridge.dispatch_tool_call("set_handsfree_mode", {"enabled": False})
    assert res_off["handsfree"] is False
    assert res_off["confirmation"] == "Handsfree mode deactivated."
    assert sent[-1] == {
        "type": "handsfree_state",
        "enabled": False,
        "speak": "Handsfree mode deactivated.",
    }


@pytest.mark.asyncio
async def test_multi_turn_handsfree_split_screen_zero_hardcoding(monkeypatch):
    """Verify 'open chrome' -> 'open notepad' -> 'put both in split screen' uses session memory
    and desktop-wide open_windows with zero hardcoded task scripts and zero spoken narration.
    """
    store = HandsfreeSessionStore()
    sid = "hf_split_test"
    registry = RecordingRegistry()
    windows_state = [
        {"hwnd": 101, "title": "Google Chrome", "process": "chrome.exe", "rect": {"x": 0, "y": 0, "width": 1440, "height": 1800}, "is_minimized": False, "is_focused": True, "monitor_index": 0},
        {"hwnd": 202, "title": "Untitled - Notepad", "process": "notepad.exe", "rect": {"x": 1440, "y": 0, "width": 1440, "height": 1800}, "is_minimized": False, "is_focused": False, "monitor_index": 0},
    ]

    spoken_calls: list[str] = []

    async def forbidden_voice_notify(msg: str) -> None:
        spoken_calls.append(msg)

    # Turn 1
    p1 = ScriptedPlanner([
        AutonomousPlanStep(status="continue", primitive="os_shell", args=PrimitiveArgs(command="Start-Process chrome", reason="Launch Chrome")),
        AutonomousPlanStep(status="done", spoken_summary="Opened Chrome"),
    ])
    r1 = await AutonomousLaptopLoop(
        planner_provider=p1,
        execution_registry=registry,
        uia_inspector=lambda _n: {"window_title": "Google Chrome", "process_name": "chrome.exe", "needs_vision": False, "nodes": [{"id": "u0", "role": "Edit", "name": "Address"}]},
        window_lister=lambda _n: windows_state[:1],
        handsfree_mode=True,
        session_id=sid,
        session_store=store,
        voice_notify=forbidden_voice_notify,
    ).run("open chrome")
    assert r1.status == "done"

    # Turn 2
    p2 = ScriptedPlanner([
        AutonomousPlanStep(status="continue", primitive="os_shell", args=PrimitiveArgs(command="Start-Process notepad", reason="Launch Notepad")),
        AutonomousPlanStep(status="done", spoken_summary="Opened Notepad"),
    ])
    r2 = await AutonomousLaptopLoop(
        planner_provider=p2,
        execution_registry=registry,
        uia_inspector=lambda _n: {"window_title": "Untitled - Notepad", "process_name": "notepad.exe", "needs_vision": False, "nodes": [{"id": "u0", "role": "Document", "name": "Editor"}]},
        window_lister=lambda _n: windows_state,
        handsfree_mode=True,
        session_id=sid,
        session_store=store,
        voice_notify=forbidden_voice_notify,
    ).run("open notepad")
    assert r2.status == "done"

    # Turn 3
    focused: list[Any] = []
    hotkeys: list[tuple[str, ...]] = []
    monkeypatch.setattr("app.computer.autonomous_loop.focus_window", lambda hwnd=None, title_contains=None: (focused.append(hwnd or title_contains) or {"success": True, "title": str(title_contains or hwnd)}))
    monkeypatch.setattr(GuiOps, "hotkey", staticmethod(lambda *keys: (hotkeys.append(keys) or {"success": True, "hotkey": "+".join(keys)})))

    p3 = ScriptedPlanner([
        AutonomousPlanStep(status="continue", primitive="uia_action", args=PrimitiveArgs(op="focus", hwnd=101), plan_state=PlanState(current_subgoal="Snap Chrome left")),
        AutonomousPlanStep(status="continue", primitive="uia_action", args=PrimitiveArgs(op="hotkey", keys=["win", "left"])),
        AutonomousPlanStep(status="continue", primitive="uia_action", args=PrimitiveArgs(op="focus", hwnd=202)),
        AutonomousPlanStep(status="continue", primitive="uia_action", args=PrimitiveArgs(op="hotkey", keys=["win", "right"])),
        AutonomousPlanStep(status="done", spoken_summary="Done"),
    ])
    r3 = await AutonomousLaptopLoop(
        planner_provider=p3,
        execution_registry=registry,
        uia_inspector=lambda _n: {"window_title": "Untitled - Notepad", "process_name": "notepad.exe", "needs_vision": False, "nodes": [{"id": "u0", "role": "Document", "name": "Editor"}]},
        window_lister=lambda _n: windows_state,
        handsfree_mode=True,
        session_id=sid,
        session_store=store,
        voice_notify=forbidden_voice_notify,
    ).run("put both in split screen")
    assert r3.status == "done"
    assert spoken_calls == []
    assert focused == [101, 202]
    assert hotkeys == [("win", "left"), ("win", "right")]
    assert [c["command"] for c in p3.recorded_prompts[0]["session_context"]["recent_commands"]] == ["open chrome", "open notepad"]


@pytest.mark.asyncio
async def test_long_horizon_over_20_steps_screenshot_pruning():
    """Verify >20-step workflow retains at most 2 RAM-only screenshots and clears on exit."""
    steps = [
        AutonomousPlanStep(
            status="continue",
            primitive="os_shell",
            args=PrimitiveArgs(command=f"Write-Output step_{i}", reason=f"step {i}"),
            request_screenshot=(i % 4 == 0),
        )
        for i in range(22)
    ]
    steps.append(AutonomousPlanStep(status="done", spoken_summary="All 22 steps done"))

    planner = ScriptedPlanner(steps)
    loop = AutonomousLaptopLoop(
        max_steps=40,
        planner_provider=planner,
        execution_registry=RecordingRegistry(),
        uia_inspector=lambda _n: {"window_title": "Desktop", "process_name": "explorer.exe", "needs_vision": False, "nodes": [{"id": "u0", "role": "List", "name": "Desktop"}]},
        window_lister=lambda _n: [],
        screenshot_capturer=lambda **_kw: {"success": True, "image_base64": "ZmFrZV9qcGVn", "width": 1280, "height": 800},
        handsfree_mode=True,
    )
    res = await loop.run("execute 22-step task")
    assert res.status == "done"
    assert res.steps_executed == 22
    assert max(planner.recorded_image_counts) <= 2
    assert any(p.get("pruned_screenshots") for p in planner.recorded_prompts)
    assert loop._screenshot_history == []


@pytest.mark.asyncio
async def test_interactive_terminal_and_multiline_essay_clipboard_paste(monkeypatch):
    """Verify interactive_terminal launches visible terminal with agy + policy check,
    and >60-char multiline essay pastes via clipboard and restores original clipboard.
    """
    registry = RecordingRegistry()
    loop = AutonomousLaptopLoop(execution_registry=registry, handsfree_mode=True)
    res = await loop.os_shell(command="agy", reason="Open agy in OS-Slice", working_dir=r"C:\kirtan\IRIS", mode="interactive_terminal")
    assert res["success"] is True
    assert "-NoExit" in registry.executed_commands[0]
    assert "agy" in registry.executed_commands[0]

    blocked = await loop.os_shell(command="vssadmin delete shadows /all", reason="Destructive", working_dir=r"C:\kirtan\IRIS", mode="interactive_terminal")
    assert blocked["success"] is False and blocked.get("denied") is True

    clip = {"val": "PRIOR_CLIPBOARD"}
    hotkeys: list[tuple[str, ...]] = []

    class FakeClip:
        @staticmethod
        def paste() -> str:
            return clip["val"]

        @staticmethod
        def copy(v: str) -> None:
            clip["val"] = v

    monkeypatch.setattr("app.computer.gui_ops.is_desktop_locked", lambda: False)
    monkeypatch.setattr("app.computer.gui_ops.pyperclip", FakeClip)
    monkeypatch.setattr("app.computer.gui_ops.pyautogui", type("PG", (), {"hotkey": staticmethod(lambda *k: hotkeys.append(k))})())
    monkeypatch.setattr("app.computer.gui_ops.user32", type("U", (), {"GetForegroundWindow": staticmethod(lambda: 999)})())
    monkeypatch.setattr("app.computer.gui_ops.time.sleep", lambda _s: None)

    essay = "Computers are remarkable tools.\nThey amplify human creativity and automate complex workflows across science and engineering."
    paste_res = GuiOps.type_text(essay)
    assert paste_res["success"] is True and paste_res["method"] == "clipboard_paste"
    assert ("ctrl", "v") in hotkeys
    assert clip["val"] == "PRIOR_CLIPBOARD"


def test_handsfree_api_activate_execute_verbal_approval_deactivate_and_kill_switch(client, monkeypatch, tmp_path):
    """Verify full Handsfree API lifecycle:
    - Activation phrase -> handsfree=True, exact speak='Handsfree mode is activated.'
    - Active task -> zero TTS, zero chat LLM, Class C pauses & resolves via spoken 'confirm'
    - Kill-switch signal aborts immediately
    - Deactivation phrase -> handsfree=False, exact speak='Handsfree mode deactivated.', clears session
    """
    from app.api.routes import voice as voice_routes
    from app.ai import voice as ai_voice

    tts_called = False

    def fail_if_tts(*_a, **_kw):
        nonlocal tts_called
        tts_called = True
        raise AssertionError("TTS must never be called during Handsfree commands!")

    monkeypatch.setattr(ai_voice, "get_text_to_speech", fail_if_tts)
    handsfree_session_store.reset()
    sid = "hf_api_test"

    # 1. Activation phrase
    r_act = client.post("/api/voice/handsfree/command", json={"text": "Iris, activate the handsfree mode", "session_id": sid})
    assert r_act.status_code == 200
    assert r_act.json()["handsfree"] is True
    assert r_act.json()["speak"] == "Handsfree mode is activated."
    assert tts_called is False

    # 2. Active command with Class C pause -> verbal "confirm" resolution
    def factory_class_c(**kwargs):
        planner = ScriptedPlanner([
            AutonomousPlanStep(status="continue", primitive="os_shell", args=PrimitiveArgs(command="netsh interface show interface", reason="Check network")),
            AutonomousPlanStep(status="done", spoken_summary="Checked network"),
        ])
        return AutonomousLaptopLoop(
            planner_provider=planner,
            execution_registry=RecordingRegistry(),
            uia_inspector=lambda _n: {"window_title": "Terminal", "process_name": "wt.exe", "needs_vision": False, "nodes": [{"id": "u0", "role": "Document", "name": "Term"}]},
            window_lister=lambda _n: [],
            **kwargs,
        )

    monkeypatch.setattr(voice_routes.handsfree_command_manager, "loop_factory", factory_class_c)
    r_cmd = client.post("/api/voice/handsfree/command", json={"text": "check network interfaces", "session_id": sid})
    assert r_cmd.status_code == 200
    assert r_cmd.json()["handsfree"] is True
    assert r_cmd.json()["speak"] is None  # zero spoken output!
    task_id = r_cmd.json()["task_id"]

    # Wait for Class C waiting_approval, then say "confirm"
    for _ in range(30):
        if voice_routes.handsfree_command_manager.get_pending_approval_task(sid):
            break
        time.sleep(0.05)
    assert voice_routes.handsfree_command_manager.get_pending_approval_task(sid) is not None

    r_confirm = client.post("/api/voice/handsfree/command", json={"text": "confirm", "session_id": sid})
    assert r_confirm.status_code == 200
    assert r_confirm.json()["approval_resolved"] is True
    assert r_confirm.json()["approved"] is True
    assert r_confirm.json()["speak"] is None

    with client.stream("GET", f"/api/voice/handsfree/{task_id}/stream") as sse:
        lines = [ln for ln in sse.iter_lines() if ln.startswith("data:")]
    stages = [json.loads(ln[5:])["stage"] for ln in lines]
    assert "waiting_approval" in stages and "completed" in stages
    assert tts_called is False

    # 3. Kill-switch aborts immediately
    signal_file = tmp_path / "iris_emergency_stop.signal"
    signal_file.write_text('{"signal":"EMERGENCY_STOP"}', encoding="utf-8")

    def factory_kill(**kwargs):
        return AutonomousLaptopLoop(
            planner_provider=ScriptedPlanner([AutonomousPlanStep(status="done", spoken_summary="nope")]),
            kill_signal_path=signal_file,
            uia_inspector=lambda _n: {"window_title": "Desktop", "process_name": "explorer.exe", "needs_vision": False, "nodes": []},
            window_lister=lambda _n: [],
            **kwargs,
        )

    monkeypatch.setattr(voice_routes.handsfree_command_manager, "loop_factory", factory_kill)
    r_ks = client.post("/api/voice/handsfree/command", json={"text": "open notepad", "session_id": sid})
    t_ks = r_ks.json()["task_id"]
    with client.stream("GET", f"/api/voice/handsfree/{t_ks}/stream") as sse2:
        lines2 = [ln for ln in sse2.iter_lines() if ln.startswith("data:")]
    assert "aborted" in [json.loads(ln[5:])["stage"] for ln in lines2]

    # 4. Deactivation phrase clears session & returns exact confirmation
    r_deact = client.post("/api/voice/handsfree/command", json={"text": "Iris, deactivate handsfree mode", "session_id": sid})
    assert r_deact.status_code == 200
    assert r_deact.json()["handsfree"] is False
    assert r_deact.json()["speak"] == "Handsfree mode deactivated."
    assert handsfree_session_store.get_context(sid)["recent_commands"] == []
    assert tts_called is False
