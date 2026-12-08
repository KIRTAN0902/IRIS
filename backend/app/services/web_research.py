"""SSRF-Safe Live Web Research & Clean Webpage Reader (Wave 3B).

Provides zero-billing web search (with optional Brave/Tavily enhancement when API keys
are present, and a zero-key DuckDuckGo HTML fallback) and clean HTML/OpenGraph webpage
extraction with strict SSRF protection, redirect re-validation, 8s timeout cap, and
1 MB response body cap.
"""

from __future__ import annotations

import asyncio
import html
import ipaddress
import os
import re
import socket
import time
from html.parser import HTMLParser
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlparse

import httpx
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.mcp.policy import ContextPolicyEngine
from app.services.telemetry import default_telemetry_service

logger = get_logger("iris.web_research")

MAX_TIMEOUT_SECONDS = 8.0
MAX_RESPONSE_BYTES = 1024 * 1024  # 1 MB
MAX_REDIRECTS = 5
MAX_READ_CHARS = 3000

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 IRIS-Research/1.0"
)

_BLOCKED_HOSTNAMES: frozenset[str] = frozenset({
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "0.0.0.0",
    "::",
    "::1",
})

_BLOCKED_SUFFIXES: tuple[str, ...] = (
    ".localhost",
    ".local",
    ".internal",
    ".home.arpa",
)


class SSRFError(ValueError):
    """Raised when a URL fails SSRF validation."""


def _is_public_ip(ip_str: str) -> bool:
    """Return True iff the IP address is strictly globally routable (non-private/loopback/link-local)."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False

    # Unwrap IPv4-mapped IPv6 (e.g. ::ffff:127.0.0.1)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped

    if (
        addr.is_loopback
        or addr.is_private
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        return False

    # Explicit carrier-grade NAT 100.64.0.0/10 check
    if isinstance(addr, ipaddress.IPv4Address):
        cgnat = ipaddress.IPv4Network("100.64.0.0/10")
        if addr in cgnat:
            return False

    return bool(addr.is_global)


def _default_dns_resolver(hostname: str) -> list[str]:
    """Resolve hostname to a list of IP strings via stdlib socket.getaddrinfo."""
    infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for _family, _type, _proto, _canon, sockaddr in infos:
        ip = sockaddr[0]
        if ip and ip not in ips:
            ips.append(ip)
    return ips


def validate_public_url(
    url: str,
    *,
    resolver: Callable[[str], list[str]] | None = None,
) -> str:
    """Validate that ``url`` is strictly public HTTP(S) and safe from SSRF.

    Blocks non-HTTP(S) schemes, credentials in URLs, localhost/loopback, RFC1918
    private networks, link-local / cloud metadata IPs, and non-global addresses.
    """
    raw = (url or "").strip()
    if not raw:
        raise SSRFError("URL must not be empty.")

    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise SSRFError(f"Blocked URL scheme '{scheme or 'missing'}': only http and https are allowed.")

    if parsed.username or parsed.password:
        raise SSRFError("Blocked URL containing embedded credentials.")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise SSRFError("URL is missing a valid hostname.")

    if hostname in _BLOCKED_HOSTNAMES or any(hostname.endswith(sfx) for sfx in _BLOCKED_SUFFIXES):
        raise SSRFError(f"Blocked non-public hostname '{hostname}'.")

    # Check if hostname is already an IP literal
    try:
        ipaddress.ip_address(hostname)
        is_literal = True
    except ValueError:
        is_literal = False

    if is_literal:
        if not _is_public_ip(hostname):
            raise SSRFError(f"Blocked non-public IP address '{hostname}'.")
        return raw

    # Resolve domain name and verify every returned IP is public
    resolve_fn = resolver or _default_dns_resolver
    try:
        resolved_ips = resolve_fn(hostname)
    except Exception as exc:  # noqa: BLE001
        raise SSRFError(f"DNS resolution failed for '{hostname}': {type(exc).__name__}") from exc

    if not resolved_ips:
        raise SSRFError(f"Hostname '{hostname}' resolved to no IP addresses.")

    for ip_str in resolved_ips:
        if not _is_public_ip(ip_str):
            raise SSRFError(f"Blocked hostname '{hostname}' resolving to non-public IP '{ip_str}'.")

    return raw


class _ReadableHTMLParser(HTMLParser):
    """Lightweight stdlib HTML parser extracting title, OpenGraph meta, and clean readable text."""

    _SKIP_TAGS: frozenset[str] = frozenset({
        "script",
        "style",
        "noscript",
        "nav",
        "footer",
        "header",
        "svg",
        "iframe",
        "aside",
        "template",
    })
    _BLOCK_TAGS: frozenset[str] = frozenset({
        "p",
        "div",
        "article",
        "section",
        "main",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "li",
        "br",
        "tr",
        "blockquote",
        "pre",
    })

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []
        self.meta: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if t == "title":
            self._in_title = True
            return
        if t == "meta":
            attr_map = {k.lower(): (v or "").strip() for k, v in attrs if k}
            prop = (attr_map.get("property") or attr_map.get("name") or "").lower()
            content = attr_map.get("content", "")
            if prop in ("og:title", "og:description", "og:site_name", "description", "twitter:title", "twitter:description") and content:
                self.meta.setdefault(prop, content)
            return
        if self._skip_depth == 0 and t in self._BLOCK_TAGS:
            self.text_parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if t == "title":
            self._in_title = False
            return
        if self._skip_depth == 0 and t in self._BLOCK_TAGS:
            self.text_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
            return
        if self._skip_depth == 0 and data:
            self.text_parts.append(data)

    def get_title(self) -> str:
        raw = "".join(self.title_parts).strip()
        return re.sub(r"\s+", " ", raw)

    def get_text(self) -> str:
        raw = "".join(self.text_parts)
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in raw.splitlines()]
        clean_lines = [ln for ln in lines if ln]
        return "\n".join(clean_lines)


def _decode_ddg_url(href: str) -> str:
    """Extract real destination URL from DuckDuckGo redirect links like //duckduckgo.com/l/?uddg=..."""
    if not href:
        return ""
    if href.startswith("//"):
        href = "https:" + href
    parsed = urlparse(href)
    if "duckduckgo.com" in (parsed.netloc or "") and parsed.path.startswith("/l/"):
        qs = parse_qs(parsed.query)
        uddg = qs.get("uddg")
        if uddg and uddg[0]:
            return unquote(uddg[0])
    return href


