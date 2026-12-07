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
from app.mcp.gateway import BrainGateway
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
    """Resolve node by UUID, canonical_key, project alias, exact title, or BrainGateway query."""
    gateway = BrainGateway(organizer=organizer)
    return gateway.resolve_target(db, ref, include_archived=False, include_sleeping=True)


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
            # Non-mutating preview of all nodes that would be archived for a topic/hub via BrainGateway
            res = svc.gateway.query(
                db,
                query=params.node_id_or_key,
                limit=8,
                hops=1,
                include_secrets=False,
                include_archived=False,
                include_sleeping=True,
                layer_scope="all",
            ).to_dict()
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


class QueryBrainParams(BaseModel):
    query: str = Field(
        ...,
        description="Natural language query, project name, identifier, or topic to search in IRIS Brain v2.",
    )
    project: str | None = Field(
        default=None,
        description="Optional canonical project name or key (e.g. 'iris', 'marketory') to scope results.",
    )
    limit: int = Field(
        default=8,
        ge=1,
        le=20,
        description="Maximum number of knowledge nodes to return.",
    )
    include_sleeping: bool = Field(
        default=True,
        description="Include sleeping projects when explicitly queried (default True).",
    )


class QueryBrainTool(Tool):
    name = "query_brain"
    description = (
        "Authoritative read tool for IRIS Brain v2 (`kb_nodes`, MCP checkpoints, handoffs, "
        "codebase summaries, decisions, preferences, and project briefs). Use this to look up "
        "any project state, past decision, handoff, or stored memory."
    )
    params_model = QueryBrainParams
    mutates_state = False
    risk_level = RiskLevel.READ_ONLY

    async def run(self, db: Session, user: User, params: QueryBrainParams) -> ToolResult:  # noqa: ARG002
        organizer = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
        policy = ContextPolicyEngine()
        gateway = BrainGateway(organizer=organizer, policy=policy)
        res = gateway.query(
            db,
            query=params.query,
            project_key=params.project,
            limit=params.limit,
            hops=1,
            include_secrets=False,
            include_archived=False,
            include_sleeping=params.include_sleeping,
            layer_scope="all",
        ).to_dict()

        safe_nodes: list[dict[str, Any]] = []
        for n in res.get("nodes") or []:
            title_s, _ = policy.scrub_outbound_payload(str(n.get("title") or ""))
            summary_s, _ = policy.scrub_outbound_payload(str(n.get("summary") or ""))
            safe_nodes.append(
                {
                    "id": n.get("id"),
                    "canonical_key": n.get("canonical_key"),
                    "node_type": n.get("node_type"),
                    "title": title_s,
                    "summary": summary_s,
                    "status": n.get("status"),
                    "score": n.get("score"),
                }
            )
        payload = {
            "intent": res.get("intent"),
            "resolved_hubs": res.get("resolved_hubs") or [],
            "nodes": safe_nodes,
            "count": len(safe_nodes),
            "withheld_secrets_count": res.get("withheld_secrets_count", 0),
        }
        top_titles = ", ".join(f"{n['title']} ({n['node_type']})" for n in safe_nodes[:4])
        summary = (
            f"Brain v2 returned {len(safe_nodes)} node(s) (intent={payload['intent']}): {top_titles}"
            if safe_nodes
            else f"No matching IRIS Brain v2 nodes found for '{params.query}'."
        )
        return ToolResult(tool_name=self.name, success=True, data=payload, summary=summary)


def render_brain_v2_context_pack(
    db: Session,
    *,
    max_chars: int = 1200,
    include_preferences: bool = True,
) -> str:
    """Build a compact, screen-safe Brain v2 active context summary via BrainGateway.

    Omits ``sleeping`` and ``archived`` projects while surfacing active project hubs,
    key decisions, recent checkpoints/handoffs, and (optionally) user preferences/identity.
    All text is scrubbed through ``ContextPolicyEngine`` before returning.
    """
    organizer = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    policy = ContextPolicyEngine()
    gateway = BrainGateway(organizer=organizer, policy=policy)

    lines: list[str] = ["IRIS BRAIN (ACTIVE CONTEXT):"]

    # 1. Active projects & key decisions via BrainGateway (omits sleeping & archived)
    brief = gateway.query(
        db,
        query="active projects and key decisions",
        project_key=None,
        explicit_intent="project_brief",
        limit=10,
        hops=1,
        include_secrets=False,
        include_archived=False,
        include_sleeping=False,
        layer_scope="all",
    ).to_dict()

    nodes = brief.get("nodes") or []
    active_projects = [n for n in nodes if n.get("node_type") == "project"]
    active_decisions = [n for n in nodes if n.get("node_type") == "decision"]

    if active_projects:
        proj_strs = []
        for p in active_projects[:5]:
            s = (p.get("summary") or "").strip()[:80]
            proj_strs.append(f"{p.get('title')}" + (f" ({s})" if s else ""))
        lines.append("- Active Projects: " + "; ".join(proj_strs))

    if active_decisions:
        dec_strs = [f"{(d.get('title') or '').strip()[:90]}" for d in active_decisions[:4]]
        lines.append("- Key Decisions: " + "; ".join(dec_strs))

    # 2. Recent MCP checkpoints & pending handoffs (active projects only)
    recent_ops = (
        db.query(KBNode)
        .filter(
            KBNode.node_type.in_(("checkpoint", "handoff")),
            KBNode.status.notin_(("archived", "superseded", "sleeping")),
            KBNode.sensitivity != "secret",
        )
        .order_by(KBNode.updated_at.desc())
        .limit(4)
        .all()
    )
    if recent_ops:
        op_strs = [f"[{n.node_type}] {n.title[:80]}" for n in recent_ops]
        lines.append("- Recent Checkpoints/Handoffs: " + "; ".join(op_strs))

    # 3. User preferences & identity anchored in kb_nodes
    if include_preferences:
        prefs = (
            db.query(KBNode)
            .filter(
                KBNode.node_type.in_(("preference", "identity")),
                KBNode.status == "active",
                KBNode.sensitivity != "secret",
            )
            .order_by(KBNode.importance.desc(), KBNode.updated_at.desc())
            .limit(5)
            .all()
        )
        if prefs:
            pref_strs = [f"{n.title[:90]}" for n in prefs]
            lines.append("- Preferences/Identity: " + "; ".join(pref_strs))

    if len(lines) == 1:
        return ""

    raw_block = "\n".join(lines)
    scrubbed, _ = policy.scrub_outbound_payload(raw_block)
    if len(scrubbed) > max_chars:
        scrubbed = scrubbed[: max(0, max_chars - 3)].rstrip() + "..."
    return scrubbed


def brain_tools() -> list[Tool]:
    return [QueryBrainTool(), ApproveSecretShareTool(), IngestClipboardHandoffTool(), CurateKnowledgeTool()]
