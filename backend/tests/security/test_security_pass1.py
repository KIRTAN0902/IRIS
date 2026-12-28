"""Security Pass 1 verification suite (offline, zero live API calls)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.computer.browser_ops import BrowserOperator
from app.computer.gui_ops import GuiOps
from app.computer.security import (
    SENSITIVE_VISION_REFUSAL,
    SecurityPolicyError,
    assert_not_password_field,
    check_sensitive_window,
)
from app.core.config import Settings, settings
from app.core.egress_safety import egress_redact, is_luhn_valid
from app.main import create_app


# ---------------------------------------------------------------------------
# 1. Core HTTP Auth (401 unauthenticated, 200 authenticated, /health public)
# ---------------------------------------------------------------------------


def test_http_auth_rejects_unauthenticated_core_routes(unauthenticated_client: TestClient) -> None:
    assert unauthenticated_client.get("/health").status_code == 200
    assert unauthenticated_client.get("/api/health").status_code == 200

    for method, path, kwargs in [
        ("GET", "/api/tasks", {}),
        ("GET", "/api/goals", {}),
        ("GET", "/api/brain/graph", {}),
        ("POST", "/api/chat", {"json": {"message": "hello"}}),
    ]:
        resp = unauthenticated_client.request(method, path, **kwargs)
        assert resp.status_code == 401, f"Expected 401 on {method} {path}, got {resp.status_code}"


def test_http_auth_accepts_valid_bearer_and_session_cookie(unauthenticated_client: TestClient) -> None:
    token = settings.get_effective_api_token()
    assert unauthenticated_client.get("/api/tasks", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    assert unauthenticated_client.get("/api/goals", headers={"Authorization": f"Bearer {token}"}).status_code == 200

    # Exchange Bearer token for signed HttpOnly session cookie
    session_resp = unauthenticated_client.post(
        "/api/auth/session",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert session_resp.status_code == 200
    assert "iris_session=" in session_resp.headers.get("set-cookie", "")
    # Subsequent request using only the signed cookie succeeds
    assert unauthenticated_client.get("/api/tasks").status_code == 200


# ---------------------------------------------------------------------------
# 2. WebSocket Auth via Sec-WebSocket-Protocol (4401 reject, no ?token= query)
# ---------------------------------------------------------------------------


def test_ws_voice_live_rejects_unauthenticated_and_query_token(unauthenticated_client: TestClient) -> None:
    token = settings.get_effective_api_token()

    # No auth at all -> 4401
    with pytest.raises(WebSocketDisconnect) as exc_no_auth:
        with unauthenticated_client.websocket_connect("/api/voice/live"):
            pass
    assert exc_no_auth.value.code == 4401

    # Query param ?token=... alone -> 4401 (never accepted!)
    with pytest.raises(WebSocketDisconnect) as exc_qs:
        with unauthenticated_client.websocket_connect(f"/api/voice/live?token={token}"):
            pass
    assert exc_qs.value.code == 4401

    # Wrong subprotocol token -> 4401
    with pytest.raises(WebSocketDisconnect) as exc_bad:
        with unauthenticated_client.websocket_connect(
            "/api/voice/live",
            subprotocols=["iris-auth", "wrong-token-value-12345"],
        ):
            pass
    assert exc_bad.value.code == 4401


def test_ws_voice_live_accepts_valid_subprotocol(unauthenticated_client: TestClient) -> None:
    token = settings.get_effective_api_token()
    assert token is not None
    with unauthenticated_client.websocket_connect(
        "/api/voice/live",
        subprotocols=["iris-auth", token],
    ) as ws:
        # Gemini Live is disabled in tests, so server accepts handshake and sends JSON error
        msg = ws.receive_json()
        assert msg.get("type") == "error"


# ---------------------------------------------------------------------------
# 3. Fail-Closed Secrets (Production Settings & Remote Companion)
# ---------------------------------------------------------------------------


def test_production_settings_fail_closed_without_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("TESTING", raising=False)
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.delenv("IRIS_API_TOKEN", raising=False)

    with pytest.raises(RuntimeError, match="Missing required security configuration"):
        Settings(
            _env_file=None,
            environment="production",
            secret_key=None,
            iris_api_token=None,
        )


def test_local_dev_auto_provisions_random_token(tmp_path: Path) -> None:
    s = Settings(_env_file=None, environment="development", secret_key=None, iris_api_token=None)
    token_file = tmp_path / ".iris_local_token"
    tok1 = s._load_or_create_local_token(token_file)
    assert len(tok1) >= 32
    assert token_file.exists()
    # Second instance reads same persisted token
    s2 = Settings(_env_file=None, environment="development", secret_key=None, iris_api_token=None)
    assert s2._load_or_create_local_token(token_file) == tok1


def test_remote_companion_fails_closed_without_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    companion_path = Path(__file__).resolve().parents[3] / "remote_companion" / "main.py"
    spec = importlib.util.spec_from_file_location("remote_companion_main_sec_test", companion_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.delenv("IRIS_COMPANION_SECRET", raising=False)
    spec.loader.exec_module(mod)

    assert mod.get_companion_secret() is None
    with TestClient(mod.app) as rc_client:
        resp = rc_client.post(
            "/api/workspaces/provision",
            json={"workspace_id": "w1", "repo_url": "https://github.com/example/repo.git"},
            headers={"Authorization": "Bearer dev-secret-token"},
        )
        assert resp.status_code == 503


# ---------------------------------------------------------------------------
# 4. Pinned Extension CORS, Disabled Prod Docs, Security Headers, DNS Rebinding & CSRF
# ---------------------------------------------------------------------------


def test_cors_pins_extension_ids_and_rejects_wildcard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "allowed_extension_ids", "abcdefghijklmnop")
    pinned_app = create_app()
    with TestClient(pinned_app) as c:
        # Evil unpinned extension rejected
        bad = c.options(
            "/api/tasks",
            headers={
                "Origin": "chrome-extension://evil1234567890",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert "access-control-allow-origin" not in bad.headers

        # Pinned extension accepted
        good = c.options(
            "/api/tasks",
            headers={
                "Origin": "chrome-extension://abcdefghijklmnop",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert good.headers.get("access-control-allow-origin") == "chrome-extension://abcdefghijklmnop"


def test_prod_disables_swagger_docs_and_emits_security_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "environment", "production")
    prod_app = create_app()
    token = settings.get_effective_api_token()
    with TestClient(prod_app, headers={"Authorization": f"Bearer {token}"}) as c:
        assert c.get("/docs").status_code == 404
        assert c.get("/redoc").status_code == 404
        assert c.get("/openapi.json").status_code == 404

        health_resp = c.get("/health")
        assert health_resp.status_code == 200
        assert health_resp.headers.get("x-content-type-options") == "nosniff"
        assert health_resp.headers.get("x-frame-options") == "DENY"
        assert health_resp.headers.get("referrer-policy") == "no-referrer"
        assert "default-src 'none'" in (health_resp.headers.get("content-security-policy") or "")


def test_dns_rebinding_host_and_csrf_simple_post_rejected(client: TestClient) -> None:
    # Arbitrary Host header -> 403
    rebind = client.get("/health", headers={"Host": "evil.attacker.com"})
    assert rebind.status_code == 403

    # Cross-origin mutating POST with text/plain -> 403
    csrf_origin = client.post(
        "/api/tasks",
        content="title=pwned",
        headers={"Origin": "https://evil.attacker.com", "Content-Type": "text/plain"},
    )
    assert csrf_origin.status_code == 403

    # Same-origin mutating POST with text/plain -> 415
    bad_ct = client.post(
        "/api/tasks",
        content="title=pwned",
        headers={"Content-Type": "text/plain"},
    )
    assert bad_ct.status_code == 415


# ---------------------------------------------------------------------------
# 5. Universal Egress Secret Redaction
# ---------------------------------------------------------------------------


def test_egress_redact_strips_all_secret_classes_without_false_positives(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CUSTOM_APP_API_SECRET", "SuperSecretHostValue9876")
    monkeypatch.setenv("SHORT_KEY", "1234")  # len < 8 -> must NOT be redacted

    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAtest\n-----END RSA PRIVATE KEY-----"
    sample = (
        f"PEM: {pem}\n"
        "OpenAI: sk-proj-AbCdEfGhIjKlMnOpQrStUvWxYz123456\n"
        "Gemini: AIzaSyDummyKeyValue1234567890abcdef\n"
        "GitHub: ghp_1234567890abcdefghijklmnopqrstuvwxyz\n"
        "Groq: gsk_1234567890abcdefghijklmnop\n"
        "JWT: eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF1234567890xyz\n"
        "Creds: password=MyS3cretPass! pin: 8421\n"
        "SMS: Your HDFC verification code is 492817 for UPI.\n"
        "Card: 4532-0151-1283-0366\n"
        "NonCardID: 4532-0151-1283-0367\n"
        "EnvSecret: SuperSecretHostValue9876\n"
        "Normal: hello 1234 world"
    )
    assert is_luhn_valid("4532015112830366") is True
    assert is_luhn_valid("4532015112830367") is False

    redacted = egress_redact(sample)
    assert "BEGIN RSA PRIVATE KEY" not in redacted
    assert "sk-proj-" not in redacted
    assert "AIzaSyDummy" not in redacted
    assert "ghp_123456" not in redacted
    assert "gsk_123456" not in redacted
    assert "eyJhbGciOiJIUzI1NiJ9" not in redacted
    assert "MyS3cretPass!" not in redacted
    assert "8421" not in redacted
    assert "492817" not in redacted
    assert "4532-0151-1283-0366" not in redacted
    assert "SuperSecretHostValue9876" not in redacted

    # Non-Luhn ID and normal short strings preserved
    assert "4532-0151-1283-0367" in redacted
    assert "hello 1234 world" in redacted


# ---------------------------------------------------------------------------
# 6. Hard Password-Field Refusal (UIA + Browser)
# ---------------------------------------------------------------------------


def test_uia_and_browser_refuse_password_fields() -> None:
    # Direct UIA IsPassword=True element refusal
    with pytest.raises(SecurityPolicyError):
        assert_not_password_field({"name": "Login", "is_password": True}, operation="type into")

    # GuiOps.type_text refuses when focused UIA element has is_password=True
    with patch("app.computer.gui_ops.is_desktop_locked", return_value=False), patch(
        "app.computer.screen_perception.ScreenPerception.get_focused_uia_element",
        return_value={"name": "Master", "automation_id": "txt1", "is_password": True},
    ):
        with pytest.raises(SecurityPolicyError):
            GuiOps.type_text("secret123")

    # BrowserOperator.type_into refuses password selector before even opening browser
    browser = BrowserOperator()
    with pytest.raises(SecurityPolicyError):
        browser.type_into('input[type="password"]', "hunter2")

    # BrowserOperator.type_into refuses when DOM element reports security_blocked
    mock_sess = MagicMock()
    mock_sess.eval_js.return_value = {
        "ok": False,
        "security_blocked": True,
        "error": "Security policy refusal: cannot type into password or credential field.",
    }
    with patch.object(browser, "_get_or_start", return_value=(mock_sess, None)):
        with pytest.raises(SecurityPolicyError):
            browser.type_into("#login-box", "hunter2")


# ---------------------------------------------------------------------------
# 7. Fail-Closed Sensitive Window Vision Guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sensitive_vision_guard_blocks_cloud_and_routes_local_ollama(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.ai.voice_bridge import UnifiedVoiceBridge

    for title in ("Bitwarden", ".env - Visual Studio Code", "HDFC NetBanking - Chrome"):
        is_sens, _reason = check_sensitive_window(title, "")
        assert is_sens is True, f"Expected sensitive match for {title!r}"

    cloud_called = False

    def _cloud_analyzer(_jpeg: bytes, _prompt: str) -> str:
        nonlocal cloud_called
        cloud_called = True
        return "cloud result"

    bridge = UnifiedVoiceBridge(db_factory=MagicMock(), user=MagicMock())
    bridge._vision_analyzer = _cloud_analyzer

    # Case A: Sensitive window + NO local Ollama configured -> fail closed, cloud NEVER called
    monkeypatch.setattr(settings, "iris_local_vision_model", None)
    monkeypatch.delenv("IRIS_LOCAL_VISION_MODEL", raising=False)
    for title in ("Bitwarden", ".env - Visual Studio Code", "HDFC NetBanking"):
        with patch(
            "app.computer.screen_perception.capture_live_frame_jpeg",
            return_value=(b"\xff\xd8\xff", "hash", {"window_title": title, "process_name": ""}),
        ):
            out = await bridge.capture_and_explain_screen("What is on screen?")
            assert out == SENSITIVE_VISION_REFUSAL
            assert cloud_called is False

    # Case B: Sensitive window + mocked local Ollama available -> routes strictly locally, cloud NEVER called
    monkeypatch.setattr(settings, "iris_local_vision_model", "qwen2.5vl")
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {"response": "Local Ollama sees a password vault."}
    with patch(
        "app.computer.screen_perception.capture_live_frame_jpeg",
        return_value=(b"\xff\xd8\xff", "hash", {"window_title": "Bitwarden", "process_name": "bitwarden.exe"}),
    ), patch("app.computer.security.httpx.post", return_value=mock_resp) as mock_post:
        out = await bridge.capture_and_explain_screen("What is on screen?")
        assert "Local Ollama sees a password vault" in out
        assert mock_post.called
        assert cloud_called is False


# ---------------------------------------------------------------------------
# 8. Trusted Loopback Dev Auto-Auth & Anti-CSWSH Origin Guard
# ---------------------------------------------------------------------------


def test_local_dev_auto_auth_allows_trusted_loopback_http_and_ws(
    unauthenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "local_dev_auto_auth", True)
    monkeypatch.setenv("IRIS_LOCAL_AUTO_AUTH", "true")

    # Loopback HTTP from allowed dev origins succeeds without a token
    resp = unauthenticated_client.get(
        "/api/brain/graph",
        headers={"Origin": "http://127.0.0.1:5173"},
    )
    assert resp.status_code == 200

    resp_host = unauthenticated_client.get(
        "/api/brain/graph",
        headers={"Host": "127.0.0.1:8000", "Origin": "http://localhost:5179"},
    )
    assert resp_host.status_code == 200

    # Explicit invalid Bearer token is STILL rejected even under local dev auto-auth
    bad_tok = unauthenticated_client.get(
        "/api/brain/graph",
        headers={"Authorization": "Bearer wrong-token-value", "Origin": "http://127.0.0.1:5173"},
    )
    assert bad_tok.status_code == 401

    # Loopback WS /api/events from allowed Origin connects without subprotocol token
    with unauthenticated_client.websocket_connect(
        "/api/events",
        headers={"Origin": "http://127.0.0.1:5173"},
    ) as ws:
        msg = ws.receive_json()
        assert msg.get("type") == "events_ready"

    # Query-string ?token=... is STILL rejected even under local dev auto-auth
    token = settings.get_effective_api_token()
    with pytest.raises(WebSocketDisconnect) as exc_qs:
        with unauthenticated_client.websocket_connect(
            f"/api/events?token={token}",
            headers={"Origin": "http://127.0.0.1:5173"},
        ):
            pass
    assert exc_qs.value.code == 4401


def test_local_dev_auto_auth_blocks_evil_origin_http_and_ws(
    unauthenticated_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.security import is_trusted_local_dev_request

    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "local_dev_auto_auth", True)
    monkeypatch.setenv("IRIS_LOCAL_AUTO_AUTH", "true")

    # Direct helper invariants
    assert is_trusted_local_dev_request("127.0.0.1", "127.0.0.1:8000", "http://127.0.0.1:5173") is True
    assert is_trusted_local_dev_request("127.0.0.1", "127.0.0.1:8000", "https://evil.com") is False
    assert is_trusted_local_dev_request("192.168.1.50", "127.0.0.1:8000", "http://127.0.0.1:5173") is False
    assert is_trusted_local_dev_request("127.0.0.1", "evil.com", "http://127.0.0.1:5173") is False

    # HTTP GET from evil Origin -> 403
    http_evil = unauthenticated_client.get(
        "/api/brain/graph",
        headers={"Origin": "https://evil.com"},
    )
    assert http_evil.status_code == 403

    # WS /api/events from evil Origin -> 4403 before accept
    with pytest.raises(WebSocketDisconnect) as exc_events:
        with unauthenticated_client.websocket_connect(
            "/api/events",
            headers={"Origin": "https://evil.com"},
        ):
            pass
    assert exc_events.value.code == 4403

    # WS /api/voice/live from evil Origin -> 4403 before accept
    with pytest.raises(WebSocketDisconnect) as exc_voice:
        with unauthenticated_client.websocket_connect(
            "/api/voice/live",
            headers={"Origin": "https://evil.com"},
        ):
            pass
    assert exc_voice.value.code == 4403


def test_production_ignores_local_dev_auto_auth(monkeypatch: pytest.MonkeyPatch, db) -> None:
    from app.core.security import is_trusted_local_dev_request

    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "local_dev_auto_auth", True)
    monkeypatch.setenv("IRIS_LOCAL_AUTO_AUTH", "true")

    assert is_trusted_local_dev_request("127.0.0.1", "127.0.0.1:8000", None) is False

    prod_app = create_app()
    with TestClient(prod_app) as c:
        assert c.get("/api/brain/graph").status_code == 401
        assert (
            c.get("/api/brain/graph", headers={"Origin": "http://127.0.0.1:5173"}).status_code == 403
        )
        with pytest.raises(WebSocketDisconnect) as exc_ws:
            with c.websocket_connect("/api/events"):
                pass
        assert exc_ws.value.code == 4401

        with pytest.raises(WebSocketDisconnect) as exc_dev_origin:
            with c.websocket_connect(
                "/api/events",
                headers={"Origin": "http://127.0.0.1:5173"},
            ):
                pass
        assert exc_dev_origin.value.code == 4403
