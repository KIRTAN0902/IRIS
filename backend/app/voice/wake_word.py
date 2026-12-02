"""Offline Local 'HEY IRIS' Wake-Word Detection Service.

Designed for low idle CPU/memory on Windows 11 using native Win32 audio device
enumeration (`winmm.dll`) and an offline `.NET System.Speech.Recognition` grammar
spotter with false-positive suppression, configurable sensitivity/microphone,
privacy pause/disable toggles, automatic mic disconnect recovery, and real-time
state event streaming to the IRIS Desktop Companion and PersistentIrisSphere.
"""

from __future__ import annotations

import asyncio
from collections import deque
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
import json
import os
import re
import subprocess
import threading
import time
from typing import Any

from app.core.logging import get_logger

logger = get_logger("iris.voice.wake_word")

WAKE_PHRASES = (
    "hey iris",
    "hey i r i s",
    "a iris",
)

# Negative phrases that share phonemes and must be rejected if isolated without 'hey'
_AMBIENT_NOISE_EXACT = {
    "iris",
    "irish",
    "high",
    "hey",
    "hi",
    "eyes",
    "virus",
    "i rest",
    "hey there",
    "hey siri",
}


class WakeWordState(str, Enum):
    DISABLED = "disabled"
    STANDBY = "standby"
    LISTENING = "listening"
    THINKING = "thinking"
    SPEAKING = "speaking"
    PAUSED = "paused"
    ERROR = "error"


@dataclass
class WakeEvent:
    event_type: str
    state: str
    timestamp: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    phrase: str | None = None
    command_text: str | None = None
    confidence: float = 0.0
    latency_ms: int = 0
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.event_type,
            "state": self.state,
            "timestamp": self.timestamp,
            "phrase": self.phrase,
            "command_text": self.command_text,
            "confidence": self.confidence,
            "latency_ms": self.latency_ms,
            "reason": self.reason,
        }


class _WAVEINCAPSW(ctypes.Structure):
    _fields_ = [
        ("wMid", wintypes.WORD),
        ("wPid", wintypes.WORD),
        ("vDriverVersion", wintypes.UINT),
        ("szPname", wintypes.WCHAR * 32),
        ("dwFormats", wintypes.DWORD),
        ("wChannels", wintypes.WORD),
        ("wReserved1", wintypes.WORD),
    ]


def list_input_microphones() -> list[dict[str, Any]]:
    """Enumerate Windows waveform microphone input devices without extra binaries."""
    if os.name != "nt":
        return []
    devices: list[dict[str, Any]] = []
    try:
        winmm = ctypes.windll.winmm
        count = int(winmm.waveInGetNumDevs())
        for idx in range(count):
            caps = _WAVEINCAPSW()
            rc = winmm.waveInGetDevCapsW(idx, ctypes.byref(caps), ctypes.sizeof(caps))
            if rc == 0:
                devices.append({
                    "id": str(idx),
                    "index": idx,
                    "name": caps.szPname.strip(),
                    "channels": int(caps.wChannels),
                    "is_default": idx == 0,
                })
    except Exception as exc:
        logger.debug("Microphone enumeration failed: %s", exc)
    return devices


def evaluate_wake_transcript(transcript: str, confidence: float, sensitivity: float) -> tuple[bool, str | None, str]:
    """Validate whether a recognized phrase is an intentional 'HEY IRIS' activation.

    Returns (accepted, trailing_command_text, reason).
    Suppresses ambient speech false positives cleanly by requiring 'hey' + 'iris'
    and enforcing the configured confidence threshold, while preserving paths/flags
    inside any trailing command.
    """
    raw = (transcript or "").strip()
    clean = re.sub(r"[^\w\s]", " ", raw.lower()).strip()
    clean = re.sub(r"\s+", " ", clean)
    if not clean:
        return False, None, "empty_transcript"

    if clean in _AMBIENT_NOISE_EXACT:
        return False, None, "ambient_noise_rejected"

    # Require minimum effective confidence derived from sensitivity (higher sensitivity -> slightly lower min threshold)
    # sensitivity 0.75 -> min_conf 0.62 ; sensitivity 0.90 -> min_conf 0.50 ; sensitivity 0.50 -> min_conf 0.78
    min_conf = max(0.35, min(0.92, 1.15 - (sensitivity * 0.7)))
    if confidence < min_conf:
        return False, None, f"below_confidence_threshold({confidence:.2f}<{min_conf:.2f})"

    m = re.match(r"^\s*(?:hey|ok|okay)[,\s]+(?:iris|i\.?\s*r\.?\s*i\.?\s*s)(?:[,:\s]+(.*))?$", raw, re.IGNORECASE | re.DOTALL)
    if not m:
        return False, None, "phrase_mismatch"

    trailing = (m.group(1) or "").strip()
    return True, (trailing.lower() if trailing and not re.search(r"[\\/:]|-[A-Za-z]", trailing) else (trailing or None)), "matched_hey_iris"


