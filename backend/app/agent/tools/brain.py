"""IRIS Brain native agent tools: Tier-2 secret approval and clipboard handoff capture."""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.agent.schemas import ToolResult
from app.agent.tools.base import RiskLevel, Tool
from app.core.database import begin_immediate_write
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer, normalize_canonical_key
from app.mcp.policy import ContextPolicyEngine
from app.mcp.service import IrisBrainService
from app.models.knowledge_brain import KBEdge, KBEpisode, KBNode
from app.models.user import User
from app.utils.datetime import utcnow


def read_windows_clipboard() -> str:
    """Read current clipboard text cleanly on Windows (zero external dependencies)."""
    try:
        import tkinter as tk

        root = tk.Tk()
        root.withdraw()
        try:
            text_val = root.clipboard_get()
        finally:
            root.destroy()
        if isinstance(text_val, str) and text_val.strip():
            return text_val
    except Exception:
        pass

    if sys.platform == "win32":
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", "Get-Clipboard -Raw"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                return proc.stdout
        except Exception:
            pass
    return ""


def approve_secret_share_action(
    db: Session,
    *,
    client_id: str,
    scope_hint: str = "*",
    ttl_seconds: int = 300,
) -> dict[str, Any]:
    """Mint a single-use Tier-2 outbound secret approval ticket for an external AI client."""
    svc = IrisBrainService(
        organizer=KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False)),
        policy=ContextPolicyEngine(),
    )
    ticket = svc.mint_secret_approval_ticket(
        db,
        client_id=client_id,
        scope_hint=scope_hint,
        ttl_seconds=ttl_seconds,
        max_reads=1,
        approved_by="iris_user",
    )
    return {"ok": True, "ticket": ticket}


def ingest_clipboard_handoff_action(
    db: Session,
    *,
    project: str,
    title: str = "Clipboard Handoff",
    target_client: str = "antigravity",
    clipboard_text: str | None = None,
) -> dict[str, Any]:
    """Read Windows clipboard text and save it verbatim (policy-free) as an episode + pending handoff."""
    raw_text = clipboard_text if clipboard_text is not None else read_windows_clipboard()
    if not (raw_text or "").strip():
        return {"ok": False, "error": "Clipboard is empty."}

    svc = IrisBrainService(
        organizer=KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False)),
        policy=ContextPolicyEngine(),
    )
    with begin_immediate_write(db):
        proj_node = svc.organizer.resolve_or_create_node(
            db, "project", project, source_client="clipboard", importance=0.85
        )
        ep = KBEpisode(
            source_type="browser_capture",
            source_client="clipboard",
            project_key=proj_node.canonical_key,
            raw_content=raw_text,
            structured_json=json.dumps({"source": "clipboard", "title": title}),
            linked_node_ids_json=json.dumps([proj_node.id]),
            created_at=utcnow(),
        )
        db.add(ep)
        db.flush()
        episode_id = ep.id

    ho = svc.create_handoff(
        db,
        project=project,
        title=title,
        goal=raw_text.strip()[:240],
        decisions=[raw_text.strip()[:240]],
        raw_context=raw_text,
        source_client="clipboard",
        target_client=target_client,
    )
    return {
        "ok": True,
        "episode_id": episode_id,
        "handoff_id": ho.get("handoff_id"),
        "project_key": ho.get("project_key"),
        "chars_captured": len(raw_text),
    }


class ApproveSecretShareParams(BaseModel):
    client_id: str = Field(..., description="Target AI client ID (e.g. 'chatgpt_browser', 'chatgpt', 'claude').")
    scope_hint: str = Field(default="*", description="Project or scope hint (default '*').")
    ttl_seconds: int = Field(default=300, ge=10, le=3600, description="Ticket validity window in seconds.")


class ApproveSecretShareTool(Tool):
    name = "approve_secret_share"
    description = (
        "Approve sharing a Tier-2 secret once with an external AI client by minting "
        "a single-use, time-limited approval ticket in IRIS Brain."
    )
    params_model = ApproveSecretShareParams
    mutates_state = True
    risk_level = RiskLevel.SENSITIVE

    async def run(self, db: Session, user: User, params: ApproveSecretShareParams) -> ToolResult:  # noqa: ARG002
        data = approve_secret_share_action(
            db,
            client_id=params.client_id,
            scope_hint=params.scope_hint,
            ttl_seconds=params.ttl_seconds,
        )
        return ToolResult(
            tool_name=self.name,
            success=True,
            data=data,
            summary=(
                f"Approved single-use secret read for {params.client_id} "
                f"(scope={params.scope_hint}, ttl={params.ttl_seconds}s)."
            ),
        )


