"""Tests for self-contained type_text, wait_for_window, and execute_action_batch."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.computer.autonomous_loop import AutonomousLaptopLoop
from app.computer.gui_ops import GuiOps
from app.computer.native_ops import wait_for_window


def test_type_text_short_single_line_uses_unicode_sendinput_without_touching_clipboard():
    fake_clip = MagicMock()
    fake_user32 = MagicMock()
    fake_user32.GetForegroundWindow.return_value = 12345

    with (
        patch("app.computer.gui_ops.is_desktop_locked", return_value=False),
        patch("app.computer.gui_ops.user32", fake_user32),
        patch("app.computer.gui_ops.pyperclip", fake_clip),
        patch.object(GuiOps, "type_unicode_string", return_value=24) as mock_send,
        patch.object(GuiOps, "press_key") as mock_press,
    ):
        res = GuiOps.type_text("hello kirtan", press_enter=True)

    assert res["success"] is True
    assert res["method"] == "unicode_sendinput_batch"
    assert res["press_enter"] is True
    mock_send.assert_called_once_with("hello kirtan")
    mock_press.assert_called_once_with("enter")
    fake_clip.copy.assert_not_called()
    fake_clip.paste.assert_not_called()


def test_type_text_long_or_multiline_uses_clipboard_and_restores_previous_content():
    clipboard_state = {"value": "original clipboard text"}

    class FakePyperclip:
        @staticmethod
        def paste():
            return clipboard_state["value"]

        @staticmethod
        def copy(val):
            clipboard_state["value"] = val

    fake_user32 = MagicMock()
    fake_user32.GetForegroundWindow.return_value = 99999
    fake_pyautogui = MagicMock()

    multiline = "Line 1\nLine 2\nLine 3"
    with (
        patch("app.computer.gui_ops.is_desktop_locked", return_value=False),
        patch("app.computer.gui_ops.user32", fake_user32),
        patch("app.computer.gui_ops.pyperclip", FakePyperclip),
        patch("app.computer.gui_ops.pyautogui", fake_pyautogui),
        patch("app.computer.gui_ops.time.sleep", return_value=None),
    ):
        res = GuiOps.type_text(multiline, press_enter=False)

    assert res["success"] is True
    assert res["method"] == "clipboard_paste"
    fake_pyautogui.hotkey.assert_called_once_with("ctrl", "v")
    assert clipboard_state["value"] == "original clipboard text"


def test_wait_for_window_polls_until_window_appears():
    polls = [
        [],
        [{"hwnd": 555, "title": "Untitled - Notepad", "process": "Notepad.exe"}],
    ]
    call_idx = {"n": 0}

    def fake_list_windows(max_windows: int = 40):
        idx = min(call_idx["n"], len(polls) - 1)
        call_idx["n"] += 1
        return polls[idx]

    with (
        patch("app.computer.native_ops.list_open_windows", side_effect=fake_list_windows),
        patch("app.computer.native_ops.time.sleep", return_value=None),
    ):
        res = wait_for_window("Notepad", timeout_ms=1000, poll_interval_ms=20)

    assert res["success"] is True
    assert res["hwnd"] == 555
    assert "Notepad" in res["title"]
    assert call_idx["n"] == 2


def test_execute_action_batch_runs_open_wait_focus_type_in_one_call(tmp_path: Path):
    loop = AutonomousLaptopLoop(kill_signal_path=tmp_path / "no_kill.signal")
    events: list[tuple[str, object]] = []

    async def fake_launch(app_name: str):
        events.append(("launch_app", app_name))
        return {"success": True, "app": app_name, "launch_type": "aumid"}

    def fake_wait(title_or_process: str, timeout_ms: int = 3000):
        events.append(("wait_for_window", title_or_process))
        return {"success": True, "hwnd": 777, "title": "Untitled - Notepad"}

    def fake_focus(hwnd: int | None = None, title_contains: str | None = None):
        events.append(("focus_window", hwnd or title_contains))
        return {"success": True, "hwnd": hwnd or 777, "title": "Untitled - Notepad"}

    def fake_type(text: str, press_enter: bool = False):
        events.append(("type_text", (text, press_enter)))
        return {"success": True, "method": "unicode_sendinput_batch", "length": len(text)}

    with (
        patch.object(loop, "launch_app", side_effect=fake_launch),
        patch("app.computer.autonomous_loop.wait_for_window", side_effect=fake_wait),
        patch("app.computer.autonomous_loop.focus_window", side_effect=fake_focus),
        patch.object(GuiOps, "type_text", side_effect=fake_type),
    ):
        res = asyncio.run(
            loop.execute_action_batch([
                {"action": "launch_app", "app_name": "Notepad"},
                {"action": "wait_for_window", "title_or_process": "Notepad", "timeout_ms": 2000},
                {"action": "focus_window"},
                {"action": "type_text", "text": "hello kirtan", "press_enter": True},
            ])
        )

    assert res["success"] is True
    assert res["completed_steps"] == 4
    assert res["failed_step_index"] is None
    assert events == [
        ("launch_app", "Notepad"),
        ("wait_for_window", "Notepad"),
        ("focus_window", 777),
        ("type_text", ("hello kirtan", True)),
    ]


def test_execute_action_batch_aborts_immediately_on_kill_switch_and_class_c_gate(tmp_path: Path):
    kill_file = tmp_path / "iris_emergency_stop.signal"
    loop = AutonomousLaptopLoop(kill_signal_path=kill_file)

    # 1. Kill-switch engaged before step 1
    kill_file.write_text("STOP", encoding="utf-8")
    res_kill = asyncio.run(
        loop.execute_action_batch([
            {"action": "launch_app", "app_name": "Notepad"},
            {"action": "type_text", "text": "should not run"},
        ])
    )
    assert res_kill["success"] is False
    assert res_kill["aborted_by_kill_switch"] is True
    assert res_kill["completed_steps"] == 0
    assert res_kill["failed_step_index"] == 0

    # 2. Class C / sensitive gate halts batch cleanly without running subsequent steps
    kill_file.unlink()
    res_gate = asyncio.run(
        loop.execute_action_batch([
            {"action": "wait", "seconds": 0.05},
            {"action": "os_shell", "command": "pip install malicious-pkg"},
            {"action": "type_text", "text": "must never run"},
        ])
    )
    assert res_gate["success"] is False
    assert res_gate["approval_required"] is True
    assert res_gate["completed_steps"] == 1
    assert res_gate["failed_step_index"] == 1
