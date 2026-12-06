"""Root Identity Anchor (`self:kirtan`), Cross-Project Bridge Extractor, and Idempotent Graph Reconciler."""

from __future__ import annotations

import json
import re
from typing import Any

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.database import begin_immediate_write
from app.mcp.ontology import OntologyValidator, get_default_ontology
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
from app.models.knowledge_brain import KBEdge, KBEpisode, KBNode

SELF_CANONICAL_KEY = "self:kirtan"
SELF_TITLE = "Kirtan"

# Canonical Tech Registry: (canonical_key, display_title, regex_pattern)
_TECH_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("tech:python", "Python", re.compile(r"\b(?:python|pytest|pyyaml|pydantic)\b", re.I)),
    ("tech:sqlite-wal", "SQLite WAL", re.compile(r"\b(?:sqlite\s*wal|sqlite3?|iris\.db|wal\s+mode)\b", re.I)),
    ("tech:sqlite-vec", "sqlite-vec", re.compile(r"\b(?:sqlite[-_ ]?vec|vec_distance_cosine)\b", re.I)),
    ("tech:fts5", "SQLite FTS5", re.compile(r"\b(?:fts5|bm25)\b", re.I)),
    ("tech:fastapi", "FastAPI", re.compile(r"\b(?:fastapi|uvicorn|starlette)\b", re.I)),
    ("tech:react", "React", re.compile(r"\b(?:react|jsx|tsx)\b", re.I)),
    ("tech:typescript", "TypeScript", re.compile(r"\b(?:typescript|tsconfig)\b", re.I)),
    ("tech:threejs", "Three.js", re.compile(r"\b(?:three\.?js|3d-force-graph|webgl|unrealbloompass)\b", re.I)),
    ("tech:mcp", "MCP", re.compile(r"\b(?:mcp|mcpserver|model context protocol|stdio_client)\b", re.I)),
    ("tech:gemini-live", "Gemini Live", re.compile(r"\b(?:gemini[- ]?4[- ]?live|gemini[- ]?3\.8[- ]?live|gemini[- ]?live|gemini[- ]?3\.5[- ]?flash)\b", re.I)),
    ("tech:kokoro-tts", "Kokoro TTS", re.compile(r"\b(?:kokoro|kokoro-82m)\b", re.I)),
    ("tech:pytorch", "PyTorch", re.compile(r"\b(?:pytorch|torch)\b", re.I)),
    ("tech:remotion", "Remotion", re.compile(r"\b(?:remotion)\b", re.I)),
    ("tech:playwright", "Playwright", re.compile(r"\b(?:playwright)\b", re.I)),
    ("tech:chrome-extension", "Manifest V3 Extension", re.compile(r"\b(?:manifest\s*v3|mv3|chrome\.runtime|brave/edge extension|browser extension)\b", re.I)),
    ("tech:vite", "Vite", re.compile(r"\b(?:vite)\b", re.I)),
    ("tech:electron", "Electron", re.compile(r"\b(?:electron)\b", re.I)),
    ("tech:docker", "Docker", re.compile(r"\b(?:docker|dockerfile)\b", re.I)),
    ("tech:linux", "Linux", re.compile(r"\b(?:linux|ubuntu|bash)\b", re.I)),
    ("tech:esp32", "ESP32", re.compile(r"\b(?:esp32|esp-idf)\b", re.I)),
    ("tech:arduino", "Arduino", re.compile(r"\b(?:arduino)\b", re.I)),
    ("tech:postgresql", "PostgreSQL", re.compile(r"\b(?:postgres(?:ql)?|supabase|pgvector)\b", re.I)),
    ("tech:websockets", "WebSockets", re.compile(r"\b(?:websocket|ws\b|wss\b)\b", re.I)),
)

# Canonical Reusable Concept Registry: (canonical_key, display_title, regex_pattern)
_CONCEPT_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("concept:multi-agent-orchestration", "Multi-Agent Orchestration", re.compile(r"\b(?:multi[- ]?agent|agent orchestration|cross[- ]?agent|supervisor|subagent)\b", re.I)),
    ("concept:knowledge-graph", "Knowledge Graph", re.compile(r"\b(?:knowledge\s+graph|kb_nodes|kb_edges|graph\s+traversal|constellation)\b", re.I)),
    ("concept:ontology-governance", "Ontology Governance", re.compile(r"\b(?:ontology|ontology\.yaml|ontologyvalidator|domain/range|supersedes)\b", re.I)),
    ("concept:egress-only-policy", "Egress-Only Policy", re.compile(r"\b(?:egress[- ]?only|2[- ]?tier\s+policy|redacted|secret\s+approval|tier[- ]?2\s+secret)\b", re.I)),
    ("concept:hybrid-vector-search", "Hybrid Vector Search", re.compile(r"\b(?:hybrid\s+(?:vector|graph|neural)\s+(?:search|retrieval)|cosine\s+similarity|semantic\s+(?:xyz|vector))\b", re.I)),
    ("concept:local-first-architecture", "Local-First Architecture", re.compile(r"\b(?:local[- ]?first|zero[- ]?background[- ]?ram|zero\s+background\s+daemons?|loopback)\b", re.I)),
    ("concept:voice-pipeline", "Voice Pipeline", re.compile(r"\b(?:voice\s+pipeline|realtime\s+audio|vad|live\s+voice|speech[- ]?to[- ]?text|tts)\b", re.I)),
    ("concept:computer-vision", "Computer Vision", re.compile(r"\b(?:computer\s+vision|screen\s+perception|ocr|yolo|opencv|object\s+detection)\b", re.I)),
    ("concept:context-handoff", "Context Handoff", re.compile(r"\b(?:handoff\s+capsule|progress\s+delta|sync\s+cursor|context\s+pack|context\s+bridge)\b", re.I)),
    ("concept:token-economy", "Token Economy", re.compile(r"\b(?:token[- ]?lean|token[- ]?budget|quota\s+discipline|zero\s+api\s+quota)\b", re.I)),
    ("concept:deterministic-verification", "Deterministic Verification", re.compile(r"\b(?:deterministic|idempotency|idempotent|zero\s+regressions|audit\s+log)\b", re.I)),
    ("concept:spatial-visualization", "Spatial Visualization", re.compile(r"\b(?:3d\s+spatial|brain\s+observatory|cortex|pca|svd|force\s+layout)\b", re.I)),
)