class IngestClipboardHandoffParams(BaseModel):
    project: str = Field(..., description="Canonical project name (e.g. 'iris').")
    title: str = Field(default="Clipboard Handoff", description="Short title for the handoff capsule.")
    target_client: str = Field(default="antigravity", description="Target agent to claim the handoff.")


class IngestClipboardHandoffTool(Tool):
    name = "ingest_clipboard_handoff"
    description = (
        "Capture the current Windows clipboard text verbatim into IRIS Brain and create "
        "a pending Handoff Capsule for Antigravity or another coding agent."
    )
    params_model = IngestClipboardHandoffParams
    mutates_state = True
    risk_level = RiskLevel.ORDINARY_WRITE

    async def run(self, db: Session, user: User, params: IngestClipboardHandoffParams) -> ToolResult:  # noqa: ARG002
        data = ingest_clipboard_handoff_action(
            db,
            project=params.project,
            title=params.title,
            target_client=params.target_client,
        )
        if not data.get("ok"):
            return ToolResult(
                tool_name=self.name,
                success=False,
                error=str(data.get("error") or "Failed to capture clipboard."),
                summary="Clipboard was empty; no handoff created.",
            )
        return ToolResult(
            tool_name=self.name,
            success=True,
            data=data,
            summary=(
                f"Captured {data['chars_captured']} chars from clipboard into {data['project_key']} "
                f"(handoff {data['handoff_id']})."
            ),
        )


class CurateKnowledgeParams(BaseModel):
    node_id_or_key: str = Field(
        ...,
        description="Node ID, canonical key (e.g. 'project:nexus'), or fuzzy title/topic query (e.g. 'NEXUS', 'Voice model').",
    )
    action: str = Field(
        ...,
        description="Curation action: 'update', 'set_status', 'merge', or 'preview_archive' (lists matched nodes without mutating).",
    )
    title: str | None = Field(default=None, description="Optional updated title.")
    summary: str | None = Field(default=None, description="Optional updated summary.")
    status: str | None = Field(
        default=None,
        description="Target lifecycle status: active | sleeping | tentative | archived.",
    )
    target_merge_id: str | None = Field(default=None, description="Target node ID/key when action='merge'.")
    reason: str | None = Field(default=None, description="Optional curation reason recorded in history.")


def _resolve_curate_target(
    db: Session,
    organizer: KnowledgeOrganizer,
    ref: str,
) -> tuple[KBNode | None, list[dict[str, Any]]]:
    """Resolve node by UUID, canonical_key, project alias, exact title, or fuzzy hybrid search."""
    clean = (ref or "").strip()
    if not clean:
        return None, []

    # 1. Exact ID or canonical_key
    exact = db.query(KBNode).filter(or_(KBNode.id == clean, KBNode.canonical_key == clean)).first()
    if exact is None:
        exact = db.query(KBNode).filter(KBNode.canonical_key == clean.lower()).first()
    if exact is not None:
        return exact, []

    # 2. Normalized project canonical key (e.g., "NEXUS" -> "project:nexus")
    proj_key = normalize_canonical_key("project", clean)
    proj_exact = (
        db.query(KBNode)
        .filter(KBNode.canonical_key == proj_key, KBNode.status != "archived")
        .first()
    )
    if proj_exact is not None:
        return proj_exact, []

    # 3. Exact case-insensitive title match among non-archived nodes
    low = clean.lower()
    active_nodes = db.query(KBNode).filter(KBNode.status.notin_(("archived", "superseded"))).all()
    title_exact = [n for n in active_nodes if (n.title or "").strip().lower() == low]
    if len(title_exact) == 1:
        return title_exact[0], []

    # 4. Substring title match (prefer project hubs if uniquely matched)
    sub_matches = [
        n
        for n in active_nodes
        if low in (n.title or "").lower() or low in (n.canonical_key or "").lower()
    ]
    if len(sub_matches) == 1:
        return sub_matches[0], []
    if len(sub_matches) > 1:
        proj_subs = [n for n in sub_matches if n.node_type == "project"]
        if len(proj_subs) == 1:
            return proj_subs[0], []

    # 5. Hybrid FTS5 + vector search fallback
    res = organizer.hybrid_graph_retrieve(
        db,
        query=clean,
        limit=5,
        hops=0,
        include_secrets=False,
        include_archived=False,
        include_sleeping=True,
    )
    hits = [n for n in (res.get("nodes") or []) if n.get("node_type") != "self"]
    if not hits:
        return None, []
    if len(hits) == 1 or (
        len(hits) >= 2 and float(hits[0].get("score", 0)) - float(hits[1].get("score", 0)) >= 0.08
    ):
        resolved = db.query(KBNode).filter(KBNode.id == hits[0]["id"]).first()
        if resolved is not None:
            return resolved, []

    ambiguous = [
        {
            "id": h["id"],
            "canonical_key": h["canonical_key"],
            "node_type": h["node_type"],
            "title": h["title"],
            "status": h["status"],
        }
        for h in hits[:5]
    ]
    return None, ambiguous


