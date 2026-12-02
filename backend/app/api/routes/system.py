"""Local ephemeral lifecycle control endpoints (localhost-only)."""

from __future__ import annotations

import asyncio
import os
import signal
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status

from app.core.execution_provider import is_serverless_runtime
from app.core.logging import get_logger

logger = get_logger("iris.api.system")

router = APIRouter(prefix="/system", tags=["System"])

_LOCALHOST_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _is_ephemeral_mode() -> bool:
    return os.getenv("IRIS_EPHEMERAL_MODE", "").strip() in {"1", "true", "TRUE", "yes"}


def _trigger_process_exit() -> None:
    """Signal Uvicorn to perform a clean shutdown of the local process."""
    try:
        os.kill(os.getpid(), signal.SIGINT)
    except Exception as exc:
        logger.warning("Failed to send SIGINT for clean shutdown: %s", exc)


async def _cleanup_active_runtime() -> None:
    """Abort any active handsfree/voice tasks and stop wake-word listener before exiting."""
    try:
        from app.api.routes.voice import _HANDSFREE_TASKS
        from app.computer.autonomous_loop import handsfree_session_store

        for task_id, entry in list(_HANDSFREE_TASKS.items()):
            task = entry.get("task")
            if task is not None and not task.done():
                task.cancel()
            _HANDSFREE_TASKS.pop(task_id, None)
        handsfree_session_store.reset()
    except Exception:
        pass

    try:
        from app.voice.wake_word import wake_word_service

        wake_word_service.stop()
    except Exception:
        pass


@router.post("/shutdown")
async def shutdown_local_backend(request: Request) -> dict[str, Any]:
    """Cleanly terminate the local ephemeral backend when the IRIS window/tab closes.

    Strictly gated to localhost (`127.0.0.1` / `::1`) AND `IRIS_EPHEMERAL_MODE=1`
    (never active on Vercel / serverless or remote hosts).
    """
    if is_serverless_runtime() or not _is_ephemeral_mode():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Local shutdown is disabled unless IRIS_EPHEMERAL_MODE=1.",
        )

    client_host = (request.client.host if request.client else "").strip()
    if client_host not in _LOCALHOST_HOSTS:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Local shutdown is restricted to localhost.",
        )

    logger.info("Received localhost ephemeral shutdown request; cleaning up active tasks.")
    await _cleanup_active_runtime()

    loop = asyncio.get_running_loop()
    loop.call_later(0.12, _trigger_process_exit)
    return {"status": "shutting_down"}
