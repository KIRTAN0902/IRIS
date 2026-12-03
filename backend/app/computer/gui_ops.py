"""Real-time Windows GUI automation: Mouse, keyboard, clipboard, and input synthesis."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import time
from typing import Any

try:
    import pyautogui
    pyautogui.FAILSAFE = False
    pyautogui.PAUSE = 0.03
except Exception:  # pragma: no cover - desktop automation unavailable on headless/serverless hosts
    pyautogui = None  # type: ignore[assignment]

try:
    import pyperclip
except Exception:  # pragma: no cover - clipboard unavailable on headless/serverless hosts
    pyperclip = None  # type: ignore[assignment]

from app.computer.native_ops import ensure_dpi_aware, ensure_interactive_desktop, is_desktop_locked
from app.computer.session import KillSwitchTriggeredError, session_manager
from app.core.logging import get_logger

logger = get_logger("iris.computer.gui_ops")

user32 = getattr(ctypes, "windll", None).user32 if hasattr(ctypes, "windll") else None

# Pointer-width ULONG_PTR for exact 64-bit / 32-bit SendInput ABI compatibility
ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

# Input injection constants
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
INPUT_HARDWARE = 2
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_SCANCODE = 0x0008

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class INPUT(ctypes.Structure):
    class _INPUT(ctypes.Union):
        _fields_ = [
            ("mi", MOUSEINPUT),
            ("ki", KEYBDINPUT),
            ("hi", HARDWAREINPUT),
        ]

    _anonymous_ = ("_input",)
    _fields_ = [("type", wintypes.DWORD), ("_input", _INPUT)]

# Win32 Virtual Key Codes
VK_MAP = {
    "enter": 0x0D,
    "return": 0x0D,
    "tab": 0x09,
    "space": 0x20,
    "backspace": 0x08,
    "delete": 0x2E,
    "escape": 0x1B,
    "esc": 0x1B,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "shift": 0x10,
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "win": 0x5B,
    "windows": 0x5B,
    "capslock": 0x14,
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
}


class GuiOps:
    """Provides high-fidelity, interactive Windows desktop GUI control."""

    # --- 1. Mouse Operations ---
    @staticmethod
    def get_screen_size() -> tuple[int, int]:
        """Return primary screen resolution (width, height)."""
        ensure_dpi_aware()
        ensure_interactive_desktop()
        w = user32.GetSystemMetrics(0)
        h = user32.GetSystemMetrics(1)
        return (w, h)

    @staticmethod
    def get_virtual_screen_bounds() -> tuple[int, int, int, int]:
        """Return virtual desktop bounds (left, top, width, height) across all monitors."""
        ensure_dpi_aware()
        ensure_interactive_desktop()
        vx = int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
        vy = int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
        vw = int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)) or int(user32.GetSystemMetrics(0))
        vh = int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)) or int(user32.GetSystemMetrics(1))
        return (vx, vy, max(1, vw), max(1, vh))

    @staticmethod
    def scale_screenshot_point(
        x: int,
        y: int,
        image_width: int,
        image_height: int,
        monitor_left: int = 0,
        monitor_top: int = 0,
        monitor_width: int | None = None,
        monitor_height: int | None = None,
    ) -> tuple[int, int]:
        """Convert coordinates measured inside a resized screenshot back to desktop pixel coordinates."""
        mw = monitor_width or GuiOps.get_screen_size()[0]
        mh = monitor_height or GuiOps.get_screen_size()[1]
        sx = mw / max(1, image_width)
        sy = mh / max(1, image_height)
        return (int(round(monitor_left + x * sx)), int(round(monitor_top + y * sy)))

    @staticmethod
    def get_mouse_position() -> tuple[int, int]:
        """Return current mouse pointer (x, y) coordinates."""
        ensure_dpi_aware()
        ensure_interactive_desktop()
        pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        return (pt.x, pt.y)

    @staticmethod
    def move_mouse(x: int, y: int, duration: float = 0.15) -> dict[str, Any]:
        """Smoothly move mouse pointer to virtual-desktop (x, y) coordinates."""
        if is_desktop_locked():
            return {"success": False, "error": "Workstation is locked; mouse input blocked."}
        vx, vy, vw, vh = GuiOps.get_virtual_screen_bounds()
        cx = max(vx, min(vx + vw - 1, int(x)))
        cy = max(vy, min(vy + vh - 1, int(y)))
        pyautogui.moveTo(cx, cy, duration=max(0.0, min(2.0, duration)))
        return {"success": True, "x": cx, "y": cy}

    @staticmethod
    def click(
        x: int | None = None,
        y: int | None = None,
        button: str = "left",
        clicks: int = 1,
    ) -> dict[str, Any]:
        """Click at (x, y) or at the current mouse position."""
        if x is not None and y is not None:
            GuiOps.move_mouse(x, y, duration=0.1)
        btn = button.lower().strip()
        if btn not in ("left", "right", "middle"):
            btn = "left"
        pyautogui.click(button=btn, clicks=max(1, min(5, clicks)))
        pos = GuiOps.get_mouse_position()
        return {"success": True, "clicked_at": {"x": pos[0], "y": pos[1]}, "button": btn, "clicks": clicks}

    @staticmethod
    def double_click(x: int | None = None, y: int | None = None) -> dict[str, Any]:
        """Double click at (x, y) or current position."""
        return GuiOps.click(x=x, y=y, button="left", clicks=2)

    @staticmethod
    def right_click(x: int | None = None, y: int | None = None) -> dict[str, Any]:
        """Right click at (x, y) or current position."""
        return GuiOps.click(x=x, y=y, button="right", clicks=1)

    @staticmethod
    def scale_normalized_point(nx: int | float, ny: int | float) -> tuple[int, int]:
        """Map normalized 0..999 (or 0..1000) coordinates onto DPI-aware primary monitor pixels."""
        sw, sh = GuiOps.get_screen_size()
        cx = max(0.0, min(1000.0, float(nx)))
        cy = max(0.0, min(1000.0, float(ny)))
        px = min(max(0, sw - 1), int(round(cx * sw / 1000.0)))
        py = min(max(0, sh - 1), int(round(cy * sh / 1000.0)))
        return (px, py)

    @staticmethod
    def wait(seconds: float = 0.5) -> dict[str, Any]:
        """Pause briefly between UI transitions while respecting the emergency kill-switch."""
        dur = max(0.05, min(10.0, float(seconds)))
        end = time.monotonic() + dur
        while time.monotonic() < end:
            if session_manager.is_kill_switch_engaged:
                raise KillSwitchTriggeredError("Wait aborted: Emergency kill-switch engaged.")
            time.sleep(min(0.1, max(0.01, end - time.monotonic())))
        return {"success": True, "waited_seconds": round(dur, 2)}

    @staticmethod
    def drag(from_x: int, from_y: int, to_x: int, to_y: int, duration: float = 0.4) -> dict[str, Any]:
        """Drag mouse from (from_x, from_y) to (to_x, to_y)."""
        if is_desktop_locked():
            return {"success": False, "error": "Workstation is locked; mouse input blocked."}
        pyautogui.moveTo(from_x, from_y)
        time.sleep(0.05)
        pyautogui.dragTo(to_x, to_y, duration=duration, button="left")
        return {"success": True, "from": {"x": from_x, "y": from_y}, "to": {"x": to_x, "y": to_y}}

    drag_and_drop = drag

    @staticmethod
    def scroll(clicks: int = 3, direction: str = "down") -> dict[str, Any]:
        """Scroll vertical wheel (positive up, negative down)."""
        amount = -abs(clicks) if direction.lower() == "down" else abs(clicks)
        pyautogui.scroll(amount * 120)
        return {"success": True, "amount": amount}

    # --- 2. Keyboard Operations ---
    @staticmethod
    def type_unicode_char(char: str) -> None:
        """Type a Unicode character (including surrogate pairs) using 64-bit safe Win32 SendInput."""
        if not char:
            return
        raw = char.encode("utf-16-le")
        code_units = [int.from_bytes(raw[i : i + 2], "little") for i in range(0, len(raw), 2)]
        inputs_list = []
        for unit in code_units:
            inp_down = INPUT()
            inp_down.type = INPUT_KEYBOARD
            inp_down.ki = KEYBDINPUT(wVk=0, wScan=unit, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=0)
            inp_up = INPUT()
            inp_up.type = INPUT_KEYBOARD
            inp_up.ki = KEYBDINPUT(wVk=0, wScan=unit, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, time=0, dwExtraInfo=0)
            inputs_list.extend([inp_down, inp_up])

        arr = (INPUT * len(inputs_list))(*inputs_list)
        sent = user32.SendInput(len(inputs_list), arr, ctypes.sizeof(INPUT))
        if sent == 0:
            raise OSError(f"SendInput returned 0 (lastError={ctypes.GetLastError()})")

    @staticmethod
    def type_unicode_string(text: str) -> int:
        """Send an entire Unicode string in a single batched Win32 SendInput call (~2-20ms, zero clipboard)."""
        if not text:
            return 0
        raw = text.encode("utf-16-le")
        code_units = [int.from_bytes(raw[i : i + 2], "little") for i in range(0, len(raw), 2)]
        inputs_list: list[INPUT] = []
        for unit in code_units:
            inp_down = INPUT()
            inp_down.type = INPUT_KEYBOARD
            inp_down.ki = KEYBDINPUT(wVk=0, wScan=unit, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=0)
            inp_up = INPUT()
            inp_up.type = INPUT_KEYBOARD
            inp_up.ki = KEYBDINPUT(wVk=0, wScan=unit, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, time=0, dwExtraInfo=0)
            inputs_list.extend([inp_down, inp_up])

        arr = (INPUT * len(inputs_list))(*inputs_list)
        sent = user32.SendInput(len(inputs_list), arr, ctypes.sizeof(INPUT))
        if sent == 0:
            raise OSError(f"SendInput returned 0 (lastError={ctypes.GetLastError()})")
        return int(sent)

    @staticmethod
    def type_text(
        text: str,
        press_enter: bool = False,
        interval: float = 0.0,
        use_clipboard_fallback: bool = False,
    ) -> dict[str, Any]:
        """Type text into the currently active / focused application without needing any external clipboard tool.

        - Short single-line text (<= 60 chars, no newline): batched Win32 SendInput KEYEVENTF_UNICODE
          (~20ms, never touches the clipboard).
        - Long or multiline text (> 60 chars or contains newline): internally snapshots clipboard,
          pastes via Ctrl+V, waits ~120ms, and restores prior clipboard in try/finally.
        - If press_enter=True, presses Enter afterward.
        """
        if is_desktop_locked():
            return {"success": False, "error": "Workstation is locked; keyboard input blocked."}
        if session_manager.is_kill_switch_engaged:
            raise KillSwitchTriggeredError("Typing aborted: Emergency kill-switch engaged.")
        if not text:
            if press_enter:
                GuiOps.press_key("enter")
            return {"success": True, "typed_chars": 0, "length": 0, "press_enter": bool(press_enter)}

        # Normalize CRLF
        normalized = text.replace("\r\n", "\n")

        # When operating in an isolated/sandboxed desktop where GetForegroundWindow() == 0,
        # type via child WM_CHAR if available.
        fg_hwnd = int(user32.GetForegroundWindow() or 0) if user32 is not None else 0
        if fg_hwnd == 0 and user32 is not None:
            try:
                import win32con
                import win32gui

                target_edit_hwnd = 0

                def _find_top(hwnd: int, _lp: Any) -> bool:
                    nonlocal target_edit_hwnd
                    if target_edit_hwnd or not win32gui.IsWindowVisible(hwnd):
                        return True

                    def _find_child(chwnd: int, _clp: Any) -> bool:
                        nonlocal target_edit_hwnd
                        if target_edit_hwnd:
                            return False
                        cls = win32gui.GetClassName(chwnd).lower()
                        if any(k in cls for k in ("richedit", "edit", "scintilla")):
                            target_edit_hwnd = chwnd
                            return False
                        return True

                    try:
                        win32gui.EnumChildWindows(hwnd, _find_child, None)
                    except Exception:
                        pass
                    return not target_edit_hwnd

                win32gui.EnumWindows(_find_top, None)
                if target_edit_hwnd:
                    for ch in normalized:
                        win32gui.SendMessage(target_edit_hwnd, win32con.WM_CHAR, ord("\r" if ch == "\n" else ch), 0)
                        if interval > 0:
                            time.sleep(min(interval, 0.005))
                    if press_enter:
                        win32gui.SendMessage(target_edit_hwnd, win32con.WM_CHAR, ord("\r"), 0)
                    return {
                        "success": True,
                        "method": "wm_char_child_control",
                        "length": len(normalized),
                        "press_enter": bool(press_enter),
                    }
            except Exception:
                pass

        # Long (> 60 chars) or multiline text: self-contained clipboard paste with try/finally restoration
        if len(normalized) > 60 or "\n" in normalized or use_clipboard_fallback:
            prev_clip = None
            has_prev = False
            try:
                if pyperclip is not None:
                    prev_clip = pyperclip.paste()
                    has_prev = True
            except Exception:
                pass

            try:
                if pyperclip is None or pyautogui is None:
                    return {"success": False, "error": "Clipboard paste unavailable on this host."}
                pyperclip.copy(normalized)
                time.sleep(0.04)
                pyautogui.hotkey("ctrl", "v")
                time.sleep(0.12)
                if press_enter:
                    GuiOps.press_key("enter")
                return {
                    "success": True,
                    "method": "clipboard_paste",
                    "length": len(normalized),
                    "press_enter": bool(press_enter),
                }
            finally:
                try:
                    if has_prev and pyperclip is not None:
                        pyperclip.copy(prev_clip if prev_clip is not None else "")
                except Exception:
                    pass

        # Short single-line text (<= 60 chars, no '\n'): fast Win32 SendInput KEYEVENTF_UNICODE (zero clipboard touch)
        if interval <= 0 and "\t" not in normalized and user32 is not None:
            try:
                GuiOps.type_unicode_string(normalized)
                if press_enter:
                    GuiOps.press_key("enter")
                return {
                    "success": True,
                    "method": "unicode_sendinput_batch",
                    "length": len(normalized),
                    "press_enter": bool(press_enter),
                }
            except Exception as exc:
                logger.debug("Batched SendInput fallback to char-by-char: %s", exc)

        for ch in normalized:
            if session_manager.is_kill_switch_engaged:
                raise KillSwitchTriggeredError("Typing aborted: Emergency kill-switch engaged.")
            if ch == "\n" or ch == "\r":
                pyautogui.press("enter")
            elif ch == "\t":
                pyautogui.press("tab")
            else:
                try:
                    GuiOps.type_unicode_char(ch)
                except Exception:
                    pyautogui.write(ch)
            if interval > 0:
                time.sleep(interval)

        if press_enter:
            GuiOps.press_key("enter")

        return {
            "success": True,
            "method": "unicode_keystrokes",
            "length": len(normalized),
            "press_enter": bool(press_enter),
        }

    @staticmethod
    def press_key(key: str) -> dict[str, Any]:
        """Press an individual key (e.g. 'enter', 'tab', 'escape', 'backspace', 'win')."""
        clean_key = key.lower().strip()
        if clean_key in ("win", "windows"):
            pyautogui.press("win")
        elif clean_key in VK_MAP:
            pyautogui.press(clean_key)
        else:
            pyautogui.press(clean_key)
        return {"success": True, "key": clean_key}

    @staticmethod
    def hotkey(*keys: str) -> dict[str, Any]:
        """Execute a keyboard shortcut combination (e.g. 'win', 'left' or 'ctrl', 'l' or 'alt', 'tab')."""
        alias = {"windows": "win", "winleft": "win", "control": "ctrl", "return": "enter", "esc": "escape"}
        clean_keys = [alias.get(k.lower().strip(), k.lower().strip()) for k in keys if k and k.strip()]
        if not clean_keys:
            return {"success": False, "error": "No keys supplied"}
        pyautogui.hotkey(*clean_keys)
        time.sleep(0.1)
        return {"success": True, "hotkey": "+".join(clean_keys)}

    # --- 3. Clipboard Operations ---
    @staticmethod
    def write_clipboard(text: str) -> dict[str, Any]:
        """Write text to the Windows system clipboard."""
        pyperclip.copy(text or "")
        return {"success": True, "length": len(text or "")}

    @staticmethod
    def read_clipboard() -> dict[str, Any]:
        """Read current text from the Windows system clipboard."""
        try:
            val = pyperclip.paste()
            return {"success": True, "text": val, "length": len(val)}
        except Exception as exc:
            return {"success": False, "error": f"Failed to read clipboard: {exc}"}

    @staticmethod
    def copy_selection() -> dict[str, Any]:
        """Send Ctrl+C to copy selected text in focused app and return the clipboard text."""
        # Clear clipboard temporarily to detect whether copy actually produced new text
        pyperclip.copy("")
        time.sleep(0.05)
        pyautogui.hotkey("ctrl", "c")
        time.sleep(0.2)
        copied = pyperclip.paste()
        return {"success": bool(copied), "text": copied, "length": len(copied)}

    @staticmethod
    def paste_clipboard() -> dict[str, Any]:
        """Send Ctrl+V to paste the current clipboard into the focused app."""
        pyautogui.hotkey("ctrl", "v")
        time.sleep(0.1)
        return {"success": True}

    set_clipboard_text = write_clipboard
    get_clipboard_text = read_clipboard
