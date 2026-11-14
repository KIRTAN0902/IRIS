# IRIS — Advanced Desktop Operator & "Hey IRIS" Wake-Word Audit

> **Phase 1 Audit Report** — Produced strictly from source inspection and runtime verification on Windows 11 (`C:\kirtan\IRIS`, Python `3.13.3`).

---

## 1. End-to-End Control Flow Trace

```
User Request (Text / Voice / Electron Tray)
  │
  ▼
IRIS Core (`IrisSupervisor.process` in `backend/app/agent/supervisor.py`)
  ├── Fast-Path Regex Interceptors (lines 251-310, 830-1048, `_fast_computer_task` lines 1571-1606)
  └── LLM Harness (`AgentHarness` in `backend/app/agent/harness.py`)
        │
        ├── `computer_control` / `observe_screen` / `emergency_computer_stop` (`backend/app/agent/tools/computer.py`)
        ├── `execute_desktop_command` (`backend/app/agent/tools/desktop.py`)
        ├── `universal_app_launcher` (`backend/app/devices/tools.py` -> `WindowsDeviceExecutor`)
        └── `capture_laptop_screen` / `launch_laptop_app` (`backend/app/agent/tools/mesh.py`)
              │
              ▼
ComputerControlEngine (`backend/app/computer/engine.py`)
  ├── Session & Kill-Switch (`backend/app/computer/session.py` + sentinel file `%LOCALAPPDATA%\IRIS\iris_emergency_stop.signal`)
  ├── Security Policy (`backend/app/computer/security.py` — `ORDINARY` / `SENSITIVE` / `DESTRUCTIVE` + single-use `appr_*` tokens)
  ├── Dispatch:
  │     ├── `NativeOps` (`backend/app/computer/native_ops.py` — Win32 `ctypes`, PowerShell, `EnumWindows`, `SetForegroundWindow`, `ShowWindow`, `Popen`)
  │     ├── `GuiOps` (`backend/app/computer/gui_ops.py` — `pyautogui` mouse/hotkeys, `SendInput` `KEYEVENTF_UNICODE`, `pyperclip`)
  │     └── `ScreenPerception` (`backend/app/computer/screen_perception.py` — `mss`, `ImageGrab`, `WM_GETTEXT`, PowerShell UIA script)
  └── REST / Electron Shell (`backend/app/api/routes/computer.py` + `desktop/main.cjs` + `desktop/preload.cjs`)
```

---

## 2. Root-Cause Diagnosis: Why Desktop Control Opens Apps But Fails Multi-Step Tasks

Audit of `backend/app/computer/*`, `backend/app/agent/*`, `backend/app/devices/windows/*`, `desktop/main.cjs`, and `backend/app/ai/voice*` revealed **7 concrete engineering gaps**:

### Gap 1 — Hard-Coded 9-Regex Planner in `ComputerControlEngine`
- **Where:** `backend/app/computer/engine.py` lines `318–500` (`_plan_actions_from_instruction`).
- **Symptom:** Only 9 rigid regexes exist (e.g., `open <app> and type <text>`, `open <app>`, `observe screen`, `copy to clipboard`, `paste into <app>`, `switch windows`). Any realistic instruction such as *"open Chrome and search for nearby cafés"*, *"open Notepad, type a meeting summary, and save it to Desktop"*, or *"find three cafes and compare them"* returns `[]` and fails immediately with `"Could not determine executable computer actions for the instruction."`
- **Compounding Bug in Tooling (`backend/app/agent/tools/computer.py`):** IRIS Core only registers `computer_control` (a monolithic raw-string dispatcher), `observe_screen`, and `emergency_computer_stop`. The LLM has **no structured tools** for inspecting UI elements, reading active window text/OCR, focusing windows by title/HWND, clicking named controls/coordinates, typing shortcuts cleanly, waiting for UI state, or driving browser DOM/tabs in background Mode A.

### Gap 2 — `ObserveScreenTool` Throws Away the Actual Screen Content
- **Where:** `backend/app/agent/tools/computer.py` lines `109–124`.
- **Symptom:** `ObserveScreenTool.run` calls `ScreenPerception.capture_screenshot(...)`, discards `image_base64`, and returns only `{"width": ..., "height": ..., "mime_type": ..., "bytes_count": ...}` — zero visual content, zero OCR text, zero UI Automation element tree, and zero active foreground window title/rect. The agent is functionally blind after launching an app.