def _parse_ddg_html(body: str, max_results: int) -> list[dict[str, str]]:
    """Parse DuckDuckGo HTML search page into compact structured results."""
    results: list[dict[str, str]] = []
    # Match result links (<a class="result__a" href="...">Title</a>)
    link_re = re.compile(
        r'<a[^>]*class="[^"]*result__a[^"]*"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
        re.I | re.S,
    )
    snip_re = re.compile(
        r'<(?:a|div|span)[^>]*class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</(?:a|div|span)>',
        re.I | re.S,
    )
    links = link_re.findall(body or "")
    snippets = snip_re.findall(body or "")

    for idx, (raw_href, raw_title) in enumerate(links):
        if len(results) >= max_results:
            break
        url = _decode_ddg_url(html.unescape(raw_href).strip())
        if not url.startswith(("http://", "https://")):
            continue
        title = re.sub(r"<[^>]+>", "", html.unescape(raw_title)).strip()
        title = re.sub(r"\s+", " ", title)
        raw_snip = snippets[idx] if idx < len(snippets) else ""
        snippet = re.sub(r"<[^>]+>", "", html.unescape(raw_snip)).strip()
        snippet = re.sub(r"\s+", " ", snippet)[:320]
        domain = (urlparse(url).hostname or "").lower()
        results.append({
            "title": title[:180] or domain,
            "url": url,
            "snippet": snippet,
            "domain": domain,
        })
    return results


