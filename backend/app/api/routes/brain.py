"""Localhost IRIS Brain HTTP Bridge (`/api/brain/*`) for Browser Extension & Local Clients.

Security & Architecture invariants:
1. Loopback-only: rejects non-local callers (allows 127.0.0.1, ::1, localhost, testclient).
2. Inbound (`POST /api/brain/capture-chat`): 100% policy-free and lossless. Stores raw
   transcripts verbatim in `kb_episodes` and organizes canonical nodes/handoffs via
   `KnowledgeOrganizer` + `IrisBrainService`.
3. Outbound (`POST /api/brain/inject-context`): 100% delegated to `IrisBrainService` +
   `ContextPolicyEngine` (egress-only 2-tier policy).
"""

from __future__ import annotations

import json
import math
import re
from typing import Any, Literal

import numpy as np
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import func as safunc, or_, text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import begin_immediate_write, get_db
from app.mcp.analytics import (
    build_undirected_adjacency,
    compute_betweenness_centrality,
    detect_communities,
)
from app.mcp.bridges import reconcile_knowledge_graph
from app.mcp.ingestion import IngestEnvelope, OntologyIngestionPipeline
from app.mcp.ontology import get_default_ontology
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer, _sqlite_vec_available, normalize_canonical_key
from app.mcp.policy import ContextPolicyEngine
from app.mcp.service import IrisBrainService
from app.models.knowledge_brain import KBEdge, KBEpisode, KBNode, MCPPolicyAudit, MCPSyncCursor
from app.utils.datetime import utcnow

router = APIRouter(prefix="/brain", tags=["Brain"])

_REDACTED_TAG_RE = re.compile(r"\[REDACTED:([A-Z0-9_]+)\]")
_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}


def _require_loopback(request: Request) -> None:
    """Restrict /api/brain/* routes strictly to local loopback callers."""
    client_host = (request.client.host if request.client else "") or ""
    if client_host not in _LOOPBACK_HOSTS:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="IRIS Brain bridge is restricted to localhost loopback callers.",
        )


def _get_brain_service() -> IrisBrainService:
    return IrisBrainService(
        organizer=KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False)),
        policy=ContextPolicyEngine(),
    )


# ------------------------------------------------------------------
# Schemas
# ------------------------------------------------------------------


class ChatMessageItem(BaseModel):
    role: str = Field(..., min_length=1, max_length=40)
    content: str = Field(default="")


class CaptureChatIn(BaseModel):
    source_site: Literal["chatgpt", "gemini", "claude", "clipboard"] = "chatgpt"
    url: str = ""
    page_title: str = ""
    project: str = Field(..., min_length=1, max_length=200)
    messages: list[ChatMessageItem] = Field(default_factory=list)
    save_as_handoff: bool = True
    target_client: str = "antigravity"
    goal_override: str = ""
    distill: bool = False


class InjectContextIn(BaseModel):
    client_id: str = Field(..., min_length=1, max_length=120)
    project: str | None = None
    mode: Literal["delta", "brief", "query"] = "delta"
    query: str = ""
    include: list[str] | None = None
    advance_cursor: bool = False
    max_tokens: int = Field(default=1500, ge=200, le=8000)


class ApprovalTicketIn(BaseModel):
    client_id: str = Field(..., min_length=1, max_length=120)
    scope_hint: str = "*"
    ttl_seconds: int = Field(default=300, ge=10, le=3600)
    max_reads: int = Field(default=1, ge=1, le=5)


class CurateNodePatchIn(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=240)
    summary: str | None = None
    status: Literal["active", "sleeping", "tentative", "archived"] | None = None
    reason: str | None = Field(default=None, max_length=400)


class MergeNodeIn(BaseModel):
    target_node_id: str = Field(..., min_length=1, max_length=200)
    reason: str | None = Field(default=None, max_length=400)


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------


def _extract_deterministic_summary(
    messages: list[ChatMessageItem],
    page_title: str,
    goal_override: str,
) -> tuple[str, list[str], list[str], list[str]]:
    """Fast (<5ms), offline extraction of goal, decisions, constraints, and file hints."""
    decisions: list[str] = []
    constraints: list[str] = []
    file_hints: list[str] = []
    file_re = re.compile(r"\b[\w./\\-]+\.(?:py|ts|tsx|js|jsx|json|yaml|yml|md|sql)\b")

    for msg in messages:
        text_val = (msg.content or "").strip()
        if not text_val:
            continue
        for match in file_re.findall(text_val):
            if match not in file_hints and len(file_hints) < 12:
                file_hints.append(match)
        for line in text_val.splitlines():
            clean = line.strip(" -*•\t")
            if len(clean) < 12:
                continue
            low = clean.lower()
            if any(k in low for k in ("decided", "decision", "we will use", "let's use", "architecture:", "plan:")):
                if clean[:220] not in decisions and len(decisions) < 8:
                    decisions.append(clean[:220])
            elif any(k in low for k in ("must ", "constraint", "never ", "do not ", "non-negotiable", "requirement")):
                if clean[:220] not in constraints and len(constraints) < 6:
                    constraints.append(clean[:220])

    if not decisions and messages:
        # Take the last substantive assistant or user turn snippet as fallback decision context
        for msg in reversed(messages):
            snippet = (msg.content or "").strip()
            if snippet:
                decisions.append(snippet[:240])
                break

    goal = (goal_override or "").strip()
    if not goal:
        first_user = next((m.content.strip() for m in messages if m.role.lower() == "user" and m.content.strip()), "")
        goal = (first_user[:240] if first_user else page_title) or "Continue captured browser discussion"

    return goal, decisions, constraints, file_hints


def _optional_cloud_distill(
    transcript: str,
    policy: ContextPolicyEngine,
) -> dict[str, Any] | None:
    """Optional cloud distillation on a transiently scrubbed prompt copy only (never mutates SQLite)."""
    api_key = (getattr(settings, "gemini_api_key", "") or "").strip()
    if not api_key:
        return None
    try:
        from google import genai

        # Mask transient secrets ONLY inside the temporary off-device prompt copy.
        scrubbed_copy, _ = policy.scrub_outbound_payload(transcript[:12000])
        client = genai.Client(api_key=api_key)
        prompt = (
            "Extract JSON with keys: goal (str), decisions (list[str]), constraints (list[str]), "
            "rejected_ideas (list[str]), file_hints (list[str]). Keep items concise.\n\n"
            f"TRANSCRIPT:\n{scrubbed_copy}"
        )
        resp = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=prompt,
        )
        raw = (getattr(resp, "text", "") or "").strip()
        start = raw.find("{")
        end = raw.rfind("}")
        if start >= 0 and end > start:
            return json.loads(raw[start : end + 1])
    except Exception:
        return None
    return None