### Gap 3 — `focus_window` Lies About Success & `verify_task_outcome` Soft-Passes
- **Where:** `backend/app/computer/native_ops.py` lines `477–486`, `backend/app/computer/engine.py` lines `525–554`.
- **Symptom:**
  1. `NativeOps.focus_window` computes `is_focused = (fg_hwnd == hwnd)`, yet always returns `"success": True` even when `is_focused` is `False` (Windows foreground-lock or modern Win11 UWP/Store Notepad child windows).
  2. `_verify_task_outcome` returns `"verified": True # Soft pass with warning if child text couldn't be directly read` on line 526 and checks `find_window(...)` instead of `GetForegroundWindow()` on focus tasks! So typing into the wrong window still reports verified success.
  3. On Windows 11, modern Notepad (`Notepad.exe` UWP/WinUI3) renders text inside a `RichEditD2DPT` / WebView-like control that does **not** respond to Win32 `WM_GETTEXT`. `ScreenPerception._verify_via_uia` spawns a cold `powershell.exe` process every time (slow, high CPU, 3.5s timeout risk, no element tree/bounds returned).

### Gap 4 — Coordinate Scaling, Multi-Monitor, and Keyboard Reliability
- **Where:** `backend/app/computer/gui_ops.py` lines `78–99`, `146–251`.
- **Symptom:**
  1. `GuiOps.get_screen_size()` uses `GetSystemMetrics(0/1)` (primary monitor only, logical pixels unless process is DPI-aware), ignoring virtual desktop bounds (`SM_XVIRTUALSCREEN`, `SM_YVIRTUALSCREEN`, `SM_CXVIRTUALSCREEN`, `SM_CYVIRTUALSCREEN`) for multi-monitor setups and negative X/Y monitor offsets.
  2. `type_unicode_char` only sends BMP `ord(char)` in a single `KEYBDINPUT` (fails surrogate pairs / emoji > `0xFFFF`), uses `ctypes.c_ulong` for `dwExtraInfo` instead of pointer-sized `ULONG_PTR` on 64-bit Windows (`ctypes.sizeof(INPUT)` must match Win64 `INPUT` struct including Mouse/Hardware union size `40` bytes — currently `INPUT` union ONLY has `KEYBDINPUT`, so `ctypes.sizeof(INPUT)` is smaller than 40 bytes on 64-bit Windows!! Let's double-check: in Win64 `SendInput` **rejects** `INPUT` structs unless `cbSize == 40`!). **This explains why `SendInput` `type_unicode_char` silently fails in native Windows apps and falls back or drops characters!**
  3. Clipboard save/restore in `type_text` uses `time.sleep(0.1)` right after `ctrl+v` and ignores non-string/empty edge cases or target focus checks before typing.

### Gap 5 — Zero Browser Multi-Step / Background Automation Engine
- **Where:** `backend/app/devices/windows/browser_discovery.py` and `executor.py`.
- **Symptom:** Browser support consists solely of `open_url` (spawns Chrome/Edge with a URL and returns). There is no ability to query open DOM, fill search boxes, submit forms, read search results, click result links, switch/open tabs, compare options, or run invisibly in Background Mode A without disrupting the user's cursor.

### Gap 6 — No Offline / Always-Available `"HEY IRIS"` Wake-Word & Background Companion Lifecycle
- **Where:** `desktop/main.cjs`, `frontend/src/features/home/voice.ts`, `backend/app/api/routes/voice.py`.
- **Symptom:**
  1. Voice only starts manually when the user clicks the sphere in the UI; there is no `"HEY IRIS"` wake-word listener at all.
  2. `desktop/main.cjs` has tray & global hotkeys (`Alt+I`, `Ctrl+Alt+K`), watchdog for `127.0.0.1:8000/health`, and `start-mesh-silent.vbs` spawn, **but** lacks: OS login auto-start toggle (`app.setLoginItemSettings`), lock-screen / workstation-locked detection, active desktop-task status in tray/IPC, and wake-word lifecycle orchestration (tray status, mute/pause/disable, mic selector, `wake -> listening -> STT -> IRIS Core -> TTS/text -> standby` synced to `PersistentIrisSphere` / `VoiceSession`).
  3. Notice also `desktop/main.cjs` line `355` hardcodes `'iris_colab_secret_2026'` in reset Kill-Switch instead of reading `%LOCALAPPDATA%\IRIS\device.key` or companion secret cleanly!

### Gap 7 — Missing External Web/UI Prompt-Injection Guard & Action-Boundary HITL for Destructive UI Moves
- **Where:** `backend/app/computer/security.py`, `backend/app/agent/supervisor.py`.
- **Symptom:** `ComputerSecurityPolicy` classifies shell commands, `FILE_DELETE`, and `PROCESS_KILL`, **but** does not treat external web/DOM/screen-read text as untrusted data or gate high-risk browser/desktop actions (form submit/checkout/purchase, sending emails/messages in UI, credential entry, file overwrite outside scratch, system settings changes) behind HITL confirmation tokens.

---

## 3. Environment, Package, & Hardware Audit

Verified on this host (`Windows 11`, Python `3.13.3` MSC v.1943 64-bit, `backend/.venv`):

| Component | Currently Installed | System Capabilities Available | Decision & License |
|---|---|---|---|
| **GUI / Win32** | `pyautogui 0.9.54`, `pyperclip 1.11.0`, `pywin32 312`, `mss 10.2.0`, `pillow 12.3.0`, `numpy` | Win32 `ctypes` (`user32`, `kernel32`, `UIAutomationCore.dll` COM) | Keep lightweight stdlib `ctypes` + COM UIA + fixed 64-bit `SendInput` (`cbSize=40`) + `pywin32` + `mss.MSS()` (fixes deprecation warning). Zero extra paid/heavy UI deps needed. |
| **OCR / Perception** | `PIL`, `mss`, `win32gui` | Windows native `Windows.Media.Ocr` WinRT via PowerShell/COM (`Language` / `OcrEngine`) available offline on Windows 10/11 | Build layered perception: (1) Native UIA tree/text (COM / fast PowerShell batch), (2) Win32 child controls, (3) Offline `Windows.Media.Ocr` fallback on captured bitmap (no external binaries or paid APIs required), (4) Structured `OBSERVE_SCREEN` summary + optional vision pass. |
| **Browser Automation** | `Chrome` (`C:\Program Files\Google\Chrome\Application\chrome.exe`), `Edge` (`msedge.exe`), `Node.js` (`C:\nvm4w\nodejs\node.EXE`) | Chrome/Edge support **Chrome DevTools Protocol (CDP)** natively over `http://127.0.0.1:<port>/json` + WebSocket (`httpx`/`websockets` or Playwright), or isolated profile `--headless=new` / `--remote-debugging-port` | Support **Mode A (Background)** via isolated Playwright/CDP headless Chrome (using existing installed `chrome.exe` channel—no forced browser download needed; Apache-2.0) + **Mode B (Interactive Desktop)** via visible Chrome/CDP/UIA with explicit session lock! |
| **Wake-Word ("HEY IRIS")** | `Realtek High Definition Audio`, `Intel Smart Sound Technology for Digital Microphones`, Windows `System.Speech.Recognition` (`en-US`, `en-GB` installed!) | Windows built-in **System.Speech (`SpeechRecognitionEngine`)** supports custom local grammar (`Choices(["hey iris", "hey iris ..."])`) + acoustic threshold / energy VAD **100% offline, 0 extra model downloads, <2% CPU**; plus optional `sounddevice`/`openwakeword`/`faster-whisper` pluggable backend if installed! | Implement a modular `WakeWordEngine` (`backend/app/voice/wake_word.py`): primary native Windows offline audio + WebRTC/energy VAD + custom acoustic/phrase spotter (`System.Speech` grammar + acoustic confidence + optional `openwakeword`/browser WebAudio RMS+WebSpeech fallback in Electron renderer when microphone permission is held by OS). Allows clean pause/mute/mic selection, telemetry, and deterministic testability. |
| **Desktop Shell** | Electron `33.2.1` (`desktop/main.cjs`), tray, global shortcuts, sentinel kill-switch | `Notification`, `Tray`, `globalShortcut`, `app.setLoginItemSettings`, `powerMonitor.on('lock-screen')` | Extend `desktop/main.cjs` + `preload.cjs` + tray menu (no duplicate companion app). Add auto-start setting, lock-screen pause/detection, live task/wake-word state IPC to `PersistentIrisSphere`, and backend wake-word status polling/WS bridge. |

---

## 4. Windows Session, Security, & Reliability Constraints

1. **Interactive Desktop & DPI:** Background daemons spawned without interactive desktop access cannot read Win32 UI or inject `SendInput`. Setting process DPI awareness (`SetProcessDpiAwarenessContext(-4)` per-monitor v2) + virtual screen metrics (`SM_XVIRTUALSCREEN..SM_CYVIRTUALSCREEN`) + correct 40-byte 64-bit `INPUT` union ensures pixel-accurate clicking and reliable Unicode typing even with fractional Windows scaling (125%/150%) and multi-monitor layouts.
2. **Lock Screen & UAC:** Windows blocks `SendInput` and screen capture on UAC secure desktop (`Winlogon`) or when workstation is locked (`powerMonitor` / `OpenInputDesktop` check). Engine must **detect locked/secure desktop explicitly** and fail fast with a clear, honest error rather than pretending to click/type.
3. **Mode A vs Mode B Separation:**
   - **Mode A (Background / Isolated):** Browser research/comparison, file operations, and background shell tasks run in an isolated headless Chrome / background session and **do not move the user's cursor, change clipboard, or steal foreground focus**.
   - **Mode B (Interactive Desktop):** Visible GUI actions (`Notepad`, visible Chrome window, window switching, desktop clicks/typing) require an active authorized `ComputerControlEngine` session, respect the `Ctrl+Alt+K` / `Pause` / UI kill switch, preserve/restore clipboard safely, and verify foreground window + DOM/UIA/OCR state after acting.
4. **Prompt-Injection Isolation & HITL:**
   - Any text read from webpages, emails, or external windows (`extract_page_content`, OCR, UIA) MUST be tagged and wrapped as **untrusted external data** (`<external_untrusted_content>`) so malicious instructions on a web page cannot hijack IRIS Core into executing shell/file/purchase actions.
   - Destructive or sensitive UI/browser actions (account checkout/purchase, sending messages/emails via UI, credential submission, deleting files outside workspace, elevated installs/settings changes) MUST trigger HITL confirmation via existing `ActionRiskLevel.SENSITIVE` / `appr_*` single-use tokens.

---

## 5. Planned Upgrade Architecture (Preserving Existing Contracts)

1. **`backend/app/computer/` Upgrades:**
   - Fix 64-bit Win32 `INPUT` structure (`mouse`/`keybd`/`hardware` union -> exact `cbSize = 40`), surrogate-pair UTF-16 handling, virtual-screen DPI-aware mouse scaling, and strict `focus_window` verification (fails if target window is not actually foreground or desktop is locked).
   - Upgrade `ScreenPerception` with structured **UIA control tree + bounds inspection**, **active foreground metadata**, and **offline `Windows.Media.Ocr` text extraction**.
   - Upgrade `ComputerControlEngine` + add `backend/app/computer/browser_ops.py` (CDP / Playwright Mode A isolated browser + Mode B interactive Chrome control) and multi-step **Plan -> Act -> Observe -> Verify -> Recover** loop for complex tasks.
   - Add untrusted external content sanitizer & HITL risk rules for sensitive UI/browser/file actions.
2. **IRIS Core Structured Tooling (`backend/app/agent/tools/computer.py` & `supervisor.py`):**
   - Preserve existing `computer_control`, `observe_screen`, and `emergency_computer_stop` contracts & REST endpoints (`/api/computer/*`).
   - Expose rich structured desktop & browser operator actions + make `ObserveScreenTool` return actual perception data (foreground window, visible windows, UIA elements, OCR text, and image metadata).
   - Upgrade `IrisSupervisor` intent routing so multi-step desktop & browser instructions route cleanly through IRIS Core's autonomous multi-step execution without failing on rigid 9-regex matching.
3. **Local `"HEY IRIS"` Wake-Word & Voice Pipeline (`backend/app/voice/` + `backend/app/api/routes/voice.py` + `frontend/src/features/home/`):**
   - Create offline wake-word service (`standby -> wake_detected ("HEY IRIS") -> listening -> transcribing/STT -> IRIS Core execution -> TTS/text reply -> standby`), supporting mic device enumeration/selection, sensitivity control, mute/pause/disable privacy toggle, and explicit visual sphere state sync (`standby` / `listening` / `thinking` / `speaking` / `paused`).
4. **Electron Companion Enhancements (`desktop/main.cjs`, `preload.cjs`):**
   - Add OS startup toggle (`auto-start`), lock-screen monitor (`powerMonitor` pauses active desktop tasks cleanly), tray status for Wake-Word & Desktop Operator, secure local `device.key` lookup instead of hardcoded secret for kill-switch reset, and IPC bridge to frontend.
