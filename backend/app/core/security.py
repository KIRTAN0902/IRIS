"""Security primitives, owner authentication, and WebSocket auth verification.

Provides constant-time Bearer token and signed HttpOnly session cookie verification
for all HTTP routes, plus ``Sec-WebSocket-Protocol`` verification for WebSockets.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import time
from typing import Any

from fastapi import Depends, HTTPException, Request, WebSocket, status
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.errors import NotFoundError
from app.models.user import User

DEFAULT_USER_EMAIL = "owner@iris.local"
SESSION_COOKIE_NAME = "iris_session"
WS_AUTH_SUBPROTOCOL = "iris-auth"
WS_AUTH_PREFIX = "iris-auth."
_WS_TOKEN_CHAR_RE = re.compile(r"^[A-Za-z0-9._~+/=-]{8,512}$")

PUBLIC_HTTP_PATHS: frozenset[str] = frozenset({
    "/health",
    "/api/health",
    "/api/auth/session",
})

DEV_DOC_PATHS: frozenset[str] = frozenset({
    "/docs",
    "/redoc",
    "/openapi.json",
    "/docs/oauth2-redirect",
})

TRUSTED_LOOPBACK_HOSTS: frozenset[str] = frozenset({
    "127.0.0.1",
    "::1",
    "localhost",
    "testclient",
})

LOCAL_HOSTS: frozenset[str] = frozenset({
    "127.0.0.1",
    "localhost",
    "[::1]",
    "::1",
})

_APP_LOCAL_ORIGINS: tuple[str, ...] = (
    "https://localhost",
    "capacitor://localhost",
    "iris://app",
)

_DEV_LOCAL_ORIGINS: tuple[str, ...] = (
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:5179",
    "http://127.0.0.1:5179",
)


def extract_host_without_port(raw_host: str) -> str:
    """Extract lowercase hostname (preserving bracketed IPv6) without port."""
    host = (raw_host or "").strip().lower()
    if not host:
        return ""
    if host.startswith("["):
        end = host.find("]")
        return host[: end + 1] if end != -1 else host
    return host.split(":", 1)[0]


def get_allowed_origins() -> set[str]:
    """Build the exact set of trusted CORS/CSRF/WebSocket origins."""
    allowed: set[str] = {o.strip() for o in settings.cors_origins if o and o.strip()}
    allowed.update(_APP_LOCAL_ORIGINS)
    for ext_id in settings.parsed_allowed_extension_ids:
        for scheme in ("chrome-extension", "edge-extension"):
            allowed.add(f"{scheme}://{ext_id}")
    if settings.is_development:
        allowed.update(_DEV_LOCAL_ORIGINS)
    return allowed


def is_allowed_origin(origin_header: str | None) -> bool:
    """Return True if Origin is absent (non-browser/same-origin) or explicitly allowlisted."""
    origin = (origin_header or "").strip()
    if not origin:
        return True
    return origin in get_allowed_origins()


def is_trusted_local_dev_request(
    client_host: str | None,
    host_header: str | None,
    origin_header: str | None,
) -> bool:
    """Allow tokenless local dev auth strictly for trusted loopback origins.

    Security invariants:
    1. Hard-disabled outside ``development`` or when ``local_dev_auto_auth`` is False.
    2. Disabled by default under pytest (``PYTEST_CURRENT_TEST``) unless
       ``IRIS_LOCAL_AUTO_AUTH`` is explicitly set truthy by the test.
    3. ``client_host`` must be a loopback address (or ``testclient``).
    4. ``Host`` header must be a local loopback host (or ``testserver`` under tests).
    5. If ``Origin`` is present, it must match ``get_allowed_origins()`` exactly.
    """
    if not settings.is_development or not settings.local_dev_auto_auth:
        return False

    if os.getenv("PYTEST_CURRENT_TEST"):
        override = os.getenv("IRIS_LOCAL_AUTO_AUTH")
        if override is None or override.strip().lower() not in {"1", "true", "yes", "on"}:
            return False

    norm_client = (client_host or "").strip().lower()
    if norm_client not in TRUSTED_LOOPBACK_HOSTS:
        return False

    host_only = extract_host_without_port(host_header or "")
    allowed_local_hosts = set(LOCAL_HOSTS)
    if os.getenv("PYTEST_CURRENT_TEST") or os.getenv("TESTING") == "1":
        allowed_local_hosts.add("testserver")
    if not host_only or host_only not in allowed_local_hosts:
        return False

    if not is_allowed_origin(origin_header):
        return False

    return True


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def create_session_token(subject: str = DEFAULT_USER_EMAIL, ttl_seconds: int = 86400 * 7) -> str:
    """Create an HMAC-SHA256 signed session token bound to ``secret_key``."""
    secret = settings.get_effective_secret_key()
    if not secret:
        raise RuntimeError("Cannot sign session token: SECRET_KEY is not configured.")
    header = _b64url_encode(json.dumps({"alg": "HS256", "typ": "IRIS"}).encode("utf-8"))
    payload_obj = {
        "sub": subject,
        "iat": int(time.time()),
        "exp": int(time.time()) + max(60, int(ttl_seconds)),
    }
    payload = _b64url_encode(json.dumps(payload_obj, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header}.{payload}".encode("ascii")
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header}.{payload}.{_b64url_encode(sig)}"


def verify_session_token(token: str | None) -> dict[str, Any] | None:
    """Verify an HMAC-SHA256 signed session token in constant time."""
    if not token or not isinstance(token, str):
        return None
    secret = settings.get_effective_secret_key()
    if not secret:
        return None
    parts = token.strip().split(".")
    if len(parts) != 3:
        return None
    header_b64, payload_b64, sig_b64 = parts
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    expected_sig = _b64url_encode(hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest())
    if not hmac.compare_digest(sig_b64.encode("ascii"), expected_sig.encode("ascii")):
        return None
    try:
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or time.time() > float(exp):
        return None
    return payload


def verify_owner_token(provided: str | None) -> bool:
    """Constant-time verification against the configured owner API token or signed session token."""
    if not provided or not isinstance(provided, str):
        return False
    candidate = provided.strip()
    if not candidate:
        return False

    expected = settings.get_effective_api_token()
    if expected and hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8")):
        return True

    if verify_session_token(candidate) is not None:
        return True

    return False


def is_public_http_path(path: str) -> bool:
    """Return True only for explicitly allowlisted public endpoints."""
    if path in PUBLIC_HTTP_PATHS:
        return True
    if settings.is_development and path in DEV_DOC_PATHS:
        return True
    return False


def verify_http_request(request: Request) -> bool:
    """Verify Authorization: Bearer <token>, signed session cookie, or trusted loopback dev request."""
    auth_header = request.headers.get("authorization") or ""
    if auth_header:
        parts = auth_header.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            if verify_owner_token(parts[1]):
                return True

    cookie_token = request.cookies.get(SESSION_COOKIE_NAME)
    if cookie_token and verify_session_token(cookie_token) is not None:
        return True

    # Only fall back to loopback dev auto-auth when no credentials were supplied.
    if not auth_header and not cookie_token:
        client_host = request.client.host if request.client else None
        if is_trusted_local_dev_request(
            client_host=client_host,
            host_header=request.headers.get("host"),
            origin_header=request.headers.get("origin"),
        ):
            return True

    return False


def require_auth(request: Request) -> None:
    """FastAPI dependency enforcing authenticated HTTP access."""
    if not verify_http_request(request):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
            headers={"WWW-Authenticate": "Bearer"},
        )


def parse_ws_auth_subprotocol(websocket: WebSocket) -> tuple[str | None, str | None]:
    """Extract (negotiated_subprotocol, token) from Sec-WebSocket-Protocol header.

    Never reads tokens from query parameters.
    Supports:
    - ``Sec-WebSocket-Protocol: iris-auth, <token>`` -> returns ``("iris-auth", token)``
    - ``Sec-WebSocket-Protocol: iris-auth.<token>`` -> returns ``("iris-auth.<token>", token)``
    """
    raw = websocket.headers.get("sec-websocket-protocol") or ""
    if not raw.strip():
        return None, None
    protocols = [p.strip() for p in raw.split(",") if p.strip()]
    if not protocols:
        return None, None

    # Form 1: ["iris-auth", "<token>"]
    for idx, proto in enumerate(protocols):
        if proto == WS_AUTH_SUBPROTOCOL and idx + 1 < len(protocols):
            cand = protocols[idx + 1]
            if _WS_TOKEN_CHAR_RE.fullmatch(cand):
                return WS_AUTH_SUBPROTOCOL, cand

    # Form 2: ["iris-auth.<token>"]
    for proto in protocols:
        if proto.startswith(WS_AUTH_PREFIX):
            cand = proto[len(WS_AUTH_PREFIX):]
            if _WS_TOKEN_CHAR_RE.fullmatch(cand):
                return proto, cand

    # Form 3: Browser cookie + ["iris-auth"] subprotocol
    if WS_AUTH_SUBPROTOCOL in protocols:
        cookie_token = websocket.cookies.get(SESSION_COOKIE_NAME)
        if cookie_token and verify_session_token(cookie_token) is not None:
            return WS_AUTH_SUBPROTOCOL, cookie_token

    return None, None


async def verify_ws_auth(websocket: WebSocket) -> str | None:
    """Verify WebSocket Origin and authentication before accepting.

    Closes the socket with code ``4403`` for untrusted Origin or ``4401`` if unauthorized.
    Returns the subprotocol string to pass to ``await websocket.accept(subprotocol=...)``,
    or ``None`` if rejected (or cookie/loopback accepted without subprotocol).
    """
    if not is_allowed_origin(websocket.headers.get("origin")):
        await websocket.close(code=4403)
        return None

    if "token" in websocket.query_params:
        await websocket.close(code=4401)
        return None

    negotiated, token = parse_ws_auth_subprotocol(websocket)
    if token and verify_owner_token(token):
        return negotiated or WS_AUTH_SUBPROTOCOL

    # Also allow signed session cookie without subprotocol if present
    cookie_token = websocket.cookies.get(SESSION_COOKIE_NAME)
    if cookie_token and verify_session_token(cookie_token) is not None:
        return None  # valid via cookie, no subprotocol needed — handled below

    await websocket.close(code=4401)
    return None


async def accept_authenticated_websocket(websocket: WebSocket) -> bool:
    """Validate Origin and authenticate a WebSocket connection before accepting.

    - Always validates ``Origin`` against ``get_allowed_origins()`` (anti-CSWSH, closes ``4403``).
    - Always rejects query-string tokens (``?token=...``) with code ``4401``.
    - Accepts valid ``Sec-WebSocket-Protocol`` tokens (negotiating ``iris-auth``) or signed cookies.
    - When no credentials are supplied, permits trusted loopback dev requests (closes ``4401`` otherwise).
    """
    if not is_allowed_origin(websocket.headers.get("origin")):
        await websocket.close(code=4403)
        return False

    if "token" in websocket.query_params:
        await websocket.close(code=4401)
        return False

    negotiated, token = parse_ws_auth_subprotocol(websocket)
    if token:
        if verify_owner_token(token):
            await websocket.accept(subprotocol=negotiated)
            return True
        await websocket.close(code=4401)
        return False

    cookie_token = websocket.cookies.get(SESSION_COOKIE_NAME)
    if cookie_token and verify_session_token(cookie_token) is not None:
        await websocket.accept()
        return True

    client_host = websocket.client.host if websocket.client else None
    if is_trusted_local_dev_request(
        client_host=client_host,
        host_header=websocket.headers.get("host"),
        origin_header=websocket.headers.get("origin"),
    ):
        await websocket.accept()
        return True

    await websocket.close(code=4401)
    return False


def get_current_user(db: Session | None = None, email: str | None = None, request: Request | None = None) -> User:
    """Resolve the acting user.

    When called with an HTTP ``request``, enforces real authentication before resolving.
    Internal service/background callers without a Request continue to resolve the owner.
    """
    if request is not None:
        require_auth(request)

    from app.core.database import SessionLocal  # local import to avoid cycles in tooling

    db = db or SessionLocal()
    target_email = email or DEFAULT_USER_EMAIL
    user = db.query(User).filter(User.email == target_email).first()
    if user is None:
        user = User(
            name="Kirtan",
            email=target_email,
            timezone=settings.default_timezone,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
    return user


def get_authenticated_user(request: Request, db: Session = Depends(get_db)) -> User:
    """FastAPI dependency that verifies HTTP auth and resolves the current user."""
    require_auth(request)
    return get_current_user(db)


def require_user(db: Session) -> User:
    """Dependency-style variant used by routes (raises 404 if absent)."""
    user = db.query(User).filter(User.email == DEFAULT_USER_EMAIL).first()
    if user is None:
        raise NotFoundError("User not found. Run scripts/seed.py or restart the API.")
    return user


__all__ = [
    "DEFAULT_USER_EMAIL",
    "LOCAL_HOSTS",
    "PUBLIC_HTTP_PATHS",
    "SESSION_COOKIE_NAME",
    "TRUSTED_LOOPBACK_HOSTS",
    "WS_AUTH_PREFIX",
    "WS_AUTH_SUBPROTOCOL",
    "accept_authenticated_websocket",
    "create_session_token",
    "extract_host_without_port",
    "get_allowed_origins",
    "get_authenticated_user",
    "get_current_user",
    "get_db",
    "is_allowed_origin",
    "is_public_http_path",
    "is_trusted_local_dev_request",
    "parse_ws_auth_subprotocol",
    "require_auth",
    "require_user",
    "verify_http_request",
    "verify_owner_token",
    "verify_session_token",
    "verify_ws_auth",
]