def _format_outbound_markdown(mode: str, project: str | None, result: dict[str, Any]) -> str:
    """Format an allowed outbound brain payload into crisp, ready-to-paste Markdown."""
    proj_label = project or result.get("project_key") or result.get("project", {}).get("canonical_key") or "global"
    lines: list[str] = []

    if mode == "delta":
        deltas = result.get("deltas") or []
        lines.append(f"## IRIS Progress Update ({proj_label})")
        if not deltas:
            lines.append("No new checkpoints since your last sync.")
            return "\n".join(lines)
        for d in deltas:
            structured = d.get("structured") or {}
            milestone = d.get("milestone") or structured.get("milestone") or f"Update #{d.get('episode_id')}"
            what = d.get("what_changed") or structured.get("what_changed") or d.get("raw_content") or ""
            tests = d.get("tests_status") or structured.get("tests_status")
            blockers = d.get("blockers") or structured.get("blockers") or []
            next_steps = d.get("next_steps") or structured.get("next_steps") or []
            lines.append(f"### {milestone} (from {d.get('source_client', 'agent')})")
            if what:
                lines.append(f"- **Changed:** {what}")
            if tests and tests != "unknown":
                lines.append(f"- **Tests:** {tests}")
            if blockers:
                lines.append(f"- **Blockers:** {', '.join(str(b) for b in blockers)}")
            if next_steps:
                lines.append(f"- **Next:** {', '.join(str(s) for s in next_steps)}")
        return "\n".join(lines)

    if mode == "brief":
        proj_info = result.get("project") or {}
        lines.append(f"## IRIS Project Brief: {proj_info.get('title') or proj_label}")
        if result.get("active_priorities"):
            lines.append("### Active Priorities")
            for p in result["active_priorities"]:
                lines.append(f"- {p.get('title')}: {p.get('summary') or ''}".rstrip(": "))
        if result.get("connected_goals"):
            lines.append("### Connected Goals")
            for g in result["connected_goals"]:
                lines.append(f"- {g.get('title')} ({g.get('status')})")
        if result.get("latest_checkpoints"):
            lines.append("### Latest Checkpoints")
            for cp in result["latest_checkpoints"]:
                lines.append(f"- **{cp.get('title')}**: {cp.get('summary') or ''}".rstrip(": "))
        if result.get("decisions"):
            lines.append("### Key Decisions")
            for dec in result["decisions"]:
                lines.append(f"- {dec.get('summary') or dec.get('title')}")
        if result.get("pending_handoffs"):
            lines.append("### Pending Handoffs")
            for ho in result["pending_handoffs"]:
                lines.append(f"- [{ho.get('status')}] {ho.get('title')}: {ho.get('summary') or ''}".rstrip(": "))
        return "\n".join(lines)

    # mode == "query"
    nodes = result.get("nodes") or []
    lines.append(f"## IRIS Knowledge Recall ({proj_label})")
    if not nodes:
        lines.append("No matching knowledge nodes found.")
        return "\n".join(lines)
    for n in nodes:
        lines.append(f"- **[{n.get('node_type')}] {n.get('title')}**: {n.get('summary') or ''}".rstrip(": "))
    return "\n".join(lines)


# ------------------------------------------------------------------
# Routes
# ------------------------------------------------------------------


@router.get("/health", dependencies=[Depends(_require_loopback)])
def brain_health(db: Session = Depends(get_db)) -> dict[str, Any]:
    total_nodes = db.query(KBNode).count()
    checkpoints = db.query(KBNode).filter(KBNode.node_type == "checkpoint").count()
    pending_handoffs = (
        db.query(KBNode)
        .filter(KBNode.node_type == "handoff", KBNode.status == "pending")
        .count()
    )
    return {
        "status": "ok",
        "nodes": total_nodes,
        "checkpoints": checkpoints,
        "pending_handoffs": pending_handoffs,
        "sqlite_vec_active": _sqlite_vec_available(db),
    }