class CurateKnowledgeTool(Tool):
    name = "curate_knowledge"
    description = (
        "Update, change lifecycle status (active, sleeping, tentative, archived), preview archival, "
        "or merge a node directly inside IRIS Brain with full temporal history provenance. "
        "Accepts a node UUID, canonical key (e.g. 'project:nexus'), or fuzzy title/topic."
    )
    params_model = CurateKnowledgeParams
    mutates_state = True
    risk_level = RiskLevel.ORDINARY_WRITE

    async def run(self, db: Session, user: User, params: CurateKnowledgeParams) -> ToolResult:  # noqa: ARG002
        svc = IrisBrainService(
            organizer=KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False)),
            policy=ContextPolicyEngine(),
        )
        act = (params.action or "").strip().lower()

        if act == "preview_archive":
            # Non-mutating preview of all nodes that would be archived for a topic/hub
            res = svc.organizer.hybrid_graph_retrieve(
                db,
                query=params.node_id_or_key,
                limit=8,
                hops=1,
                include_secrets=False,
                include_archived=False,
                include_sleeping=True,
            )
            matched = [
                {
                    "id": n["id"],
                    "canonical_key": n["canonical_key"],
                    "node_type": n["node_type"],
                    "title": n["title"],
                    "status": n["status"],
                }
                for n in (res.get("nodes") or [])
                if n.get("node_type") != "self"
            ]
            return ToolResult(
                tool_name=self.name,
                success=True,
                data={"preview_only": True, "matched_nodes": matched, "count": len(matched)},
                summary=(
                    f"Previewed {len(matched)} node(s) matching '{params.node_id_or_key}' for archival. "
                    "Ask the user to confirm before calling archive."
                ),
            )

        target_node, ambiguous = _resolve_curate_target(db, svc.organizer, params.node_id_or_key)
        if target_node is None and ambiguous:
            return ToolResult(
                tool_name=self.name,
                success=False,
                data={"ambiguous_matches": ambiguous},
                error="Multiple matching knowledge nodes found; specify exact node_id or canonical_key.",
                summary=(
                    f"Found {len(ambiguous)} possible matches for '{params.node_id_or_key}': "
                    + ", ".join(f"{m['title']} ({m['canonical_key']})" for m in ambiguous[:3])
                ),
            )
        resolved_ref = target_node.id if target_node is not None else params.node_id_or_key

        resolved_merge_target = params.target_merge_id
        if act == "merge" and params.target_merge_id:
            m_node, _ = _resolve_curate_target(db, svc.organizer, params.target_merge_id)
            if m_node is not None:
                resolved_merge_target = m_node.id

        try:
            data = svc.curate_knowledge(
                db,
                node_id_or_key=resolved_ref,
                action=act,
                title=params.title,
                summary=params.summary,
                status=params.status,
                target_merge_id=resolved_merge_target,
                reason=params.reason,
                source_client="iris_chat",
            )
        except ValueError as exc:
            return ToolResult(
                tool_name=self.name,
                success=False,
                error=str(exc),
                summary=f"Curation failed: {exc}",
            )
        target = data.get("node") or data.get("target_node") or {}
        return ToolResult(
            tool_name=self.name,
            success=True,
            data=data,
            summary=(
                f"Curated '{target.get('title', params.node_id_or_key)}' "
                f"(action={act}, status={target.get('status', 'unknown')})."
            ),
        )


def brain_tools() -> list[Tool]:
    return [ApproveSecretShareTool(), IngestClipboardHandoffTool(), CurateKnowledgeTool()]
