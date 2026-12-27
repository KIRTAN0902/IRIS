"""Chrome/Edge DevTools Protocol (CDP) Browser Operator for IRIS.

Supports two explicit execution modes:
- Mode A ('background'): Isolated headless browser session with a dedicated user-data
  directory. Never moves the user's cursor, steals foreground focus, or touches clipboard.
- Mode B ('interactive'): Visible Chrome/Edge window controlled over CDP with foreground
  focus verification and HITL kill-switch enforcement.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import socket
import subprocess
import threading
import time
from typing import Any
import urllib.parse

import httpx
try:
    from websockets.sync.client import connect as ws_connect
except Exception:  # pragma: no cover - optional when CDP browser control is unavailable
    ws_connect = None  # type: ignore[assignment]

from app.computer.security import sanitize_untrusted_text
from app.computer.session import get_secure_sentinel_dir, session_manager
from app.core.logging import get_logger

logger = get_logger("iris.computer.browser_ops")

_CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]

_CAPTCHA_PATTERN = re.compile(
    r"(?i)(unusual traffic|our systems have detected|verify you are human|"
    r"confirm this search was made by a human|complete the following challenge|"
    r"bots use duckduckgo|are you a robot|cloudflare turnstile|"
    r"enable javascript and cookies to continue|\bcaptcha\b)"
)


def find_chromium_executable() -> str | None:
    """Locate Chrome or Edge executable on the local Windows workstation."""
    for cand in _CHROME_CANDIDATES:
        if cand and os.path.isfile(cand):
            return cand
    return None


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _BrowserSession:
    """Represents a single managed Chromium CDP session (Mode A or Mode B)."""

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.port: int | None = None
        self.process: subprocess.Popen | None = None
        self.profile_dir: Path = get_secure_sentinel_dir() / f"chrome_profile_{mode}"
        self.active_target_id: str | None = None
        self._cmd_id = 0

    def is_alive(self) -> bool:
        if self.port is None:
            return False
        if self.process is not None and self.process.poll() is not None:
            return False
        try:
            r = httpx.get(f"http://127.0.0.1:{self.port}/json/version", timeout=1.2)
            return r.status_code == 200
        except Exception:
            return False

    def start(self) -> dict[str, Any]:
        if self.is_alive():
            return {"success": True, "port": self.port, "mode": self.mode}

        exe = find_chromium_executable()
        if not exe:
            return {"success": False, "error": "Neither Chrome nor Microsoft Edge was found on this machine."}

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        port = _pick_free_port()
        args = [
            exe,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={self.profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-sync",
            "--window-size=1280,860",
        ]
        if self.mode == "background":
            args.extend(["--headless=new", "--disable-gpu", "--mute-audio"])
        else:
            args.append("--new-window")

        args.append("about:blank")

        creation_flags = 0
        if os.name == "nt":
            creation_flags = subprocess.CREATE_NO_WINDOW if self.mode == "background" else subprocess.DETACHED_PROCESS

        proc = subprocess.Popen(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creation_flags,
        )
        self.process = proc
        self.port = port

        # Wait up to 8s for DevTools endpoint
        deadline = time.perf_counter() + 8.0
        while time.perf_counter() < deadline:
            if proc.poll() is not None:
                return {"success": False, "error": f"Browser exited prematurely with code {proc.returncode}"}
            try:
                r = httpx.get(f"http://127.0.0.1:{port}/json/list", timeout=1.0)
                if r.status_code == 200:
                    targets = [t for t in r.json() if t.get("type") == "page"]
                    if targets:
                        self.active_target_id = targets[0].get("id")
                    return {"success": True, "port": port, "pid": proc.pid, "mode": self.mode, "executable": exe}
            except Exception:
                pass
            time.sleep(0.15)

        self.stop()
        return {"success": False, "error": "Timed out waiting for Chrome DevTools endpoint."}

    def stop(self) -> None:
        if self.process is not None:
            try:
                self.process.terminate()
                self.process.wait(timeout=2.0)
            except Exception:
                try:
                    self.process.kill()
                except Exception:
                    pass
        self.process = None
        self.port = None
        self.active_target_id = None

    def list_targets(self) -> list[dict[str, Any]]:
        if not self.port:
            return []
        try:
            r = httpx.get(f"http://127.0.0.1:{self.port}/json/list", timeout=2.5)
            r.raise_for_status()
            return [t for t in r.json() if t.get("type") == "page"]
        except Exception:
            return []

    def _get_active_ws_url(self) -> str | None:
        targets = self.list_targets()
        if not targets:
            return None
        if self.active_target_id:
            for t in targets:
                if t.get("id") == self.active_target_id and t.get("webSocketDebuggerUrl"):
                    return str(t["webSocketDebuggerUrl"])
        for t in targets:
            if t.get("webSocketDebuggerUrl"):
                self.active_target_id = t.get("id")
                return str(t["webSocketDebuggerUrl"])
        return None

    def cdp_call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 12.0) -> dict[str, Any]:
        ws_url = self._get_active_ws_url()
        if not ws_url:
            raise RuntimeError("No active browser page target available.")
        self._cmd_id += 1
        cid = self._cmd_id
        payload = {"id": cid, "method": method, "params": params or {}}
        with ws_connect(ws_url, open_timeout=5.0, close_timeout=2.0, max_size=8 * 1024 * 1024) as ws:
            ws.send(json.dumps(payload))
            deadline = time.perf_counter() + timeout
            while time.perf_counter() < deadline:
                remaining = max(0.1, deadline - time.perf_counter())
                raw = ws.recv(timeout=remaining)
                msg = json.loads(raw)
                if msg.get("id") == cid:
                    if "error" in msg:
                        raise RuntimeError(msg["error"].get("message", "CDP error"))
                    return msg.get("result") or {}
        raise TimeoutError(f"CDP command '{method}' timed out.")

    def eval_js(self, expression: str, timeout: float = 12.0) -> Any:
        res = self.cdp_call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": True,
            },
            timeout=timeout,
        )
        if res.get("exceptionDetails"):
            detail = res["exceptionDetails"].get("text") or "JS evaluation error"
            raise RuntimeError(detail)
        return (res.get("result") or {}).get("value")


class BrowserOperator:
    """Thread-safe coordinator for Mode A (background) and Mode B (interactive) Chrome automation."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: dict[str, _BrowserSession] = {}

    def _normalize_mode(self, mode: str | None) -> str:
        m = (mode or "background").strip().lower()
        return "interactive" if m == "interactive" else "background"

    def _get_or_start(self, mode: str | None = None) -> tuple[_BrowserSession | None, str | None]:
        if session_manager.is_kill_switch_engaged:
            return None, "Emergency kill-switch engaged; browser automation aborted."
        m = self._normalize_mode(mode)
        with self._lock:
            sess = self._sessions.get(m)
            if sess is None:
                sess = _BrowserSession(m)
                self._sessions[m] = sess
            if not sess.is_alive():
                start_res = sess.start()
                if not start_res.get("success"):
                    return None, start_res.get("error", "Failed to start browser session.")
            return sess, None

    def close_all(self) -> None:
        with self._lock:
            for sess in self._sessions.values():
                sess.stop()
            self._sessions.clear()

    def navigate(self, url: str, mode: str = "background", wait_seconds: float = 1.5) -> dict[str, Any]:
        """Navigate the active tab to URL, wait for completion, and extract page snapshot."""
        clean_url = (url or "").strip()
        if not clean_url:
            return {"success": False, "error": "URL is required."}
        if not re.match(r"^(https?|file|about):", clean_url, re.IGNORECASE):
            clean_url = f"https://{clean_url}"

        sess, err = self._get_or_start(mode)
        if not sess:
            return {"success": False, "error": err}

        try:
            sess.cdp_call("Page.enable")
            sess.cdp_call("Page.navigate", {"url": clean_url}, timeout=15.0)
            deadline = time.perf_counter() + min(12.0, max(1.0, wait_seconds + 6.0))
            while time.perf_counter() < deadline:
                if session_manager.is_kill_switch_engaged:
                    return {"success": False, "error": "Aborted by emergency kill-switch."}
                state = sess.eval_js("document.readyState")
                if state in ("interactive", "complete"):
                    time.sleep(min(wait_seconds, 1.2))
                    if state == "complete":
                        break
                time.sleep(0.25)

            if sess.mode == "interactive" and sess.process is not None:
                from app.computer.native_ops import NativeOps
                NativeOps.focus_window("chrome")

            return self.extract_page_content(mode=sess.mode)
        except Exception as exc:
            return {"success": False, "error": f"Navigation failed: {exc}", "url": clean_url}

    def search(self, query: str, engine: str = "bing", mode: str = "background") -> dict[str, Any]:
        """Perform a web search and return structured organic results from the live browser page."""
        q = (query or "").strip()
        if not q:
            return {"success": False, "error": "Search query is required."}

        eng = (engine or "bing").strip().lower()
        encoded = urllib.parse.quote_plus(q)
        if eng == "google":
            url = f"https://www.google.com/search?q={encoded}&hl=en"
        elif eng == "duckduckgo":
            url = f"https://html.duckduckgo.com/html/?q={encoded}"
        else:
            eng = "bing"
            url = f"https://www.bing.com/search?q={encoded}&hl=en"

        nav = self.navigate(url, mode=mode, wait_seconds=1.5)
        if not nav.get("success"):
            return nav

        if nav.get("captcha_blocked"):
            return nav

        # Parse structured search results directly from rendered DOM
        sess, err = self._get_or_start(mode)
        if not sess:
            return {"success": False, "error": err}

        js_extract_results = r"""
(() => {
    const out = [];
    const seen = new Set();
    const unwrapBing = (href) => {
        try {
            const u = new URL(href);
            if (u.hostname.includes('bing.com') && u.pathname.startsWith('/ck/a')) {
                const rawU = u.searchParams.get('u');
                if (rawU && rawU.startsWith('a1')) {
                    const b64 = rawU.slice(2).replace(/-/g, '+').replace(/_/g, '/');
                    const decoded = atob(b64);
                    if (decoded.startsWith('http')) return decoded;
                }
            }
        } catch {}
        return href;
    };
    const pushItem = (title, rawHref, snippet) => {
        const href = unwrapBing(rawHref);
        if (!title || !href || !href.startsWith('http')) return;
        try {
            const u = new URL(href);
            if (u.hostname.includes('duckduckgo.com') && u.pathname.startsWith('/y.js')) return;
            if (u.hostname.includes('google.') && u.pathname.startsWith('/search')) return;
            if (u.hostname.includes('bing.com') && (u.pathname.startsWith('/search') || u.pathname.startsWith('/aclick'))) return;
        } catch { return; }
        if (seen.has(href)) return;
        seen.add(href);
        out.push({
            title: String(title).trim().slice(0, 180),
            url: href,
            snippet: String(snippet || '').trim().slice(0, 320),
        });
    };

    // Bing SERP selectors
    document.querySelectorAll('li.b_algo').forEach((el) => {
        const a = el.querySelector('h2 a, a');
        const sn = el.querySelector('.b_caption p, .b_algoSlug, p');
        if (a) pushItem(a.innerText || a.textContent, a.href, sn ? (sn.innerText || sn.textContent) : '');
    });

    // DuckDuckGo HTML/SERP selectors
    if (out.length === 0) {
        document.querySelectorAll('.result, article[data-testid="result"]').forEach((el) => {
            const a = el.querySelector('a.result__a, a[data-testid="result-title-a"], h2 a, a');
            const sn = el.querySelector('.result__snippet, [data-result="snippet"]');
            if (a) pushItem(a.innerText || a.textContent, a.href, sn ? (sn.innerText || sn.textContent) : '');
        });
    }

    // Google SERP selectors
    if (out.length === 0) {
        document.querySelectorAll('div.g, div[data-hveid]').forEach((el) => {
            const h3 = el.querySelector('h3');
            const a = h3 ? h3.closest('a') : el.querySelector('a');
            const sn = el.querySelector('.VwiC3b, span[data-sncf]');
            if (a && h3) pushItem(h3.innerText, a.href, sn ? sn.innerText : '');
        });
    }

    // Generic anchor fallback
    if (out.length === 0) {
        document.querySelectorAll('a[href^="http"]').forEach((a) => {
            const txt = (a.innerText || '').trim();
            if (txt.length >= 10) pushItem(txt, a.href, '');
        });
    }

    return out.slice(0, 10);
})()
"""
        try:
            results = sess.eval_js(js_extract_results) or []
            nav["query"] = q
            nav["engine"] = eng
            nav["results"] = results
            nav["result_count"] = len(results)
            return nav
        except Exception as exc:
            nav["query"] = q
            nav["results"] = []
            nav["warning"] = f"Structured result extraction partial: {exc}"
            return nav

    def extract_page_content(self, max_links: int = 20, max_chars: int = 6000, mode: str = "background") -> dict[str, Any]:
        """Extract current page URL, title, readable text, links, and CAPTCHA check."""
        sess, err = self._get_or_start(mode)
        if not sess:
            return {"success": False, "error": err}

        js = f"""
(() => {{
    const url = window.location.href || '';
    const title = document.title || '';
    const bodyText = (document.body && (document.body.innerText || document.body.textContent)) || '';
    const links = Array.from(document.querySelectorAll('a[href]'))
        .map((a, idx) => ({{
            index: idx,
            text: (a.innerText || a.getAttribute('aria-label') || '').trim().slice(0, 120),
            href: a.href,
        }}))
        .filter((x) => x.text.length > 0 && x.href && !x.href.startsWith('javascript:'))
        .slice(0, {int(max_links)});
    return {{
        url,
        title,
        text: bodyText.replace(/\\s+/g, ' ').trim().slice(0, {int(max_chars)}),
        links,
    }};
}})()
"""
        try:
            data = sess.eval_js(js) or {}
            title = str(data.get("title") or "")
            raw_text = str(data.get("text") or "")
            url = str(data.get("url") or "")
            captcha_hit = bool(_CAPTCHA_PATTERN.search(f"{title} {raw_text[:1500]}"))
            if captcha_hit:
                return {
                    "success": False,
                    "captcha_blocked": True,
                    "mode": sess.mode,
                    "url": url,
                    "title": title,
                    "error": "Target site presented a human-verification / CAPTCHA gate; IRIS stopped and will not bypass it.",
                    "safe_content": sanitize_untrusted_text(url or "browser", raw_text[:1000]),
                }
            return {
                "success": True,
                "mode": sess.mode,
                "url": url,
                "title": title,
                "text": raw_text,
                "safe_content": sanitize_untrusted_text(url or "browser", raw_text),
                "links": data.get("links") or [],
            }
        except Exception as exc:
            return {"success": False, "error": f"Failed to inspect page content: {exc}"}

    def click_element(self, target: str, mode: str = "background") -> dict[str, Any]:
        """Click an element matching CSS selector or visible link/button text in the current tab."""
        sess, err = self._get_or_start(mode)
        if not sess:
            return {"success": False, "error": err}

        target_json = json.dumps((target or "").strip())
        js = f"""
(() => {{
    const q = {target_json};
    let el = null;
    try {{ el = document.querySelector(q); }} catch {{}}
    if (!el) {{
        const low = q.toLowerCase();
        const candidates = Array.from(document.querySelectorAll('a, button, [role="button"], input[type="submit"], input[type="button"]'));
        el = candidates.find((c) => ((c.innerText || c.value || c.getAttribute('aria-label') || '').toLowerCase().includes(low)));
    }}
    if (!el) return {{ clicked: false, reason: 'Element not found: ' + q }};
    el.scrollIntoView({{ block: 'center', behavior: 'instant' }});
    el.click();
    return {{
        clicked: true,
        tag: el.tagName,
        text: (el.innerText || el.value || '').trim().slice(0, 120),
        href: el.href || null,
    }};
}})()
"""
        try:
            res = sess.eval_js(js) or {}
            if not res.get("clicked"):
                return {"success": False, "error": res.get("reason", f"Element '{target}' not found.")}
            time.sleep(1.0)
            page = self.extract_page_content(mode=sess.mode)
            page["clicked"] = res
            return page
        except Exception as exc:
            return {"success": False, "error": f"Browser click failed: {exc}"}

    def type_into(self, selector_or_label: str, text: str, submit: bool = False, mode: str = "background") -> dict[str, Any]:
        """Set text into a matching input/textarea by CSS selector, aria-label, placeholder, or name."""
        from app.computer.security import SecurityPolicyError, assert_not_password_field

        assert_not_password_field(selector=selector_or_label or "", operation="type into")

        sess, err = self._get_or_start(mode)
        if not sess:
            return {"success": False, "error": err}

        sel_json = json.dumps((selector_or_label or "").strip())
        val_json = json.dumps(text or "")
        js = f"""
(() => {{
    const q = {sel_json};
    const v = {val_json};
    let el = null;
    try {{ el = document.querySelector(q); }} catch {{}}
    if (!el) {{
        const low = q.toLowerCase();
        const inputs = Array.from(document.querySelectorAll('input, textarea, [contenteditable="true"]'));
        el = inputs.find((i) => {{
            const meta = [
                i.getAttribute('aria-label') || '',
                i.getAttribute('placeholder') || '',
                i.getAttribute('name') || '',
                i.id || '',
            ].join(' ').toLowerCase();
            return meta.includes(low);
        }}) || inputs.find((i) => i.type === 'search' || i.type === 'text');
    }}
    if (!el) return {{ ok: false, error: 'Input element not found: ' + q }};
    const elType = String(el.type || '').toLowerCase();
    const ac = String(el.getAttribute('autocomplete') || '').toLowerCase();
    const sensitiveAc = ['current-password', 'new-password', 'one-time-code', 'cc-number', 'cc-csc'];
    const metaText = [
        el.getAttribute('aria-label') || '',
        el.getAttribute('placeholder') || '',
        el.getAttribute('name') || '',
        el.id || '',
    ].join(' ').toLowerCase();
    if (
        elType === 'password' ||
        sensitiveAc.includes(ac) ||
        /\\b(password|passwd|passcode|pin|mpin|otp|cvv|cvc|secret)\\b/i.test(metaText)
    ) {{
        return {{ ok: false, security_blocked: true, error: 'Security policy refusal: cannot type into password or credential field.' }};
    }}
    el.focus();
    if (el.isContentEditable) {{
        el.textContent = v;
    }} else {{
        el.value = v;
    }}
    el.dispatchEvent(new Event('input', {{ bubbles: true }}));
    el.dispatchEvent(new Event('change', {{ bubbles: true }}));
    if ({'true' if submit else 'false'}) {{
        const form = el.closest('form');
        if (form) form.submit();
        else el.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true }}));
    }}
    return {{ ok: true, value: el.isContentEditable ? el.textContent : el.value }};
}})()
"""
        try:
            res = sess.eval_js(js) or {}
            if res.get("security_blocked"):
                raise SecurityPolicyError(res.get("error") or "Refused to type into password or credential field.")
            if not res.get("ok"):
                return {"success": False, "error": res.get("error", "Input failed")}
            if submit:
                time.sleep(1.2)
            return {
                "success": True,
                "mode": sess.mode,
                "typed_value": res.get("value"),
                "submitted": submit,
            }
        except SecurityPolicyError:
            raise
        except Exception as exc:
            return {"success": False, "error": f"Browser type failed: {exc}"}

    def list_tabs(self, mode: str = "background") -> dict[str, Any]:
        sess, err = self._get_or_start(mode)
        if not sess:
            return {"success": False, "error": err, "tabs": []}
        targets = sess.list_targets()
        return {
            "success": True,
            "mode": sess.mode,
            "tabs": [
                {
                    "index": idx,
                    "id": t.get("id"),
                    "title": t.get("title"),
                    "url": t.get("url"),
                    "active": t.get("id") == sess.active_target_id,
                }
                for idx, t in enumerate(targets)
            ],
        }

    def new_tab(self, url: str = "about:blank", mode: str = "background") -> dict[str, Any]:
        sess, err = self._get_or_start(mode)
        if not sess:
            return {"success": False, "error": err}
        try:
            target_url = urllib.parse.quote(url, safe=":/?&=#%+-._~") if url else "about:blank"
            resp = httpx.put(f"http://127.0.0.1:{sess.port}/json/new?{target_url}", timeout=4.0)
            resp.raise_for_status()
            created = resp.json()
            sess.active_target_id = created.get("id")
            if url and url != "about:blank":
                time.sleep(1.0)
                return self.extract_page_content(mode=sess.mode)
            return {"success": True, "mode": sess.mode, "tab_id": sess.active_target_id, "url": url}
        except Exception as exc:
            return {"success": False, "error": f"Failed to open new tab: {exc}"}

    def switch_tab(self, index_or_title: int | str, mode: str = "background") -> dict[str, Any]:
        sess, err = self._get_or_start(mode)
        if not sess:
            return {"success": False, "error": err}
        targets = sess.list_targets()
        chosen = None
        if isinstance(index_or_title, int) or str(index_or_title).isdigit():
            idx = int(index_or_title)
            if 0 <= idx < len(targets):
                chosen = targets[idx]
        else:
            q = str(index_or_title).lower().strip()
            for t in targets:
                if q in str(t.get("title", "")).lower() or q in str(t.get("url", "")).lower():
                    chosen = t
                    break
        if not chosen:
            return {"success": False, "error": f"No matching browser tab for '{index_or_title}'."}
        sess.active_target_id = chosen.get("id")
        try:
            httpx.get(f"http://127.0.0.1:{sess.port}/json/activate/{sess.active_target_id}", timeout=2.0)
        except Exception:
            pass
        return self.extract_page_content(mode=sess.mode)

    def research_and_compare(self, query: str, max_results: int = 3, mode: str = "background") -> dict[str, Any]:
        """Run a multi-step browser research loop: search -> open top results -> extract & compare."""
        search_res = self.search(query, engine="bing", mode=mode)
        if not search_res.get("success"):
            return search_res

        results = search_res.get("results") or []
        if not results:
            return {
                "success": True,
                "mode": self._normalize_mode(mode),
                "query": query,
                "search_url": search_res.get("url"),
                "compared_options": [],
                "safe_content": search_res.get("safe_content"),
                "note": "Search completed, though no external result links matched the DOM parser; inspect search snippet.",
            }

        compared: list[dict[str, Any]] = []
        for item in results[: max(1, min(5, max_results))]:
            if session_manager.is_kill_switch_engaged:
                return {"success": False, "error": "Aborted by emergency kill-switch."}
            href = item.get("url")
            if not href:
                continue
            tab_res = self.new_tab(href, mode=mode)
            excerpt = ""
            page_title = item.get("title") or ""
            final_url = href
            if tab_res.get("success"):
                excerpt = str(tab_res.get("text") or "")[:900]
                page_title = str(tab_res.get("title") or page_title)
                final_url = str(tab_res.get("url") or final_url)
            compared.append({
                "title": page_title,
                "url": final_url,
                "search_snippet": item.get("snippet", ""),
                "page_excerpt": excerpt,
                "safe_excerpt": sanitize_untrusted_text(final_url, excerpt, max_chars=900),
            })

        return {
            "success": True,
            "mode": self._normalize_mode(mode),
            "query": query,
            "search_url": search_res.get("url"),
            "tabs_opened": len(compared),
            "compared_options": compared,
        }


browser_operator = BrowserOperator()
session_manager.register_kill_callback(browser_operator.close_all)
