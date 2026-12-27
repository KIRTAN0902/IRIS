"""Authenticated HTTP routes for Cross-Modal Unified Approvals (`GET /api/approvals/pending`, `POST /api/approvals/{id}/resolve`)."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.deps import current_user
from app.core.database import get_db
from app.models.user import User
from app.services.approval_broker import approval_broker

router = APIRouter(prefix="/approvals", tags=["Approvals"])


class ResolveApprovalIn(BaseModel):
    approved: bool
    resolved_via: Literal["ui", "voice", "text"] = "ui"
    conversation_id: int | None = None


@router.get("/pending")
def list_pending_approvals(
    conversation_id: int | None = Query(default=None),
    _: User = Depends(current_user),
) -> dict[str, Any]:
    """Return all currently active, non-expired cross-modal pending approvals."""
    items = approval_broker.list_pending(conversation_id=conversation_id)
    return {"approvals": items, "count": len(items)}


@router.post("/{approval_id}/resolve")
async def resolve_pending_approval(
    approval_id: str,
    payload: ResolveApprovalIn,
    _: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Approve or reject a pending cross-modal approval (desktop Class C/D, /memory plan, or coworker)."""
    res = await approval_broker.resolve_approval(
        approval_id,
        approved=bool(payload.approved),
        resolved_via=payload.resolved_via,
        db=db,
        conversation_id=payload.conversation_id,
    )
    if res.get("status") == "not_found":
        raise HTTPException(status_code=404, detail=f"Approval '{approval_id}' not found or expired.")
    if not res.get("ok", False):
        raise HTTPException(status_code=400, detail=str(res.get("error") or res.get("summary") or "Failed to resolve approval."))
    return res
