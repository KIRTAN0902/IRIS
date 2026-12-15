"""Nightly / On-Idle Sleep-Time Consolidator & Self-Healer for IRIS Brain v2.

Runs 4 deterministic offline maintenance passes without blocking live chat/MCP hot paths:
- Pass A: Episode Distillation (unconsolidated kb_episodes -> BrainGateway.ingest)
- Pass B: Orphan & Index Self-Healer (DEGREE=0 L1 orphans, FTS5 parity, L2 norm, dangling edges)
- Pass C: Stale Operational Decay (archive old completed L2 tasks/checkpoints; flag >24h handoffs)
- Pass D: Contradiction & Near-Duplicate Detector (open kb_maintenance_alerts for review)
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Callable, Literal
from uuid import uuid4

import numpy as np
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import begin_immediate_write
from app.mcp.bridges import ensure_self_anchor
from app.mcp.gateway import BRIDGE_TYPES, BrainGateway, filter_layer1_noise
from app.mcp.ingestion import COMPATIBLE_L1_SUPERSEDE_TYPES, IngestEnvelope
from app.mcp.invariants import assert_graph_invariants, capture_graph_stats
from app.mcp.ontology import get_default_ontology
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer, _sync_node_fts
from app.mcp.policy import ContextPolicyEngine
from app.models.knowledge_brain import KBEdge, KBEpisode, KBNode
from app.utils.datetime import utcnow

_DISTILLATION_MIN_CONFIDENCE = 0.65
_CHAT_SPEAKER_PREFIX_RE = re.compile(
    r"^\s*(?:you\s+said|gemini\s+said|chatgpt\s+said|claude\s+said|assistant\s+said|user\s+said)\s*:\s*",
    re.I,
)


class DistilledCandidate(BaseModel):
    """Strict structured-JSON schema for a single sleep-time distilled knowledge candidate."""

    title: str
    summary: str
    node_type: Literal["fact", "decision", "preference", "priority", "knowledge", "habit_pattern"]
    project_or_domain: str | None = None
    shelf_path: list[str] | None = None
    supersedes_hint: str | None = None
    confidence: float = Field(ge=0.0, le=1.0)


class DistillationBatch(BaseModel):
    """Strict structured-JSON container returned by sleep-time LLM distillation."""

    items: list[DistilledCandidate] = Field(default_factory=list)


def _strip_speaker_prefix(val: str) -> str:
    cleaned = (val or "").strip()
    while True:
        nxt = _CHAT_SPEAKER_PREFIX_RE.sub("", cleaned).strip()
        if nxt == cleaned:
            break
        cleaned = nxt
    return cleaned


def _resolve_existing_hub(db: Session, hint: str | None) -> KBNode | None:
    """Resolve ``hint`` to an existing active/sleeping project or domain hub; never mint new hubs."""
    raw = (hint or "").strip()
    if not raw:
        return None
    low = raw.lower()
    slug = re.sub(r"[^a-z0-9]+", "-", low).strip("-")
    hubs = (
        db.query(KBNode)
        .filter(
            KBNode.node_type.in_(("project", "domain")),
            KBNode.status.notin_(("archived", "superseded")),
        )
        .all()
    )
    for h in hubs:
        ck = (h.canonical_key or "").lower()
        if ck == low or ck in (f"project:{slug}", f"domain:{slug}"):
            return h
        if (h.title or "").strip().lower() == low:
            return h
        try:
            aliases = json.loads(h.aliases_json or "[]")
        except Exception:
            aliases = []
        if any(str(a).strip().lower() == low for a in aliases if a):
            return h
    return None


def verify_distilled_candidate(
    db: Session,
    candidate: DistilledCandidate,
    *,
    organizer: KnowledgeOrganizer | None = None,
) -> tuple[bool, str, dict[str, Any] | None]:
    """Deterministic verification gate for LLM-distilled sleep candidates.

    Rejects low-confidence (<0.65) or noisy/ephemeral candidates, strips speaker prefixes,
    and anchors verified items to an existing project/domain hub or ``self:kirtan``.
    """
    if float(candidate.confidence) < _DISTILLATION_MIN_CONFIDENCE:
        return False, "low_confidence", None

    clean_title = _strip_speaker_prefix(candidate.title)
    clean_summary = _strip_speaker_prefix(candidate.summary)
    if not clean_title or not clean_summary:
        return False, "empty_after_strip", None

    is_noise, noise_reason = filter_layer1_noise(
        candidate.node_type,
        clean_title,
        clean_summary,
        source_type="sleep_consolidation",
    )
    if is_noise:
        return False, f"layer1_noise:{noise_reason}", None

    hub = _resolve_existing_hub(db, candidate.project_or_domain)
    if hub is not None:
        parent_key = hub.canonical_key
    else:
        org = organizer or KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
        self_node = ensure_self_anchor(db, org)
        parent_key = self_node.canonical_key

    spec: dict[str, Any] = {
        "node_type": candidate.node_type,
        "title": clean_title,
        "summary": clean_summary,
        "parent_key": parent_key,
        "attributes": {
            "distillation_confidence": float(candidate.confidence),
            "distilled_by": "sleep_llm",
        },
    }
    if candidate.shelf_path:
        spec["shelf_path"] = list(candidate.shelf_path)
    if candidate.supersedes_hint:
        spec["supersedes_topic_key"] = candidate.supersedes_hint.strip().lower()
    return True, "ok", spec


def _invoke_sleep_llm_distiller(
    raw_content: str,
    *,
    llm_distiller: Callable[[str], Any] | None,
    policy: ContextPolicyEngine,
) -> DistillationBatch | None:
    """Invoke injectable or opt-in cheap JSON-mode distiller on a scrubbed copy of ``raw_content``."""
    scrubbed_text, _ = policy.scrub_outbound_payload(raw_content)
    if llm_distiller is not None:
        try:
            raw_out = llm_distiller(str(scrubbed_text))
            if isinstance(raw_out, DistillationBatch):
                return raw_out
            if isinstance(raw_out, str):
                return DistillationBatch.model_validate_json(raw_out)
            if isinstance(raw_out, dict):
                return DistillationBatch.model_validate(raw_out)
            return None
        except Exception:
            return None

    if not getattr(settings, "enable_sleep_llm_distillation", False):
        return None

    api_key = getattr(settings, "gemini_api_key", None) or getattr(settings, "ai_api_key", None)
    if not api_key:
        return None

    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=api_key)
        prompt = (
            "Extract durable Layer-1 personal/project knowledge items (fact, decision, preference, "
            "priority, knowledge, habit_pattern) from the scrubbed note below. Skip chatter, "
            "questions, and ephemeral status updates. Return strict JSON matching DistillationBatch.\n\n"
            f"NOTE:\n{str(scrubbed_text)[:4000]}"
        )
        resp = client.models.generate_content(
            model=getattr(settings, "ai_sleep_distiller_model", "gemini-2.5-flash-lite"),
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=DistillationBatch,
                temperature=0.1,
            ),
        )
        if getattr(resp, "text", None):
            return DistillationBatch.model_validate_json(resp.text)
    except Exception:
        return None
    return None

_CREATE_RUNS_TABLE_SQL = text(
    """
    CREATE TABLE IF NOT EXISTS kb_consolidation_runs (
        run_id TEXT PRIMARY KEY,
        started_at TEXT NOT NULL,
        finished_at TEXT NOT NULL,
        mode TEXT NOT NULL,
        last_episode_id INTEGER NOT NULL,
        stats_json TEXT NOT NULL
    )
    """
)

_CREATE_ALERTS_TABLE_SQL = text(
    """
    CREATE TABLE IF NOT EXISTS kb_maintenance_alerts (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        node_ids_json TEXT NOT NULL,
        summary TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """
)

_NEGATION_TOKENS = frozenset({"not", "never", "no", "stop", "stopped", "disabled", "avoid", "drop", "dropped"})
_ORPHAN_ELIGIBLE_TYPES = frozenset({"fact", "decision", "knowledge"})


def _table_exists(db: Session, name: str) -> bool:
    row = db.execute(
        text("SELECT 1 FROM sqlite_master WHERE type='table' AND name=:n"),
        {"n": name},
    ).fetchone()
    return row is not None


def _ensure_consolidation_tables(db: Session) -> None:
    db.execute(_CREATE_RUNS_TABLE_SQL)
    db.execute(_CREATE_ALERTS_TABLE_SQL)


def _norm_vec(blob: bytes | None) -> tuple[np.ndarray | None, float]:
    if not blob:
        return None, 0.0
    arr = np.frombuffer(blob, dtype=np.float32)
    if arr.size == 0 or not np.all(np.isfinite(arr)):
        return None, 0.0
    n = float(np.linalg.norm(arr))
    if n <= 0.0 or not np.isfinite(n):
        return None, 0.0
    return arr / n, n


def _looks_contradictory(a: KBNode, b: KBNode) -> bool:
    toks_a = set(re.findall(r"[a-z0-9]+", f"{a.title} {a.summary}".lower()))
    toks_b = set(re.findall(r"[a-z0-9]+", f"{b.title} {b.summary}".lower()))
    neg_a = bool(toks_a & _NEGATION_TOKENS)
    neg_b = bool(toks_b & _NEGATION_TOKENS)
    if neg_a != neg_b:
        return True
    nums_a = set(re.findall(r"\b\d+(?:\.\d+)?\b", f"{a.title} {a.summary}"))
    nums_b = set(re.findall(r"\b\d+(?:\.\d+)?\b", f"{b.title} {b.summary}"))
    if nums_a and nums_b and nums_a != nums_b:
        return True
    return False


class SleepTimeConsolidator:
    """Offline self-healing and sleep-time consolidation engine for IRIS Brain v2."""

    def __init__(
        self,
        organizer: KnowledgeOrganizer | None = None,
        policy: ContextPolicyEngine | None = None,
        gateway: BrainGateway | None = None,
    ) -> None:
        self.organizer = organizer or KnowledgeOrganizer(
            embedding_service=EmbeddingService(allow_remote=False)
        )
        self.policy = policy or ContextPolicyEngine()
        self.gateway = gateway or BrainGateway(organizer=self.organizer, policy=self.policy)
        self.ontology = get_default_ontology()

    def _get_last_episode_id(self, db: Session) -> int:
        if not _table_exists(db, "kb_consolidation_runs"):
            return 0
        row = db.execute(
            text("SELECT last_episode_id FROM kb_consolidation_runs ORDER BY finished_at DESC LIMIT 1")
        ).fetchone()
        return int(row[0]) if row and row[0] is not None else 0

    def _existing_alert_keys(self, db: Session) -> set[tuple[str, str]]:
        if not _table_exists(db, "kb_maintenance_alerts"):
            return set()
        rows = db.execute(text("SELECT kind, node_ids_json FROM kb_maintenance_alerts")).fetchall()
        out: set[tuple[str, str]] = set()
        for kind, ids_json in rows:
            try:
                ids = sorted(json.loads(ids_json or "[]"))
                out.add((str(kind), json.dumps(ids)))
            except Exception:
                continue
        return out

    def run(
        self,
        db: Session,
        *,
        dry_run: bool = False,
        llm_extractor: Callable[..., Any] | None = None,
        llm_distiller: Callable[[str], Any] | None = None,
        stale_completed_days: int = 30,
        stale_handoff_hours: int = 24,
        duplicate_cosine_threshold: float = 0.80,
        max_direct_leaves: int = 15,
        llm_namer: Callable[[str, list[str]], str] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Execute all 5 deterministic maintenance passes (A–E).

        When ``dry_run=True``, performs ZERO database mutations and returns the exact
        preview of actions that would be taken.
        """
        started = now or utcnow()
        run_id = uuid4().hex[:16]
        last_ep_id = self._get_last_episode_id(db)
        existing_alerts = self._existing_alert_keys(db)

        stats: dict[str, Any] = {
            "pass_a_distillation": {
                "episodes_scanned": 0,
                "candidates_found": 0,
                "nodes_added": 0,
                "nodes_merged": 0,
                "noise_filtered": 0,
            },
            "pass_b_self_heal": {
                "orphans_archived": 0,
                "fts_repaired": 0,
                "vectors_renormalized": 0,
                "dangling_edges_removed": 0,
            },
            "pass_c_stale_decay": {
                "completed_l2_archived": 0,
                "stale_handoffs_flagged": 0,
            },
            "pass_d_duplicates": {
                "duplicate_alerts_created": 0,
                "contradiction_alerts_created": 0,
            },
            "pass_e_librarian": {
                "crowded_hubs_found": 0,
                "hubs_split": 0,
                "shelves_created": 0,
                "leaves_moved": 0,
                "redundant_shelf_alerts": 0,
                "undo_tokens": [],
            },
        }
        pending_alerts: list[dict[str, Any]] = []

        # ------------------------------------------------------------------
        # Pass A: Episode Distillation (id > last_episode_id)
        # ------------------------------------------------------------------
        episodes = (
            db.query(KBEpisode)
            .filter(KBEpisode.id > last_ep_id)
            .order_by(KBEpisode.id.asc())
            .all()
        )
        max_ep_id = last_ep_id
        for ep in episodes:
            max_ep_id = max(max_ep_id, int(ep.id))
            if ep.source_type == "codebase_scan" or not (ep.raw_content or "").strip():
                continue
            stats["pass_a_distillation"]["episodes_scanned"] += 1
            cands: list[dict[str, Any]] = []
            used_distiller = False
            if llm_distiller is not None or getattr(settings, "enable_sleep_llm_distillation", False):
                batch = _invoke_sleep_llm_distiller(
                    ep.raw_content,
                    llm_distiller=llm_distiller,
                    policy=self.policy,
                )
                if batch is not None:
                    used_distiller = True
                    for item in batch.items:
                        ok, _reason, verified_spec = verify_distilled_candidate(
                            db,
                            item,
                            organizer=self.organizer,
                        )
                        if ok and verified_spec is not None:
                            cands.append(verified_spec)
                        else:
                            stats["pass_a_distillation"]["noise_filtered"] += 1

            if not used_distiller:
                if llm_extractor is not None:
                    cands = llm_extractor(ep.raw_content) or []
                else:
                    cands = self.organizer._heuristic_extract(ep.raw_content)
            if not cands:
                continue
            stats["pass_a_distillation"]["candidates_found"] += len(cands)
            if not dry_run:
                with begin_immediate_write(db):
                    before_a = capture_graph_stats(db)
                    if not before_a.unreachable_ids and before_a.degree_zero_ids:
                        # If self:kirtan did not exist yet prior to Pass A, pre-existing degree-0
                        # orphans (which Pass B will self-heal next) must not trip Pass A's gate.
                        before_a.unreachable_ids |= set(before_a.degree_zero_ids)
                    res = self.gateway.ingest(
                        db,
                        IngestEnvelope(
                            source_type="sleep_consolidation",
                            source_client="sleep_consolidator",
                            raw_content=ep.raw_content,
                            project_hint=ep.project_key,
                            structured_nodes=cands,
                            record_episode=False,
                        ),
                    )
                    assert_graph_invariants(db, before_a)
                stats["pass_a_distillation"]["nodes_added"] += int(res.reconciliation_stats.get("added", 0))
                stats["pass_a_distillation"]["nodes_merged"] += int(res.reconciliation_stats.get("merged", 0))
                stats["pass_a_distillation"]["noise_filtered"] += int(res.reconciliation_stats.get("filtered_noise", 0))

        # ------------------------------------------------------------------
        # Pass B: Orphan & Index Self-Healer
        # ------------------------------------------------------------------
        all_nodes = db.query(KBNode).all()
        node_by_id = {n.id: n for n in all_nodes}
        all_edges = db.query(KBEdge).all()

        dangling_edges = [
            e for e in all_edges
            if e.source_node_id not in node_by_id or e.target_node_id not in node_by_id
        ]
        valid_active_edges = [
            e for e in all_edges
            if e.valid_to is None and e.source_node_id in node_by_id and e.target_node_id in node_by_id
        ]

        degree: dict[str, int] = defaultdict(int)
        parent_hubs_by_node: dict[str, set[str]] = defaultdict(set)
        for e in valid_active_edges:
            degree[e.source_node_id] += 1
            degree[e.target_node_id] += 1
            src_n = node_by_id[e.source_node_id]
            tgt_n = node_by_id[e.target_node_id]
            if tgt_n.node_type in ("project", "domain", "goal", "person", "self"):
                parent_hubs_by_node[src_n.id].add(tgt_n.id)
            if src_n.node_type in ("project", "domain", "goal", "person", "self"):
                parent_hubs_by_node[tgt_n.id].add(src_n.id)

        orphans_to_archive = [
            n
            for n in all_nodes
            if n.node_type in _ORPHAN_ELIGIBLE_TYPES
            and n.status not in ("archived", "superseded")
            and degree.get(n.id, 0) == 0
        ]

        # FTS5 parity check
        fts_missing_nodes: list[KBNode] = []
        fts_extra_ids: list[str] = []
        if _table_exists(db, "kb_nodes_fts"):
            fts_ids = {
                str(r[0]) for r in db.execute(text("SELECT node_id FROM kb_nodes_fts")).fetchall()
            }
            for n in all_nodes:
                if n.id not in fts_ids:
                    fts_missing_nodes.append(n)
            fts_extra_ids = [fid for fid in fts_ids if fid not in node_by_id]

        # Embedding L2-norm drift check
        drifted_nodes: list[tuple[KBNode, bytes]] = []
        for n in all_nodes:
            if not n.embedding_blob:
                continue
            unit_vec, orig_norm = _norm_vec(n.embedding_blob)
            if unit_vec is not None and abs(orig_norm - 1.0) > 1e-3:
                drifted_nodes.append((n, unit_vec.astype(np.float32).tobytes()))

        stats["pass_b_self_heal"]["orphans_archived"] = len(orphans_to_archive)
        stats["pass_b_self_heal"]["fts_repaired"] = len(fts_missing_nodes) + len(fts_extra_ids)
        stats["pass_b_self_heal"]["vectors_renormalized"] = len(drifted_nodes)
        stats["pass_b_self_heal"]["dangling_edges_removed"] = len(dangling_edges)

        if not dry_run and (orphans_to_archive or fts_missing_nodes or fts_extra_ids or drifted_nodes or dangling_edges):
            with begin_immediate_write(db):
                before_b = capture_graph_stats(db)
                for e in dangling_edges:
                    db.execute(text("DELETE FROM kb_edges WHERE id = :eid"), {"eid": e.id})
                for n in orphans_to_archive:
                    n.status = "archived"
                    n.updated_at = started
                    db.flush()
                    _sync_node_fts(db, n)
                for n in fts_missing_nodes:
                    _sync_node_fts(db, n)
                for fid in fts_extra_ids:
                    db.execute(text("DELETE FROM kb_nodes_fts WHERE node_id = :nid"), {"nid": fid})
                for n, fixed_blob in drifted_nodes:
                    n.embedding_blob = fixed_blob
                    n.updated_at = started
                assert_graph_invariants(db, before_b)

            repair_key = ("integrity_repair", json.dumps(sorted(n.id for n in orphans_to_archive)[:10]))
            if repair_key not in existing_alerts:
                pending_alerts.append(
                    {
                        "kind": "integrity_repair",
                        "node_ids": sorted(n.id for n in orphans_to_archive)[:10],
                        "summary": (
                            f"Self-healed: archived {len(orphans_to_archive)} orphan(s), "
                            f"repaired {len(fts_missing_nodes) + len(fts_extra_ids)} FTS5 row(s), "
                            f"renormalized {len(drifted_nodes)} vector(s), "
                            f"removed {len(dangling_edges)} dangling edge(s)."
                        ),
                    }
                )

        # ------------------------------------------------------------------
        # Pass C: Stale Operational Decay (Layer 2 only; Layer 1 untouched)
        # ------------------------------------------------------------------
        completed_cutoff = started - timedelta(days=stale_completed_days)
        handoff_cutoff = started - timedelta(hours=stale_handoff_hours)

        stale_l2_nodes: list[KBNode] = []
        stale_handoffs: list[KBNode] = []
        for n in all_nodes:
            if n.status in ("archived", "superseded"):
                continue
            ref_ts = n.updated_at or n.created_at or started
            if n.node_type in ("task", "checkpoint") and n.status == "completed" and ref_ts < completed_cutoff:
                stale_l2_nodes.append(n)
            elif n.node_type == "handoff" and n.status == "pending" and ref_ts < handoff_cutoff:
                stale_handoffs.append(n)

        stats["pass_c_stale_decay"]["completed_l2_archived"] = len(stale_l2_nodes)
        if not dry_run and stale_l2_nodes:
            with begin_immediate_write(db):
                before_c = capture_graph_stats(db)
                for n in stale_l2_nodes:
                    n.status = "archived"
                    n.updated_at = started
                    db.flush()
                    _sync_node_fts(db, n)
                assert_graph_invariants(db, before_c)

        for ho in stale_handoffs:
            akey = ("stale_handoff", json.dumps([ho.id]))
            if akey in existing_alerts:
                continue
            existing_alerts.add(akey)
            safe_title, _ = self.policy.scrub_outbound_payload(ho.title or "")
            age_hrs = int(max(1, (started - (ho.updated_at or ho.created_at or started)).total_seconds() // 3600))
            pending_alerts.append(
                {
                    "kind": "stale_handoff",
                    "node_ids": [ho.id],
                    "summary": f"Unclaimed MCP handoff '{safe_title}' has been pending for {age_hrs}h.",
                }
            )
            stats["pass_c_stale_decay"]["stale_handoffs_flagged"] += 1

        # ------------------------------------------------------------------
        # Pass D: Subtree-Wide Cross-Type Contradiction & Near-Duplicate Detector
        # ------------------------------------------------------------------
        l1_types = set(self.ontology.get_classes_by_layer("knowledge")) - BRIDGE_TYPES - {"self"}
        active_l1 = [
            n
            for n in all_nodes
            if n.node_type in l1_types
            and n.status not in ("archived", "superseded")
            and n not in orphans_to_archive
        ]
        vecs = {n.id: _norm_vec(n.embedding_blob)[0] for n in active_l1}

        # Map nodes to owning project/domain/self hubs across depth-1 and depth-2 shelves
        _hub_types = ("project", "domain", "goal", "person", "self")
        _shelf_types = ("feature", "pillar", "topic")
        shelf_to_hubs: dict[str, set[str]] = defaultdict(set)
        node_to_shelves: dict[str, set[str]] = defaultdict(set)
        for e in valid_active_edges:
            if e.relation_type == "SUPERSEDES":
                continue
            src_n = node_by_id[e.source_node_id]
            tgt_n = node_by_id[e.target_node_id]
            if src_n.node_type in _shelf_types and tgt_n.node_type in _hub_types:
                shelf_to_hubs[src_n.id].add(tgt_n.id)
            if tgt_n.node_type in _shelf_types and src_n.node_type in _hub_types:
                shelf_to_hubs[tgt_n.id].add(src_n.id)
            if src_n.node_type in _shelf_types and tgt_n.node_type in l1_types:
                node_to_shelves[tgt_n.id].add(src_n.id)
            if tgt_n.node_type in _shelf_types and src_n.node_type in l1_types:
                node_to_shelves[src_n.id].add(tgt_n.id)

        hub_children: dict[str, list[KBNode]] = defaultdict(list)
        for n in active_l1:
            owning_hubs = set(parent_hubs_by_node.get(n.id, set()))
            for sid in node_to_shelves.get(n.id, set()):
                owning_hubs.update(shelf_to_hubs.get(sid, set()))
            for pid in owning_hubs:
                hub_children[pid].append(n)

        seen_pairs: set[tuple[str, str]] = set()
        for _pid, children in hub_children.items():
            for i in range(len(children)):
                for j in range(i + 1, len(children)):
                    a, b = children[i], children[j]
                    if a.id == b.id:
                        continue
                    same_type = a.node_type == b.node_type
                    cross_compatible = (
                        a.node_type in COMPATIBLE_L1_SUPERSEDE_TYPES
                        and b.node_type in COMPATIBLE_L1_SUPERSEDE_TYPES
                    )
                    if not (same_type or cross_compatible):
                        continue
                    pair = (min(a.id, b.id), max(a.id, b.id))
                    if pair in seen_pairs:
                        continue
                    va, vb = vecs.get(a.id), vecs.get(b.id)
                    sim = float(np.dot(va, vb)) if (va is not None and vb is not None and va.shape == vb.shape) else -1.0
                    if not same_type and sim < duplicate_cosine_threshold:
                        # Compare type-agnostic text embeddings so cross-type duplicates aren't missed
                        pva, _ = _norm_vec(self.organizer.embeddings.embed_text(f"{a.title} {a.summary}"))
                        pvb, _ = _norm_vec(self.organizer.embeddings.embed_text(f"{b.title} {b.summary}"))
                        if pva is not None and pvb is not None and pva.shape == pvb.shape:
                            sim = max(sim, float(np.dot(pva, pvb)))
                    if sim >= duplicate_cosine_threshold:
                        seen_pairs.add(pair)
                        kind = "contradiction" if _looks_contradictory(a, b) else "duplicate_candidate"
                        akey = (kind, json.dumps(list(pair)))
                        if akey in existing_alerts:
                            continue
                        existing_alerts.add(akey)
                        ta, _ = self.policy.scrub_outbound_payload((a.title or "")[:80])
                        tb, _ = self.policy.scrub_outbound_payload((b.title or "")[:80])
                        type_label = a.node_type if same_type else f"{a.node_type}/{b.node_type}"
                        pending_alerts.append(
                            {
                                "kind": kind,
                                "node_ids": list(pair),
                                "summary": f"Potential {kind} ({type_label}, cosine={sim:.2f}): '{ta}' vs '{tb}'",
                            }
                        )
                        if kind == "contradiction":
                            stats["pass_d_duplicates"]["contradiction_alerts_created"] += 1
                        else:
                            stats["pass_d_duplicates"]["duplicate_alerts_created"] += 1

        # ------------------------------------------------------------------
        # Pass E: Librarian Advisory (crowded hubs & redundant chains)
        # ------------------------------------------------------------------
        from app.mcp.librarian import LibrarianOrchestrator

        librarian = LibrarianOrchestrator(organizer=self.organizer)
        crowded_hubs = librarian.find_crowded_hubs(db, max_direct_leaves=max_direct_leaves)
        stats["pass_e_librarian"]["crowded_hubs_found"] = len(crowded_hubs)

        for hub_node, leaf_cnt in crowded_hubs:
            akey = ("crowded_hub", json.dumps([hub_node.id]))
            if akey in existing_alerts:
                continue
            existing_alerts.add(akey)
            safe_title, _ = self.policy.scrub_outbound_payload(hub_node.title)
            pending_alerts.append(
                {
                    "kind": "crowded_hub",
                    "node_ids": [hub_node.id],
                    "summary": (
                        f"Crowded hub '{safe_title}' ({hub_node.canonical_key}) has {leaf_cnt} direct L1 leaves "
                        f"(> {max_direct_leaves}); manual curation required."
                    ),
                }
            )

        redundant_chains = librarian.detect_redundant_chains(db)
        for rc in redundant_chains:
            akey = ("redundant_shelf", json.dumps([rc["node_id"]]))
            if akey in existing_alerts:
                continue
            existing_alerts.add(akey)
            safe_chain, _ = self.policy.scrub_outbound_payload(rc["chain"])
            pending_alerts.append(
                {
                    "kind": "redundant_shelf",
                    "node_ids": [rc["node_id"]],
                    "summary": f"Redundant single-child shelf at depth {rc['depth']}: {safe_chain}",
                }
            )
            stats["pass_e_librarian"]["redundant_shelf_alerts"] += 1

        finished = utcnow()
        if not dry_run:
            with begin_immediate_write(db):
                before_stats = capture_graph_stats(db)
                _ensure_consolidation_tables(db)
                for al in pending_alerts:
                    db.execute(
                        text(
                            """
                            INSERT INTO kb_maintenance_alerts
                                (id, kind, node_ids_json, summary, status, created_at)
                            VALUES (:id, :kind, :node_ids_json, :summary, 'open', :created_at)
                            """
                        ),
                        {
                            "id": uuid4().hex[:16],
                            "kind": al["kind"],
                            "node_ids_json": json.dumps(al["node_ids"]),
                            "summary": al["summary"],
                            "created_at": finished.isoformat(),
                        },
                    )
                db.execute(
                    text(
                        """
                        INSERT INTO kb_consolidation_runs
                            (run_id, started_at, finished_at, mode, last_episode_id, stats_json)
                        VALUES (:run_id, :started_at, :finished_at, 'apply', :last_ep, :stats_json)
                        """
                    ),
                    {
                        "run_id": run_id,
                        "started_at": started.isoformat(),
                        "finished_at": finished.isoformat(),
                        "last_ep": max_ep_id,
                        "stats_json": json.dumps(stats),
                    },
                )
                assert_graph_invariants(db, before_stats)

        return {
            "ok": True,
            "run_id": run_id,
            "dry_run": dry_run,
            "last_episode_id": max_ep_id,
            "stats": stats,
            "alerts_generated": len(pending_alerts),
            "alerts_preview": pending_alerts[:20],
        }

    def list_alerts(
        self,
        db: Session,
        *,
        status: str | None = "open",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        if not _table_exists(db, "kb_maintenance_alerts"):
            return []
        if status:
            rows = db.execute(
                text(
                    "SELECT id, kind, node_ids_json, summary, status, created_at "
                    "FROM kb_maintenance_alerts WHERE status = :st ORDER BY created_at DESC LIMIT :lim"
                ),
                {"st": status, "lim": max(1, min(limit, 200))},
            ).fetchall()
        else:
            rows = db.execute(
                text(
                    "SELECT id, kind, node_ids_json, summary, status, created_at "
                    "FROM kb_maintenance_alerts ORDER BY created_at DESC LIMIT :lim"
                ),
                {"lim": max(1, min(limit, 200))},
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            safe_sum, _ = self.policy.scrub_outbound_payload(str(r[3] or ""))
            out.append(
                {
                    "id": r[0],
                    "kind": r[1],
                    "node_ids": json.loads(r[2] or "[]"),
                    "summary": str(safe_sum),
                    "status": r[4],
                    "created_at": r[5],
                }
            )
        return out

    def resolve_alert(self, db: Session, alert_id: str, *, status: str = "resolved") -> dict[str, Any]:
        target_status = status if status in ("resolved", "dismissed") else "resolved"
        if not _table_exists(db, "kb_maintenance_alerts"):
            raise ValueError(f"Alert '{alert_id}' not found.")
        with begin_immediate_write(db):
            res = db.execute(
                text("UPDATE kb_maintenance_alerts SET status = :st WHERE id = :aid"),
                {"st": target_status, "aid": alert_id},
            )
            if res.rowcount == 0:
                raise ValueError(f"Alert '{alert_id}' not found.")
        return {"ok": True, "id": alert_id, "status": target_status}

    def get_latest_run(self, db: Session) -> dict[str, Any] | None:
        if not _table_exists(db, "kb_consolidation_runs"):
            return None
        row = db.execute(
            text(
                "SELECT run_id, started_at, finished_at, mode, last_episode_id, stats_json "
                "FROM kb_consolidation_runs ORDER BY finished_at DESC LIMIT 1"
            )
        ).fetchone()
        if not row:
            return None
        return {
            "run_id": row[0],
            "started_at": row[1],
            "finished_at": row[2],
            "mode": row[3],
            "last_episode_id": int(row[4]),
            "stats": json.loads(row[5] or "{}"),
        }
