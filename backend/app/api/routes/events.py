"""Authenticated real-time UI event stream (`WS /api/events`)."""

from __future__ import annotations

import asyncio
import json
import time

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.core.security import accept_authenticated_websocket
from app.services.event_bus import event_bus

router = APIRouter(tags=["Events"])

_KEEPALIVE_INTERVAL_SECONDS = 25.0


@router.websocket("/events")
async def iris_events_websocket(websocket: WebSocket) -> None:
    """Stream real-time `iris_state_changed` (and future navigation/approval) events to UI clients.

    Strictly enforces Security Pass 1:
    - Rejects query-string tokens (`?token=...`) with code `4401`.
    - Authenticates exclusively via `accept_authenticated_websocket` (`Sec-WebSocket-Protocol: ["iris-auth", token]` or signed session cookie).
    """
    if "token" in websocket.query_params:
        await websocket.close(code=4401)
        return

    if not await accept_authenticated_websocket(websocket):
        return

    loop = asyncio.get_running_loop()
    queue = event_bus.subscribe(loop)

    async def _sender() -> None:
        await websocket.send_json({"type": "events_ready", "ts": round(time.time(), 3)})
        while True:
            try:
                evt = await asyncio.wait_for(queue.get(), timeout=_KEEPALIVE_INTERVAL_SECONDS)
                await websocket.send_json(evt)
            except TimeoutError:
                await websocket.send_json({"type": "ping", "ts": round(time.time(), 3)})

    async def _receiver() -> None:
        while True:
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                return
            raw_text = msg.get("text")
            if not raw_text:
                continue
            try:
                payload = json.loads(raw_text)
            except Exception:
                continue
            if isinstance(payload, dict) and payload.get("type") == "ping":
                await websocket.send_json({"type": "pong", "ts": round(time.time(), 3)})

    sender_task = asyncio.create_task(_sender())
    receiver_task = asyncio.create_task(_receiver())
    try:
        done, pending = await asyncio.wait(
            [sender_task, receiver_task],
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            if not task.cancelled():
                exc = task.exception()
                if exc is not None and not isinstance(exc, (WebSocketDisconnect, asyncio.CancelledError)):
                    raise exc
    except (WebSocketDisconnect, asyncio.CancelledError):
        pass
    finally:
        event_bus.unsubscribe(queue)
