#!/usr/bin/env python3
"""IRIS Complete Backend Audit, Leak Check & Benchmark Runner.

Strict Non-Destructive Mode:
- NEVER mutates live C:\\kirtan\\IRIS\\backend\\iris.db (takes a read-only SQLite
  backup snapshot into an isolated temporary directory).
- NEVER prints actual secret values, API keys, or .env values.
- Terminates any spawned MCP stdio subprocesses cleanly in finally blocks.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

# Ensure backend/ is on sys.path regardless of CWD
REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import numpy as np  # noqa: E402
from sqlalchemy import create_engine, event, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

import app.models  # noqa: E402, F401
from app.core.database import Base, begin_immediate_write  # noqa: E402
from app.mcp.codebase_scanner import CodebaseScanner  # noqa: E402
from app.mcp.gateway import (  # noqa: E402
    ALL_INTENTS,
    BRIDGE_TYPES,
    BrainGateway,
    filter_layer1_noise,
)
from app.mcp.hooks import sync_interaction_to_brain  # noqa: E402
from app.mcp.ingestion import IngestEnvelope, OntologyIngestionPipeline  # noqa: E402
from app.mcp.memory_commands import (  # noqa: E402
    MemoryCommandEngine,
    _PENDING_PLANS,
    _UNDO_TOKENS,
)
from app.mcp.ontology import get_default_ontology  # noqa: E402
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer  # noqa: E402
from app.mcp.policy import ContextPolicyEngine, _SCRUB_PATTERNS  # noqa: E402
from app.mcp.service import IrisBrainService  # noqa: E402
from app.models.knowledge_brain import KBEdge, KBEpisode, KBNode, ensure_kb_fts5  # noqa: E402


LIVE_DB_PATH = BACKEND_DIR / "iris.db"
VENV_PYTHON = BACKEND_DIR / ".venv" / "Scripts" / "python.exe"

# Meta-command and noise detection regexes for forensic DB audit
_META_CMD_RE = re.compile(
    r"\b(?:alright\s+then|you\s+can\s+(?:only\s+)?remove|remove\s+(?:all|the|that|outreach|data)|"
    r"delete\s+(?:all|the|that)|put\s+.+\s+on\s+sleep|stop\s+tracking|i\s+have\s+terminated|"
    r"forget\s+about|wipe\s+all|purge\s+all|archive\s+all)\b",
    re.I,
)
_VOICE_TAG_RE = re.compile(r"\[USER\]|\[ASSISTANT\]", re.I)
_EPHEMERAL_CHATTER_RE = re.compile(
    r"\b(?:grabbing\s+coffee|going\s+for\s+lunch|be\s+right\s+back|brb|deep\s+work\s+block|"
    r"focus\s+block|until\s+\d{1,2}\s*(?:am|pm)|for\s+the\s+next\s+\d+\s*(?:mins?|minutes?|hours?|hrs?))\b",
    re.I,
)
_QUESTION_RE = re.compile(
    r"(?:\?\s*$|^(?:what|why|how|when|where|who|which|can\s+you|could\s+you|do\s+you|did\s+we|yeah\s+then\s+what)\b)",
    re.I,
)
_VALID_STATUSES = {"active", "sleeping", "tentative", "archived", "superseded", "pending", "in_progress", "completed"}


def _file_sig(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"exists": False}
    st = path.stat()
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return {"exists": True, "size": st.st_size, "mtime": st.st_mtime, "sha256": h.hexdigest()[:16]}


def _snapshot_live_db(tmp_dir: Path) -> Path:
    """Safely snapshot live iris.db via SQLite online backup API in read-only mode."""
    dst = tmp_dir / "iris_snapshot.db"
    src_uri = f"file:{LIVE_DB_PATH.as_posix()}?mode=ro"
    src_conn = sqlite3.connect(src_uri, uri=True)
    dst_conn = sqlite3.connect(str(dst))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()
    return dst


def _make_session_factory(db_path: Path, *, create_schema: bool = False):
    eng = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
        echo=False,
    )

    @event.listens_for(eng, "connect")
    def _pragmas(dbapi_conn, _rec):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()
        try:
            import sqlite_vec

            dbapi_conn.enable_load_extension(True)
            sqlite_vec.load(dbapi_conn)
            dbapi_conn.enable_load_extension(False)
        except Exception:
            try:
                dbapi_conn.enable_load_extension(False)
            except Exception:
                pass

    if create_schema:
        Base.metadata.create_all(eng)
        with eng.begin() as conn:
            ensure_kb_fts5(conn)
    return eng, sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)


def _mask_secrets(text_val: str) -> tuple[str, list[str]]:
    found_types: list[str] = []
    masked = text_val or ""
    for label, pat, repl in _SCRUB_PATTERNS:
        if pat.search(masked):
            found_types.append(label)
            masked = pat.sub(repl, masked)
    return masked, found_types


def _percentile(samples: list[float], p: float) -> float:
    if not samples:
        return 0.0
    s = sorted(samples)
    idx = min(len(s) - 1, max(0, int(math.ceil((p / 100.0) * len(s))) - 1))
    return round(s[idx], 2)


# ===========================================================================
# PHASE B: LIVE DB FORENSIC LEAK & INTEGRITY AUDIT
# ===========================================================================

def audit_phase_b_db_forensics(snapshot_path: Path) -> dict[str, Any]:
    eng, SessionMaker = _make_session_factory(snapshot_path, create_schema=False)
    ontology = get_default_ontology()
    l1_types = set(ontology.get_classes_by_layer("knowledge"))
    l2_types = set(ontology.get_classes_by_layer("execution"))

    out: dict[str, Any] = {}
    conn = sqlite3.connect(str(snapshot_path))
    cur = conn.cursor()

    # 1. All table row counts
    tables = [
        r[0]
        for r in cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]
    table_counts: dict[str, int] = {}
    for t in tables:
        try:
            table_counts[t] = cur.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        except Exception:
            table_counts[t] = -1
    out["table_counts"] = table_counts
    out["total_tables"] = len(tables)

    # 2. Node counts by layer, type, status
    with SessionMaker() as db:
        all_nodes = db.query(KBNode).all()
        all_edges = db.query(KBEdge).all()
        all_episodes = db.query(KBEpisode).all()

        by_type = Counter(n.node_type for n in all_nodes)
        by_status = Counter(n.status for n in all_nodes)
        by_layer = Counter(
            "layer1_knowledge"
            if n.node_type in l1_types
            else ("layer2_execution" if n.node_type in l2_types else "other")
            for n in all_nodes
        )
        out["kb_summary"] = {
            "total_nodes": len(all_nodes),
            "total_edges": len(all_edges),
            "total_episodes": len(all_episodes),
            "by_layer": dict(by_layer),
            "by_type": dict(by_type),
            "by_status": dict(by_status),
        }

        # Degree map (active edges)
        degree: dict[str, int] = defaultdict(int)
        parent_hubs_by_node: dict[str, set[str]] = defaultdict(set)
        node_by_id = {n.id: n for n in all_nodes}
        for e in all_edges:
            if e.valid_to is None:
                degree[e.source_node_id] += 1
                degree[e.target_node_id] += 1
                src_n = node_by_id.get(e.source_node_id)
                tgt_n = node_by_id.get(e.target_node_id)
                if src_n and tgt_n:
                    if tgt_n.node_type in ("project", "goal", "person", "self"):
                        parent_hubs_by_node[src_n.id].add(tgt_n.id)
                    if src_n.node_type in ("project", "goal", "person", "self"):
                        parent_hubs_by_node[tgt_n.id].add(src_n.id)

        # Orphan Layer 1 active nodes (DEGREE = 0) & Noise Leaks
        active_l1 = [
            n
            for n in all_nodes
            if n.node_type in l1_types and n.status not in ("archived", "superseded")
        ]
        orphan_l1: list[dict[str, Any]] = []
        noise_leaks: list[dict[str, Any]] = []
        for n in active_l1:
            deg = degree.get(n.id, 0)
            masked_title, _ = _mask_secrets(n.title or "")
            masked_summary, _ = _mask_secrets((n.summary or "")[:180])
            is_noise_gate, gate_reason = filter_layer1_noise(n.node_type, n.title or "", n.summary or "")
            leak_reasons: list[str] = []
            if is_noise_gate:
                leak_reasons.append(f"filter_layer1_noise:{gate_reason}")
            if _META_CMD_RE.search(f"{n.title} {n.summary}"):
                leak_reasons.append("meta_command")
            if _VOICE_TAG_RE.search(f"{n.title} {n.summary}"):
                leak_reasons.append("raw_voice_transcript")
            # Recurring habit_pattern nodes anchored to self:kirtan are durable routines, not ephemeral fact leaks
            is_anchored_habit = (
                n.node_type == "habit_pattern"
                and any(
                    node_by_id.get(pid) is not None and node_by_id[pid].node_type == "self"
                    for pid in parent_hubs_by_node.get(n.id, set())
                )
            )
            if not is_anchored_habit and _EPHEMERAL_CHATTER_RE.search(f"{n.title} {n.summary}"):
                leak_reasons.append("ephemeral_chatter")
            if _QUESTION_RE.search((n.title or "").strip()):
                leak_reasons.append("verbatim_question")

            if deg == 0 and n.node_type != "self":
                orphan_l1.append(
                    {
                        "id": n.id,
                        "node_type": n.node_type,
                        "canonical_key": n.canonical_key,
                        "status": n.status,
                        "source_client": n.source_client,
                        "title": masked_title[:120],
                        "leak_reasons": leak_reasons,
                    }
                )
            if leak_reasons:
                noise_leaks.append(
                    {
                        "id": n.id,
                        "node_type": n.node_type,
                        "degree": deg,
                        "status": n.status,
                        "source_client": n.source_client,
                        "title": masked_title[:120],
                        "summary_preview": masked_summary[:120],
                        "reasons": leak_reasons,
                    }
                )

        out["orphan_l1_count"] = len(orphan_l1)
        out["orphan_l1_sample"] = orphan_l1[:25]
        out["noise_leaks_count"] = len(noise_leaks)
        out["noise_leaks_sample"] = noise_leaks[:25]

        # 3. Pairwise Cosine Dedup Scan (>= 0.72 within same parent hub & globally for bridges)
        def _vec(n: KBNode) -> np.ndarray | None:
            if not n.embedding_blob:
                return None
            arr = np.frombuffer(n.embedding_blob, dtype=np.float32)
            norm = float(np.linalg.norm(arr))
            if norm <= 0 or not np.isfinite(norm):
                return None
            return arr / norm

        vecs = {n.id: _vec(n) for n in active_l1}
        hub_children: dict[str, list[KBNode]] = defaultdict(list)
        for n in active_l1:
            for pid in parent_hubs_by_node.get(n.id, set()):
                hub_children[pid].append(n)

        sibling_dupes: list[dict[str, Any]] = []
        seen_pairs: set[tuple[str, str]] = set()
        for pid, children in hub_children.items():
            for i in range(len(children)):
                for j in range(i + 1, len(children)):
                    a, b = children[i], children[j]
                    if a.node_type != b.node_type:
                        continue
                    pair = (min(a.id, b.id), max(a.id, b.id))
                    if pair in seen_pairs:
                        continue
                    va, vb = vecs.get(a.id), vecs.get(b.id)
                    if va is None or vb is None or va.shape != vb.shape:
                        continue
                    sim = float(np.dot(va, vb))
                    if sim >= 0.72:
                        seen_pairs.add(pair)
                        sibling_dupes.append(
                            {
                                "parent_hub": node_by_id[pid].canonical_key if pid in node_by_id else pid,
                                "node_type": a.node_type,
                                "cosine": round(sim, 4),
                                "a": _mask_secrets(a.title or "")[0][:80],
                                "b": _mask_secrets(b.title or "")[0][:80],
                            }
                        )
        sibling_dupes.sort(key=lambda x: x["cosine"], reverse=True)

        # Global bridge dedup scan
        bridge_nodes = [n for n in active_l1 if n.node_type in BRIDGE_TYPES]
        bridge_dupes: list[dict[str, Any]] = []
        for i in range(len(bridge_nodes)):
            for j in range(i + 1, len(bridge_nodes)):
                a, b = bridge_nodes[i], bridge_nodes[j]
                if a.node_type != b.node_type:
                    continue
                va, vb = vecs.get(a.id), vecs.get(b.id)
                if va is None or vb is None or va.shape != vb.shape:
                    continue
                sim = float(np.dot(va, vb))
                if sim >= 0.72:
                    bridge_dupes.append(
                        {
                            "node_type": a.node_type,
                            "cosine": round(sim, 4),
                            "a": a.canonical_key,
                            "b": b.canonical_key,
                        }
                    )
        bridge_dupes.sort(key=lambda x: x["cosine"], reverse=True)
        out["dedup_audit"] = {
            "sibling_dupe_pairs_ge_072": len(sibling_dupes),
            "sibling_dupe_sample": sibling_dupes[:15],
            "bridge_dupe_pairs_ge_072": len(bridge_dupes),
            "bridge_dupe_sample": bridge_dupes[:15],
        }

        # 4. Solar-system tier & sleeping isolation
        self_node = next((n for n in all_nodes if n.canonical_key == "self:kirtan"), None)
        projects = [n for n in all_nodes if n.node_type == "project" and n.status not in ("archived", "superseded")]
        unanchored_projects = []
        if self_node:
            linked_to_self = {
                (e.target_node_id if e.source_node_id == self_node.id else e.source_node_id)
                for e in all_edges
                if e.valid_to is None and (e.source_node_id == self_node.id or e.target_node_id == self_node.id)
            }
            unanchored_projects = [p.canonical_key for p in projects if p.id not in linked_to_self]
        else:
            unanchored_projects = [p.canonical_key for p in projects]

        # Test sleeping leak in default global get_context_pack
        svc = IrisBrainService(
            organizer=KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False)),
            policy=ContextPolicyEngine(),
        )
        global_pack = svc.get_context_pack(db, client_id="audit", project=None, max_tokens=1500)
        sleeping_keys = {p.canonical_key for p in projects if p.status == "sleeping"}
        pack_str = json.dumps(global_pack, default=str)
        leaked_sleeping = [k for k in sleeping_keys if k in pack_str]

        out["hierarchy_audit"] = {
            "has_self_kirtan": self_node is not None,
            "active_or_sleeping_projects": len(projects),
            "sleeping_projects": sorted(sleeping_keys),
            "unanchored_projects_missing_self_edge": unanchored_projects,
            "sleeping_leaked_in_global_brief": leaked_sleeping,
        }

        # 5. Index (FTS5), Vector, Relational Integrity
        fts_count = cur.execute("SELECT COUNT(*) FROM kb_nodes_fts").fetchone()[0] if "kb_nodes_fts" in tables else -1
        fts_ids = (
            {r[0] for r in cur.execute("SELECT node_id FROM kb_nodes_fts").fetchall()}
            if "kb_nodes_fts" in tables
            else set()
        )
        node_ids = {n.id for n in all_nodes}
        missing_from_fts = len(node_ids - fts_ids)
        extra_in_fts = len(fts_ids - node_ids)

        vec_null = 0
        vec_bad_dim = 0
        vec_nan_inf = 0
        vec_non_unit = 0
        dims = Counter()
        for n in all_nodes:
            if not n.embedding_blob:
                vec_null += 1
                continue
            arr = np.frombuffer(n.embedding_blob, dtype=np.float32)
            dims[len(arr)] += 1
            if n.embedding_dim and len(arr) != n.embedding_dim:
                vec_bad_dim += 1
            if not np.all(np.isfinite(arr)):
                vec_nan_inf += 1
                continue
            norm = float(np.linalg.norm(arr))
            if abs(norm - 1.0) > 1e-3:
                vec_non_unit += 1

        dangling_edges = sum(
            1 for e in all_edges if e.source_node_id not in node_ids or e.target_node_id not in node_ids
        )
        self_loops = sum(1 for e in all_edges if e.source_node_id == e.target_node_id)
        edge_triples = Counter(
            (e.source_node_id, e.relation_type, e.target_node_id) for e in all_edges if e.valid_to is None
        )
        dup_edges = sum(1 for c in edge_triples.values() if c > 1)
        invalid_statuses = [
            {"id": n.id, "status": n.status} for n in all_nodes if (n.status or "").lower() not in _VALID_STATUSES
        ]
        unlinked_episodes = 0
        for ep in all_episodes:
            try:
                linked = json.loads(ep.linked_node_ids_json or "[]")
            except Exception:
                linked = []
            if not linked:
                unlinked_episodes += 1

        out["integrity_audit"] = {
            "kb_nodes_count": len(all_nodes),
            "kb_nodes_fts_count": fts_count,
            "missing_from_fts": missing_from_fts,
            "extra_in_fts": extra_in_fts,
            "vec_null": vec_null,
            "vec_dims": dict(dims),
            "vec_bad_dim": vec_bad_dim,
            "vec_nan_inf": vec_nan_inf,
            "vec_non_unit_norm": vec_non_unit,
            "dangling_edges": dangling_edges,
            "self_loops": self_loops,
            "duplicate_active_edges": dup_edges,
            "invalid_status_count": len(invalid_statuses),
            "unlinked_episodes": unlinked_episodes,
        }

        # 6. Secret & Privacy Scan (counts & types ONLY — zero secret values)
        secret_nodes_flagged = 0
        secret_pattern_hits: list[dict[str, Any]] = []
        for n in all_nodes:
            if (n.sensitivity or "").lower() == "secret":
                secret_nodes_flagged += 1
            _, types_found = _mask_secrets(f"{n.title or ''} {n.summary or ''} {n.attributes_json or ''}")
            if types_found:
                secret_pattern_hits.append(
                    {
                        "node_id": n.id,
                        "node_type": n.node_type,
                        "sensitivity": n.sensitivity,
                        "pattern_types": sorted(set(types_found)),
                    }
                )

        # Verify ContextPolicyEngine masks 100% of synthetic secret vectors
        policy = ContextPolicyEngine()
        synthetic_secrets = {
            "google": "AIzaSyD-1234567890abcdefghij123456789",
            "openai": "sk-proj-1234567890abcdefghijklmnopqrstuvwxyz",
            "github": "ghp_1234567890abcdefghijklmnopqrstuvwxyz",
            "slack": "xoxb-1234567890-abcdefghijklm",
            "aws": "AKIAIOSFODNN7EXAMPLE",
            "db_uri": "postgresql://user:supersecretpass@db.example.com:5432/prod",
            "jwt": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
            "bearer": "Bearer abcdef1234567890ghijkl",
            "pwd": "password=my_secret_pass_99",
        }
        scrubbed_map, red_count = policy.scrub_outbound_payload(synthetic_secrets)
        missed_scrubs = [
            k for k, orig in synthetic_secrets.items() if orig in str(scrubbed_map.get(k, ""))
        ]

        out["secret_audit"] = {
            "sensitivity_secret_nodes": secret_nodes_flagged,
            "nodes_matching_secret_patterns": len(secret_pattern_hits),
            "pattern_hit_summary": secret_pattern_hits[:10],
            "synthetic_egress_scrub_total": len(synthetic_secrets),
            "synthetic_egress_redacted_count": red_count,
            "synthetic_egress_missed": missed_scrubs,
        }

    conn.close()
    eng.dispose()
    return out


# ===========================================================================
# PHASE C: MULTI-CHANNEL INGESTION & CONTEXT FIDELITY TESTS
# ===========================================================================

def audit_phase_c_channels(tmp_dir: Path) -> dict[str, Any]:
    results: dict[str, Any] = {}

    # --- Channel 1: iris_chat (sync_interaction_to_brain) ---
    ch1_db = tmp_dir / "ch1_chat.db"
    eng1, SM1 = _make_session_factory(ch1_db, create_schema=True)
    with SM1() as db:
        # Seed a project hub
        org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
        org.resolve_or_create_node(db, "project", "Marketory", status="active")
        org.resolve_or_create_node(db, "project", "Nexus", status="sleeping")
        db.commit()

        cases = [
            ("casual_question", "what do you know about Marketory?"),
            ("meta_command", "alright then stop nexus and remove outreach data"),
            ("durable_preference", "from now on always use dark matte UI with zero gradients"),
            ("durable_preference_repeat", "from now on always use dark matte UI with zero gradients"),
            ("ephemeral_chatter", "I'm grabbing coffee until 5pm"),
        ]
        ch1_outcomes = {}
        for label, text_in in cases:
            before_l1 = db.query(KBNode).filter(KBNode.node_type.in_(["fact", "preference", "decision", "knowledge"])).count()
            sync_interaction_to_brain(db, text_in, source_type="iris_chat")
            after_l1 = db.query(KBNode).filter(KBNode.node_type.in_(["fact", "preference", "decision", "knowledge"])).count()
            ch1_outcomes[label] = {"l1_nodes_delta": after_l1 - before_l1}

        # Check orphan nodes created
        all_n = db.query(KBNode).filter(KBNode.node_type.in_(["fact", "preference", "decision", "knowledge"])).all()
        orphans = []
        for n in all_n:
            ec = db.query(KBEdge).filter((KBEdge.source_node_id == n.id) | (KBEdge.target_node_id == n.id)).count()
            if ec == 0:
                orphans.append({"type": n.node_type, "title": n.title[:80]})
        nexus_status = db.query(KBNode).filter(KBNode.canonical_key == "project:nexus").first().status
        results["channel_1_chat"] = {
            "outcomes": ch1_outcomes,
            "orphan_l1_created": orphans,
            "nexus_status_after_mention": nexus_status,
        }
    eng1.dispose()

    # --- Channel 2: iris_voice (schedule_voice_turn_ingest format) ---
    ch2_db = tmp_dir / "ch2_voice.db"
    eng2, SM2 = _make_session_factory(ch2_db, create_schema=True)
    with SM2() as db:
        combined_voice = "[USER] hey iris what is on my schedule today?\n[ASSISTANT] You have a focus block at 3pm and nothing else pending."
        sync_interaction_to_brain(db, combined_voice, source_type="iris_voice", source_client="iris_voice")
        voice_l1 = db.query(KBNode).filter(KBNode.node_type.in_(["fact", "preference", "decision", "knowledge"])).all()
        import inspect
        from app.api.routes.voice import _load_live_voice_context

        voice_src = inspect.getsource(_load_live_voice_context)
        results["channel_2_voice"] = {
            "casual_voice_turn_l1_leaked": len(voice_l1),
            "leaked_titles": [n.title[:90] for n in voice_l1],
            "voice_context_loads_brain_gateway": "render_brain_v2_context_pack" in voice_src,
        }
    eng2.dispose()

    # --- Channel 3: /memory slash command engine ---
    ch3_db = tmp_dir / "ch3_memory.db"
    eng3, SM3 = _make_session_factory(ch3_db, create_schema=True)
    with SM3() as db:
        org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
        p_nex = org.resolve_or_create_node(db, "project", "Nexus", status="active")
        d_llm = org.resolve_or_create_node(db, "decision", "Voice LLM", summary="Using Gemini 2.5 Flash for voice")
        org.link_nodes(db, d_llm.id, p_nex.id, "DECIDED_FOR")
        db.commit()

        cmd_eng = MemoryCommandEngine(organizer=org)
        r_sleep = cmd_eng.execute_command(db, "/memory put Nexus on sleep")
        r_switch = cmd_eng.execute_command(db, "/memory switched from Gemini 2.5 Flash to Gemini 3.0 Live")
        r_rem_preview = cmd_eng.execute_command(db, "/memory remove all Nexus data")
        plan_id = r_rem_preview.get("plan_id")
        undo_tok = r_sleep.get("undo_token")

        # Simulate server restart by clearing in-memory dicts
        plans_in_mem = len(_PENDING_PLANS)
        undos_in_mem = len(_UNDO_TOKENS)
        _PENDING_PLANS.clear()
        _UNDO_TOKENS.clear()
        try:
            r_confirm_after_restart = cmd_eng.confirm_memory_plan(db, plan_id) if plan_id else {"ok": False}
        except ValueError:
            r_confirm_after_restart = {"ok": False}
        try:
            r_undo_after_restart = cmd_eng.undo_memory_action(db, undo_tok) if undo_tok else {"ok": False}
        except ValueError:
            r_undo_after_restart = {"ok": False}

        results["channel_3_memory_cmd"] = {
            "sleep_ok": r_sleep.get("ok"),
            "switch_ok": r_switch.get("ok"),
            "removal_requires_confirm": r_rem_preview.get("state") in ("awaiting_confirmation", "confirmation_required"),
            "pending_plans_in_memory_only": plans_in_mem > 0,
            "confirm_survives_restart": bool(r_confirm_after_restart.get("ok")),
            "undo_survives_restart": bool(r_undo_after_restart.get("ok")),
        }
    eng3.dispose()

    # --- Channel 4: MCP stdio server spawned from %TEMP% ---
    ch4_db = tmp_dir / "ch4_mcp.db"
    eng4, SM4 = _make_session_factory(ch4_db, create_schema=True)
    with SM4() as db:
        org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
        org.resolve_or_create_node(db, "project", "IRIS", status="active", summary="Personal AI assistant")
        org.resolve_or_create_node(db, "project", "Marketory", status="sleeping", summary="Dormant startup")
        db.commit()
    eng4.dispose()

    mcp_res: dict[str, Any] = {}
    # Spawn stdio MCP server from tmp_dir (outside C:\kirtan\IRIS) and run JSON-RPC handshake + tools/list + context pack
    t0 = time.perf_counter()
    py_exe = str(VENV_PYTHON) if VENV_PYTHON.exists() else sys.executable
    env = dict(os.environ)
    env["PYTHONPATH"] = str(BACKEND_DIR)
    proc = subprocess.Popen(
        [py_exe, "-m", "app.mcp.server", "--client", "audit_cli", "--db-path", str(ch4_db)],
        cwd=str(tmp_dir),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        text=True,
    )
    try:
        init_req = json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "audit", "version": "1.0"},
            },
        }) + "\n"
        assert proc.stdin and proc.stdout
        proc.stdin.write(init_req)
        proc.stdin.flush()
        init_line = proc.stdout.readline()
        cold_start_ms = round((time.perf_counter() - t0) * 1000.0, 1)

        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n")
        proc.stdin.write(json.dumps({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "iris_get_context_pack", "arguments": {"max_tokens": 1500}},
        }) + "\n")
        proc.stdin.write(json.dumps({
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "iris_get_context_pack", "arguments": {"project": "marketory", "max_tokens": 1500}},
        }) + "\n")
        proc.stdin.flush()

        tools_line = proc.stdout.readline()
        pack_global_line = proc.stdout.readline()
        pack_sleep_line = proc.stdout.readline()

        tools_payload = json.loads(tools_line) if tools_line else {}
        tool_list = tools_payload.get("result", {}).get("tools", [])
        schema_chars = len(json.dumps(tool_list))
        global_text = pack_global_line or ""
        sleep_text = pack_sleep_line or ""

        mcp_res = {
            "spawn_from_temp_ok": bool(init_line and '"result"' in init_line),
            "cold_start_ms": cold_start_ms,
            "tool_count": len(tool_list),
            "tool_names": [t.get("name") for t in tool_list],
            "schema_chars": schema_chars,
            "schema_approx_tokens": schema_chars // 4,
            "global_context_pack_chars": len(global_text),
            "global_context_pack_approx_tokens": len(global_text) // 4,
            "sleeping_omitted_globally": "project:marketory" not in global_text.lower(),
            "sleeping_accessible_explicitly": "marketory" in sleep_text.lower(),
        }
    finally:
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=3)
        except Exception:
            proc.kill()
            proc.wait(timeout=3)

    # Edge-case CodebaseScanner test (binary, .env secret exclusion, sleeping preservation)
    fake_repo = tmp_dir / "fake_repo"
    fake_repo.mkdir(exist_ok=True)
    (fake_repo / "app.py").write_text("def hello_world():\n    return 'hi'\n", encoding="utf-8")
    (fake_repo / ".env").write_text("SUPER_SECRET_KEY=sk-proj-9999999999999999999999999\n", encoding="utf-8")
    (fake_repo / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
    eng4b, SM4b = _make_session_factory(ch4_db, create_schema=False)
    with SM4b() as db:
        scanner = CodebaseScanner(organizer=KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False)))
        bp = scanner.scan(db=db, repo_path=str(fake_repo), project="marketory", store_manifest=True, preserve_status=True)
        bp_json = json.dumps(bp, default=str)
        m_status = db.query(KBNode).filter(KBNode.canonical_key == "project:marketory").first().status
        mcp_res["codebase_scanner_edge_cases"] = {
            "env_value_excluded": "9999999999999999999999999" not in bp_json,
            "env_key_captured": "SUPER_SECRET_KEY" in bp_json,
            "binary_skipped": "logo.png" not in bp_json,
            "sleeping_status_preserved": m_status == "sleeping",
        }
    eng4b.dispose()
    results["channel_4_mcp"] = mcp_res

    # --- Channel 5: Browser Extension Backend (/api/brain/capture-chat & /inject-context) ---
    ch5_db = tmp_dir / "ch5_ext.db"
    eng5, SM5 = _make_session_factory(ch5_db, create_schema=True)
    with SM5() as db:
        org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
        org.resolve_or_create_node(db, "project", "Marketory", status="sleeping", summary="Dormant")
        db.commit()

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.routes.brain import router as brain_router
    from app.core.database import get_db

    mini_app = FastAPI()
    mini_app.include_router(brain_router, prefix="/api")

    def _override_db():
        s = SM5()
        try:
            yield s
        finally:
            s.close()

    mini_app.dependency_overrides[get_db] = _override_db
    client = TestClient(mini_app, client=("127.0.0.1", 50000))

    capture_payload = {
        "source_site": "chatgpt",
        "project": "Marketory",
        "page_title": "Architecture Thread",
        "url": "https://chatgpt.com/c/123",
        "messages": [
            {"role": "user", "content": "We decided to use Postgres with pgvector for Marketory."},
            {"role": "assistant", "content": "Great choice for hybrid search."},
        ],
        "save_as_handoff": True,
        "distill": False,
    }
    r1 = client.post("/api/brain/capture-chat", json=capture_payload)
    r2 = client.post("/api/brain/capture-chat", json=capture_payload)  # Offline queue replay!

    with SM5() as db:
        m_node = db.query(KBNode).filter(KBNode.canonical_key == "project:marketory").first()
        ep_count = db.query(KBEpisode).filter(KBEpisode.source_type == "browser_capture").count()
        ho_count = db.query(KBNode).filter(KBNode.node_type == "handoff").count()
        l1_facts = db.query(KBNode).filter(KBNode.node_type.in_(["fact", "decision"])).count()

    inj_r = client.post(
        "/api/brain/inject-context",
        json={"client_id": "chatgpt_browser", "mode": "brief", "project": "Marketory", "max_tokens": 800},
    )
    results["channel_5_extension"] = {
        "capture_1_status": r1.status_code,
        "capture_2_status": r2.status_code,
        "sleeping_project_woken_up_bug": (m_node.status != "sleeping") if m_node else False,
        "marketory_status_after_capture": m_node.status if m_node else None,
        "episodes_after_2_identical_replays": ep_count,
        "handoffs_after_2_identical_replays": ho_count,
        "replay_idempotent": ep_count == 1 and ho_count == 1,
        "l1_decisions_extracted": l1_facts,
        "inject_context_status": inj_r.status_code,
        "inject_context_allowed": inj_r.json().get("allowed") if inj_r.status_code == 200 else False,
    }
    eng5.dispose()

    return results


# ===========================================================================
# PHASE D: TOOL REGISTRY & ADVERSARIAL CHECKS
# ===========================================================================

def audit_phase_d_tools_and_adversarial(tmp_dir: Path) -> dict[str, Any]:
    from app.agent.registry import create_default_registry, create_orchestrator_registry

    def_reg = create_default_registry()
    orch_reg = create_orchestrator_registry()
    def_tools = def_reg.list_tools()
    orch_tools = orch_reg.list_tools()

    def_specs = def_reg.list_specs()
    specs_chars = len(json.dumps(def_specs, default=str))
    intent_specs = def_reg.get_schemas_for_intent("brief me on IRIS tasks and recent checkpoints", max_tools=25)
    intent_specs_chars = len(json.dumps(intent_specs, default=str))

    memory_knowledge_tools = sorted(
        t.name
        for t in def_tools
        if any(k in t.name for k in ("memory", "memor", "knowledge", "brain", "curate", "vault", "handoff"))
    )

    # Run 15 adversarial checks on filter_layer1_noise, BrainGateway, and cold-start DB
    adv_db = tmp_dir / "adv.db"
    eng, SM = _make_session_factory(adv_db, create_schema=True)
    gw = BrainGateway(organizer=KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False)))
    adversarial_checks: list[dict[str, Any]] = []

    noise_tests = [
        ("noise_question_mark", "fact", "What do you know about Marketory?", True),
        ("noise_question_no_mark", "fact", "how does marketory auth work", True),
        ("noise_meta_command", "fact", "alright then stop nexus and remove outreach data", True),
        ("noise_ephemeral_coffee", "fact", "I'm grabbing coffee until 5pm", True),
        ("noise_voice_transcript", "fact", "[USER] hi iris\n[ASSISTANT] hello kirtan", True),
        ("noise_decision_meta", "decision", "alright then stop nexus and remove outreach data", True),
        ("valid_durable_pref", "preference", "Always use dark matte UI with zero gradients", False),
        ("valid_durable_fact", "fact", "Marketory targets Indian law firms with BSA compliance", False),
    ]
    for name, nt, txt, expect_blocked in noise_tests:
        blocked, reason = filter_layer1_noise(nt, txt, txt)
        adversarial_checks.append(
            {
                "test": name,
                "expected_blocked": expect_blocked,
                "actual_blocked": blocked,
                "pass": blocked == expect_blocked,
                "reason": reason,
            }
        )

    # Empty DB cold-start query across all 6 intents
    with SM() as db:
        cold_ok = True
        for q_str in [
            "brief me on iris",
            "Section 63 BSA",
            "what did we use before switching",
            "what tech do iris and marketory share",
            "pending handoffs",
            "how does hybrid search work",
        ]:
            try:
                res = gw.query(db, query=q_str)
                assert isinstance(res.to_dict(), dict)
            except Exception:
                cold_ok = False
        adversarial_checks.append({"test": "empty_db_cold_start_6_intents", "pass": cold_ok})

    eng.dispose()
    passed = sum(1 for c in adversarial_checks if c["pass"])
    return {
        "default_registry_tool_count": len(def_tools),
        "orchestrator_registry_tool_count": len(orch_tools),
        "default_tool_schemas_chars": specs_chars,
        "default_tool_schemas_approx_tokens": specs_chars // 4,
        "intent_scoped_tool_count": len(intent_specs),
        "intent_scoped_schemas_chars": intent_specs_chars,
        "intent_scoped_schemas_approx_tokens": intent_specs_chars // 4,
        "overlapping_memory_knowledge_tools": memory_knowledge_tools,
        "has_brain_query_tool_in_chat": any(
            t.name == "query_brain" or ("brain" in t.name and "search" in t.name) for t in def_tools
        ),
        "adversarial_passed": passed,
        "adversarial_total": len(adversarial_checks),
        "adversarial_results": adversarial_checks,
    }


# ===========================================================================
# PHASE E: LATENCY, PAYLOAD & CONCURRENCY BENCHMARKS
# ===========================================================================

def _bench_gateway_queries(db: Session, gw: BrainGateway, runs: int = 12) -> dict[str, Any]:
    intent_queries = {
        "project_brief": "brief me on iris",
        "exact_identifier": "BrainGateway",
        "temporal_history": "what did we use before switching",
        "relational_bridge": "what tech do projects share",
        "execution_status": "pending handoffs and open tasks",
        "semantic_recall": "how does memory deduplication work",
    }
    out: dict[str, Any] = {}
    for intent_name, q in intent_queries.items():
        times: list[float] = []
        actual_intent = ""
        for _ in range(runs):
            t0 = time.perf_counter()
            res = gw.query(db, query=q, limit=8)
            times.append((time.perf_counter() - t0) * 1000.0)
            actual_intent = res.intent
        out[intent_name] = {
            "routed_intent": actual_intent,
            "p50_ms": _percentile(times, 50),
            "p95_ms": _percentile(times, 95),
            "exceeds_150ms": _percentile(times, 95) > 150.0,
        }
    return out


def audit_phase_e_benchmarks(snapshot_path: Path, tmp_dir: Path) -> dict[str, Any]:
    out: dict[str, Any] = {}
    gw = BrainGateway(organizer=KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False)))

    # 1. Real DB snapshot query latency
    eng_real, SM_real = _make_session_factory(snapshot_path, create_schema=False)
    with SM_real() as db:
        out["real_db_query_latency"] = _bench_gateway_queries(db, gw, runs=12)
    eng_real.dispose()

    # 2. Synthetic 1,000-node stress DB
    stress_db = tmp_dir / "stress_1000.db"
    eng_s, SM_s = _make_session_factory(stress_db, create_schema=True)
    with SM_s() as db:
        org = gw.organizer
        self_n = org.resolve_or_create_node(db, "self", "Kirtan", canonical_key="self:kirtan")
        projects = []
        for p_idx in range(10):
            p = org.resolve_or_create_node(
                db, "project", f"ProjectAlpha{p_idx}", summary=f"Synthetic project {p_idx} using FastAPI and SQLite"
            )
            org.link_nodes(db, self_n.id, p.id, "WORKS_ON")
            projects.append(p)
        techs = [
            org.resolve_or_create_node(db, "tech", t, summary=f"Technology {t}")
            for t in ("FastAPI", "SQLite", "React", "Python", "Docker", "Gemini")
        ]
        for p in projects:
            for t in techs[:3]:
                org.link_nodes(db, p.id, t.id, "USES_TECH")
        # Create 983 child nodes to hit 1,000 total nodes
        node_types = ("fact", "decision", "knowledge", "checkpoint", "task")
        for i in range(983):
            nt = node_types[i % len(node_types)]
            p = projects[i % len(projects)]
            n = org.resolve_or_create_node(
                db,
                nt,
                f"Synthetic {nt} item {i} for {p.title}",
                canonical_key=f"{nt}:synth-{i}",
                summary=f"Detailed benchmark summary {i} covering BrainGateway, sqlite-vec, and deduplication on {p.title}.",
                importance=0.5 + (i % 5) * 0.1,
            )
            org.link_nodes(db, n.id, p.id, "BELONGS_TO")
        db.commit()
        stress_count = db.query(KBNode).count()
        out["stress_1000_node_count"] = stress_count
        out["stress_1000_query_latency"] = _bench_gateway_queries(db, gw, runs=10)

        # Write & dedup latency benchmarks on 1000-node DB
        write_bench: dict[str, list[float]] = defaultdict(list)
        # filtered_noise
        for i in range(8):
            t0 = time.perf_counter()
            gw.ingest(db, IngestEnvelope(source_type="iris_chat", raw_content=f"what do you know about ProjectAlpha{i % 5}?"))
            db.commit()
            write_bench["filtered_noise"].append((time.perf_counter() - t0) * 1000.0)
        # ADD
        for i in range(8):
            t0 = time.perf_counter()
            gw.ingest(
                db,
                IngestEnvelope(
                    source_type="mcp",
                    project_hint="ProjectAlpha0",
                    structured_nodes=[{"node_type": "fact", "title": f"Unique bench fact {i}", "summary": f"Completely unique fact number {i} for latency measurement"}],
                ),
            )
            db.commit()
            write_bench["ADD"].append((time.perf_counter() - t0) * 1000.0)
        # NOOP (exact repeat)
        for i in range(8):
            t0 = time.perf_counter()
            gw.ingest(
                db,
                IngestEnvelope(
                    source_type="mcp",
                    project_hint="ProjectAlpha0",
                    structured_nodes=[{"node_type": "fact", "title": "Unique bench fact 0", "summary": "Completely unique fact number 0 for latency measurement"}],
                ),
            )
            db.commit()
            write_bench["NOOP"].append((time.perf_counter() - t0) * 1000.0)

        out["write_dedup_latency"] = {
            k: {"p50_ms": _percentile(v, 50), "p95_ms": _percentile(v, 95)} for k, v in write_bench.items()
        }
    eng_s.dispose()

    # 3. CodebaseScanner latency on C:\kirtan\IRIS (into isolated temp DB!)
    scan_db = tmp_dir / "scan_bench.db"
    eng_sc, SM_sc = _make_session_factory(scan_db, create_schema=True)
    with SM_sc() as db:
        scanner = CodebaseScanner(organizer=gw.organizer)
        t0 = time.perf_counter()
        bp = scanner.scan(db=db, repo_path=str(REPO_ROOT), project="iris", store_manifest=True)
        scan_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        out["codebase_scan_iris"] = {
            "duration_ms": scan_ms,
            "total_files": bp.get("project_meta", {}).get("total_files_scanned"),
            "blueprint_chars": len(json.dumps(bp, default=str)),
        }
    eng_sc.dispose()

    # 4. SQLite WAL Concurrency Stress Test (simultaneous writers)
    conc_db = tmp_dir / "conc_wal.db"
    eng_c, SM_c = _make_session_factory(conc_db, create_schema=True)
    lock_errors_immediate = 0
    lock_errors_deferred = 0

    def _worker_immediate(wid: int) -> int:
        errs = 0
        for i in range(10):
            s = SM_c()
            try:
                with begin_immediate_write(s):
                    n = KBNode(
                        node_type="fact",
                        canonical_key=f"fact:imm-{wid}-{i}",
                        title=f"Imm {wid}-{i}",
                        summary="Concurrent immediate write",
                        status="active",
                        source_client="audit",
                    )
                    s.add(n)
            except Exception as exc:
                if "locked" in str(exc).lower():
                    errs += 1
            finally:
                s.close()
        return errs

    def _worker_deferred(wid: int) -> int:
        errs = 0
        for i in range(10):
            s = SM_c()
            try:
                # Simulate hooks.py: read first (opens DEFERRED txn), then write without BEGIN IMMEDIATE
                _ = s.query(KBNode).count()
                n = KBNode(
                    node_type="fact",
                    canonical_key=f"fact:def-{wid}-{i}",
                    title=f"Def {wid}-{i}",
                    summary="Concurrent deferred write",
                    status="active",
                    source_client="audit",
                )
                s.add(n)
                s.commit()
            except Exception as exc:
                s.rollback()
                if "locked" in str(exc).lower():
                    errs += 1
            finally:
                s.close()
        return errs

    with ThreadPoolExecutor(max_workers=6) as pool:
        lock_errors_immediate = sum(pool.map(_worker_immediate, range(6)))
        lock_errors_deferred = sum(pool.map(_worker_deferred, range(6)))

    out["sqlite_concurrency_stress"] = {
        "threads": 6,
        "writes_per_thread": 10,
        "begin_immediate_lock_errors": lock_errors_immediate,
        "deferred_read_then_write_lock_errors": lock_errors_deferred,
    }
    eng_c.dispose()

    return out


def main() -> None:
    before_sig = _file_sig(LIVE_DB_PATH)
    tmp_dir = Path(tempfile.mkdtemp(prefix="iris_audit_"))
    try:
        snapshot_path = _snapshot_live_db(tmp_dir)
        report = {
            "meta": {
                "live_db_path": str(LIVE_DB_PATH),
                "live_db_before": before_sig,
            },
            "phase_b_db_forensics": audit_phase_b_db_forensics(snapshot_path),
            "phase_c_channels": audit_phase_c_channels(tmp_dir),
            "phase_d_tools_adversarial": audit_phase_d_tools_and_adversarial(tmp_dir),
            "phase_e_benchmarks": audit_phase_e_benchmarks(snapshot_path, tmp_dir),
        }
        after_sig = _file_sig(LIVE_DB_PATH)
        report["meta"]["live_db_after"] = after_sig
        report["meta"]["live_db_untouched"] = before_sig.get("sha256") == after_sig.get("sha256")
        print(json.dumps(report, indent=2, default=str))
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