def ensure_self_anchor(db: Session, organizer: KnowledgeOrganizer | None = None) -> KBNode:
    """Deterministically resolve/create the single root anchor node `self:kirtan`."""
    org = organizer or KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    return org.resolve_or_create_node(
        db,
        "self",
        SELF_TITLE,
        canonical_key=SELF_CANONICAL_KEY,
        summary="Personal identity root anchor for Kirtan's unified IRIS Brain.",
        aliases=["Kirtan", "Self", "Me"],
        importance=1.0,
        status="active",
        source_client="iris",
    )


def extract_bridges(text: str) -> dict[str, list[dict[str, str]]]:
    """Deterministically extract canonical shared `tech` and `concept` bridge entities from text."""
    content = (text or "").strip()
    if not content:
        return {"tech": [], "concept": []}

    tech_hits: list[dict[str, str]] = []
    for ckey, title, pat in _TECH_PATTERNS:
        if pat.search(content):
            tech_hits.append({"canonical_key": ckey, "title": title})

    concept_hits: list[dict[str, str]] = []
    for ckey, title, pat in _CONCEPT_PATTERNS:
        if pat.search(content):
            concept_hits.append({"canonical_key": ckey, "title": title})

    return {"tech": tech_hits, "concept": concept_hits}


def attach_bridges_for_text(
    db: Session,
    organizer: KnowledgeOrganizer,
    text: str,
    anchor_node: KBNode,
    *,
    source_client: str = "iris",
) -> list[KBNode]:
    """Materialize shared Layer 1 `tech` & `concept` bridge nodes and link them to `anchor_node`."""
    validator = OntologyValidator(get_default_ontology())
    bridges = extract_bridges(text)
    created: list[KBNode] = []

    for item in bridges["tech"]:
        tnode = organizer.resolve_or_create_node(
            db,
            "tech",
            item["title"],
            canonical_key=item["canonical_key"],
            summary=f"Technology bridge: {item['title']}",
            importance=0.72,
            source_client=source_client,
        )
        ok, _ = validator.validate_edge(anchor_node.node_type, "USES_TECH", "tech")
        if ok and anchor_node.id != tnode.id:
            organizer.link_nodes(db, anchor_node.id, tnode.id, "USES_TECH", weight=1.0)
        created.append(tnode)

    for item in bridges["concept"]:
        cnode = organizer.resolve_or_create_node(
            db,
            "concept",
            item["title"],
            canonical_key=item["canonical_key"],
            summary=f"Architectural/domain concept bridge: {item['title']}",
            importance=0.78,
            source_client=source_client,
        )
        ok, _ = validator.validate_edge(anchor_node.node_type, "APPLIES_CONCEPT", "concept")
        if ok and anchor_node.id != cnode.id:
            organizer.link_nodes(db, anchor_node.id, cnode.id, "APPLIES_CONCEPT", weight=1.0)
        created.append(cnode)

    return created