class WakeWordService:
    """Offline always-available local 'HEY IRIS' listener with privacy and recovery controls."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        env_flag = os.getenv("WAKE_WORD_ENABLED", os.getenv("IRIS_WAKE_WORD_ENABLED", "false"))
        self._enabled: bool = env_flag.lower() in {"1", "true", "yes", "on"}
        self._paused: bool = False
        self._state: WakeWordState = WakeWordState.STANDBY if self._enabled else WakeWordState.DISABLED
        self._sensitivity: float = 0.75
        self._cooldown_seconds: float = 2.0
        self._selected_mic_id: str | None = None
        self._last_wake_monotonic: float = 0.0
        self._last_wake_at: str | None = None
        self._last_error: str | None = None

        self._wake_count: int = 0
        self._false_reject_count: int = 0
        self._mic_error_count: int = 0
        self._mic_reconnect_count: int = 0
        self._latencies_ms: deque[int] = deque(maxlen=50)
        self._recent_events: deque[dict[str, Any]] = deque(maxlen=30)

        self._worker_proc: subprocess.Popen | None = None
        self._worker_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()
        self._process_handle = None

    # --- Event Pub/Sub --------------------------------------------------------

    def subscribe(self, loop: asyncio.AbstractEventLoop) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=64)
        with self._lock:
            self._subscribers.add((loop, q))
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        with self._lock:
            self._subscribers = {(lp, sub_q) for (lp, sub_q) in self._subscribers if sub_q is not q}

    def _emit_event(self, event: WakeEvent) -> None:
        payload = event.to_dict()
        with self._lock:
            self._recent_events.append(payload)
            subs = list(self._subscribers)
        for loop, q in subs:
            try:
                if loop.is_running():
                    loop.call_soon_threadsafe(self._try_put, q, payload)
            except Exception:
                pass

    @staticmethod
    def _try_put(q: asyncio.Queue, item: dict[str, Any]) -> None:
        try:
            q.put_nowait(item)
        except asyncio.QueueFull:
            pass

    # --- Lifecycle & Privacy Controls ----------------------------------------

    def start(self, spawn_worker: bool = True) -> dict[str, Any]:
        with self._lock:
            self._stop_event.clear()
            if not self._enabled:
                self._state = WakeWordState.DISABLED
                return self.get_status()
            if self._paused:
                self._state = WakeWordState.PAUSED
                return self.get_status()

            mics = list_input_microphones()
            if not mics:
                self._last_error = "No microphone input device detected."
                self._state = WakeWordState.ERROR
                return self.get_status()

            if self._selected_mic_id is None:
                self._selected_mic_id = mics[0]["id"]

            self._last_error = None
            self._state = WakeWordState.STANDBY
            if spawn_worker and os.name == "nt" and (self._worker_thread is None or not self._worker_thread.is_alive()):
                self._worker_thread = threading.Thread(target=self._worker_supervisor_loop, name="iris-wakeword", daemon=True)
                self._worker_thread.start()

        self._emit_event(WakeEvent(event_type="state_changed", state=self._state.value, reason="started"))
        return self.get_status()

    def stop(self) -> None:
        with self._lock:
            self._stop_event.set()
            self._terminate_worker_proc()
            self._state = WakeWordState.DISABLED if not self._enabled else WakeWordState.STANDBY

    def configure(
        self,
        *,
        enabled: bool | None = None,
        paused: bool | None = None,
        sensitivity: float | None = None,
        microphone_id: str | None = None,
        spawn_worker: bool = True,
    ) -> dict[str, Any]:
        restart_needed = False
        with self._lock:
            if sensitivity is not None:
                self._sensitivity = max(0.25, min(0.99, float(sensitivity)))
            if microphone_id is not None and microphone_id != self._selected_mic_id:
                self._selected_mic_id = str(microphone_id)
                restart_needed = True
            if enabled is not None:
                self._enabled = bool(enabled)
                if not self._enabled:
                    self._paused = False
                    self._stop_event.set()
                    self._terminate_worker_proc()
                    self._state = WakeWordState.DISABLED
                else:
                    self._stop_event.clear()
                    restart_needed = True
            if paused is not None and self._enabled:
                self._paused = bool(paused)
                if self._paused:
                    self._terminate_worker_proc()
                    self._state = WakeWordState.PAUSED
                else:
                    self._state = WakeWordState.STANDBY
                    restart_needed = True

        if restart_needed and self._enabled and not self._paused:
            with self._lock:
                self._terminate_worker_proc()
            self.start(spawn_worker=spawn_worker)
        else:
            self._emit_event(WakeEvent(event_type="state_changed", state=self._state.value, reason="configured"))
        return self.get_status()

    def set_interaction_state(self, state: WakeWordState | str, reason: str | None = None) -> dict[str, Any]:
        """Synchronize voice lifecycle states: standby -> listening -> thinking -> speaking -> standby."""
        target = WakeWordState(state) if isinstance(state, str) else state
        with self._lock:
            if not self._enabled and target not in {WakeWordState.DISABLED, WakeWordState.ERROR}:
                return self.get_status()
            self._state = target
        self._emit_event(WakeEvent(event_type="state_changed", state=target.value, reason=reason))
        return self.get_status()

    # --- Detection & Debounce ------------------------------------------------

    def evaluate_and_trigger(
        self,
        transcript: str,
        confidence: float = 0.9,
        detected_monotonic: float | None = None,
    ) -> dict[str, Any]:
        """Evaluate an offline transcript sample against 'HEY IRIS' grammar & cooldown guards."""
        t0 = detected_monotonic or time.perf_counter()
        with self._lock:
            if not self._enabled or self._paused or self._state in {WakeWordState.DISABLED, WakeWordState.PAUSED}:
                return {"triggered": False, "reason": f"service_{self._state.value}"}

            # Suppress self-trigger while IRIS itself is speaking
            if self._state == WakeWordState.SPEAKING:
                self._false_reject_count += 1
                return {"triggered": False, "reason": "self_speech_suppressed"}

            now = time.monotonic()
            if (now - self._last_wake_monotonic) < self._cooldown_seconds:
                return {"triggered": False, "reason": "cooldown_active"}

            accepted, trailing_cmd, reason = evaluate_wake_transcript(transcript, confidence, self._sensitivity)
            if not accepted:
                self._false_reject_count += 1
                return {"triggered": False, "reason": reason, "transcript": transcript}

            self._last_wake_monotonic = now
            self._last_wake_at = datetime.now(UTC).isoformat()
            self._wake_count += 1
            self._state = WakeWordState.LISTENING
            latency_ms = max(1, int((time.perf_counter() - t0) * 1000))
            self._latencies_ms.append(latency_ms)

        evt = WakeEvent(
            event_type="wake_detected",
            state=WakeWordState.LISTENING.value,
            phrase="hey iris",
            command_text=trailing_cmd,
            confidence=round(float(confidence), 3),
            latency_ms=latency_ms,
            reason="wake_word_matched",
        )
        self._emit_event(evt)
        return {"triggered": True, "event": evt.to_dict()}

    def _terminate_worker_proc(self) -> None:
        proc = self._worker_proc
        self._worker_proc = None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _build_ps_listener_script(self) -> str:
        # Runs offline System.Speech SpeechRecognitionEngine listening strictly to 'hey iris' grammar
        return r"""
