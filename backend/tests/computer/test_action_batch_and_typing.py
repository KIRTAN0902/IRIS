"""Tests for self-contained paced VkKeyScanW type_text, wait_for_window, and execute_action_batch."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.computer.autonomous_loop import AutonomousLaptopLoop
from app.computer.gui_ops import GuiOps, KEYEVENTF_KEYUP, KEYEVENTF_UNICODE
from app.computer.native_ops import wait_for_window


def _make_fake_user32():
    """Return a mock Win32 user32 that simulates VkKeyScanW, MapVirtualKeyW, and records SendInput events."""
    recorded: list[dict] = []

    vk_table = {
        " ": 0x20,
        ",": 0xBC,
        "!": (1 << 8) | 0x31,  # Shift + '1'
    }
    for code in range(ord("a"), ord("z") + 1):
        vk_table[chr(code)] = ord(chr(code).upper())
    for code in range(ord("A"), ord("Z") + 1):
        vk_table[chr(code)] = (1 << 8) | code
    for code in range(ord("0"), ord("9") + 1):
        vk_table[chr(code)] = code

    def fake_vk_key_scan(ch: str) -> int:
        return vk_table.get(ch, -1)

    def fake_map_vk(vk: int, mode: int) -> int:
        return (vk & 0xFF) + 10

    def fake_send_input(count: int, arr, _cb_size: int) -> int:
        items = []
        for i in range(count):
            ki = arr[i].ki
            items.append({"wVk": ki.wVk, "wScan": ki.wScan, "dwFlags": ki.dwFlags})
        recorded.append({"count": count, "items": items})
        return count

    fake = MagicMock()
    fake.GetForegroundWindow.return_value = 12345
    fake.GetAsyncKeyState.return_value = 0
    fake.VkKeyScanW.side_effect = fake_vk_key_scan
    fake.MapVirtualKeyW.side_effect = fake_map_vk
    fake.SendInput.side_effect = fake_send_input
    return fake, recorded


def test_type_text_short_ascii_uses_paced_vk_sendinput_without_touching_clipboard():
    fake_clip = MagicMock()
    fake_user32, recorded = _make_fake_user32()
    sleeps: list[float] = []

    with (
        patch("app.computer.gui_ops.is_desktop_locked", return_value=False),
        patch("app.computer.gui_ops.user32", fake_user32),
        patch("app.computer.gui_ops.pyperclip", fake_clip),
        patch("app.computer.gui_ops.time.sleep", side_effect=sleeps.append),
        patch.object(GuiOps, "press_key") as mock_press,
    ):
        res = GuiOps.type_text("hello kirtan good morning", press_enter=True)

    assert res["success"] is True
    assert res["method"] == "vk_paced_keystrokes"
    assert res["vk_chars"] == len("hello kirtan good morning")
    assert res["unicode_chars"] == 0
    assert res["press_enter"] is True
    mock_press.assert_called_once_with("enter")
    fake_clip.copy.assert_not_called()
    fake_clip.paste.assert_not_called()

    # Every SendInput call must be a single hardware/VK event (count == 1, wVk != 0, no KEYEVENTF_UNICODE)
    assert len(recorded) == len("hello kirtan good morning") * 2
    for call in recorded:
        assert call["count"] == 1
        item = call["items"][0]
        assert item["wVk"] != 0
        assert (item["dwFlags"] & KEYEVENTF_UNICODE) == 0

    # Verify initial settle (0.08s) + 3 space boundaries (0.018s each) + normal keystrokes (0.008s)
    assert sleeps[0] == 0.08
    assert sleeps.count(0.018) == 3
    assert sleeps.count(0.008) == len("hello kirtan good morning") - 3


def test_type_text_uppercase_and_shifted_punctuation_wraps_vk_shift():
    fake_user32, recorded = _make_fake_user32()

    with (
        patch("app.computer.gui_ops.is_desktop_locked", return_value=False),
        patch("app.computer.gui_ops.user32", fake_user32),
        patch("app.computer.gui_ops.time.sleep", return_value=None),
    ):
        res = GuiOps.type_text("Hello, Kirtan!")

    assert res["success"] is True
    assert res["method"] == "vk_paced_keystrokes"
    assert res["vk_chars"] == len("Hello, Kirtan!")

    # First 4 events must be Shift down -> 'H' down -> 'H' up -> Shift up
    first_four = [c["items"][0] for c in recorded[:4]]
    assert first_four[0]["wVk"] == 0x10 and first_four[0]["dwFlags"] == 0
    assert first_four[1]["wVk"] == ord("H") and first_four[1]["dwFlags"] == 0
    assert first_four[2]["wVk"] == ord("H") and first_four[2]["dwFlags"] == KEYEVENTF_KEYUP
    assert first_four[3]["wVk"] == 0x10 and first_four[3]["dwFlags"] == KEYEVENTF_KEYUP

    # Last 4 events must be Shift down -> '1' (!) down -> '1' up -> Shift up
    last_four = [c["items"][0] for c in recorded[-4:]]
    assert last_four[0]["wVk"] == 0x10 and last_four[0]["dwFlags"] == 0
    assert last_four[1]["wVk"] == 0x31 and last_four[1]["dwFlags"] == 0
    assert last_four[2]["wVk"] == 0x31 and last_four[2]["dwFlags"] == KEYEVENTF_KEYUP
    assert last_four[3]["wVk"] == 0x10 and last_four[3]["dwFlags"] == KEYEVENTF_KEYUP


def test_type_text_non_ascii_falls_back_to_single_char_paced_unicode():
    fake_user32, recorded = _make_fake_user32()
    sleeps: list[float] = []

    with (
        patch("app.computer.gui_ops.is_desktop_locked", return_value=False),
        patch("app.computer.gui_ops.user32", fake_user32),
        patch("app.computer.gui_ops.time.sleep", side_effect=sleeps.append),
    ):
        res = GuiOps.type_text("ok ✓—🚀")

    assert res["success"] is True
    assert res["vk_chars"] == 3  # 'o', 'k', ' '
    assert res["unicode_chars"] == 3  # '✓', '—', '🚀'
    assert sleeps.count(0.015) == 3

    # Verify non-ASCII chars were sent individually via KEYEVENTF_UNICODE (never bulked together)
    unicode_calls = [c for c in recorded if c["items"][0]["dwFlags"] & KEYEVENTF_UNICODE]
    assert len(unicode_calls) == 3
    assert unicode_calls[0]["count"] == 2  # '✓' (BMP: 1 down + 1 up)
    assert unicode_calls[1]["count"] == 2  # '—' (BMP: 1 down + 1 up)
    assert unicode_calls[2]["count"] == 4  # '🚀' (surrogate pair: 2 UTF-16 units * 2)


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
        return {"success": True, "method": "vk_paced_keystrokes", "length": len(text)}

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
