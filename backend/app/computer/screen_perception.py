"""Screen observation, window inspection, and desktop perception engine."""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import hashlib
import io
import os
import time
from typing import Any

try:
    import mss
except Exception:  # pragma: no cover - optional on serverless/non-desktop hosts
    mss = None  # type: ignore[assignment]

try:
    from PIL import Image, ImageGrab
except Exception:  # pragma: no cover - optional on headless/serverless hosts
    Image = None  # type: ignore[assignment]
    ImageGrab = None  # type: ignore[assignment]

try:
    import win32con
    import win32gui
except Exception:  # pragma: no cover - Windows-only pywin32
    win32con = None  # type: ignore[assignment]
    win32gui = None  # type: ignore[assignment]

from app.computer.native_ops import NativeOps, ensure_dpi_aware, ensure_interactive_desktop, is_desktop_locked
from app.computer.security import sanitize_untrusted_text
from app.core.logging import get_logger

logger = get_logger("iris.computer.screen_perception")

user32 = getattr(ctypes, "windll", None).user32 if hasattr(ctypes, "windll") else None


class ScreenPerception:
    """Provides high-performance screen capture and window inspection primitives."""

    @staticmethod
    def capture_screenshot(
        output_path: str | None = None,
        max_width: int = 1920,
        monitor_index: int = 1,
        quality: int = 85,
    ) -> dict[str, Any]:
        """Capture the visible Windows desktop display as a base64-encoded JPEG image."""
        ensure_interactive_desktop()
        if isinstance(output_path, int):
            max_width = output_path
            output_path = None
        elif isinstance(max_width, str):
            output_path = max_width
            max_width = 1920

        try:
            with mss.MSS() as sct:
                monitors = sct.monitors
                mon = monitors[monitor_index] if monitor_index < len(monitors) else monitors[0]
                sct_img = sct.grab(mon)

                img = Image.frombytes("RGB", sct_img.size, sct_img.bgra, "raw", "BGRX")
                orig_w, orig_h = img.size

                if orig_w > max_width:
                    scale = max_width / float(orig_w)
                    new_h = max(1, int(orig_h * scale))
                    img = img.resize((max_width, new_h), Image.Resampling.LANCZOS)

                if output_path:
                    from pathlib import Path
                    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
                    img.save(output_path, format="JPEG" if not output_path.endswith(".png") else "PNG", quality=quality)

                buffer = io.BytesIO()
                img.save(buffer, format="JPEG", quality=quality, optimize=True)
                raw_bytes = buffer.getvalue()
                b64 = base64.b64encode(raw_bytes).decode("utf-8")

                return {
                    "success": True,
                    "image_base64": b64,
                    "mime_type": "image/jpeg",
                    "width": img.width,
                    "height": img.height,
                    "original_width": orig_w,
                    "original_height": orig_h,
                    "bytes_count": len(raw_bytes),
                    "monitor_count": len(monitors) - 1,
                    "output_path": output_path,
                }
        except Exception as exc:
            logger.error("Screen capture failed: %s", exc)
            return {"success": False, "error": f"Screen capture error: {exc}"}

    capture_desktop = capture_screenshot

    @staticmethod
    def capture_live_frame_jpeg(
        max_dim: int = 1024,
        quality: int = 72,
    ) -> tuple[bytes, str, dict[str, Any]]:
        """Capture primary monitor in RAM as a compact JPEG for Gemini Live Smart Vision (<35ms, 0 disk I/O).

        Returns `(jpeg_bytes, frame_hash, metadata)`.
        """
        t0 = time.perf_counter()
        if mss is None or Image is None:
            return b"", "", {"error": "mss or Pillow unavailable"}
        if is_desktop_locked():
            return b"", "", {"error": "Workstation is locked"}

        ensure_interactive_desktop()
        active_win = NativeOps.get_active_window() if os.name == "nt" else {}
        win_title = str(active_win.get("title") or "")
        proc_name = str(active_win.get("process_name") or "")

        try:
            with mss.MSS() as sct:
                monitors = sct.monitors
                mon = monitors[1] if len(monitors) > 1 else monitors[0]
                sct_img = sct.grab(mon)

            img = Image.frombytes("RGB", sct_img.size, sct_img.bgra, "raw", "BGRX")
            orig_w, orig_h = img.size

            # Downscale preserving aspect ratio so max(w, h) <= max_dim
            longest = max(orig_w, orig_h)
            if max_dim > 0 and longest > max_dim:
                scale = max_dim / float(longest)
                new_w = max(1, int(round(orig_w * scale)))
                new_h = max(1, int(round(orig_h * scale)))
                img = img.resize((new_w, new_h), Image.Resampling.BILINEAR)

            # Fast lightweight perceptual-ish hash over a 32x18 downsampled thumbnail (sub-ms)
            thumb = img.resize((32, 18), Image.Resampling.NEAREST)
            frame_hash = hashlib.blake2b(thumb.tobytes(), digest_size=12).hexdigest()

            buffer = io.BytesIO()
            img.save(buffer, format="JPEG", quality=quality, optimize=False)
            jpeg_bytes = buffer.getvalue()
            capture_ms = round((time.perf_counter() - t0) * 1000.0, 1)

            return (
                jpeg_bytes,
                frame_hash,
                {
                    "width": img.width,
                    "height": img.height,
                    "original_width": orig_w,
                    "original_height": orig_h,
                    "bytes": len(jpeg_bytes),
                    "capture_ms": capture_ms,
                    "window_title": win_title,
                    "process_name": proc_name,
                },
            )
        except Exception as exc:
            logger.debug("Live vision frame capture failed: %s", exc)
            return b"", "", {"error": str(exc), "capture_ms": round((time.perf_counter() - t0) * 1000.0, 1)}

    @staticmethod
    def capture_window_screenshot(
        hwnd_or_title: int | str,
        quality: int = 85,
        output_path: str | None = None,
    ) -> dict[str, Any]:
        """Capture a screenshot bounded strictly to a specific application window."""
        ensure_interactive_desktop()
        win = NativeOps.find_window(hwnd_or_title) if isinstance(hwnd_or_title, str) else {"hwnd": int(hwnd_or_title)}
        if not win or not win.get("hwnd"):
            return {"success": False, "error": f"Window not found: {hwnd_or_title}"}

        hwnd = win["hwnd"]
        try:
            rect = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            bbox = (rect.left, rect.top, rect.right, rect.bottom)
            if rect.right <= rect.left or rect.bottom <= rect.top:
                return {"success": False, "error": "Window has non-positive geometry"}

            img = ImageGrab.grab(bbox=bbox)
            if output_path:
                img.save(output_path, format="JPEG" if not output_path.endswith(".png") else "PNG", quality=quality)

            buffer = io.BytesIO()
            img.convert("RGB").save(buffer, format="JPEG", quality=quality)
            raw_bytes = buffer.getvalue()
            b64 = base64.b64encode(raw_bytes).decode("utf-8")

            return {
                "success": True,
                "hwnd": hwnd,
                "title": win.get("title", ""),
                "image_base64": b64,
                "mime_type": "image/jpeg",
                "width": img.width,
                "height": img.height,
                "output_path": output_path,
            }
        except Exception as exc:
            return {"success": False, "error": f"Failed to capture window {hwnd}: {exc}"}

    capture_window = capture_window_screenshot

    @staticmethod
    def read_window_text(hwnd_or_title: int | str) -> dict[str, Any]:
        """Inspect and extract visible text from a window's controls and child elements."""
        win = NativeOps.find_window(hwnd_or_title) if isinstance(hwnd_or_title, str) else {"hwnd": int(hwnd_or_title)}
        if not win or not win.get("hwnd"):
            return {"success": False, "error": f"Window not found: {hwnd_or_title}"}

        hwnd = win["hwnd"]
        found_texts: list[str] = []

        def enum_child(child_hwnd: int, lparam: int) -> bool:
            # Check length via WM_GETTEXTLENGTH
            length = win32gui.SendMessage(child_hwnd, win32con.WM_GETTEXTLENGTH, 0, 0)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 2)
                user32.SendMessageW(child_hwnd, win32con.WM_GETTEXT, length + 1, ctypes.byref(buf))
                txt = buf.value.strip()
                if txt and txt not in found_texts:
                    found_texts.append(txt)
            else:
                txt = win32gui.GetWindowText(child_hwnd).strip()
                if txt and txt not in found_texts:
                    found_texts.append(txt)
            return True

        try:
            win32gui.EnumChildWindows(hwnd, enum_child, 0)
        except Exception:
            pass

        return {
            "success": True,
            "hwnd": hwnd,
            "title": win.get("title", ""),
            "extracted_texts": found_texts,
            "full_text": "\n".join(found_texts),
        }

    @staticmethod
    def _verify_via_uia(hwnd: int, expected_snippet: str) -> bool:
        """Inspect window elements via Windows UI Automation without touching clipboard or cursor selection."""
        if os.name != "nt" or not hwnd:
            return False
        res = ScreenPerception.inspect_ui_tree(hwnd, max_elements=60, query=expected_snippet)
        if not res.get("success"):
            return False
        needle = (expected_snippet or "").strip().lower()
        if needle and needle in (res.get("extracted_text") or "").lower():
            return True
        for el in res.get("elements") or []:
            if needle in str(el.get("value") or "").lower() or needle in str(el.get("name") or "").lower():
                return True
        return False

    @staticmethod
    def verify_window_text_contains(hwnd_or_title: int | str, expected_snippet: str) -> dict[str, Any]:
        """Verify whether an application window contains an expected text substring.

        Uses non-invasive methods exclusively: child control inspection, UI Automation
        Text/Value patterns, window title checks, and offline OCR.
        """
        win = NativeOps.find_window(hwnd_or_title) if isinstance(hwnd_or_title, str) else None
        if win is None and isinstance(hwnd_or_title, int):
            buf = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(int(hwnd_or_title), buf, 512)
            win = {"hwnd": int(hwnd_or_title), "title": buf.value.strip()}
        if not win or not win.get("hwnd"):
            return {"success": False, "verified": False, "error": f"Window '{hwnd_or_title}' not found"}

        hwnd = win["hwnd"]
        expected = expected_snippet.strip().lower()

        # 1. Child control inspection via WM_GETTEXT
        res = ScreenPerception.read_window_text(hwnd)
        full_text = res.get("full_text", "").lower()
        if expected in full_text:
            return {
                "success": True,
                "verified": True,
                "method": "child_controls_inspection",
                "matched_text": expected_snippet,
                "hwnd": hwnd,
                "title": win.get("title"),
            }

        # 2. Window title check
        if expected in win.get("title", "").lower():
            return {
                "success": True,
                "verified": True,
                "method": "window_title",
                "matched_text": expected_snippet,
                "hwnd": hwnd,
                "title": win.get("title"),
            }

        # 3. Non-invasive UI Automation inspection (reads TextPattern / ValuePattern in-place)
        if ScreenPerception._verify_via_uia(hwnd, expected_snippet):
            return {
                "success": True,
                "verified": True,
                "method": "ui_automation_inspection",
                "matched_text": expected_snippet,
                "hwnd": hwnd,
                "title": win.get("title"),
            }

        # 4. Offline Windows.Media.Ocr fallback on window screenshot
        ocr_res = ScreenPerception.extract_ocr_text(hwnd)
        ocr_text = (ocr_res.get("text") or "").lower()
        if expected and expected in ocr_text:
            return {
                "success": True,
                "verified": True,
                "method": "windows_ocr_inspection",
                "matched_text": expected_snippet,
                "hwnd": hwnd,
                "title": win.get("title"),
            }

        return {
            "success": True,
            "verified": False,
            "error": f"Text '{expected_snippet}' was not confirmed in window '{win.get('title')}'",
            "hwnd": hwnd,
        }

    @staticmethod
    def _run_ps_encoded(script: str, timeout: float = 6.0) -> tuple[int, str, str]:
        """Run a UTF-16LE base64-encoded PowerShell snippet without shell-quoting hazards."""
        import base64
        import subprocess

        enc = base64.b64encode(script.encode("utf-16le")).decode("ascii")
        res = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return res.returncode, (res.stdout or "").strip(), (res.stderr or "").strip()

    @staticmethod
    def inspect_ui_tree(
        hwnd_or_title: int | str | None = None,
        max_elements: int = 80,
        query: str | None = None,
    ) -> dict[str, Any]:
        """Inspect UI Automation tree (elements, control types, bounds, values) for a window."""
        if os.name != "nt":
            return {"success": False, "elements": [], "error": "Windows UIA requires Windows host."}
        if is_desktop_locked():
            return {"success": False, "elements": [], "error": "Workstation is locked."}
        ensure_dpi_aware()
        ensure_interactive_desktop()

        if hwnd_or_title is None:
            win = NativeOps.get_active_window()
        elif isinstance(hwnd_or_title, str):
            win = NativeOps.find_window(hwnd_or_title) or {}
        else:
            win = {"hwnd": int(hwnd_or_title), "title": ""}

        hwnd = int(win.get("hwnd") or 0)
        if not hwnd:
            return {"success": False, "elements": [], "error": f"Window not found: {hwnd_or_title}"}

        q_filter = (query or "").strip().lower().replace("'", "''")
        ps_script = f"""
$OutputEncoding = [Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName UIAutomationClient -ErrorAction SilentlyContinue
Add-Type -AssemblyName UIAutomationTypes -ErrorAction SilentlyContinue
$items = New-Object System.Collections.Generic.List[object]
$texts = New-Object System.Collections.Generic.List[string]
try {{
    $root = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]{hwnd})
    if ($root) {{
        $cond = [System.Windows.Automation.Condition]::TrueCondition
        $desc = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
        foreach ($el in $desc) {{
            if ($items.Count -ge {int(max_elements)}) {{ break }}
            try {{
                $c = $el.Current
                $name = [string]$c.Name
                $aid = [string]$c.AutomationId
                $ctype = [string]$c.ControlType.ProgrammaticName
                $isPwd = [bool]$c.IsPassword
                $isSensitiveName = ($name -match '(?i)\b(password|passcode|pin|otp|cvv|secret)\b') -or ($aid -match '(?i)\b(password|passcode|pin|otp|cvv|secret)\b')
                $rect = $c.BoundingRectangle
                if ($rect.IsEmpty -or [double]::IsNaN($rect.Left) -or [double]::IsInfinity($rect.Left) -or [double]::IsNaN($rect.Width) -or [double]::IsInfinity($rect.Width) -or $rect.Width -le 0 -or $rect.Height -le 0) {{ continue }}
                $val = ""
                if (-not $isPwd -and -not $isSensitiveName) {{
                    try {{
                        $tp = $el.GetCurrentPattern([System.Windows.Automation.TextPattern]::Pattern)
                        if ($tp) {{
                            $t = [string]$tp.DocumentRange.GetText(4000)
                            if ($t) {{
                                $val = $t
                                $texts.Add($t)
                            }}
                        }}
                    }} catch {{}}
                    if (-not $val) {{
                        try {{
                            $vp = $el.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
                            if ($vp) {{
                                $v = [string]$vp.Current.Value
                                if ($v) {{
                                    $val = $v
                                    $texts.Add($v)
                                }}
                            }}
                        }} catch {{}}
                    }}
                }}
                $q = '{q_filter}'
                if ($q -and -not ($name.ToLower().Contains($q) -or $aid.ToLower().Contains($q) -or $val.ToLower().Contains($q) -or $ctype.ToLower().Contains($q))) {{
                    continue
                }}
                if (-not $name -and -not $aid -and -not $val) {{ continue }}
                $cx = [int]($rect.Left + ($rect.Width / 2))
                $cy = [int]($rect.Top + ($rect.Height / 2))
                $items.Add([pscustomobject]@{{
                    name = $name
                    automation_id = $aid
                    control_type = $ctype
                    is_enabled = [bool]$c.IsEnabled
                    is_password = $isPwd
                    value = $val
                    rect = @{{
                        left = [int]$rect.Left
                        top = [int]$rect.Top
                        width = [int]$rect.Width
                        height = [int]$rect.Height
                        center_x = $cx
                        center_y = $cy
                    }}
                }})
            }} catch {{}}
        }}
    }}
}} catch {{}}
[pscustomobject]@{{
    elements = $items
    extracted_text = ($texts -join "`n")
}} | ConvertTo-Json -Depth 5 -Compress
"""
        import json

        try:
            rc, out, err = ScreenPerception._run_ps_encoded(ps_script, timeout=7.0)
            if not out:
                return {"success": True, "hwnd": hwnd, "title": win.get("title", ""), "elements": [], "extracted_text": ""}
            parsed = json.loads(out)
            elements = parsed.get("elements") or []
            if isinstance(elements, dict):
                elements = [elements]
            extracted = (parsed.get("extracted_text") or "").strip()
            return {
                "success": True,
                "hwnd": hwnd,
                "title": win.get("title", ""),
                "element_count": len(elements),
                "elements": elements,
                "extracted_text": extracted,
                "safe_text": sanitize_untrusted_text(f"uia:{win.get('title', hwnd)}", extracted),
            }
        except Exception as exc:
            logger.debug("inspect_ui_tree failed: %s", exc)
            return {"success": False, "hwnd": hwnd, "elements": [], "error": str(exc)}

    @staticmethod
    def get_focused_uia_element() -> dict[str, Any] | None:
        """Inspect currently focused Windows UIA element metadata (including IsPassword)."""
        if os.name != "nt" or is_desktop_locked():
            return None
        ps_script = """
$OutputEncoding = [Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName UIAutomationClient -ErrorAction SilentlyContinue
Add-Type -AssemblyName UIAutomationTypes -ErrorAction SilentlyContinue
try {
    $el = [System.Windows.Automation.AutomationElement]::FocusedElement
    if ($el) {
        $c = $el.Current
        [pscustomobject]@{
            name = [string]$c.Name
            automation_id = [string]$c.AutomationId
            control_type = [string]$c.ControlType.ProgrammaticName
            is_password = [bool]$c.IsPassword
        } | ConvertTo-Json -Compress
    }
} catch {}
"""
        import json

        try:
            _rc, out, _err = ScreenPerception._run_ps_encoded(ps_script, timeout=3.0)
            if not out:
                return None
            data = json.loads(out)
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    @staticmethod
    def extract_ocr_text(
        hwnd_or_title: int | str | None = None,
        image_path: str | None = None,
    ) -> dict[str, Any]:
        """Extract visible on-screen text offline using Windows.Media.Ocr (WinRT)."""
        if os.name != "nt":
            return {"success": False, "text": "", "error": "Windows OCR requires Windows host."}
        if is_desktop_locked() and not image_path:
            return {"success": False, "text": "", "error": "Workstation is locked."}

        import tempfile

        temp_created = False
        target_path = image_path
        if not target_path:
            tmp = tempfile.NamedTemporaryFile(prefix="iris_ocr_", suffix=".png", delete=False)
            target_path = tmp.name
            tmp.close()
            temp_created = True
            cap = (
                ScreenPerception.capture_window_screenshot(hwnd_or_title, quality=95, output_path=target_path)
                if hwnd_or_title is not None
                else ScreenPerception.capture_screenshot(output_path=target_path, max_width=2560, quality=95)
            )
            if not cap.get("success"):
                try:
                    os.unlink(target_path)
                except OSError:
                    pass
                return {"success": False, "text": "", "error": cap.get("error", "Capture failed")}

        safe_path = str(target_path).replace("'", "''")
        ps_script = f"""
$OutputEncoding = [Console]::OutputEncoding = [Text.Encoding]::UTF8
try {{
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    $asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {{ $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' }})[0]
    function Await($op, $type) {{
        $netTask = $asTaskGeneric.MakeGenericMethod($type).Invoke($null, @($op))
        $netTask.Wait(-1) | Out-Null
        return $netTask.Result
    }}
    [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime] | Out-Null
    [Windows.Storage.Streams.IRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime] | Out-Null
    [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime] | Out-Null
    [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType=WindowsRuntime] | Out-Null
    [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
    $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync('{safe_path}')) ([Windows.Storage.StorageFile])
    $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
    $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
    if (-not $engine) {{
        $lang = [Windows.Globalization.Language]::new('en-US')
        $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
    }}
    if ($engine) {{
        $res = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
        Write-Output $res.Text
    }}
}} catch {{
    Write-Error $_.Exception.Message
}}
"""
        try:
            rc, out, err = ScreenPerception._run_ps_encoded(ps_script, timeout=8.0)
            text = out.strip()
            return {
                "success": bool(rc == 0 or text),
                "text": text,
                "safe_text": sanitize_untrusted_text("screen_ocr", text),
                "error": err if (not text and rc != 0) else None,
            }
        except Exception as exc:
            return {"success": False, "text": "", "error": str(exc)}
        finally:
            if temp_created and target_path:
                try:
                    os.unlink(target_path)
                except OSError:
                    pass

    @staticmethod
    def observe_rich(hwnd_or_title: int | str | None = None, include_ocr: bool = True) -> dict[str, Any]:
        """Capture structured desktop perception: foreground window, windows list, UIA elements, OCR, and screenshot."""
        if is_desktop_locked():
            return {"success": False, "locked": True, "error": "Workstation is locked."}
        active = NativeOps.get_active_window()
        wins = NativeOps.list_windows(visible_only=True)
        target = hwnd_or_title if hwnd_or_title is not None else active.get("hwnd")
        uia = ScreenPerception.inspect_ui_tree(target, max_elements=50) if target else {"elements": [], "extracted_text": ""}
        shot = ScreenPerception.capture_screenshot(max_width=1440)
        ocr = ScreenPerception.extract_ocr_text(hwnd_or_title) if include_ocr else {"text": ""}
        ocr_text = (ocr.get("text") or "").strip()
        uia_text = (uia.get("extracted_text") or "").strip()
        combined_text = "\n".join(part for part in (uia_text, ocr_text) if part)
        return {
            "success": bool(shot.get("success") or active.get("success") or uia.get("success")),
            "active_window": active,
            "windows": [{"hwnd": w["hwnd"], "title": w["title"], "pid": w["pid"], "is_minimized": w["is_minimized"]} for w in wins[:20]],
            "ui_elements": uia.get("elements", [])[:40],
            "uia_text": uia_text[:3000],
            "ocr_text": ocr_text[:3000],
            "safe_untrusted_text": sanitize_untrusted_text("desktop_perception", combined_text),
            "screenshot": {
                "width": shot.get("width"),
                "height": shot.get("height"),
                "original_width": shot.get("original_width"),
                "original_height": shot.get("original_height"),
                "mime_type": shot.get("mime_type"),
                "bytes_count": shot.get("bytes_count"),
            },
        }


capture_live_frame_jpeg = ScreenPerception.capture_live_frame_jpeg
