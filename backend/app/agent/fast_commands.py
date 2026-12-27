"""LocalCommandFastPath: Stateless ~0.1s zero-LLM Windows OS reflex engine.

Shared automatically by Text Chat, Turn-Based/Cascade Voice, and Wake-Word Quick-Commands
via `IrisSupervisor._try_fast_path_impl`.
"""

from __future__ import annotations

import ctypes
import re
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Any

from app.core.egress_safety import egress_redact
from app.core.logging import get_logger
from app.utils.datetime import to_local, utcnow

logger = get_logger("iris.agent.fast_commands")

# Windows Virtual-Key Codes
VK_VOLUME_MUTE = 0xAD
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_PLAY_PAUSE = 0xB3

_POLITE_PREFIX_RE = re.compile(
    r"^(?:hey\s+iris[,:\s]*|iris[,:\s]*|can\s+you\s+(?:please\s+)?|could\s+you\s+(?:please\s+)?|"
    r"would\s+you\s+(?:please\s+)?|will\s+you\s+(?:please\s+)?|please\s+)+",
    re.IGNORECASE,
)

# Safety guard: NEVER match potentially destructive, multi-step, or credential-bearing sentences
_UNSAFE_OR_COMPLEX_RE = re.compile(
    r"\b(?:rm\s+-rf|del\s+/|format\s+[a-z]:|shutdown|restart|reboot|regedit|powershell|cmd\.exe|"
    r"drop\s+table|password|passcode|otp|pin\s+code|secret|token|send\s+email|delete\s+all)\b",
    re.IGNORECASE,
)

# UI navigation destinations that belong to `navigate_iris_ui` instead of OS app launching
_UI_NAVIGATION_TARGETS: frozenset[str] = frozenset({
    "home",
    "dashboard",
    "studio",
    "chat",
    "conversations",
    "horizon",
    "today",
    "overview",
    "focus",
    "tasks",
    "priorities",
    "schedule",
    "calendar",
    "routines",
    "habits",
    "projects",
    "goals",
    "finance",
    "finances",
    "budget",
    "expenses",
    "fitness",
    "gym",
    "workouts",
    "workout",
    "diary",
    "journal",
    "notes",
    "fleet",
    "coworkers",
    "vault",
    "knowledge",
    "graph",
    "memory",
    "memories",
    "mesh",
    "devices",
    "brain",
    "brain observatory",
    "observatory",
    "3d brain",
    "knowledge graph",
    "settings",
    "startup",
    "college",
    "internship",
    "insights",
    "modules",
    "agy",
    "agy drawer",
    "agy session",
    "antigravity",
    "antigravity session",
    "terminal",
    "windows terminal",
    "powershell",
    "cmd",
    "command prompt",
    "history drawer",
    "settings overlay",
    "context deck",
})


@dataclass
class FastPathResult:
    handled: bool
    command_type: str
    message: str
    actions: list[dict[str, Any]] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    mutates_state: bool = False
    domains: list[str] = field(default_factory=list)


