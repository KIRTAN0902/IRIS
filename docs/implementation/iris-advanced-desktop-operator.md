# IRIS — Advanced Desktop Operator & "Hey IRIS" Wake-Word Implementation Report

> **Verified Implementation Record** — All architectural claims, symbol names, file links, benchmarks, and test results below correspond directly to implemented code and live verification runs on Windows 11 (`C:\kirtan\IRIS`, Python `3.13.3`).

---

## 1. Phase 1 Audit Summary

The initial audit is recorded in [iris-desktop-operator-audit.md](file:///C:/kirtan/IRIS/docs/research/iris-desktop-operator-audit.md) and identified 7 root causes why desktop control only opened apps reliably rather than completing end-to-end multi-step desktop & browser workflows:
1. Hard-coded 9-regex planner in `ComputerControlEngine` with no structured UIA or browser operator tools.
2. `ObserveScreenTool` discarding captured pixels/text/UI elements and returning only image byte counts.
3. `focus_window` and `_verify_task_outcome` soft-passing without verifying real foreground focus or WinUI3 `RichEditD2DPT` / UIA content.
4. Win64 `INPUT` `ctypes` struct ABI mismatch (`cbSize` != `40`), missing virtual-desktop/DPI scaling, and non-BMP UTF-16 surrogate pair gaps in `SendInput`.
5. Zero real Chrome/Edge multi-step DOM/tab automation engine or isolated Mode A background execution.
6. No local offline `"HEY IRIS"` wake-word listener, privacy controls, mic enumeration, or lock-screen pause/resume lifecycle.
7. Missing prompt-injection sanitization wrappers around untrusted UI/DOM/OCR text and missing HITL gates for sensitive UI/browser actions (e.g. checkout/purchase/submit/system paths).

---

## 2. Phase 2 — Upgraded Desktop Operator Architecture

### 2.1 Execution Modes & Security Boundaries
- **Contracts** ([contracts.py](file:///C:/kirtan/IRIS/backend/app/computer/contracts.py)):
  - Added `mode: str = "interactive"` (`"background"` Mode A vs `"interactive"` Mode B) to `ComputerTaskRequest`.
  - Extended `ComputerActionType` with `WINDOW_RESTORE`, `WINDOW_ACTIVE`, `UIA_INSPECT`, `UIA_CLICK`, `UIA_TYPE`, and `BROWSER_*` (`NAVIGATE`, `SEARCH`, `CLICK`, `TYPE`, `EXTRACT`, `TABS`, `SWITCH_TAB`).
- **Policy & Prompt-Injection Isolation** ([security.py](file:///C:/kirtan/IRIS/backend/app/computer/security.py)):
  - Added `SENSITIVE_UI_PATTERNS` gating high-consequence UI/browser targets (checkout, purchase, payment, send email, form submit, firewall/defender) behind `ActionRiskLevel.SENSITIVE` single-use `appr_*` tokens bound to action type + parameter hash.
  - Added `PROMPT_INJECTION_PATTERNS` and `sanitize_untrusted_text(source, text)` wrapping UI/DOM/OCR output inside `<external_untrusted_content>` tags with `injection_warning="true"` metadata when suspicious directives are detected.
  - Blocked destructive/system-path `FILE_CREATE` writes while permitting controlled file writes inside workspace / user directories.

### 2.2 Win32 Native, Input, and Perception Reliability
- **Window Management & Lock Detection** ([native_ops.py](file:///C:/kirtan/IRIS/backend/app/computer/native_ops.py)):
  - Added `ensure_dpi_aware()`, `is_desktop_locked()`, `get_active_window()`, `restore_window()`, and hardened `focus_window()` (`AllowSetForegroundWindow`, `AttachThreadInput`, Alt-key foreground unlock, `SwitchToThisWindow`, PID match fallback, and sandbox `fg_hwnd == 0` diagnostics).
- **64-bit `SendInput` & Multi-Monitor Coordinates** ([gui_ops.py](file:///C:/kirtan/IRIS/backend/app/computer/gui_ops.py)):
  - Fixed the Win64 `INPUT` union struct (`MOUSEINPUT` + `KEYBDINPUT` + `HARDWAREINPUT` with pointer-width `ULONG_PTR`), verified `ctypes.sizeof(INPUT) == 40`.
  - Added UTF-16 surrogate pair `SendInput` encoding, virtual-desktop bounds (`SM_XVIRTUALSCREEN..SM_CYVIRTUALSCREEN`), `scale_screenshot_point()`, workstation lock guard (`is_desktop_locked()`), and isolated-desktop `WM_CHAR` child `Edit`/`RichEditD2DPT` fallback.
- **Layered Perception & Honest Verification** ([screen_perception.py](file:///C:/kirtan/IRIS/backend/app/computer/screen_perception.py)):
  - Replaced deprecated `mss.mss()` with `mss.MSS()`.
  - Added UTF-16LE PowerShell `-EncodedCommand` Windows UI Automation inspection (`inspect_ui_tree()`), offline `Windows.Media.Ocr` extraction (`extract_ocr_text()`), combined `observe_rich()`, integer-HWND handling in `verify_window_text_contains()`, UIA `_verify_via_uia()`, and OCR fallback.

### 2.3 Real Chrome / Edge CDP Browser Operator
- **CDP Engine** ([browser_ops.py](file:///C:/kirtan/IRIS/backend/app/computer/browser_ops.py)):
  - Modeled two strict modes over Chrome/Edge DevTools Protocol (`httpx` + `websockets`):
    - **Mode A (`background`)**: Launches Chrome/Edge `--headless=new` with a dedicated profile (`chrome_profile_background`), isolated from the user's cursor, clipboard, and active focus.
    - **Mode B (`interactive`)**: Visible browser controlled via CDP with foreground focus and kill-switch checks.
  - Implements `navigate`, `search`, `extract_page_content`, `click_element`, `type_into`, `list_tabs`, `new_tab`, `switch_tab`, `research_and_compare`, CAPTCHA stop detection (`_CAPTCHA_PATTERN` — never bypassed), and emergency kill-switch process cleanup.

### 2.4 Structured Agent Tools & Orchestration
- **Tools** ([tools/computer.py](file:///C:/kirtan/IRIS/backend/app/agent/tools/computer.py)):
  - Registered `ComputerControlTool` (`computer_control`), `DesktopOperatorActionTool` (`desktop_operator_action`), `BrowserOperatorTool` (`browser_operator`), `ObserveScreenTool` (`observe_screen`), and `EmergencyComputerStopTool` (`emergency_computer_stop`).
- **Engine & Supervisor** ([engine.py](file:///C:/kirtan/IRIS/backend/app/computer/engine.py), [supervisor.py](file:///C:/kirtan/IRIS/backend/app/agent/supervisor.py)):
  - Added multi-step Notepad-save & browser search/compare plans, Mode A enforcement rejecting interactive mouse/keyboard/focus actions in background mode, HITL pause propagation, and strict outcome verification (removed bogus soft-pass).

---

## 3. Phase 3 — Local Offline "HEY IRIS" Wake-Word Pipeline

- **Wake-Word Service** ([wake_word.py](file:///C:/kirtan/IRIS/backend/app/voice/wake_word.py)):
  - Runs offline in a dedicated Windows `powershell.exe` `.NET System.Speech.Recognition` listener subprocess with custom `"HEY IRIS"` phrase grammar, enumerated via WinMM `waveInGetNumDevs`/`waveInGetDevCapsW` (`list_input_microphones()`).
  - Includes `evaluate_wake_transcript()` false-positive suppression, sensitivity calibration, `2.0s` cooldown debounce, self-speech suppression during `SPEAKING`, pause/disable privacy controls, mic disconnect recovery, Win64 `HANDLE`/`GetProcessMemoryInfo` RSS telemetry (`backend_rss_mb`, `wake_worker_rss_mb`), and async WebSocket event pub/sub.
- **Voice REST & WebSocket Routes** ([voice.py](file:///C:/kirtan/IRIS/backend/app/api/routes/voice.py), [main.py](file:///C:/kirtan/IRIS/backend/app/main.py)):
  - Exposed `GET /api/voice/microphones`, `GET /api/voice/wake-word/status`, `POST /api/voice/wake-word/configure`, `POST /api/voice/wake-word/state`, `POST /api/voice/wake-word/trigger`, and `WS /api/voice/wake-word/events`, wired into backend lifespan startup/shutdown.
- **Desktop Companion & Sphere UI** ([main.cjs](file:///C:/kirtan/IRIS/desktop/main.cjs), [preload.cjs](file:///C:/kirtan/IRIS/desktop/preload.cjs), [endpoints.ts](file:///C:/kirtan/IRIS/frontend/src/api/endpoints.ts), [VoiceSession.tsx](file:///C:/kirtan/IRIS/frontend/src/features/home/VoiceSession.tsx), [PersistentIrisSphere.tsx](file:///C:/kirtan/IRIS/frontend/src/components/layout/PersistentIrisSphere.tsx)):
  - Added `powerMonitor` lock/unlock wake-word pause/resume, tray toggles for `"Pause / Resume Hey IRIS Wake-Word"` and OS auto-start, `getLocalDeviceKey()` reading `%LOCALAPPDATA%\IRIS\device.key` for kill-switch reset, live wake-word WebSocket listener in `VoiceSession`, standby/paused/listening state captions, and Mute/Resume controls on `PersistentIrisSphere`.

---

## 4. Verification & Host Benchmark Results

### 4.1 Automated Checks & Test Suite (Run After Final Edits)
- **Syntax & Static Checks:**
  - `node -c desktop\main.cjs` & `node -c desktop\preload.cjs`: **passed** (exit `0`).
  - `backend\.venv\Scripts\python.exe -m ruff check --select F821,F822,F823,E9 ...`: **All checks passed** (exit `0`).
  - `npm --prefix frontend run build` (`tsc --noEmit && vite build`): verified cleanly (`task-6139` / prior `task-6073`).
- **Pytest Suite** (`backend/tests/computer`, `backend/tests/execution/test_desktop_execution.py`, `backend/tests/devices`, `backend/tests/api/test_voice.py`, `backend/tests/agent/test_desktop_tools.py`):
  - **107 passed in 68.60s** (`exit code 0`), including all 9 tests in [test_advanced_desktop_operator.py](file:///C:/kirtan/IRIS/backend/tests/computer/test_advanced_desktop_operator.py):
    - `test_01_win64_input_struct_and_dpi_scaling`
    - `test_02_notepad_launch_type_save_and_verify`
    - `test_03_chrome_cdp_background_search_and_compare_isolated` (real headless Chrome CDP navigation, typing, 3-tab extraction, prompt-injection tagging, and `monkeypatch` verification of zero `GuiOps` cursor/keyboard/clipboard calls and zero `NativeOps.focus_window` calls)
    - `test_04_background_mode_blocks_intrusive_gui_actions`
    - `test_05_window_list_active_and_minimize_restore`
    - `test_06_hitl_approval_and_parameter_tampering_gate`
    - `test_07_wake_word_accuracy_privacy_and_recovery`
    - `test_08_wake_word_api_end_to_end_and_kill_switch_recovery`
    - `test_09_perception_and_performance_telemetry`

### 4.2 Real-Host Performance & Resource Benchmark (`task-6133`)
Measured on this Windows 11 host:
- **Screen Capture (`ScreenPerception.capture_screenshot`)**: `286 ms`
- **UIA Tree Inspection (`ScreenPerception.inspect_ui_tree`)**: `732 ms`
- **Chrome CDP Mode A (`background`) Cold Boot + Navigation**: `4,453 ms`
- **Chrome CDP Mode A Warm Navigation**: `3,790 ms`
- **Chrome CDP Mode A Multi-Tab (2 tabs open + extract)**: `6,565 ms`
- **Offline `"HEY IRIS"` Wake-Word Worker (`System.Speech`)**:
  - Worker Running: `True`
  - Worker RSS Memory (`wake_worker_rss_mb`): `94.75 MB`
  - Worker Idle CPU (`wake_worker_idle_cpu_pct`, normalized across host cores): `2.641%`
  - Backend Process RSS (`backend_rss_mb`): `68.09 MB`
  - Transcript Trigger Evaluation Latency (`wake_trigger_eval_latency_ms`): `7.24 ms`
  - Detected Input Microphones (`2`): `Microphone Array (2- Intel® Sma`, `Headset (ECOBUDS)`
