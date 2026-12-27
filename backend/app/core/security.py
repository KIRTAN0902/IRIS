"""Security primitives, owner authentication, and WebSocket auth verification.

Provides constant-time Bearer token and signed HttpOnly session cookie verification
for all HTTP routes, plus ``Sec-WebSocket-Protocol`` verification for WebSockets.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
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
    """Verify Authorization: Bearer <token> or signed HttpOnly session cookie."""
    auth_header = request.headers.get("authorization") or ""
    if auth_header:
        parts = auth_header.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            if verify_owner_token(parts[1]):
                return True

    cookie_token = request.cookies.get(SESSION_COOKIE_NAME)
    if cookie_token and verify_session_token(cookie_token) is not None:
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
    """Verify WebSocket authentication via ``Sec-WebSocket-Protocol`` (or signed session cookie).

    Closes the socket with code ``4401`` before accepting if unauthorized.
    Returns the subprotocol string to pass to ``await websocket.accept(subprotocol=...)``,
    or ``None`` if rejected.
    """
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
    """Authenticate a WebSocket connection via ``Sec-WebSocket-Protocol`` and accept it.

    Rejects query-string tokens (``?token=...``) and closes unauthorized connections
    with code ``4401`` before accepting.
    """
    negotiated, token = parse_ws_auth_subprotocol(websocket)
    if token and verify_owner_token(token):
        await websocket.accept(subprotocol=negotiated)
        return True

    cookie_token = websocket.cookies.get(SESSION_COOKIE_NAME)
    if cookie_token and verify_session_token(cookie_token) is not None:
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
    "PUBLIC_HTTP_PATHS",
    "SESSION_COOKIE_NAME",
    "WS_AUTH_PREFIX",
    "WS_AUTH_SUBPROTOCOL",
    "accept_authenticated_websocket",
    "create_session_token",
    "get_authenticated_user",
    "get_current_user",
    "get_db",
    "is_public_http_path",
    "parse_ws_auth_subprotocol",
    "require_auth",
    "require_user",
    "verify_http_request",
    "verify_owner_token",
    "verify_session_token",
    "verify_ws_auth",
]
