"""IRIS -- Intelligent Responsive Information System. FastAPI application."""

from __future__ import annotations

import logging
import os
import re
import time
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import settings
from app.core.errors import register_exception_handlers
from app.core.logging import request_id_context, setup_logging


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    from app.core.execution_provider import is_serverless_runtime

    # Function instances can be created and retired for individual requests.
    # Do not run recovery writes or start process-local managers/loops here.
    if is_serverless_runtime():
        yield
        return

    # Ensure the default single-user account exists (v1 auth stub).
    from app.core.database import SessionLocal
    from app.core.security import get_current_user

    try:
        db = SessionLocal()
        try:
            get_current_user(db)
            from app.coworkers.execution import recover_interrupted_tasks
            recover_interrupted_tasks(db)
        finally:
            db.close()
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning(
            "startup_database_initialization_failed error_type=%s", type(exc).__name__
        )

    # Start sovereign laptop relay daemon if on local host (not serverless)
    import asyncio

    from app.coding.headless import headless_manager
    from app.coding.persistence import persist_headless_loop, persist_headless_sessions
    from app.services.agy_bridge import agy_manager
    from app.services.mesh_relay_service import relay_daemon
    from app.voice.wake_word import wake_word_service

    agy_manager.start(asyncio.get_running_loop())
    session_persistence_task = asyncio.create_task(persist_headless_loop())
    await relay_daemon.start()
    try:
        import os
        if os.name == "nt" and settings.wake_word_enabled:
            wake_word_service.start(spawn_worker=True)
    except Exception as exc:
        logging.getLogger(__name__).warning("wake_word_startup_skipped error=%s", exc)

    # Pre-warm Live voice bridge imports, GenAI client, and context cache off the event loop
    # so first WS /api/voice/live connection has ~0ms import/DB wait. Kokoro-82M stays lazy-loaded.
    import threading

    def _prewarm_voice_stack() -> None:
        try:
            from app.ai import voice as voice_mod
            from app.ai.voice_bridge import UnifiedVoiceBridge  # noqa: F401
            from app.api.routes.voice import _load_live_voice_context

            if voice_mod.is_live_enabled():
                voice_mod.get_genai_client()
            _load_live_voice_context(force_refresh=True)
        except Exception:
            pass

    threading.Thread(target=_prewarm_voice_stack, name="iris-voice-prewarm", daemon=True).start()

    # Non-blocking startup refresh of the local Windows native app registry
    # (runs ONLY if system_apps is empty or older than 24h; zero polling daemon).
    app_registry_task = None
    try:
        import os as _os
        if _os.name == "nt" and "PYTEST_CURRENT_TEST" not in _os.environ:
            from app.computer.app_registry import system_app_registry

            app_registry_task = asyncio.create_task(system_app_registry.ensure_fresh_on_startup(max_age_hours=24.0))
    except Exception as exc:
        logging.getLogger(__name__).debug("app_registry_startup_skipped error=%s", exc)

    # Legacy Knowledge Graph v1 background worker is disabled by default so IRIS
    # Brain v2 (`kb_*`) is the sole active memory store. Opt in explicitly via
    # ENABLE_LEGACY_KG_V1_WORKER=true if draining historical KG v1 jobs.
    knowledge_stop = asyncio.Event()
    knowledge_task = None
    _legacy_kg_worker_env = _os.getenv("ENABLE_LEGACY_KG_V1_WORKER", "").strip().lower() in ("1", "true", "yes")
    if settings.knowledge_worker_enabled and (settings.enable_legacy_kg_v1_worker or _legacy_kg_worker_env):
        from app.core.database import SessionLocal
        from app.knowledge.jobs import recover_stale_jobs, worker_loop

        try:
            db = SessionLocal()
            try:
                recover_stale_jobs(db)
            finally:
                db.close()
        except Exception as exc:  # noqa: BLE001 - migration may be pending
            logging.getLogger(__name__).warning(
                "knowledge_job_recovery_skipped error_type=%s", type(exc).__name__
            )
        knowledge_task = asyncio.create_task(worker_loop(knowledge_stop))

    autonomy_stop = asyncio.Event()
    autonomy_task = None
    if (
        settings.enable_autonomy_daemon
        and "PYTEST_CURRENT_TEST" not in _os.environ
        and _os.getenv("TESTING", "").strip().lower() not in ("1", "true", "yes")
    ):
        from app.services.autonomy_daemon import run_autonomy_daemon

        autonomy_task = asyncio.create_task(run_autonomy_daemon(autonomy_stop))

    yield

    if autonomy_task is not None:
        autonomy_stop.set()
        autonomy_task.cancel()
        await asyncio.gather(autonomy_task, return_exceptions=True)
    if app_registry_task is not None and not app_registry_task.done():
        app_registry_task.cancel()
        await asyncio.gather(app_registry_task, return_exceptions=True)
    if knowledge_task is not None:
        knowledge_stop.set()
        knowledge_task.cancel()
        await asyncio.gather(knowledge_task, return_exceptions=True)
    session_persistence_task.cancel()
    await asyncio.gather(session_persistence_task, return_exceptions=True)
    await asyncio.to_thread(persist_headless_sessions)
    await agy_manager.shutdown()
    headless_manager.shutdown()
    await relay_daemon.stop()
    try:
        wake_word_service.stop()
    except Exception:
        pass
    try:
        from app.ai.voice import close_shared_http_client

        await close_shared_http_client()
    except Exception:
        pass


