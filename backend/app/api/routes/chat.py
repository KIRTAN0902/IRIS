"""Chat & Conversational Agent API Endpoints."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.agent.agent import default_agent
from app.agent.schemas import (
    ChatMessageIn,
    ChatMessageOut,
    ConversationDetailOut,
    ConversationOut,
)
from app.api.deps import current_user
from app.core.database import get_db
from app.models.ai_conversation import AIConversation
from app.models.user import User
from app.schemas.memory import MemoryCreate, MemoryOut, MemoryUpdate
from app.services.memory_service import memory_service
from app.services.vision_service import (
    VisionError,
    VisionImageTooLarge,
    VisionValidationError,
    vision_service,
)

router = APIRouter(prefix="/chat", tags=["Chat"])



@router.post("/conversations", response_model=ConversationOut, status_code=status.HTTP_201_CREATED)
def create_conversation(
    title: str | None = Query(default="New conversation", max_length=255),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """Create a new conversational thread."""
    conv = AIConversation(user_id=user.id, title=title or "New conversation")
    db.add(conv)
    db.commit()
    db.refresh(conv)
    return conv


@router.get("/conversations", response_model=list[ConversationOut])
def list_conversations(
    limit: int = Query(default=50, ge=1, le=200),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """List all conversations for the user, ordered by most recent."""
    return (
        db.query(AIConversation)
        .filter(AIConversation.user_id == user.id)
        .order_by(AIConversation.updated_at.desc())
        .limit(limit)
        .all()
    )


@router.get("/conversations/{conversation_id}", response_model=ConversationDetailOut)
def get_conversation(
    conversation_id: int,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """Retrieve conversation details and chronological message history."""
    conv = (
        db.query(AIConversation)
        .filter(AIConversation.id == conversation_id, AIConversation.user_id == user.id)
        .first()
    )
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")

    from app.ai.response_sanitizer import sanitize_model_response

    formatted_messages: list[ChatMessageOut] = []
    for m in conv.messages:
        meta = m.metadata_json or {}
        content = m.content
        evidence = list(meta.get("evidence", []))
        if m.role == "assistant" and content:
            san = sanitize_model_response(content)
            content = san.text
            if san.evidence and not evidence:
                evidence = san.evidence
        formatted_messages.append(
            ChatMessageOut(
                id=m.id,
                conversation_id=conv.id,
                role=m.role,
                content=content,
                actions_taken=meta.get("actions_taken", []),
                evidence=evidence,
                recommended_action=meta.get("recommended_action"),
                source=meta.get("source", "AI"),
                memories_updated=meta.get("memories_updated", []),
                created_at=m.created_at,
                fast_path=bool(meta.get("fast_path", False)),
                visual_context=meta.get("visual_context"),
                memory_action=meta.get("memory_action"),
            )
        )

    return ConversationDetailOut(
        id=conv.id,
        title=conv.title,
        created_at=conv.created_at,
        updated_at=conv.updated_at,
        messages=formatted_messages,
    )


_GENERIC_CONV_TITLES = frozenset({"", "conversation", "new conversation", "voice conversation"})


def _build_conversation_title(prompt: str, max_chars: int = 52) -> str:
    """Build a crisp, egress-scrubbed conversation title from the first user prompt."""
    from app.core.egress_safety import egress_redact

    raw = str(egress_redact(prompt or "")).strip()
    raw = " ".join(raw.split())
    if not raw:
        return "Conversation"
    if len(raw) > max_chars:
        cut = raw[: max(1, max_chars - 1)].rsplit(" ", 1)[0].rstrip(" ,;:-")
        raw = f"{cut}…" if cut else f"{raw[: max_chars - 1]}…"
    return raw[0].upper() + raw[1:] if len(raw) > 1 else raw.upper()


def _maybe_auto_title_conversation(
    db: Session,
    *,
    user_id: int,
    conversation_id: int,
    prompt: str,
) -> None:
    """Auto-title a new conversation whose title is still blank or generic."""
    conv = (
        db.query(AIConversation)
        .filter(AIConversation.id == conversation_id, AIConversation.user_id == user_id)
        .first()
    )
    if conv is None:
        return
    if (conv.title or "").strip().lower() not in _GENERIC_CONV_TITLES:
        return
    new_title = _build_conversation_title(prompt)
    if new_title and new_title.lower() not in _GENERIC_CONV_TITLES:
        conv.title = new_title
        db.commit()


@router.post("/conversations/{conversation_id}/messages", response_model=ChatMessageOut)
async def send_message(
    conversation_id: int,
    payload: ChatMessageIn,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """Send a user message, trigger agent reasoning and tools, and return response.

    When ``image_base64`` is supplied it is treated as an ephemeral vision turn:
    the image is decoded in RAM, sent to Nemotron Super VL, and dropped. Only
    the structured context and a badge are written to conversation history.
    """
    images_to_process: list[tuple[bytes, str]] = []
    if payload.images:
        for item in payload.images:
            if isinstance(item, str):
                b64_str, mime_str = item, None
            elif hasattr(item, "image_base64"):
                b64_str, mime_str = item.image_base64, item.mime_type
            elif isinstance(item, dict):
                b64_str = (
                    item.get("image_base64")
                    or item.get("data_url")
                    or item.get("url")
                    or ""
                )
                mime_str = item.get("mime_type")
            else:
                continue
            if b64_str:
                try:
                    b, m = vision_service.decode_base64_image(b64_str, mime_str)
                    images_to_process.append((b, m))
                except VisionImageTooLarge as exc:
                    raise HTTPException(status_code=413, detail=str(exc)) from exc
                except VisionValidationError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc

    elif payload.image_base64:
        try:
            b, m = vision_service.decode_base64_image(
                payload.image_base64, payload.mime_type
            )
            images_to_process.append((b, m))
        except VisionImageTooLarge as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except VisionValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    if images_to_process:
        payload.image_base64 = None
        payload.mime_type = None
        payload.images = None
        prompt = (
            payload.content.strip()
            if payload.content and payload.content.strip()
            else (
                "Extract the useful context from these images and act on it."
                if len(images_to_process) > 1
                else "Extract the useful context from this image and act on it."
            )
        )
        try:
            msg_out, _result, _memory = await vision_service.process_ephemeral_turn(
                db=db,
                user=user,
                images=images_to_process,
                prompt=prompt,
                conversation_id=conversation_id,
            )
        except VisionError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        finally:
            images_to_process.clear()
        _maybe_auto_title_conversation(
            db,
            user_id=user.id,
            conversation_id=conversation_id,
            prompt=prompt,
        )
        from app.services.event_bus import emit_state_changed
        from app.services.live_session_registry import live_session_registry

        await live_session_registry.inject_text_turn(conversation_id, prompt, msg_out.content)
        emit_state_changed(["chat"], conversation_id=conversation_id, source="text_chat", summary=prompt[:120])
        return msg_out

    # Phase 7.3: Intercept explicit `/memory <instruction>` slash commands directly
    if (payload.content or "").strip().lower().startswith("/memory"):
        from app.mcp.memory_commands import default_memory_command_engine
        from app.models.ai_conversation import AIMessage
        from app.models.enums import AIRole
        from app.utils.datetime import utcnow

        conv = (
            db.query(AIConversation)
            .filter(AIConversation.id == conversation_id, AIConversation.user_id == user.id)
            .first()
        )
        if not conv:
            raise HTTPException(status_code=404, detail="Conversation not found.")

        mem_res = await asyncio.to_thread(
            default_memory_command_engine.execute_command,
            db,
            payload.content.strip(),
            source_client="iris_chat",
        )
        u_msg = AIMessage(
            conversation_id=conv.id,
            role=AIRole.USER,
            content=payload.content.strip(),
            metadata_json={"source": "MEMORY_COMMAND"},
        )
        a_msg = AIMessage(
            conversation_id=conv.id,
            role=AIRole.ASSISTANT,
            content=str(mem_res.get("summary") or "Memory command processed."),
            metadata_json={
                "source": "MEMORY_COMMAND",
                "fast_path": True,
                "memory_action": mem_res,
            },
        )
        conv.updated_at = utcnow()
        if (conv.title or "").strip().lower() in _GENERIC_CONV_TITLES:
            new_title = _build_conversation_title(payload.content.strip())
            if new_title and new_title.lower() not in _GENERIC_CONV_TITLES:
                conv.title = new_title
        db.add(u_msg)
        db.add(a_msg)
        db.commit()
        db.refresh(a_msg)
        from app.services.event_bus import emit_state_changed
        from app.services.live_session_registry import live_session_registry

        await live_session_registry.inject_text_turn(conv.id, payload.content.strip(), a_msg.content)
        emit_state_changed(
            ["chat", "brain", "memory"],
            conversation_id=conv.id,
            source="memory_cmd",
            summary=a_msg.content[:160],
        )
        return ChatMessageOut(
            id=a_msg.id,
            conversation_id=conv.id,
            role=a_msg.role.value if hasattr(a_msg.role, "value") else str(a_msg.role),
            content=a_msg.content,
            actions_taken=[],
            evidence=[],
            recommended_action=None,
            source="MEMORY_COMMAND",
            memories_updated=[],
            created_at=a_msg.created_at,
            fast_path=True,
            visual_context=None,
            memory_action=mem_res,
        )

    msg_out, _ = await default_agent.run_turn(
        db=db,
        user=user,
        user_message=payload.content,
        conversation_id=conversation_id,
        voice=payload.voice,
        defer_memory=payload.defer_memory,
    )
    _maybe_auto_title_conversation(
        db,
        user_id=user.id,
        conversation_id=conversation_id,
        prompt=payload.content,
    )
    from app.services.event_bus import emit_state_changed
    from app.services.live_session_registry import live_session_registry

    await live_session_registry.inject_text_turn(conversation_id, payload.content, msg_out.content)
    emit_state_changed(
        ["chat"],
        conversation_id=conversation_id,
        source="text_chat",
        summary=(payload.content or "")[:120],
    )
    return msg_out


@router.post("/messages/{message_id}/remember")
async def remember_message(
    message_id: int,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """Update IRIS's memory from a reply sent with ``defer_memory`` (idempotent)."""
    return {"memories_updated": await default_agent.remember_turn(db, user, message_id)}