class WindowsOSAdapter:
    """Thin Win32 / WMI OS reflex adapter (easily mocked in tests with zero live OS side effects)."""

    def is_local_windows(self) -> bool:
        if sys.platform != "win32":
            return False
        try:
            from app.services import mesh_relay_service as mrs

            return bool(mrs.is_local_windows_host())
        except Exception:
            return True

    def send_vk(self, vk_code: int, repeat: int = 1) -> bool:
        """Press & release a Windows media/volume virtual key using SendInput."""
        if sys.platform != "win32":
            return False
        steps = max(1, min(20, int(repeat)))

        class _KEYBDINPUT(ctypes.Structure):
            _fields_ = [
                ("wVk", ctypes.c_ushort),
                ("wScan", ctypes.c_ushort),
                ("dwFlags", ctypes.c_ulong),
                ("time", ctypes.c_ulong),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
            ]

        class _INPUTUNION(ctypes.Union):
            _fields_ = [("ki", _KEYBDINPUT)]

        class _INPUT(ctypes.Structure):
            _fields_ = [("type", ctypes.c_ulong), ("union", _INPUTUNION)]

        INPUT_KEYBOARD = 1
        KEYEVENTF_KEYUP = 0x0002
        extra = ctypes.c_ulong(0)
        send_input = ctypes.windll.user32.SendInput

        for _ in range(steps):
            down = _INPUT(INPUT_KEYBOARD, _INPUTUNION(ki=_KEYBDINPUT(vk_code, 0, 0, 0, ctypes.pointer(extra))))
            up = _INPUT(INPUT_KEYBOARD, _INPUTUNION(ki=_KEYBDINPUT(vk_code, 0, KEYEVENTF_KEYUP, 0, ctypes.pointer(extra))))
            arr = (_INPUT * 2)(down, up)
            send_input(2, ctypes.byref(arr), ctypes.sizeof(_INPUT))
        return True

    def set_volume_percent(self, percent: int) -> tuple[bool, str]:
        """Set exact system master volume via optional pycaw, falling back to SendInput."""
        level = max(0, min(100, int(percent)))
        if sys.platform != "win32":
            return False, "Volume control is only available on Windows."
        try:
            from comtypes import CLSCTX_ALL  # type: ignore[import-not-found]
            from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume  # type: ignore[import-not-found]

            devices = AudioUtilities.GetSpeakers()
            interface = devices.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
            volume = ctypes.cast(interface, ctypes.POINTER(IAudioEndpointVolume))
            volume.SetMasterVolumeLevelScalar(level / 100.0, None)
            return True, f"Volume set to {level}%."
        except Exception:
            # Deterministic SendInput approximation: zero-out then step up in 2% increments
            self.send_vk(VK_VOLUME_DOWN, repeat=50)
            steps = max(0, round(level / 2))
            if steps > 0:
                self.send_vk(VK_VOLUME_UP, repeat=steps)
            return True, f"Volume adjusted to ~{level}%."

    def set_brightness(self, *, level: int | None = None, delta: int | None = None) -> tuple[bool, str]:
        """Adjust laptop display brightness via Windows WMI WmiMonitorBrightnessMethods."""
        if sys.platform != "win32":
            return False, "Brightness control is only available on Windows."
        try:
            if level is not None:
                target = max(5, min(100, int(level)))
                ps_cmd = (
                    "$m = Get-WmiObject -Namespace root/WMI -Class WmiMonitorBrightnessMethods -ErrorAction Stop; "
                    f"$m.WmiSetBrightness(1, {target})"
                )
                proc = subprocess.run(
                    ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
                    capture_output=True,
                    text=True,
                    timeout=1.8,
                    check=False,
                )
                if proc.returncode == 0:
                    return True, f"Brightness set to {target}%."
                return False, "This display does not support WMI brightness control."

            step = int(delta or 15)
            ps_cmd = (
                "$cur = (Get-WmiObject -Namespace root/WMI -Class WmiMonitorBrightness -ErrorAction Stop).CurrentBrightness; "
                f"$next = [Math]::Max(5, [Math]::Min(100, [int]$cur + ({step}))); "
                "$m = Get-WmiObject -Namespace root/WMI -Class WmiMonitorBrightnessMethods -ErrorAction Stop; "
                "$m.WmiSetBrightness(1, $next); Write-Output $next"
            )
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                timeout=1.8,
                check=False,
            )
            if proc.returncode == 0:
                val = (proc.stdout or "").strip().splitlines()[-1] if proc.stdout else ""
                if val.isdigit():
                    return True, f"Brightness adjusted to {val}%."
                return True, "Brightness adjusted."
            return False, "This display does not support WMI brightness control."
        except Exception as exc:
            logger.debug("fast_brightness_failed error=%s", type(exc).__name__)
            return False, "This display does not support WMI brightness control."

    def lock_workstation(self) -> tuple[bool, str]:
        """Lock the local Windows workstation immediately via user32.LockWorkStation."""
        if sys.platform != "win32":
            return False, "Workstation lock is only available on Windows."
        try:
            ok = bool(ctypes.windll.user32.LockWorkStation())
            return (True, "Windows workstation locked.") if ok else (False, "LockWorkStation returned False.")
        except Exception as exc:
            return False, f"Failed to lock workstation: {type(exc).__name__}"

    def launch_app(self, app_name: str) -> dict[str, Any]:
        """Delegate app launch to SystemAppRegistry (<200ms)."""
        from app.computer.app_registry import system_app_registry

        return system_app_registry.launch_app(app_name)


