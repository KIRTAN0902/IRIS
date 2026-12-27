"""Loopback-safe `/api/memory/*` HTTP routes for `/memory` slash commands, confirm, cancel, and undo."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import current_user
from app.core.database import get_db
from app.mcp.memory_commands import default_memory_command_engine
from app.models.ai_conversation import AIConversation, AIMessage
from app.models.enums import AIRole
from app.models.user import User

router = APIRouter(prefix="/memory", tags=["Memory Commands"])

_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}


def _require_loopback(request: Request) -> None:
    client_host = (request.client.host if request.client else "") or ""
    if client_host not in _LOOPBACK_HOSTS:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="IRIS Memory Command API is restricted to localhost loopback callers.",
        )


class MemoryCommandIn(BaseModel):
    instruction: str = Field(..., min_length=1, max_length=2000)
    conversation_id: int | None = None


class ConfirmPlanIn(BaseModel):
    selected_node_ids: list[str] | None = None
    message_id: int | None = None


class MessageLinkIn(BaseModel):
    message_id: int | None = None


def _update_message_memory_action(db: Session, message_id: int | None, action_payload: dict[str, Any]) -> None:
    if not message_id:
        return
    msg = db.query(AIMessage).filter(AIMessage.id == message_id).first()
    if msg is None:
        return
    meta = dict(msg.metadata_json or {})
    meta["memory_action"] = action_payload
    msg.metadata_json = meta
    if action_payload.get("summary"):
        msg.content = str(action_payload["summary"])
    db.commit()


@router.post("/command", dependencies=[Depends(_require_loopback)])
def run_memory_command(
    payload: MemoryCommandIn,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Execute or plan a `/memory <instruction>` command, optionally persisting into a conversation."""
    res = default_memory_command_engine.execute_command(
        db,
        payload.instruction,
        source_client="iris_chat",
        conversation_id=payload.conversation_id,
    )

    message_id: int | None = None
    if payload.conversation_id is not None:
        conv = (
            db.query(AIConversation)
            .filter(AIConversation.id == payload.conversation_id, AIConversation.user_id == user.id)
            .first()
        )
        if conv is not None:
            u_msg = AIMessage(
                conversation_id=conv.id,
                role=AIRole.USER,
                content=payload.instruction,
                metadata_json={"source": "MEMORY_COMMAND"},
            )
            a_msg = AIMessage(
                conversation_id=conv.id,
                role=AIRole.ASSISTANT,
                content=str(res.get("summary") or "Memory command processed."),
                metadata_json={
                    "source": "MEMORY_COMMAND",
                    "memory_action": res,
                },
            )
            db.add(u_msg)
            db.add(a_msg)
            db.commit()
            db.refresh(a_msg)
            message_id = a_msg.id

    if message_id is not None:
        res["message_id"] = message_id
    if res.get("state") in {"applied", "reverted", "cancelled"}:
        from app.services.event_bus import emit_state_changed

        emit_state_changed(
            ["brain", "memory"],
            source="memory_cmd",
            conversation_id=payload.conversation_id,
            summary=str(res.get("summary") or "Memory command executed."),
        )
    return res


@router.post("/command/{plan_id}/confirm", dependencies=[Depends(_require_loopback)])
def confirm_memory_command(
    plan_id: str,
    payload: ConfirmPlanIn | None = None,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Commit confirmed soft-archive removals for a pending `/memory` plan."""
    body = payload or ConfirmPlanIn()
    try:
        res = default_memory_command_engine.confirm_memory_plan(
            db,
            plan_id,
            selected_node_ids=body.selected_node_ids,
            source_client="iris_chat",
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    _update_message_memory_action(db, body.message_id, res)
    from app.services.approval_broker import approval_broker
    from app.services.event_bus import emit_state_changed

    approval_broker.mark_resolved_external(
        plan_id,
        approved=True,
        resolved_via="ui",
        summary=str(res.get("summary") or "Confirmed memory archive plan."),
    )
    emit_state_changed(
        ["brain", "memory"],
        source="memory_cmd",
        summary=str(res.get("summary") or "Confirmed memory archive plan."),
    )
    return res


@router.post("/command/{plan_id}/cancel", dependencies=[Depends(_require_loopback)])
def cancel_memory_command(
    plan_id: str,
    payload: MessageLinkIn | None = None,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Discard a pending `/memory` archive confirmation plan cleanly."""
    body = payload or MessageLinkIn()
    res = default_memory_command_engine.cancel_memory_plan(plan_id, db=db)
    _update_message_memory_action(db, body.message_id, res)
    from app.services.approval_broker import approval_broker
    from app.services.event_bus import emit_state_changed

    approval_broker.mark_resolved_external(
        plan_id,
        approved=False,
        resolved_via="ui",
        summary=str(res.get("summary") or "Cancelled memory archive plan."),
    )
    emit_state_changed(
        ["brain", "memory"],
        source="memory_cmd",
        summary=str(res.get("summary") or "Cancelled memory archive plan."),
    )
    return res


@router.post("/undo/{undo_token}", dependencies=[Depends(_require_loopback)])
def undo_memory_command(
    undo_token: str,
    payload: MessageLinkIn | None = None,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Revert an applied `/memory` update, status change, or archive cleanly."""
    body = payload or MessageLinkIn()
    try:
        res = default_memory_command_engine.undo_memory_action(db, undo_token)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    _update_message_memory_action(db, body.message_id, res)
    from app.services.event_bus import emit_state_changed

    emit_state_changed(
        ["brain", "memory"],
        source="memory_cmd",
        summary=str(res.get("summary") or "Reverted memory action."),
    )
    return res