@router.get("/projects", dependencies=[Depends(_require_loopback)])
def list_brain_projects(db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    projects = (
        db.query(KBNode)
        .filter(KBNode.node_type == "project", KBNode.status != "archived")
        .order_by(KBNode.updated_at.desc())
        .all()
    )
    out: list[dict[str, Any]] = []
    for p in projects:
        edges = (
            db.query(KBEdge)
            .filter(
                KBEdge.valid_to.is_(None),
                or_(KBEdge.source_node_id == p.id, KBEdge.target_node_id == p.id),
            )
            .all()
        )
        neighbor_ids = {
            e.target_node_id if e.source_node_id == p.id else e.source_node_id for e in edges
        }
        pending_ho = 0
        cp_count = 0
        if neighbor_ids:
            neighbors = db.query(KBNode).filter(KBNode.id.in_(neighbor_ids)).all()
            pending_ho = sum(1 for n in neighbors if n.node_type == "handoff" and n.status == "pending")
            cp_count = sum(1 for n in neighbors if n.node_type == "checkpoint")
        slug = p.canonical_key.split(":", 1)[-1] if ":" in p.canonical_key else p.canonical_key
        out.append(
            {
                "canonical_key": p.canonical_key,
                "slug": slug,
                "title": p.title,
                "pending_handoffs": pending_ho,
                "checkpoints": cp_count,
            }
        )
    return out


@router.post("/capture-chat", dependencies=[Depends(_require_loopback)])
def capture_browser_chat(
    payload: CaptureChatIn,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Unrestricted, policy-free inbound capture of a browser AI conversation."""
    service = _get_brain_service()
    source_client = f"{payload.source_site}_browser"

    transcript_lines = []
    for msg in payload.messages:
        transcript_lines.append(f"[{msg.role.upper()}]\n{msg.content}")
    full_transcript = "\n\n".join(transcript_lines)

    # 1. Deterministic SHA-256 fingerprint for idempotent offline-queue replays
    import hashlib

    norm_url = (payload.url or "").strip().rstrip("/").lower()
    last_msg_text = payload.messages[-1].content.strip() if payload.messages else ""
    last_msg_hash = hashlib.sha256(last_msg_text.encode("utf-8")).hexdigest()[:24]
    fp_raw = f"capture_chat|{payload.source_site.lower()}|{norm_url}|{len(payload.messages)}|{last_msg_hash}"
    capture_fingerprint = hashlib.sha256(fp_raw.encode("utf-8")).hexdigest()[:32]

    # Route strictly through BrainGateway.ingest (never bypass via OntologyIngestionPipeline directly)
    with begin_immediate_write(db):
        ingest_res = service.gateway.ingest(
            db,
            IngestEnvelope(
                source_type="browser_capture",
                source_client=source_client,
                raw_content=full_transcript,
                project_hint=payload.project,
                structured_nodes=[],
                fingerprint=capture_fingerprint,
                structured_meta={
                    "source_site": payload.source_site,
                    "url": payload.url,
                    "page_title": payload.page_title,
                    "message_count": len(payload.messages),
                },
            ),
        )
        episode_id = ingest_res.episode_id
        project_key = ingest_res.project_key

    if ingest_res.skipped_duplicate:
        return {
            "ok": True,
            "skipped_duplicate": True,
            "episode_id": None,
            "handoff_id": None,
            "project_key": normalize_canonical_key("project", payload.project),
            "source_site": payload.source_site,
            "messages_captured": len(payload.messages),
            "chars_captured": len(full_transcript),
            "decisions_extracted": 0,
        }

    # 2. Extract decisions/constraints deterministically (or opt-in cloud distill on scrubbed copy)
    goal, decisions, constraints, file_hints = _extract_deterministic_summary(
        payload.messages, payload.page_title, payload.goal_override
    )
    rejected_ideas: list[str] = []
    if payload.distill and full_transcript:
        distilled = _optional_cloud_distill(full_transcript, service.policy)
        if distilled:
            goal = str(distilled.get("goal") or goal)
            decisions = [str(d) for d in (distilled.get("decisions") or decisions)]
            constraints = [str(c) for c in (distilled.get("constraints") or constraints)]
            rejected_ideas = [str(r) for r in (distilled.get("rejected_ideas") or [])]
            file_hints = [str(f) for f in (distilled.get("file_hints") or file_hints)]

    # 3. Optional claimable Handoff Capsule for antigravity
    handoff_id: str | None = None
    if payload.save_as_handoff:
        ho_title = (payload.page_title or f"{payload.source_site.title()} Handoff").strip()[:160]
        ho = service.create_handoff(
            db,
            project=payload.project,
            title=ho_title,
            goal=goal,
            decisions=decisions,
            constraints=constraints,
            rejected_ideas=rejected_ideas,
            file_hints=file_hints,
            raw_context=full_transcript,
            source_client=source_client,
            target_client=payload.target_client,
        )
        handoff_id = ho.get("handoff_id")

    return {
        "ok": True,
        "episode_id": episode_id,
        "project_key": project_key,
        "handoff_id": handoff_id,
        "messages_captured": len(payload.messages),
    }


@router.post("/inject-context", dependencies=[Depends(_require_loopback)])
def inject_context(
    payload: InjectContextIn,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Egress-only policy-gated outbound context retrieval & Markdown formatting."""
    service = _get_brain_service()

    if payload.mode == "delta":
        if not payload.project:
            raise HTTPException(status_code=400, detail="project is required for mode='delta'.")
        result = service.get_progress_delta(
            db,
            client_id=payload.client_id,
            project=payload.project,
            include=payload.include,
            advance_cursor=payload.advance_cursor,
        )
    elif payload.mode == "brief":
        if not payload.project:
            raise HTTPException(status_code=400, detail="project is required for mode='brief'.")
        result = service.get_context_pack(
            db,
            client_id=payload.client_id,
            project=payload.project,
            task_hint=payload.query,
            max_tokens=payload.max_tokens,
        )
    else:
        if not payload.query.strip():
            raise HTTPException(status_code=400, detail="query is required for mode='query'.")
        result = service.search_knowledge(
            db,
            client_id=payload.client_id,
            query=payload.query,
            project=payload.project,
            limit=8,
        )

    pol = result.get("policy") or {}
    allowed = bool(pol.get("allowed", False))
    tier = str(pol.get("tier", "operational"))
    decision = str(pol.get("decision", "deny"))
    redacted_count = int(pol.get("redacted_count", 0))
    withheld_secrets_count = int(result.get("withheld_secrets_count", 0))

    if not allowed:
        return {
            "allowed": False,
            "tier": tier,
            "decision": decision,
            "redacted_count": 0,
            "redacted_types": [],
            "withheld_secrets_count": max(1, withheld_secrets_count),
            "formatted_text": "",
            "meta": {
                "error": result.get("error", "secret_approval_required"),
                "message": result.get("message", "Tier 2 secret approval required."),
            },
        }

    formatted_text = _format_outbound_markdown(payload.mode, payload.project, result)
    redacted_types = sorted(set(_REDACTED_TAG_RE.findall(json.dumps(result, default=str))))

    meta: dict[str, Any] = {
        "mode": payload.mode,
        "project_key": result.get("project_key") or (result.get("project") or {}).get("canonical_key"),
    }
    if payload.mode == "delta":
        meta["delta_count"] = result.get("delta_count", 0)
        meta["previous_cursor"] = result.get("previous_cursor", 0)
        meta["new_cursor"] = result.get("new_cursor", 0)
    elif payload.mode == "query":
        meta["result_count"] = len(result.get("nodes") or [])

    return {
        "allowed": True,
        "tier": tier,
        "decision": decision,
        "redacted_count": redacted_count,
        "redacted_types": redacted_types,
        "withheld_secrets_count": withheld_secrets_count,
        "formatted_text": formatted_text,
        "meta": meta,
    }


@router.post("/approvals", dependencies=[Depends(_require_loopback)])
def create_secret_approval(
    payload: ApprovalTicketIn,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Mint a single-use Tier-2 secret release ticket."""
    service = _get_brain_service()
    return service.mint_secret_approval_ticket(
        db,
        client_id=payload.client_id,
        scope_hint=payload.scope_hint,
        ttl_seconds=payload.ttl_seconds,
        max_reads=payload.max_reads,
        approved_by="local_user",
    )


@router.get("/audit", dependencies=[Depends(_require_loopback)])
def get_brain_audit(
    limit: int = Query(default=30, ge=1, le=200),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Return recent egress policy audit rows, pending handoffs, and recent checkpoints (metadata only)."""
    audits = (
        db.query(MCPPolicyAudit)
        .order_by(MCPPolicyAudit.id.desc())
        .limit(limit)
        .all()
    )
    pending_handoffs = (
        db.query(KBNode)
        .filter(KBNode.node_type == "handoff", KBNode.status == "pending")
        .order_by(KBNode.created_at.desc())
        .limit(10)
        .all()
    )
    recent_checkpoints = (
        db.query(KBNode)
        .filter(KBNode.node_type == "checkpoint")
        .order_by(KBNode.created_at.desc())
        .limit(10)
        .all()
    )
    return {
        "audit": [
            {
                "id": a.id,
                "client_id": a.client_id,
                "operation": a.operation,
                "tier": a.tier,
                "decision": a.decision,
                "redacted_count": a.redacted_count,
                "details": json.loads(a.details_json or "{}"),
                "created_at": a.created_at.isoformat() if a.created_at else None,
            }
            for a in audits
        ],
        "pending_handoffs": [
            {
                "id": h.id,
                "title": h.title,
                "status": h.status,
                "source_client": h.source_client,
                "created_at": h.created_at.isoformat() if h.created_at else None,
            }
            for h in pending_handoffs
        ],
        "recent_checkpoints": [
            {
                "id": c.id,
                "title": c.title,
                "source_client": c.source_client,
                "created_at": c.created_at.isoformat() if c.created_at else None,
            }
            for c in recent_checkpoints
        ],
    }


@router.get("/ontology", dependencies=[Depends(_require_loopback)])
def get_brain_ontology(db: Session = Depends(get_db)) -> dict[str, Any]:
    """Return canonical ontology classes, relations, and live graph node/edge counts (zero secrets)."""
    ontology = get_default_ontology()
    node_counts = {
        str(nt): int(cnt)
        for nt, cnt in db.query(KBNode.node_type, safunc.count(KBNode.id))
        .group_by(KBNode.node_type)
        .all()
    }
    edge_counts = {
        str(rt): int(cnt)
        for rt, cnt in db.query(KBEdge.relation_type, safunc.count(KBEdge.id))
        .group_by(KBEdge.relation_type)
        .all()
    }
    return {
        **ontology.to_introspection_dict(),
        "live_counts": {
            "nodes_by_class": node_counts,
            "edges_by_relation": edge_counts,
            "total_nodes": sum(node_counts.values()),
            "total_edges": sum(edge_counts.values()),
        },
    }


# ------------------------------------------------------------------
# Phase 6: Read-Only 3D Spatial Brain Observatory & Telemetry Routes
# ------------------------------------------------------------------

_LOCKED_SECRET_MASK = "[PROTECTED SECRET NODE — LOCKED BY POLICY]"


def _safe_json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _screen_safe_node_fields(
    node: KBNode,
    policy: ContextPolicyEngine,
) -> tuple[str, dict[str, Any]]:
    """Return screen-safe (summary, attributes) without ever mutating SQLite."""
    if str(node.sensitivity or "").lower() == "secret":
        return _LOCKED_SECRET_MASK, {"locked": True, "policy": _LOCKED_SECRET_MASK}
    attrs = _safe_json_loads(node.attributes_json, {})
    scrubbed, _ = policy.scrub_outbound_payload({"summary": node.summary or "", "attributes": attrs})
    return str(scrubbed.get("summary") or ""), dict(scrubbed.get("attributes") or {})


def _compute_semantic_coords(nodes: list[KBNode]) -> tuple[dict[str, tuple[float, float, float]], bool]:
    """Compute centered 3D SVD/PCA coordinates in [-180, 180] from node embeddings, with golden-sphere fallback."""
    embedded_ids: list[str] = []
    vectors: list[np.ndarray] = []
    target_dim: int | None = None

    for n in nodes:
        if n.embedding_blob and n.embedding_dim and n.embedding_dim > 0:
            if target_dim is None:
                target_dim = int(n.embedding_dim)
            if int(n.embedding_dim) == target_dim and len(n.embedding_blob) == target_dim * 4:
                vec = np.frombuffer(n.embedding_blob, dtype=np.float32)
                if np.all(np.isfinite(vec)):
                    embedded_ids.append(n.id)
                    vectors.append(vec)

    coords_map: dict[str, tuple[float, float, float]] = {}
    has_semantic = False

    if len(vectors) >= 3:
        mat = np.vstack(vectors).astype(np.float64)
        centered = mat - mat.mean(axis=0, keepdims=True)
        try:
            u, s, _ = np.linalg.svd(centered, full_matrices=False)
            k = min(3, u.shape[1])
            proj = np.zeros((mat.shape[0], 3), dtype=np.float64)
            proj[:, :k] = u[:, :k] * s[:k]
            max_abs = float(np.max(np.abs(proj)))
            if max_abs > 1e-8 and np.isfinite(max_abs):
                proj = (proj / max_abs) * 180.0
                has_semantic = True
            for nid, row in zip(embedded_ids, proj):
                coords_map[nid] = (
                    round(float(row[0]), 2),
                    round(float(row[1]), 2),
                    round(float(row[2]), 2),
                )
        except Exception:
            has_semantic = False

    # Deterministic golden-sphere fallback for any remaining nodes
    missing = [n for n in nodes if n.id not in coords_map]
    total_missing = max(1, len(missing))
    golden_angle = math.pi * (3.0 - math.sqrt(5.0))
    for i, n in enumerate(missing):
        y = 1.0 - (i / float(max(1, total_missing - 1))) * 2.0 if total_missing > 1 else 0.0
        radius = math.sqrt(max(0.0, 1.0 - y * y))
        theta = golden_angle * i
        scale = 120.0
        coords_map[n.id] = (
            round(math.cos(theta) * radius * scale, 2),
            round(y * scale, 2),
            round(math.sin(theta) * radius * scale, 2),
        )

    return coords_map, has_semantic


@router.get("/graph", dependencies=[Depends(_require_loopback)])
def get_brain_graph(
    include_superseded: bool = Query(default=False),
    include_execution: bool = Query(default=False),
    include_sleeping: bool = Query(default=True),
    expand_project_execution: str | None = Query(default=None),
    project: str | None = Query(default=None),
    node_types: str | None = Query(default=None),
    limit: int = Query(default=800, ge=1, le=2000),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Return Two-Layer screen-safe 3D graph (Layer 1 knowledge by default, Layer 2 on demand)."""
    policy = ContextPolicyEngine()
    ontology = get_default_ontology()
    knowledge_classes = ontology.get_classes_by_layer("knowledge")
    execution_classes = ontology.get_classes_by_layer("execution")

    q = db.query(KBNode).filter(KBNode.status != "archived")
    if not include_superseded:
        q = q.filter(KBNode.status != "superseded")
    if not include_sleeping:
        q = q.filter(KBNode.status != "sleeping")
    if node_types:
        allowed_types = [t.strip().lower() for t in node_types.split(",") if t.strip()]
        if allowed_types:
            q = q.filter(KBNode.node_type.in_(allowed_types))

    if project:
        norm_proj = normalize_canonical_key("project", project)
        proj_node = db.query(KBNode).filter(KBNode.canonical_key == norm_proj).first()
        if proj_node is None:
            return {
                "nodes": [],
                "edges": [],
                "communities": [],
                "meta": {
                    "total_nodes": 0,
                    "total_edges": 0,
                    "active_nodes": 0,
                    "superseded_nodes": 0,
                    "knowledge_nodes": 0,
                    "execution_nodes": 0,
                    "include_execution": include_execution,
                    "has_semantic_coords": False,
                    "sqlite_vec_active": _sqlite_vec_available(db),
                },
            }
        proj_edges = (
            db.query(KBEdge)
            .filter(or_(KBEdge.source_node_id == proj_node.id, KBEdge.target_node_id == proj_node.id))
            .all()
        )
        subgraph_ids = {proj_node.id}
        for e in proj_edges:
            subgraph_ids.add(e.source_node_id)
            subgraph_ids.add(e.target_node_id)
        q = q.filter(KBNode.id.in_(subgraph_ids))

    all_candidate_nodes = q.order_by(KBNode.importance.desc(), KBNode.updated_at.desc()).limit(limit).all()

    # Determine which Layer 2 execution nodes to include
    expanded_exec_ids: set[str] = set()
    if expand_project_execution and not include_execution:
        raw_exp = expand_project_execution.strip()
        exp_key = (
            raw_exp.lower()
            if ":" in raw_exp
            else normalize_canonical_key("project", raw_exp)
        )
        anchor = db.query(KBNode).filter(KBNode.canonical_key == exp_key).first()
        if anchor is not None:
            anchor_edges = (
                db.query(KBEdge)
                .filter(or_(KBEdge.source_node_id == anchor.id, KBEdge.target_node_id == anchor.id))
                .all()
            )
            for e in anchor_edges:
                other_id = e.target_node_id if e.source_node_id == anchor.id else e.source_node_id
                expanded_exec_ids.add(other_id)

    if include_execution or node_types:
        nodes = all_candidate_nodes
    else:
        nodes = [
            n
            for n in all_candidate_nodes
            if (n.node_type in knowledge_classes) or (n.id in expanded_exec_ids)
        ]

    node_id_set = {n.id for n in nodes}
    edges = (
        db.query(KBEdge)
        .filter(
            KBEdge.source_node_id.in_(node_id_set),
            KBEdge.target_node_id.in_(node_id_set),
        )
        .all()
        if node_id_set
        else []
    )

    # Compute attached hidden execution summaries for project & self hubs
    hub_ids = {n.id for n in nodes if n.node_type in ("project", "self")}
    exec_summaries: dict[str, dict[str, int]] = {
        hid: {"goals": 0, "tasks": 0, "checkpoints": 0, "handoffs": 0} for hid in hub_ids
    }
    if hub_ids:
        all_hub_edges = (
            db.query(KBEdge)
            .filter(or_(KBEdge.source_node_id.in_(hub_ids), KBEdge.target_node_id.in_(hub_ids)))
            .all()
        )
        neighbor_ids_all = {
            e.target_node_id if e.source_node_id in hub_ids else e.source_node_id
            for e in all_hub_edges
        }
        nb_map = (
            {n.id: n for n in db.query(KBNode).filter(KBNode.id.in_(neighbor_ids_all), KBNode.status != "archived").all()}
            if neighbor_ids_all
            else {}
        )
        seen_pairs: set[tuple[str, str]] = set()
        for e in all_hub_edges:
            for hid, other_id in ((e.source_node_id, e.target_node_id), (e.target_node_id, e.source_node_id)):
                if hid not in hub_ids or (hid, other_id) in seen_pairs:
                    continue
                seen_pairs.add((hid, other_id))
                nb = nb_map.get(other_id)
                if nb is None:
                    continue
                if nb.node_type == "goal":
                    exec_summaries[hid]["goals"] += 1
                elif nb.node_type == "task":
                    exec_summaries[hid]["tasks"] += 1
                elif nb.node_type == "checkpoint":
                    exec_summaries[hid]["checkpoints"] += 1
                elif nb.node_type == "handoff":
                    exec_summaries[hid]["handoffs"] += 1

    # Compute pure-Python graph analytics (degree, betweenness, communities)
    adj = build_undirected_adjacency(
        [n.id for n in nodes],
        [(e.source_node_id, e.target_node_id, float(e.weight)) for e in edges],
    )
    betweenness = compute_betweenness_centrality([n.id for n in nodes], adj)
    node_to_comm, communities = detect_communities(
        [{"id": n.id, "node_type": n.node_type, "title": n.title} for n in nodes],
        adj,
        betweenness,
    )
    comm_label_map = {c["id"]: c["label"] for c in communities}

    coords_map, has_semantic = _compute_semantic_coords(nodes)
    project_id_to_key = {n.id: n.canonical_key for n in nodes if n.node_type == "project"}

    nodes_out: list[dict[str, Any]] = []
    active_count = 0
    superseded_count = 0
    sleeping_count = 0
    l1_count = 0
    l2_count = 0

    for n in nodes:
        if n.status == "superseded":
            superseded_count += 1
        elif n.status == "sleeping":
            sleeping_count += 1
        else:
            active_count += 1
        layer = ontology.get_layer(n.node_type)
        if layer == "execution":
            l2_count += 1
        else:
            l1_count += 1

        safe_summary, safe_attrs = _screen_safe_node_fields(n, policy)
        sx, sy, sz = coords_map[n.id]
        cid = node_to_comm.get(n.id, 1)
        deg = len(adj.get(n.id, {}))
        exec_sum = exec_summaries.get(n.id)
        ev_count = deg + (sum(exec_sum.values()) if exec_sum else 0)

        tier = 0 if n.node_type == "self" else (1 if n.node_type == "project" else 2)
        connected_projects = [
            project_id_to_key[nb_id]
            for nb_id in adj.get(n.id, {})
            if nb_id in project_id_to_key
        ]
        primary_project_key = (
            connected_projects[0]
            if (tier == 2 and len(connected_projects) == 1)
            else None
        )
        history_list = safe_attrs.get("history") if isinstance(safe_attrs.get("history"), list) else []

        item: dict[str, Any] = {
            "id": n.id,
            "node_type": n.node_type,
            "layer": layer,
            "tier": tier,
            "primary_project_key": primary_project_key,
            "history_count": len(history_list),
            "canonical_key": n.canonical_key,
            "title": n.title,
            "summary": safe_summary,
            "status": n.status,
            "sensitivity": n.sensitivity,
            "importance": float(n.importance),
            "source_client": n.source_client,
            "degree": deg,
            "betweenness": betweenness.get(n.id, 0.0),
            "community_id": cid,
            "community_label": comm_label_map.get(cid, "01 · Core"),
            "evidence_count": ev_count,
            "sx": sx,
            "sy": sy,
            "sz": sz,
            "created_at": n.created_at.isoformat() if n.created_at else None,
            "updated_at": n.updated_at.isoformat() if n.updated_at else None,
        }
        if exec_sum is not None:
            item["execution_summary"] = exec_sum
        nodes_out.append(item)

    edges_out = [
        {
            "id": e.id,
            "source": e.source_node_id,
            "target": e.target_node_id,
            "relation_type": e.relation_type,
            "weight": float(e.weight),
            "valid_from": e.valid_from.isoformat() if e.valid_from else None,
            "valid_to": e.valid_to.isoformat() if e.valid_to else None,
        }
        for e in edges
    ]

    return {
        "nodes": nodes_out,
        "edges": edges_out,
        "communities": communities,
        "meta": {
            "total_nodes": len(nodes_out),
            "total_edges": len(edges_out),
            "active_nodes": active_count,
            "sleeping_nodes": sleeping_count,
            "superseded_nodes": superseded_count,
            "knowledge_nodes": l1_count,
            "execution_nodes": l2_count,
            "include_execution": include_execution,
            "include_sleeping": include_sleeping,
            "has_semantic_coords": has_semantic,
            "sqlite_vec_active": _sqlite_vec_available(db),
        },
    }


@router.get("/graph/node/{node_id}", dependencies=[Depends(_require_loopback)])
def get_brain_graph_node(node_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    """Return full screen-safe details, connections, SUPERSEDES lineage, and origin episodes for one node."""
    node = db.query(KBNode).filter(KBNode.id == node_id).first()
    if node is None:
        raise HTTPException(status_code=404, detail="Knowledge node not found.")

    policy = ContextPolicyEngine()
    safe_summary, safe_attrs = _screen_safe_node_fields(node, policy)
    aliases = _safe_json_loads(node.aliases_json, [])

    out_edges = db.query(KBEdge).filter(KBEdge.source_node_id == node.id).all()
    in_edges = db.query(KBEdge).filter(KBEdge.target_node_id == node.id).all()

    neighbor_ids = {e.target_node_id for e in out_edges} | {e.source_node_id for e in in_edges}
    neighbors_map = (
        {n.id: n for n in db.query(KBNode).filter(KBNode.id.in_(neighbor_ids)).all()}
        if neighbor_ids
        else {}
    )

    def _serialize_neighbor(n: KBNode | None) -> dict[str, Any] | None:
        if n is None:
            return None
        if n.sensitivity == "secret":
            safe_title = "[PROTECTED SECRET NODE]"
            safe_key = f"{n.node_type}:[protected]"
        else:
            scrubbed, _ = policy.scrub_outbound_payload(n.title or "")
            safe_title = str(scrubbed)
            safe_key = n.canonical_key
        return {
            "id": n.id,
            "title": safe_title,
            "node_type": n.node_type,
            "canonical_key": safe_key,
            "status": n.status,
            "sensitivity": n.sensitivity,
        }

    outgoing_out = [
        {
            "id": e.id,
            "relation_type": e.relation_type,
            "weight": float(e.weight),
            "valid_to": e.valid_to.isoformat() if e.valid_to else None,
            "neighbor": _serialize_neighbor(neighbors_map.get(e.target_node_id)),
        }
        for e in out_edges
    ]
    incoming_out = [
        {
            "id": e.id,
            "relation_type": e.relation_type,
            "weight": float(e.weight),
            "valid_to": e.valid_to.isoformat() if e.valid_to else None,
            "neighbor": _serialize_neighbor(neighbors_map.get(e.source_node_id)),
        }
        for e in in_edges
    ]

    # Walk full SUPERSEDES lineage (older ancestors this node replaced + newer nodes that replaced this node)
    older_chain: list[dict[str, Any]] = []
    visited = {node.id}
    cur_id = node.id
    for _ in range(15):
        sup_edge = (
            db.query(KBEdge)
            .filter(KBEdge.source_node_id == cur_id, KBEdge.relation_type == "SUPERSEDES")
            .first()
        )
        if not sup_edge or sup_edge.target_node_id in visited:
            break
        visited.add(sup_edge.target_node_id)
        old_n = db.query(KBNode).filter(KBNode.id == sup_edge.target_node_id).first()
        if not old_n:
            break
        old_sum, _ = _screen_safe_node_fields(old_n, policy)
        older_chain.append(
            {
                "id": old_n.id,
                "title": old_n.title,
                "summary": old_sum[:240],
                "status": old_n.status,
                "updated_at": old_n.updated_at.isoformat() if old_n.updated_at else None,
            }
        )
        cur_id = old_n.id

    newer_chain: list[dict[str, Any]] = []
    cur_id = node.id
    for _ in range(15):
        sup_edge = (
            db.query(KBEdge)
            .filter(KBEdge.target_node_id == cur_id, KBEdge.relation_type == "SUPERSEDES")
            .first()
        )
        if not sup_edge or sup_edge.source_node_id in visited:
            break
        visited.add(sup_edge.source_node_id)
        new_n = db.query(KBNode).filter(KBNode.id == sup_edge.source_node_id).first()
        if not new_n:
            break
        new_sum, _ = _screen_safe_node_fields(new_n, policy)
        newer_chain.append(
            {
                "id": new_n.id,
                "title": new_n.title,
                "summary": new_sum[:240],
                "status": new_n.status,
                "updated_at": new_n.updated_at.isoformat() if new_n.updated_at else None,
            }
        )
        cur_id = new_n.id

    # Linked origin episodes (scrubbed preview)
    linked_eps = (
        db.query(KBEpisode)
        .filter(KBEpisode.linked_node_ids_json.contains(node.id))
        .order_by(KBEpisode.id.desc())
        .limit(8)
        .all()
    )
    episodes_out = []
    for ep in linked_eps:
        if str(node.sensitivity or "").lower() == "secret":
            snippet = _LOCKED_SECRET_MASK
        else:
            scrubbed_ep, _ = policy.scrub_outbound_payload((ep.raw_content or "")[:280])
            snippet = str(scrubbed_ep)
        episodes_out.append(
            {
                "id": ep.id,
                "source_type": ep.source_type,
                "source_client": ep.source_client,
                "created_at": ep.created_at.isoformat() if ep.created_at else None,
                "preview": snippet,
            }
        )

    ontology = get_default_ontology()
    execution_classes = ontology.get_classes_by_layer("execution")
    attached_execution: dict[str, list[dict[str, Any]]] = {
        "goals": [],
        "tasks": [],
        "checkpoints": [],
        "handoffs": [],
        "priorities": [],
        "blockers": [],
    }
    bucket_map = {
        "goal": "goals",
        "task": "tasks",
        "checkpoint": "checkpoints",
        "handoff": "handoffs",
        "priority": "priorities",
        "blocker": "blockers",
    }
    for nb in neighbors_map.values():
        if nb.node_type in execution_classes and nb.status != "archived":
            nb_sum, _ = _screen_safe_node_fields(nb, policy)
            attached_execution[bucket_map[nb.node_type]].append(
                {
                    "id": nb.id,
                    "title": nb.title,
                    "summary": nb_sum[:200],
                    "status": nb.status,
                    "node_type": nb.node_type,
                }
            )

    safe_history = safe_attrs.get("history") if isinstance(safe_attrs.get("history"), list) else []
    raw_sources = safe_attrs.get("sources") if isinstance(safe_attrs.get("sources"), list) else []
    provenance_sources = list(dict.fromkeys([*(str(s) for s in raw_sources if s), node.source_client]))

    return {
        "id": node.id,
        "node_type": node.node_type,
        "layer": ontology.get_layer(node.node_type),
        "canonical_key": node.canonical_key,
        "title": node.title,
        "summary": safe_summary,
        "attributes": safe_attrs,
        "history": safe_history,
        "sources": provenance_sources,
        "aliases": aliases,
        "ref_table": node.ref_table,
        "ref_id": node.ref_id,
        "status": node.status,
        "sensitivity": node.sensitivity,
        "importance": float(node.importance),
        "source_client": node.source_client,
        "created_at": node.created_at.isoformat() if node.created_at else None,
        "updated_at": node.updated_at.isoformat() if node.updated_at else None,
        "incoming_edges": incoming_out,
        "outgoing_edges": outgoing_out,
        "supersedes_chain": {
            "older": older_chain,
            "newer": newer_chain,
        },
        "episodes": episodes_out,
        "evidence": {
            "statements": episodes_out,
            "attached_execution": attached_execution,
        },
    }


@router.patch("/graph/node/{node_id}", dependencies=[Depends(_require_loopback)])
def patch_brain_graph_node(
    node_id: str,
    payload: CurateNodePatchIn,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Directly update title/summary/status on a knowledge node with in-place history provenance."""
    organizer = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    policy = ContextPolicyEngine()
    action = (
        "update"
        if (payload.title is not None or payload.summary is not None)
        else "set_status"
    )
    if action == "set_status" and payload.status is None:
        raise HTTPException(status_code=400, detail="Provide title, summary, or status to update.")
    try:
        with begin_immediate_write(db):
            res = organizer.curate_node(
                db,
                node_id_or_key=node_id,
                action=action,
                title=payload.title,
                summary=payload.summary,
                status=payload.status,
                reason=payload.reason,
                source_client="brain_ui",
            )
    except ValueError as exc:
        code = 404 if "not found" in str(exc).lower() else 400
        raise HTTPException(status_code=code, detail=str(exc)) from exc

    updated_node = db.query(KBNode).filter(KBNode.id == node_id).first()
    if updated_node is None:
        raise HTTPException(status_code=404, detail="Knowledge node not found.")
    safe_summary, safe_attrs = _screen_safe_node_fields(updated_node, policy)
    return {
        "ok": True,
        "action": res.get("action"),
        "node": {
            "id": updated_node.id,
            "canonical_key": updated_node.canonical_key,
            "node_type": updated_node.node_type,
            "title": updated_node.title,
            "summary": safe_summary,
            "status": updated_node.status,
            "history": safe_attrs.get("history") if isinstance(safe_attrs.get("history"), list) else [],
            "updated_at": updated_node.updated_at.isoformat() if updated_node.updated_at else None,
        },
    }


@router.post("/graph/node/{node_id}/merge", dependencies=[Depends(_require_loopback)])
def merge_brain_graph_node(
    node_id: str,
    payload: MergeNodeIn,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Merge duplicate node_id into target_node_id, re-pointing edges/episodes and archiving source."""
    organizer = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    policy = ContextPolicyEngine()
    try:
        with begin_immediate_write(db):
            res = organizer.curate_node(
                db,
                node_id_or_key=node_id,
                action="merge",
                target_merge_id=payload.target_node_id,
                reason=payload.reason,
                source_client="brain_ui",
            )
    except ValueError as exc:
        code = 404 if "not found" in str(exc).lower() else 400
        raise HTTPException(status_code=code, detail=str(exc)) from exc

    target_id = (res.get("target_node") or {}).get("id") or payload.target_node_id
    target_node = db.query(KBNode).filter(KBNode.id == target_id).first()
    safe_summary, safe_attrs = (
        _screen_safe_node_fields(target_node, policy)
        if target_node is not None
        else ("", {})
    )
    return {
        "ok": True,
        "action": "merge",
        "merged_node_id": res.get("merged_node_id"),
        "edges_repointed": res.get("edges_repointed", 0),
        "episodes_repointed": res.get("episodes_repointed", 0),
        "target_node": {
            "id": target_node.id if target_node else target_id,
            "canonical_key": target_node.canonical_key if target_node else "",
            "title": target_node.title if target_node else "",
            "summary": safe_summary,
            "status": target_node.status if target_node else "active",
            "history": safe_attrs.get("history") if isinstance(safe_attrs.get("history"), list) else [],
            "sources": safe_attrs.get("sources") if isinstance(safe_attrs.get("sources"), list) else [],
        },
    }


@router.post("/graph/node/{node_id}/archive", dependencies=[Depends(_require_loopback)])
def archive_brain_graph_node(node_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    """Non-destructively archive a stale node out of the active 3D view."""
    node = db.query(KBNode).filter(KBNode.id == node_id).first()
    if node is None:
        raise HTTPException(status_code=404, detail="Knowledge node not found.")
    with begin_immediate_write(db):
        node.status = "archived"
        node.updated_at = utcnow()
    return {"ok": True, "id": node.id, "status": node.status}


@router.post("/graph/reconcile", dependencies=[Depends(_require_loopback)])
def reconcile_brain_graph_endpoint(db: Session = Depends(get_db)) -> dict[str, Any]:
    """Idempotently reconcile existing graph into the Two-Layer Identity & Concept model."""
    return reconcile_knowledge_graph(db)


@router.get("/graph/search", dependencies=[Depends(_require_loopback)])
def search_brain_graph(
    q: str = Query(..., min_length=1, max_length=300),
    project: str | None = Query(default=None),
    limit: int = Query(default=12, ge=1, le=50),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Run hybrid FTS5 + sqlite-vec + graph hop search for 3D neural pathway illumination."""
    organizer = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    policy = ContextPolicyEngine()

    res = organizer.hybrid_graph_retrieve(
        db,
        query=q,
        project_key=project,
        limit=limit,
        hops=1,
        include_secrets=False,
    )
    matches = []
    highlight_node_ids = []
    for n in res.get("nodes") or []:
        scrubbed_sum, _ = policy.scrub_outbound_payload(n.get("summary") or "")
        highlight_node_ids.append(n["id"])
        matches.append(
            {
                "node_id": n["id"],
                "title": n["title"],
                "node_type": n["node_type"],
                "canonical_key": n["canonical_key"],
                "score": float(n.get("score") or 0.0),
                "summary": str(scrubbed_sum)[:220],
            }
        )
    highlight_edge_ids = [e["id"] for e in (res.get("edges") or [])]

    return {
        "query": q,
        "matches": matches,
        "highlight_node_ids": highlight_node_ids,
        "highlight_edge_ids": highlight_edge_ids,
        "withheld_secrets_count": int(res.get("withheld_secrets_count", 0)),
        "vector_backend": res.get("vector_backend", "numpy-blob"),
    }


@router.get("/graph/telemetry", dependencies=[Depends(_require_loopback)])
def get_brain_graph_telemetry(db: Session = Depends(get_db)) -> dict[str, Any]:
    """Comprehensive screen-safe Observatory telemetry (ontology, streams, projects, cursors, ops)."""
    policy = ContextPolicyEngine()

    node_counts = {
        str(nt): int(cnt)
        for nt, cnt in db.query(KBNode.node_type, safunc.count(KBNode.id))
        .group_by(KBNode.node_type)
        .all()
    }
    edge_counts = {
        str(rt): int(cnt)
        for rt, cnt in db.query(KBEdge.relation_type, safunc.count(KBEdge.id))
        .group_by(KBEdge.relation_type)
        .all()
    }
    stream_counts = {
        str(st): int(cnt)
        for st, cnt in db.query(KBEpisode.source_type, safunc.count(KBEpisode.id))
        .group_by(KBEpisode.source_type)
        .all()
    }

    projects_raw = (
        db.query(KBNode)
        .filter(KBNode.node_type == "project", KBNode.status != "archived")
        .order_by(KBNode.updated_at.desc())
        .all()
    )
    projects_out = []
    for p in projects_raw:
        p_edges = (
            db.query(KBEdge)
            .filter(or_(KBEdge.source_node_id == p.id, KBEdge.target_node_id == p.id))
            .all()
        )
        n_ids = {e.target_node_id if e.source_node_id == p.id else e.source_node_id for e in p_edges}
        neighbors = db.query(KBNode).filter(KBNode.id.in_(n_ids)).all() if n_ids else []
        projects_out.append(
            {
                "id": p.id,
                "canonical_key": p.canonical_key,
                "slug": p.canonical_key.split(":", 1)[-1],
                "title": p.title,
                "connected_nodes": len(neighbors),
                "checkpoints": sum(1 for n in neighbors if n.node_type == "checkpoint"),
                "pending_handoffs": sum(
                    1 for n in neighbors if n.node_type == "handoff" and n.status in ("pending", "in_progress")
                ),
            }
        )

    cursors = db.query(MCPSyncCursor).order_by(MCPSyncCursor.updated_at.desc()).all()
    sync_cursors = [
        {
            "client_id": c.client_id,
            "project_key": c.project_key,
            "last_episode_id": c.last_episode_id,
            "updated_at": c.updated_at.isoformat() if c.updated_at else None,
        }
        for c in cursors
    ]

    handoffs = (
        db.query(KBNode)
        .filter(KBNode.node_type == "handoff", KBNode.status.in_(["pending", "in_progress"]))
        .order_by(KBNode.created_at.desc())
        .limit(20)
        .all()
    )
    pending_handoffs = []
    for h in handoffs:
        safe_sum, safe_attrs = _screen_safe_node_fields(h, policy)
        pending_handoffs.append(
            {
                "id": h.id,
                "title": h.title,
                "summary": safe_sum[:200],
                "status": h.status,
                "source_client": h.source_client,
                "target_client": safe_attrs.get("target_client", "antigravity"),
                "created_at": h.created_at.isoformat() if h.created_at else None,
            }
        )

    checkpoints = (
        db.query(KBNode)
        .filter(KBNode.node_type == "checkpoint")
        .order_by(KBNode.created_at.desc())
        .limit(15)
        .all()
    )
    recent_checkpoints = []
    for cp in checkpoints:
        safe_sum, safe_attrs = _screen_safe_node_fields(cp, policy)
        recent_checkpoints.append(
            {
                "id": cp.id,
                "title": cp.title,
                "summary": safe_sum[:200],
                "source_client": cp.source_client,
                "tests_status": safe_attrs.get("tests_status", "unknown"),
                "files_changed": safe_attrs.get("files_changed", []),
                "created_at": cp.created_at.isoformat() if cp.created_at else None,
            }
        )

    audits = db.query(MCPPolicyAudit).order_by(MCPPolicyAudit.id.desc()).limit(25).all()
    recent_audit = [
        {
            "id": a.id,
            "client_id": a.client_id,
            "operation": a.operation,
            "tier": a.tier,
            "decision": a.decision,
            "redacted_count": a.redacted_count,
            "created_at": a.created_at.isoformat() if a.created_at else None,
        }
        for a in audits
    ]

    journal_mode = "unknown"
    try:
        bind = db.get_bind()
        if bind is not None and bind.dialect.name == "sqlite":
            journal_mode = str(db.execute(text("PRAGMA journal_mode")).scalar() or "unknown")
    except Exception:
        pass

    return {
        "ontology_counts": {
            "nodes_by_class": node_counts,
            "edges_by_relation": edge_counts,
        },
        "stream_counts": stream_counts,
        "projects": projects_out,
        "sync_cursors": sync_cursors,
        "pending_handoffs": pending_handoffs,
        "recent_checkpoints": recent_checkpoints,
        "recent_audit": recent_audit,
        "db_status": {
            "journal_mode": journal_mode,
            "sqlite_vec_active": _sqlite_vec_available(db),
            "total_nodes": sum(node_counts.values()),
            "total_edges": sum(edge_counts.values()),
            "total_episodes": sum(stream_counts.values()),
        },
    }