class WebResearchService:
    """Async, SSRF-safe web search & webpage reader with zero paid API lock-in."""

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: Callable[[str], list[str]] | None = None,
        policy: ContextPolicyEngine | None = None,
        timeout_seconds: float = MAX_TIMEOUT_SECONDS,
        max_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        self._transport = transport
        # When an offline MockTransport is provided without an explicit resolver,
        # use a safe deterministic public-IP resolver for domain names while still
        # letting validate_public_url block IP literals and localhost/local hostnames.
        if resolver is not None:
            self._resolver = resolver
        elif transport is not None:
            self._resolver = lambda _host: ["93.184.216.34"]
        else:
            self._resolver = None
        self.policy = policy or ContextPolicyEngine()
        self.timeout_seconds = min(max(1.0, float(timeout_seconds)), MAX_TIMEOUT_SECONDS)
        self.max_bytes = min(max(1024, int(max_bytes)), MAX_RESPONSE_BYTES)

    def _build_client(self) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(self.timeout_seconds),
            "follow_redirects": False,
            "headers": {"User-Agent": _USER_AGENT, "Accept-Language": "en-US,en;q=0.9"},
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)

    async def _validate_url_async(self, url: str) -> str:
        return await asyncio.to_thread(validate_public_url, url, resolver=self._resolver)

    async def fetch_safe(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> tuple[int, str, str, bytes]:
        """Fetch a public URL with SSRF validation on every redirect hop, timeout & 1 MB cap.

        Returns ``(status_code, final_url, content_type, body_bytes)``.
        """
        current_url = await self._validate_url_async(url)
        req_headers = dict(headers or {})

        async with self._build_client() as client:
            for _hop in range(MAX_REDIRECTS + 1):
                if method.upper() == "POST":
                    stream_ctx = client.stream("POST", current_url, headers=req_headers, json=json_body)
                else:
                    stream_ctx = client.stream("GET", current_url, headers=req_headers)

                async with stream_ctx as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        loc = resp.headers.get("location")
                        if not loc:
                            return resp.status_code, current_url, resp.headers.get("content-type", ""), b""
                        next_url = urljoin(current_url, loc.strip())
                        current_url = await self._validate_url_async(next_url)
                        method = "GET" if resp.status_code in (301, 302, 303) else method
                        continue

                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.aiter_bytes():
                        if not chunk:
                            continue
                        remaining = self.max_bytes - total
                        if remaining <= 0:
                            break
                        if len(chunk) > remaining:
                            chunks.append(chunk[:remaining])
                            total += remaining
                            break
                        chunks.append(chunk)
                        total += len(chunk)

                    ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                    return resp.status_code, current_url, ctype, b"".join(chunks)

        raise SSRFError(f"Exceeded maximum redirects ({MAX_REDIRECTS}) for URL.")

    async def _record_metric(
        self,
        db: Session | None,
        *,
        name: str,
        latency_ms: float,
        success: bool,
        meta: dict[str, Any] | None = None,
    ) -> None:
        if db is None:
            return
        try:
            await asyncio.to_thread(
                default_telemetry_service.record_event,
                db,
                event_type="web_research",
                name=name,
                latency_ms=latency_ms,
                success=success,
                meta=meta or {},
            )
        except Exception:
            pass

    async def search(
        self,
        query: str,
        max_results: int = 5,
        *,
        db: Session | None = None,
    ) -> dict[str, Any]:
        """Search the web using Brave/Tavily if configured, else zero-key DuckDuckGo HTML."""
        clean_query = (query or "").strip()
        if not clean_query:
            return {"ok": False, "provider": "none", "query": "", "results": [], "error": "Query must not be empty."}

        limit = max(1, min(int(max_results or 5), 10))
        t0 = time.perf_counter()
        brave_key = (os.getenv("BRAVE_API_KEY") or "").strip()
        tavily_key = (os.getenv("TAVILY_API_KEY") or "").strip()

        provider = "duckduckgo"
        results: list[dict[str, str]] = []
        error_msg: str | None = None

        try:
            if brave_key:
                provider = "brave"
                qs = urlencode({"q": clean_query, "count": limit})
                status, _final_url, _ctype, body = await self.fetch_safe(
                    f"https://api.search.brave.com/res/v1/web/search?{qs}",
                    headers={"Accept": "application/json", "X-Subscription-Token": brave_key},
                )
                if status == 200:
                    import json

                    data = json.loads(body.decode("utf-8", errors="replace"))
                    for item in (data.get("web") or {}).get("results") or []:
                        url = str(item.get("url") or "").strip()
                        if not url:
                            continue
                        results.append({
                            "title": str(item.get("title") or "")[:180],
                            "url": url,
                            "snippet": str(item.get("description") or "")[:320],
                            "domain": (urlparse(url).hostname or "").lower(),
                        })
                        if len(results) >= limit:
                            break
                else:
                    error_msg = f"Brave Search returned HTTP {status}."
            elif tavily_key:
                provider = "tavily"
                status, _final_url, _ctype, body = await self.fetch_safe(
                    "https://api.tavily.com/search",
                    method="POST",
                    headers={"Accept": "application/json"},
                    json_body={"api_key": tavily_key, "query": clean_query, "max_results": limit},
                )
                if status == 200:
                    import json

                    data = json.loads(body.decode("utf-8", errors="replace"))
                    for item in data.get("results") or []:
                        url = str(item.get("url") or "").strip()
                        if not url:
                            continue
                        results.append({
                            "title": str(item.get("title") or "")[:180],
                            "url": url,
                            "snippet": str(item.get("content") or "")[:320],
                            "domain": (urlparse(url).hostname or "").lower(),
                        })
                        if len(results) >= limit:
                            break
                else:
                    error_msg = f"Tavily Search returned HTTP {status}."
            else:
                provider = "duckduckgo"
                qs = urlencode({"q": clean_query})
                status, _final_url, _ctype, body = await self.fetch_safe(
                    f"https://html.duckduckgo.com/html/?{qs}",
                    headers={"Accept": "text/html"},
                )
                if status == 200:
                    results = _parse_ddg_html(body.decode("utf-8", errors="replace"), limit)
                elif status in (403, 429):
                    error_msg = f"Search provider rate-limited (HTTP {status})."
                else:
                    error_msg = f"Search provider returned HTTP {status}."
        except SSRFError as exc:
            error_msg = str(exc)
        except Exception as exc:  # noqa: BLE001
            error_msg = f"Search unavailable ({type(exc).__name__})."

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        ok = error_msg is None
        payload: dict[str, Any] = {
            "ok": ok,
            "provider": provider,
            "query": clean_query,
            "count": len(results),
            "results": results,
        }
        if error_msg:
            payload["error"] = error_msg

        scrubbed, _ = self.policy.scrub_outbound_payload(payload)
        await self._record_metric(
            db,
            name=f"search:{provider}",
            latency_ms=latency_ms,
            success=ok,
            meta={"source": provider, "count": len(results)},
        )
        return scrubbed if isinstance(scrubbed, dict) else payload

    async def read_url(
        self,
        url: str,
        max_chars: int = MAX_READ_CHARS,
        *,
        db: Session | None = None,
    ) -> dict[str, Any]:
        """SSRF-safely fetch and extract clean readable text + OpenGraph metadata from a URL."""
        cap = max(200, min(int(max_chars or MAX_READ_CHARS), MAX_READ_CHARS))
        t0 = time.perf_counter()
        domain = (urlparse((url or "").strip()).hostname or "").lower()

        try:
            status, final_url, ctype, body = await self.fetch_safe(url)
        except SSRFError as exc:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            await self._record_metric(
                db,
                name="read_url",
                latency_ms=latency_ms,
                success=False,
                meta={"source": "ssrf_blocked", "error_type": "SSRFError"},
            )
            return {
                "ok": False,
                "url": url,
                "error": str(exc),
                "ssrf_blocked": True,
            }
        except Exception as exc:  # noqa: BLE001
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            await self._record_metric(
                db,
                name="read_url",
                latency_ms=latency_ms,
                success=False,
                meta={"source": domain or "unknown", "error_type": type(exc).__name__},
            )
            return {
                "ok": False,
                "url": url,
                "error": f"Failed to fetch URL ({type(exc).__name__}).",
            }

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if status >= 400:
            await self._record_metric(
                db,
                name="read_url",
                latency_ms=latency_ms,
                success=False,
                meta={"source": domain or "unknown", "error_type": f"HTTP_{status}"},
            )
            return {
                "ok": False,
                "url": final_url,
                "status_code": status,
                "error": f"Remote server returned HTTP {status}.",
            }

        decoded = body.decode("utf-8", errors="replace")
        final_domain = (urlparse(final_url).hostname or domain).lower()
        og_title = ""
        og_description = ""
        og_site_name = ""
        title = ""
        content = ""

        if "html" in ctype or "<html" in decoded[:500].lower() or "<body" in decoded[:1000].lower():
            parser = _ReadableHTMLParser()
            parser.feed(decoded)
            parser.close()
            og_title = parser.meta.get("og:title") or parser.meta.get("twitter:title") or ""
            og_description = (
                parser.meta.get("og:description")
                or parser.meta.get("description")
                or parser.meta.get("twitter:description")
                or ""
            )
            og_site_name = parser.meta.get("og:site_name") or final_domain
            title = og_title or parser.get_title() or final_domain
            content = parser.get_text()
        else:
            title = final_domain or final_url
            og_site_name = final_domain
            content = re.sub(r"\s+", " ", decoded).strip()

        if len(content) > cap:
            content = content[: cap - 3].rstrip() + "..."

        payload: dict[str, Any] = {
            "ok": True,
            "url": final_url,
            "domain": final_domain,
            "status_code": status,
            "title": title[:220],
            "og": {
                "title": og_title[:220],
                "description": og_description[:400],
                "site_name": og_site_name[:120],
            },
            "content": content,
            "chars": len(content),
        }
        scrubbed, _ = self.policy.scrub_outbound_payload(payload)
        await self._record_metric(
            db,
            name="read_url",
            latency_ms=latency_ms,
            success=True,
            meta={"source": final_domain or "unknown", "count": len(content)},
        )
        return scrubbed if isinstance(scrubbed, dict) else payload


default_web_research_service = WebResearchService()