@router.delete("/conversations/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_conversation(
    conversation_id: int,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """Delete a conversation thread and its messages."""
    conv = (
        db.query(AIConversation)
        .filter(AIConversation.id == conversation_id, AIConversation.user_id == user.id)
        .first()
    )
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    db.delete(conv)
    db.commit()


# --- Memories (Contextual Memory Management) ---------------------------------


@router.get("/memories", response_model=list[MemoryOut])
def list_memories(
    category: str | None = Query(
        None, description="Filter by category (PREFERENCE, FACT, PROJECT, CONSTRAINT, INSTRUCTION)"
    ),
    search: str | None = Query(None, description="Optional search query"),
    limit: int = Query(50, ge=1, le=200),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """List persistent user memories, optionally filtered or searched."""
    if search:
        return memory_service.search_relevant_memories(
            db, user_id=user.id, query=search, limit=limit, mark_accessed=False
        )
    return memory_service.get_memories(
        db, user_id=user.id, category=category, is_active=True, limit=limit
    )


@router.post("/memories", response_model=MemoryOut, status_code=status.HTTP_201_CREATED)
def create_memory(
    payload: MemoryCreate,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """Explicitly save a persistent memory or context item."""
    mem = memory_service.store_memory(
        db=db,
        user=user,
        content=payload.content,
        category=payload.category,
        key=payload.key,
        importance=payload.importance,
        confidence=payload.confidence,
        conversation_id=payload.conversation_id,
        source="USER_EXPLICIT",
    )
    return mem


@router.patch("/memories/{memory_id}", response_model=MemoryOut)
def update_memory(
    memory_id: int,
    payload: MemoryUpdate,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """Update a stored memory item."""
    from app.models.ai_memory import AIMemory

    mem = (
        db.query(AIMemory)
        .filter(AIMemory.id == memory_id, AIMemory.user_id == user.id)
        .first()
    )
    if not mem:
        raise HTTPException(status_code=404, detail="Memory not found.")

    if payload.content is not None:
        mem.content = payload.content.strip()
    if payload.category is not None:
        mem.category = payload.category.upper()
    if payload.key is not None:
        mem.key = payload.key.strip().lower()
    if payload.importance is not None:
        mem.importance = payload.importance
    if payload.is_active is not None:
        mem.is_active = payload.is_active

    db.commit()
    db.refresh(mem)
    try:
        from app.knowledge.migration import archive_knowledge_for_memory, sync_memory_to_knowledge

        if mem.is_active:
            sync_memory_to_knowledge(db, mem, commit=True)
        else:
            archive_knowledge_for_memory(db, user_id=user.id, memory_id=mem.id)
            db.commit()
    except Exception:
        pass
    return mem


@router.delete("/memories/{memory_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_memory(
    memory_id: int,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """Delete a memory item."""
    success = memory_service.delete_memory(db=db, user_id=user.id, memory_id=memory_id)
    if not success:
        raise HTTPException(status_code=404, detail="Memory not found.")