$ErrorActionPreference = 'Stop'
$OutputEncoding = [Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName System.Speech
$culture = [System.Globalization.CultureInfo]::new('en-US')
$recognizers = [System.Speech.Recognition.SpeechRecognitionEngine]::InstalledRecognizers()
if (-not $recognizers -or $recognizers.Count -eq 0) {
    Write-Output '{"type":"error","message":"No offline System.Speech recognizer installed."}'
    exit 2
}
$rec = New-Object System.Speech.Recognition.SpeechRecognitionEngine($recognizers[0].Culture)
$gbExact = New-Object System.Speech.Recognition.GrammarBuilder('hey iris')
$gbExact.Culture = $recognizers[0].Culture
$grammarExact = New-Object System.Speech.Recognition.Grammar($gbExact)
$gbWild = New-Object System.Speech.Recognition.GrammarBuilder('hey iris')
$gbWild.Culture = $recognizers[0].Culture
$gbWild.AppendDictation()
$grammarWild = New-Object System.Speech.Recognition.Grammar($gbWild)
$rec.LoadGrammar($grammarExact)
$rec.LoadGrammar($grammarWild)
$rec.BabbleTimeout = [TimeSpan]::FromSeconds(0)
$rec.EndSilenceTimeout = [TimeSpan]::FromMilliseconds(400)
$rec.SetInputToDefaultAudioDevice()
$rec.RecognizeAsync([System.Speech.Recognition.RecognizeMode]::Multiple)
Write-Output '{"type":"ready","engine":"System.Speech"}'
[Console]::Out.Flush()

$syncHandler = {
    $res = $EventArgs.Result
    if ($res) {
        $obj = @{
            type = 'recognized'
            text = $res.Text
            confidence = [math]::Round($res.Confidence, 3)
        } | ConvertTo-Json -Compress
        Write-Output $obj
        [Console]::Out.Flush()
    }
}
$null = Register-ObjectEvent -InputObject $rec -EventName SpeechRecognized -Action $syncHandler
while ($true) {
    Start-Sleep -Milliseconds 250
}
"""

    def _worker_supervisor_loop(self) -> None:
        """Runs in a background daemon thread; keeps offline listener alive and recovers on mic errors."""
        import base64

        backoff = 1.0
        while not self._stop_event.is_set():
            with self._lock:
                active = self._enabled and not self._paused
            if not active:
                time.sleep(0.5)
                continue

            mics = list_input_microphones()
            if not mics:
                with self._lock:
                    self._mic_error_count += 1
                    self._last_error = "Microphone disconnected or unavailable."
                    self._state = WakeWordState.ERROR
                self._emit_event(WakeEvent(event_type="state_changed", state=WakeWordState.ERROR.value, reason="microphone_missing"))
                time.sleep(min(5.0, backoff))
                backoff = min(5.0, backoff * 1.5)
                continue

            with self._lock:
                was_err = self._state == WakeWordState.ERROR
                if was_err:
                    self._mic_reconnect_count += 1
                    self._state = WakeWordState.STANDBY
                    self._last_error = None
            if was_err:
                backoff = 1.0
                self._emit_event(WakeEvent(event_type="state_changed", state=WakeWordState.STANDBY.value, reason="microphone_reconnected"))

            try:
                script = self._build_ps_listener_script()
                enc = base64.b64encode(script.encode("utf-16le")).decode("ascii")
                proc = subprocess.Popen(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                with self._lock:
                    self._worker_proc = proc

                import queue as _stdlib_queue

                line_q: _stdlib_queue.Queue[str | None] = _stdlib_queue.Queue(maxsize=128)

                def _read_stdout(stream: Any) -> None:
                    try:
                        for raw in stream:
                            try:
                                line_q.put(raw, timeout=0.5)
                            except _stdlib_queue.Full:
                                pass
                    except Exception:
                        pass
                    finally:
                        try:
                            line_q.put(None, timeout=0.5)
                        except _stdlib_queue.Full:
                            pass

                if proc.stdout is not None:
                    reader = threading.Thread(target=_read_stdout, args=(proc.stdout,), daemon=True)
                    reader.start()

                prev_mic_sig = tuple((m.get("index"), m.get("name")) for m in mics)
                last_mic_check = time.monotonic()

                while not self._stop_event.is_set() and proc.poll() is None:
                    with self._lock:
                        still_active = self._enabled and not self._paused
                    if not still_active:
                        break

                    if time.monotonic() - last_mic_check >= 1.5:
                        last_mic_check = time.monotonic()
                        cur_mics = list_input_microphones()
                        cur_sig = tuple((m.get("index"), m.get("name")) for m in cur_mics)
                        if not cur_mics:
                            with self._lock:
                                self._mic_error_count += 1
                                self._last_error = "Microphone disconnected during listening."
                                self._state = WakeWordState.ERROR
                            self._emit_event(WakeEvent(event_type="state_changed", state=WakeWordState.ERROR.value, reason="microphone_disconnected"))
                            break
                        if cur_sig != prev_mic_sig:
                            with self._lock:
                                self._mic_reconnect_count += 1
                            self._emit_event(WakeEvent(event_type="state_changed", state=WakeWordState.STANDBY.value, reason="microphone_topology_changed"))
                            break

                    try:
                        raw_line = line_q.get(timeout=0.5)
                    except _stdlib_queue.Empty:
                        continue
                    if raw_line is None:
                        break
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    mtype = msg.get("type")
                    if mtype == "recognized":
                        t_detect = time.perf_counter()
                        self.evaluate_and_trigger(
                            transcript=str(msg.get("text", "")),
                            confidence=float(msg.get("confidence", 0.0)),
                            detected_monotonic=t_detect,
                        )
                    elif mtype == "error":
                        with self._lock:
                            self._mic_error_count += 1
                            self._last_error = str(msg.get("message", "Wake-word worker error"))
                            self._state = WakeWordState.ERROR
                        self._emit_event(WakeEvent(event_type="state_changed", state=WakeWordState.ERROR.value, reason=self._last_error))
            except Exception as exc:
                with self._lock:
                    self._mic_error_count += 1
                    self._last_error = str(exc)
            finally:
                with self._lock:
                    self._terminate_worker_proc()

            if not self._stop_event.is_set():
                time.sleep(min(5.0, backoff))
                backoff = min(5.0, backoff * 1.5)

    def _sample_resource_usage(self) -> dict[str, Any]:
        """Measure actual memory usage of backend/worker processes via Win32 GetProcessMemoryInfo or tasklist."""
        rss_mb = 0.0
        worker_rss_mb = 0.0
        if os.name == "nt":
            try:
                class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                    _fields_ = [
                        ("cb", wintypes.DWORD),
                        ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t),
                        ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t),
                        ("PeakPagefileUsage", ctypes.c_size_t),
                    ]

                psapi = ctypes.windll.psapi
                kernel32 = ctypes.windll.kernel32
                kernel32.GetCurrentProcess.restype = wintypes.HANDLE
                kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
                kernel32.OpenProcess.restype = wintypes.HANDLE
                kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
                kernel32.CloseHandle.restype = wintypes.BOOL
                psapi.GetProcessMemoryInfo.argtypes = [
                    wintypes.HANDLE,
                    ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
                    wintypes.DWORD,
                ]
                psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

                pmc = _PROCESS_MEMORY_COUNTERS()
                pmc.cb = ctypes.sizeof(pmc)
                if psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
                    rss_mb = round(pmc.WorkingSetSize / (1024 * 1024), 2)

                proc = self._worker_proc
                if proc is not None and proc.poll() is None:
                    h = kernel32.OpenProcess(0x0400 | 0x0010, False, proc.pid)
                    if h:
                        try:
                            pmc_w = _PROCESS_MEMORY_COUNTERS()
                            pmc_w.cb = ctypes.sizeof(pmc_w)
                            if psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc_w), pmc_w.cb):
                                worker_rss_mb = round(pmc_w.WorkingSetSize / (1024 * 1024), 2)
                        finally:
                            kernel32.CloseHandle(h)
            except Exception:
                pass
        return {
            "backend_rss_mb": rss_mb,
            "wake_worker_rss_mb": worker_rss_mb,
            "wake_worker_running": bool(self._worker_proc and self._worker_proc.poll() is None),
        }

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            mics = list_input_microphones()
            avg_lat = int(sum(self._latencies_ms) / len(self._latencies_ms)) if self._latencies_ms else 0
            return {
                "wake_phrase": "HEY IRIS",
                "offline": True,
                "enabled": self._enabled,
                "paused": self._paused,
                "state": self._state.value,
                "sensitivity": self._sensitivity,
                "cooldown_seconds": self._cooldown_seconds,
                "selected_microphone": self._selected_mic_id,
                "available_microphones": mics,
                "privacy_mic_listening": bool(self._enabled and not self._paused and self._state in {WakeWordState.STANDBY, WakeWordState.LISTENING}),
                "telemetry": {
                    "wake_count": self._wake_count,
                    "false_reject_count": self._false_reject_count,
                    "mic_error_count": self._mic_error_count,
                    "mic_reconnect_count": self._mic_reconnect_count,
                    "avg_wake_latency_ms": avg_lat,
                    "last_wake_at": self._last_wake_at,
                    **self._sample_resource_usage(),
                },
                "last_error": self._last_error,
                "recent_events": list(self._recent_events)[-10:],
            }


wake_word_service = WakeWordService()