_default_os_adapter = WindowsOSAdapter()


class LocalCommandFastPath:
    """Stateless deterministic reflex matcher for ~0.1s local Windows commands."""

    _TIME_TRIGGERS: frozenset[str] = frozenset({
        "what time is it",
        "what's the time",
        "whats the time",
        "current time",
        "what is the time",
        "time please",
        "tell me the time",
        "what day is today",
        "what date is today",
        "what's today's date",
        "whats todays date",
        "what is today's date",
        "what is todays date",
        "today's date",
        "todays date",
    })

    _LOCK_TRIGGERS: frozenset[str] = frozenset({
        "lock my pc",
        "lock pc",
        "lock screen",
        "lock my screen",
        "lock laptop",
        "lock my laptop",
        "lock workstation",
        "lock my workstation",
    })

    _MUTE_TRIGGERS: frozenset[str] = frozenset({
        "mute",
        "unmute",
        "mute volume",
        "unmute volume",
        "toggle mute",
        "mute audio",
        "unmute audio",
        "mute sound",
        "unmute sound",
    })

    _PLAY_PAUSE_TRIGGERS: frozenset[str] = frozenset({
        "play music",
        "pause music",
        "pause media",
        "play media",
        "resume music",
        "resume media",
        "play pause",
        "play/pause",
        "pause",
        "resume",
    })

    _NEXT_TRACK_TRIGGERS: frozenset[str] = frozenset({
        "next track",
        "next song",
        "skip track",
        "skip song",
    })

    _PREV_TRACK_TRIGGERS: frozenset[str] = frozenset({
        "previous track",
        "previous song",
        "prev track",
        "prev song",
        "last song",
    })

    @classmethod
    def _normalize(cls, user_message: str) -> str:
        raw = (user_message or "").strip().lower().rstrip("?.! ").strip()
        return _POLITE_PREFIX_RE.sub("", raw).strip()

    @classmethod
    def try_match(
        cls,
        user_message: str,
        db: Any = None,  # noqa: ARG003
        user: Any = None,
        *,
        os_adapter: WindowsOSAdapter | None = None,
    ) -> FastPathResult | None:
        """Match deterministic Class A/B local reflexes in <100ms with 0 LLM tokens."""
        raw = (user_message or "").strip()
        if not raw or len(raw) > 120:
            return None
        if _UNSAFE_OR_COMPLEX_RE.search(raw):
            return None

        norm = cls._normalize(raw)
        if not norm:
            return None

        adapter = os_adapter or _default_os_adapter

        # 1. Time / Date (local IST default: Asia/Kolkata)
        if norm in cls._TIME_TRIGGERS:
            tz_name = getattr(user, "timezone", None) or "Asia/Kolkata"
            local_dt = to_local(utcnow(), tz_name)
            time_str = local_dt.strftime("%I:%M %p")
            date_str = local_dt.strftime("%A, %B %d, %Y")
            msg = str(egress_redact(f"🕒 It is currently **{time_str}** on {date_str} ({tz_name})."))
            return FastPathResult(
                handled=True,
                command_type="time",
                message=msg,
                actions=[],
                evidence=[f"Local time ({tz_name}): {time_str}"],
            )

        # 2. Volume Mute / Unmute
        if norm in cls._MUTE_TRIGGERS:
            ok = adapter.send_vk(VK_VOLUME_MUTE, repeat=1)
            msg = "🔇 Toggled system mute." if ok else "Volume mute control is unavailable on this host."
            return FastPathResult(
                handled=True,
                command_type="volume_mute",
                message=str(egress_redact(msg)),
                actions=[{"tool_name": "fast_volume_mute", "success": ok, "summary": msg}],
                evidence=["VK_VOLUME_MUTE (0xAD)"],
            )

        # 3. Volume Up / Down / Exact %
        vol_pct_match = re.fullmatch(
            r"(?:set\s+)?volume(?:\s+to)?\s+(\d{1,3})\s*%?",
            norm,
        )
        if vol_pct_match:
            pct = max(0, min(100, int(vol_pct_match.group(1))))
            ok, detail = adapter.set_volume_percent(pct)
            msg = f"🔊 {detail}" if ok else f"⚠️ {detail}"
            return FastPathResult(
                handled=True,
                command_type="volume_set",
                message=str(egress_redact(msg)),
                actions=[{"tool_name": "fast_volume_set", "success": ok, "summary": detail}],
                evidence=[f"Volume set target: {pct}%"],
            )

        vol_up_match = re.fullmatch(
            r"(?:volume\s+up|turn\s+up(?:\s+the)?\s+volume|increase(?:\s+the)?\s+volume|louder)(?:\s+(?:by\s+)?(\d{1,2}))?",
            norm,
        )
        if vol_up_match:
            steps = max(1, min(15, int(vol_up_match.group(1)))) if vol_up_match.group(1) else 3
            ok = adapter.send_vk(VK_VOLUME_UP, repeat=steps)
            msg = f"🔊 Volume increased ({steps} step{'s' if steps != 1 else ''})." if ok else "Volume control unavailable."
            return FastPathResult(
                handled=True,
                command_type="volume_up",
                message=str(egress_redact(msg)),
                actions=[{"tool_name": "fast_volume_up", "success": ok, "summary": msg}],
                evidence=[f"VK_VOLUME_UP x{steps}"],
            )

        vol_down_match = re.fullmatch(
            r"(?:volume\s+down|turn\s+down(?:\s+the)?\s+volume|decrease(?:\s+the)?\s+volume|lower(?:\s+the)?\s+volume|quieter)(?:\s+(?:by\s+)?(\d{1,2}))?",
            norm,
        )
        if vol_down_match:
            steps = max(1, min(15, int(vol_down_match.group(1)))) if vol_down_match.group(1) else 3
            ok = adapter.send_vk(VK_VOLUME_DOWN, repeat=steps)
            msg = f"🔉 Volume decreased ({steps} step{'s' if steps != 1 else ''})." if ok else "Volume control unavailable."
            return FastPathResult(
                handled=True,
                command_type="volume_down",
                message=str(egress_redact(msg)),
                actions=[{"tool_name": "fast_volume_down", "success": ok, "summary": msg}],
                evidence=[f"VK_VOLUME_DOWN x{steps}"],
            )

        # 4. Media Play / Pause / Next / Previous
        if norm in cls._PLAY_PAUSE_TRIGGERS:
            ok = adapter.send_vk(VK_MEDIA_PLAY_PAUSE, repeat=1)
            msg = "⏯️ Toggled media playback." if ok else "Media control unavailable."
            return FastPathResult(
                handled=True,
                command_type="media_play_pause",
                message=str(egress_redact(msg)),
                actions=[{"tool_name": "fast_media_play_pause", "success": ok, "summary": msg}],
                evidence=["VK_MEDIA_PLAY_PAUSE (0xB3)"],
            )

        if norm in cls._NEXT_TRACK_TRIGGERS:
            ok = adapter.send_vk(VK_MEDIA_NEXT_TRACK, repeat=1)
            msg = "⏭️ Skipped to next track." if ok else "Media control unavailable."
            return FastPathResult(
                handled=True,
                command_type="media_next",
                message=str(egress_redact(msg)),
                actions=[{"tool_name": "fast_media_next", "success": ok, "summary": msg}],
                evidence=["VK_MEDIA_NEXT_TRACK (0xB0)"],
            )

        if norm in cls._PREV_TRACK_TRIGGERS:
            ok = adapter.send_vk(VK_MEDIA_PREV_TRACK, repeat=1)
            msg = "⏮️ Returned to previous track." if ok else "Media control unavailable."
            return FastPathResult(
                handled=True,
                command_type="media_previous",
                message=str(egress_redact(msg)),
                actions=[{"tool_name": "fast_media_previous", "success": ok, "summary": msg}],
                evidence=["VK_MEDIA_PREV_TRACK (0xB1)"],
            )

        # 5. Brightness Up / Down / Exact %
        bright_pct_match = re.fullmatch(
            r"(?:set\s+)?(?:screen\s+)?brightness(?:\s+to)?\s+(\d{1,3})\s*%?",
            norm,
        )
        if bright_pct_match:
            pct = max(5, min(100, int(bright_pct_match.group(1))))
            ok, detail = adapter.set_brightness(level=pct)
            msg = f"☀️ {detail}" if ok else f"⚠️ {detail}"
            return FastPathResult(
                handled=True,
                command_type="brightness_set",
                message=str(egress_redact(msg)),
                actions=[{"tool_name": "fast_brightness", "success": ok, "summary": detail}],
                evidence=[f"WMI brightness={pct}%"],
            )

        if norm in {"brightness up", "increase brightness", "brighter", "screen brighter"}:
            ok, detail = adapter.set_brightness(delta=15)
            msg = f"☀️ {detail}" if ok else f"⚠️ {detail}"
            return FastPathResult(
                handled=True,
                command_type="brightness_up",
                message=str(egress_redact(msg)),
                actions=[{"tool_name": "fast_brightness", "success": ok, "summary": detail}],
                evidence=["WMI brightness +15%"],
            )

        if norm in {"brightness down", "decrease brightness", "lower brightness", "dim screen", "dimmer"}:
            ok, detail = adapter.set_brightness(delta=-15)
            msg = f"🔅 {detail}" if ok else f"⚠️ {detail}"
            return FastPathResult(
                handled=True,
                command_type="brightness_down",
                message=str(egress_redact(msg)),
                actions=[{"tool_name": "fast_brightness", "success": ok, "summary": detail}],
                evidence=["WMI brightness -15%"],
            )

        # 6. Local Workstation Lock (only on local Windows host; remote falls through to mesh relay)
        if norm in cls._LOCK_TRIGGERS and adapter.is_local_windows():
            ok, detail = adapter.lock_workstation()
            msg = f"🔒 {detail}" if ok else f"⚠️ {detail}"
            return FastPathResult(
                handled=True,
                command_type="lock_workstation",
                message=str(egress_redact(msg)),
                actions=[{"tool_name": "lock_workstation", "success": ok, "summary": detail}],
                evidence=["user32.LockWorkStation"],
            )

        # 7. Fast Local App Launch ("open <app>" / "launch <app>") — local Windows host only
        app_match = re.fullmatch(r"(?:open|launch)\s+([a-z0-9][a-z0-9 .+\-]{0,36})", norm)
        if app_match and adapter.is_local_windows():
            candidate = app_match.group(1).strip()
            # Reject multi-clause, URLs, IRIS UI pages, or phone-targeted phrases
            if (
                candidate in _UI_NAVIGATION_TARGETS
                or any(
                    bad in candidate
                    for bad in (
                        " and ",
                        " then ",
                        " on phone",
                        " on my phone",
                        " on android",
                        "antigravity",
                        "terminal",
                        " cli",
                        "http",
                        "www.",
                        "://",
                    )
                )
                or len(candidate.split()) > 3
            ):
                return None
            res = adapter.launch_app(candidate)
            ok = bool(isinstance(res, dict) and res.get("success", res.get("ok", False)))
            if ok:
                launched_name = str(res.get("app_name") or res.get("name") or candidate)
                detail = str(res.get("message") or f"Launched {launched_name}.")
                safe_detail = str(egress_redact(detail))
                return FastPathResult(
                    handled=True,
                    command_type="launch_app",
                    message=f"🚀 {safe_detail}",
                    actions=[{"tool_name": "launch_app", "success": True, "summary": safe_detail}],
                    evidence=[f"SystemAppRegistry: {launched_name}"],
                    mutates_state=True,
                    domains=["computer"],
                )

        return None


default_fast_commands = LocalCommandFastPath()