def _extract_host_without_port(raw_host: str) -> str:
    host = (raw_host or "").strip().lower()
    if not host:
        return ""
    if host.startswith("["):
        end = host.find("]")
        return host[: end + 1] if end != -1 else host
    return host.split(":", 1)[0]


_UPLOAD_ENDPOINT_MARKERS: tuple[str, ...] = (
    "/transcribe",
    "/voice/",
    "/vision/",
    "/upload",
    "/audio",
    "/capture",
    "/ingest",
)


def _is_upload_endpoint(path: str) -> bool:
    low = (path or "").lower()
    return any(marker in low for marker in _UPLOAD_ENDPOINT_MARKERS)


def create_app() -> FastAPI:
    if not settings.is_development and not (os.getenv("PYTEST_CURRENT_TEST") or os.getenv("TESTING") == "1"):
        settings.validate_security_posture(strict=True)

    app = FastAPI(
        title="IRIS API",
        description=(
            "**IRIS — Intelligent Responsive Information System** · "
            "*Your personal command center.*\n\n"
            "Backend for managing college, internship, startup, and personal life: "
            "tasks, goals, scheduling, focus, CRM, analytics, and Gemini-powered "
            "recommendations built on deterministic priority engines."
        ),
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs" if settings.is_development else None,
        redoc_url="/redoc" if settings.is_development else None,
        openapi_url="/openapi.json" if settings.is_development else None,
    )

    cors_origins = list(settings.cors_origins)
    # App-local origins for Capacitor WebView and Electron desktop renderer.
    for app_origin in ["https://localhost", "capacitor://localhost", "iris://app"]:
        if app_origin not in cors_origins:
            cors_origins.append(app_origin)

    # Pin browser extensions strictly by explicit ALLOWED_EXTENSION_IDS env var.
    ext_ids = settings.parsed_allowed_extension_ids
    if ext_ids:
        for ext_id in ext_ids:
            for scheme in ("chrome-extension", "edge-extension"):
                ext_origin = f"{scheme}://{ext_id}"
                if ext_origin not in cors_origins:
                    cors_origins.append(ext_origin)
    else:
        logging.getLogger("iris.security").info(
            "ALLOWED_EXTENSION_IDS is unset; browser extension CORS origins are disabled."
        )

    if settings.is_development:
        for dev_origin in [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:5179",
            "http://127.0.0.1:5179",
        ]:
            if dev_origin not in cors_origins:
                cors_origins.append(dev_origin)

    allowed_origins_set = set(cors_origins)
    allowed_hosts_set = {"127.0.0.1", "localhost", "[::1]", "::1"}
    allowed_hosts_set.update(settings.parsed_allowed_hosts)
    for env_host_key in ("VERCEL_URL", "RENDER_EXTERNAL_HOSTNAME"):
        env_host = (os.getenv(env_host_key) or "").strip().lower()
        if env_host:
            allowed_hosts_set.add(_extract_host_without_port(env_host))
    if os.getenv("PYTEST_CURRENT_TEST") or os.getenv("TESTING") == "1":
        allowed_hosts_set.add("testserver")

    register_exception_handlers(app)

    from fastapi.responses import JSONResponse
    from app.core.security import (
        SESSION_COOKIE_NAME,
        create_session_token,
        is_public_http_path,
        verify_http_request,
        verify_owner_token,
    )

    @app.middleware("http")
    async def auth_and_csrf_guard(request, call_next):
        path = request.url.path
        method = request.method.upper()

        # 1. DNS-rebinding Host header validation
        raw_host = request.headers.get("host", "")
        host_only = _extract_host_without_port(raw_host)
        if host_only and host_only not in allowed_hosts_set:
            return JSONResponse(
                status_code=403,
                content={
                    "detail": "Forbidden host header.",
                    "error": {"code": "FORBIDDEN_HOST", "message": "Host header is not allowed."},
                },
            )

        # 2. Allow CORS preflight OPTIONS through to CORSMiddleware
        if method == "OPTIONS":
            return await call_next(request)

        # 3. Localhost CSRF defense on mutating HTTP requests
        if method in {"POST", "PUT", "PATCH", "DELETE"}:
            origin = (request.headers.get("origin") or "").strip()
            if origin and origin not in allowed_origins_set:
                return JSONResponse(
                    status_code=403,
                    content={
                        "detail": "Cross-origin mutating request rejected.",
                        "error": {"code": "CSRF_ORIGIN_FORBIDDEN", "message": "Untrusted origin rejected."},
                    },
                )
            content_type = (request.headers.get("content-type") or "").strip().lower()
            media_type = content_type.split(";", 1)[0].strip() if content_type else ""
            if media_type:
                if media_type == "application/json":
                    pass
                elif _is_upload_endpoint(path) and (
                    media_type == "multipart/form-data"
                    or media_type == "application/octet-stream"
                    or media_type.startswith("audio/")
                    or media_type.startswith("image/")
                ):
                    pass
                else:
                    return JSONResponse(
                        status_code=415,
                        content={
                            "detail": f"Unsupported Content-Type '{media_type}' for mutating request.",
                            "error": {
                                "code": "UNSUPPORTED_MEDIA_TYPE",
                                "message": "Mutating requests must use application/json.",
                            },
                        },
                    )

        # 4. Core HTTP Authentication (constant-time Bearer or signed session cookie)
        if not is_public_http_path(path) and not verify_http_request(request):
            return JSONResponse(
                status_code=401,
                content={
                    "detail": "Authentication required.",
                    "error": {"code": "UNAUTHORIZED", "message": "Authentication required."},
                },
                headers={"WWW-Authenticate": "Bearer"},
            )

        response = await call_next(request)

        # 4b. Lightweight real-time UI state invalidation on successful mutating REST calls
        if method in {"POST", "PUT", "PATCH", "DELETE"} and 200 <= response.status_code < 300:
            try:
                from app.services.event_bus import domains_for_http_path, emit_state_changed

                affected = domains_for_http_path(path)
                if affected:
                    emit_state_changed(affected, source="rest")
            except Exception:
                pass

        # 5. Security headers on all responses
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        if not (settings.is_development and path in {"/docs", "/redoc"}):
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'none'; frame-ancestors 'none'",
            )
        return response

    @app.middleware("http")
    async def request_diagnostics(request, call_next):
        supplied = request.headers.get("X-Request-ID", "")
        request_id = supplied if re.fullmatch(r"[A-Za-z0-9._-]{1,80}", supplied) else uuid4().hex
        request.state.correlation_id = request_id
        token = request_id_context.set(request_id)
        started = time.perf_counter()
        try:
            response = await call_next(request)
            response.headers["X-Request-ID"] = request_id
            logging.getLogger("iris.http").info(
                "request_complete method=%s path=%s status=%s duration_ms=%.1f",
                request.method,
                request.url.path,
                response.status_code,
                (time.perf_counter() - started) * 1000,
            )
            return response
        finally:
            request_id_context.reset(token)

    if cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "X-Request-ID", "Accept"],
        )

    @app.post(f"{settings.api_prefix}/auth/session", tags=["auth"])
    async def create_auth_session(request: Request):
        """Exchange a valid owner Bearer token for a signed HttpOnly session cookie."""
        auth_header = request.headers.get("authorization") or ""
        parts = auth_header.split(None, 1)
        token = parts[1].strip() if len(parts) == 2 and parts[0].lower() == "bearer" else ""
        if not verify_owner_token(token):
            return JSONResponse(
                status_code=401,
                content={"detail": "Invalid credentials.", "error": {"code": "UNAUTHORIZED", "message": "Invalid credentials."}},
            )
        session_jwt = create_session_token()
        resp = JSONResponse(status_code=200, content={"authenticated": True})
        resp.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=session_jwt,
            httponly=True,
            samesite="lax",
            secure=not settings.is_development,
            max_age=86400 * 7,
        )
        return resp

    from app.api.routes import (
        agy,
        ai,
        analytics,
        approvals,
        assistant,
        brain,
        chat,
        coding,
        coding_execution,
        computer,
        coworkers,
        diary,
        drive,
        email,
        events,
        finance,
        focus,
        goals,
        habits,
        health,
        intelligence,
        memory_commands,
        mesh,
        projects,
        remote_workspaces,
        reviews,
        schedule,
        startup,
        system,
        tasks,
        ui_orchestrator,
        users,
        vision,
        voice,
        workouts,
        knowledge,
    )

    api = settings.api_prefix
    app.include_router(health.router)  # /health at root (Vercel/health-check probes)
    app.include_router(health.router, prefix=api)  # /api/health for frontend api.get("/health")
    app.include_router(system.router, prefix=api)
    app.include_router(users.router, prefix=api)
    app.include_router(tasks.router, prefix=api)
    app.include_router(goals.router, prefix=api)
    app.include_router(projects.router, prefix=api)
    app.include_router(schedule.router, prefix=api)
    app.include_router(focus.router, prefix=api)
    app.include_router(reviews.router, prefix=api)
    app.include_router(startup.router, prefix=api)
    app.include_router(analytics.router, prefix=api)
    app.include_router(ai.router, prefix=api)
    app.include_router(knowledge.router, prefix=api)
    app.include_router(brain.router, prefix=api)
    app.include_router(memory_commands.router, prefix=api)
    app.include_router(intelligence.router, prefix=api)
    app.include_router(chat.router, prefix=api)
    app.include_router(assistant.router, prefix=api)
    app.include_router(voice.router, prefix=api)
    app.include_router(email.router, prefix=api)
    app.include_router(drive.router, prefix=api)
    app.include_router(coding.router, prefix=api)
    app.include_router(coding_execution.router, prefix=api)
    app.include_router(coding_execution.task_router, prefix=api)
    app.include_router(coworkers.router, prefix=api)
    app.include_router(remote_workspaces.router, prefix=api)
    app.include_router(ui_orchestrator.router, prefix=api)
    app.include_router(mesh.router, prefix=api)
    app.include_router(agy.router, prefix=api)
    app.include_router(vision.router, prefix=api)
    app.include_router(finance.router, prefix=api)
    app.include_router(habits.router, prefix=api)
    app.include_router(workouts.router, prefix=api)
    app.include_router(diary.router, prefix=api)
    app.include_router(computer.router, prefix=api)
    app.include_router(events.router, prefix=api)
    app.include_router(approvals.router, prefix=api)

    from fastapi.responses import HTMLResponse

    @app.get("/companion", response_class=HTMLResponse, include_in_schema=False)
    @app.get("/mesh/companion", response_class=HTMLResponse, include_in_schema=False)
    def root_companion():
        return mesh.get_companion_page()

    return app


app = create_app()