def reconcile_knowledge_graph(db: Session) -> dict[str, Any]:
    """Idempotently upgrade an existing iris.db graph to the Two-Layer Identity & Concept model."""
    ontology = get_default_ontology()
    organizer = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    knowledge_classes = ontology.get_classes_by_layer("knowledge")
    execution_classes = ontology.get_classes_by_layer("execution")

    before_nodes = db.query(KBNode).filter(KBNode.status != "archived").count()
    before_edges = db.query(KBEdge).count()
    orphans_anchored = 0
    supersedes_folded = 0
    bridges_touched: set[str] = set()

    with begin_immediate_write(db):
        self_node = ensure_self_anchor(db, organizer)

        # 0. Phase 7.1: Fold existing active -[SUPERSEDES]-> old chains into in-place history
        sup_edges = db.query(KBEdge).filter(KBEdge.relation_type == "SUPERSEDES").all()
        for se in sup_edges:
            active_node = db.query(KBNode).filter(KBNode.id == se.source_node_id).first()
            old_node = db.query(KBNode).filter(KBNode.id == se.target_node_id).first()
            if active_node is not None and old_node is not None:
                try:
                    attrs = json.loads(active_node.attributes_json or "{}")
                except Exception:
                    attrs = {}
                history = list(attrs.get("history") or [])
                snap = {
                    "previous_title": old_node.title,
                    "previous_summary": old_node.summary or "",
                    "replaced_at": (old_node.updated_at or active_node.created_at).isoformat()
                    if (old_node.updated_at or active_node.created_at)
                    else "",
                    "replaced_by_client": active_node.source_client or "iris",
                }
                if not any(
                    isinstance(h, dict)
                    and h.get("previous_title") == snap["previous_title"]
                    and h.get("previous_summary") == snap["previous_summary"]
                    for h in history
                ):
                    history.append(snap)
                attrs["history"] = history
                active_node.attributes_json = json.dumps(attrs, default=str)
                old_node.status = "archived"
                db.delete(se)
                db.flush()
                supersedes_folded += 1

        all_nodes = db.query(KBNode).filter(KBNode.status != "archived").all()
        projects = [n for n in all_nodes if n.node_type == "project"]
        projects_by_key = {p.canonical_key: p for p in projects}

        # 1. Link every project to self:kirtan via WORKS_ON
        for proj in projects:
            organizer.link_nodes(db, self_node.id, proj.id, "WORKS_ON", weight=1.0)

        # 2. Link identity / preference / habit_pattern to self:kirtan via DEFINES
        for n in all_nodes:
            if n.node_type in ("identity", "preference", "habit_pattern"):
                organizer.link_nodes(db, n.id, self_node.id, "DEFINES", weight=1.0)

        # 3. Extract shared tech & concept bridges from existing nodes
        for n in all_nodes:
            if n.node_type in ("tech", "concept", "self"):
                continue
            combined_text = f"{n.title}\n{n.summary or ''}"
            # Find parent project if n is not itself a project
            anchor = n if n.node_type == "project" else None
            if anchor is None:
                edges = (
                    db.query(KBEdge)
                    .filter(or_(KBEdge.source_node_id == n.id, KBEdge.target_node_id == n.id))
                    .all()
                )
                for e in edges:
                    other_id = e.target_node_id if e.source_node_id == n.id else e.source_node_id
                    other = next((p for p in projects if p.id == other_id), None)
                    if other is not None:
                        anchor = other
                        break
            if anchor is None and n.node_type in ("decision", "knowledge", "fact"):
                anchor = n
            if anchor is not None:
                for b in attach_bridges_for_text(db, organizer, combined_text, anchor, source_client="reconcile"):
                    bridges_touched.add(b.canonical_key)

        # 4. Scan existing episodes for additional project bridges
        for ep in db.query(KBEpisode).all():
            if ep.project_key and ep.project_key in projects_by_key and ep.raw_content:
                proj = projects_by_key[ep.project_key]
                for b in attach_bridges_for_text(db, organizer, ep.raw_content[:3000], proj, source_client="reconcile"):
                    bridges_touched.add(b.canonical_key)

        # 5. Anchor any floating Layer 2 execution orphans to matching project or self:kirtan
        all_nodes = db.query(KBNode).filter(KBNode.status != "archived").all()
        for n in all_nodes:
            if n.node_type not in execution_classes:
                continue
            existing_edges = (
                db.query(KBEdge)
                .filter(or_(KBEdge.source_node_id == n.id, KBEdge.target_node_id == n.id))
                .count()
            )
            if existing_edges > 0:
                continue

            # Try matching a project hub by name/alias
            haystack = f"{n.title} {n.summary or ''}".lower()
            matched_proj = None
            for proj in projects:
                slug = proj.canonical_key.split(":", 1)[-1]
                try:
                    aliases = json.loads(proj.aliases_json or "[]")
                except Exception:
                    aliases = []
                terms = [slug, proj.title, *(str(a) for a in aliases)]
                if any(len(t) >= 3 and re.search(rf"\b{re.escape(t.lower())}\b", haystack) for t in terms):
                    matched_proj = proj
                    break

            target = matched_proj or self_node
            rel = "TARGETS" if n.node_type in ("goal", "priority", "task") else "BELONGS_TO"
            organizer.link_nodes(db, n.id, target.id, rel, weight=0.9)
            orphans_anchored += 1

    after_nodes = db.query(KBNode).filter(KBNode.status != "archived").all()
    after_edges = db.query(KBEdge).count()
    l1_count = sum(1 for n in after_nodes if n.node_type in knowledge_classes)
    l2_count = sum(1 for n in after_nodes if n.node_type in execution_classes)

    return {
        "before_nodes": before_nodes,
        "before_edges": before_edges,
        "after_nodes": len(after_nodes),
        "after_edges": after_edges,
        "knowledge_nodes": l1_count,
        "execution_nodes": l2_count,
        "bridges_materialized": sorted(bridges_touched),
        "orphans_anchored": orphans_anchored,
        "supersedes_folded": supersedes_folded,
    }
