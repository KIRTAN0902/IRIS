#!/usr/bin/env python3
"""Wave 1 Safe DB Cleanup & Legacy ai_memories -> Brain v2 Migration Helper.

Default mode is ``--dry-run`` (strictly read-only against live ``backend/iris.db``;
runs full simulation on an isolated temp SQLite backup snapshot).

``--apply`` mode:
1. Creates a timestamped SQLite online backup in
   ``C:\\kirtan\\IRIS\\backend\\backups\\iris_pre_wave1_<timestamp>.db``.
2. Migrates durable rows from legacy ``ai_memories`` into ``kb_nodes`` via
   ``BrainGateway.ingest`` (anchored to ``self:kirtan``, letting semantic dedup
   and ``filter_layer1_noise`` drop noise or duplicates).
3. Soft-archives (``status="archived"``) any live ``DEGREE=0`` Layer 1 orphan
   nodes and the 4 audited noise leak ID prefixes (``094cff1f``, ``15e49a73``,
   ``27474e94``, ``a2c18e08``) with full FTS5 sync.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tempfile
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import create_engine, event  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

import app.models  # noqa: E402, F401
from app.core.database import begin_immediate_write  # noqa: E402
from app.mcp.gateway import BrainGateway, filter_layer1_noise  # noqa: E402
from app.mcp.ingestion import IngestEnvelope, ensure_self_anchor  # noqa: E402
from app.mcp.ontology import get_default_ontology  # noqa: E402
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer, _sync_node_fts  # noqa: E402
from app.mcp.policy import ContextPolicyEngine  # noqa: E402
from app.models.ai_memory import AIMemory  # noqa: E402
from app.models.knowledge_brain import KBEdge, KBNode  # noqa: E402
from app.utils.datetime import utcnow  # noqa: E402

DEFAULT_DB_PATH = BACKEND_DIR / "iris.db"
BACKUP_DIR = BACKEND_DIR / "backups"
AUDITED_NOISE_PREFIXES: tuple[str, ...] = ("094cff1f", "15e49a73", "27474e94", "a2c18e08")

_CATEGORY_TO_NODE_TYPE: dict[str, str] = {
    "preference": "preference",
    "identity": "identity",
    "profile": "identity",
    "habit": "habit_pattern",
    "routine": "habit_pattern",
    "decision": "decision",
    "priority": "priority",
    "goal": "priority",
    "constraint": "preference",
}


def _backup_sqlite(src: Path, dst: Path, *, read_only_src: bool = True) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if read_only_src:
        src_conn = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True)
    else:
        src_conn = sqlite3.connect(str(src))
    dst_conn = sqlite3.connect(str(dst))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()


def _make_session_factory(db_path: Path):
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

    return eng, sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)


def _map_memory_node_type(category: str | None) -> str:
    cat = (category or "").strip().lower()
    for key, nt in _CATEGORY_TO_NODE_TYPE.items():
        if key in cat:
            return nt
    return "preference"


def _run_cleanup_and_migration(db: Session, policy: ContextPolicyEngine) -> dict[str, Any]:
    organizer = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    gateway = BrainGateway(organizer=organizer, policy=policy)
    ontology = get_default_ontology()
    l1_types = set(ontology.get_classes_by_layer("knowledge"))

    # 1. Migrate durable rows from ai_memories -> kb_nodes (anchored to self:kirtan)
    legacy_rows = (
        db.query(AIMemory)
        .filter(AIMemory.is_active.is_(True))
        .order_by(AIMemory.id.asc())
        .all()
    )
    mig_stats = {
        "total_active_ai_memories": len(legacy_rows),
        "added": 0,
        "merged": 0,
        "updated": 0,
        "noop": 0,
        "filtered_noise": 0,
        "skipped_empty": 0,
        "samples": [],
    }
    if legacy_rows:
        with begin_immediate_write(db):
            self_node = ensure_self_anchor(db, organizer)
            for row in legacy_rows:
                content = (row.content or "").strip()
                if not content:
                    mig_stats["skipped_empty"] += 1
                    continue
                nt = _map_memory_node_type(row.category)
                title = (row.key or content[:120]).strip()
                res = gateway.ingest(
                    db,
                    IngestEnvelope(
                        source_type="legacy_ai_memory_migration",
                        source_client="wave1_migration",
                        raw_content=content,
                        structured_nodes=[
                            {
                                "temp_id": f"mem_{row.id}",
                                "node_type": nt,
                                "title": title[:160],
                                "summary": content,
                                "parent_key": self_node.canonical_key,
                                "importance": max(0.4, min(1.0, float(row.importance or 0.6))),
                                "attributes": {
                                    "legacy_ai_memory_id": row.id,
                                    "legacy_category": row.category,
                                    "legacy_key": row.key,
                                },
                            }
                        ],
                        structured_edges=[],
                        fingerprint=f"wave1_ai_memory:{row.id}",
                        record_episode=True,
                    ),
                )
                for k in ("added", "merged", "updated", "noop", "filtered_noise"):
                    mig_stats[k] += int(res.reconciliation_stats.get(k, 0))
                if len(mig_stats["samples"]) < 8:
                    safe_title, _ = policy.scrub_outbound_payload(title[:80])
                    mig_stats["samples"].append(
                        {
                            "legacy_id": row.id,
                            "node_type": nt,
                            "title": safe_title,
                            "stats": dict(res.reconciliation_stats),
                        }
                    )

    # 2. Identify & soft-archive DEGREE=0 Layer 1 orphans + 4 audited noise leaks
    all_nodes = db.query(KBNode).all()
    all_edges = db.query(KBEdge).filter(KBEdge.valid_to.is_(None)).all()
    degree: dict[str, int] = defaultdict(int)
    for e in all_edges:
        degree[e.source_node_id] += 1
        degree[e.target_node_id] += 1

    to_archive: list[tuple[KBNode, list[str]]] = []
    for n in all_nodes:
        if n.status in ("archived", "superseded"):
            continue
        reasons: list[str] = []
        if any((n.id or "").startswith(pfx) for pfx in AUDITED_NOISE_PREFIXES):
            reasons.append("audited_noise_leak_id")
        if n.node_type in l1_types and n.node_type != "self":
            if degree.get(n.id, 0) == 0:
                reasons.append("degree_0_orphan")
            is_noise, gate_reason = filter_layer1_noise(n.node_type, n.title or "", n.summary or "")
            if is_noise:
                reasons.append(f"noise_gate:{gate_reason}")
        if reasons:
            to_archive.append((n, reasons))

    archived_preview: list[dict[str, Any]] = []
    now = utcnow()
    if to_archive:
        with begin_immediate_write(db):
            for n, reasons in to_archive:
                n.status = "archived"
                n.updated_at = now
                db.flush()
                _sync_node_fts(db, n)
                safe_title, _ = policy.scrub_outbound_payload((n.title or "")[:90])
                archived_preview.append(
                    {
                        "id": n.id[:12],
                        "node_type": n.node_type,
                        "degree": degree.get(n.id, 0),
                        "reasons": reasons,
                        "title": safe_title,
                    }
                )

    return {
        "ai_memories_migration": mig_stats,
        "soft_archived_count": len(archived_preview),
        "soft_archived_nodes": archived_preview,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Wave 1 safe DB cleanup & legacy ai_memories migration.")
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH, help="Target SQLite DB path.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True, help="Read-only preview (default).")
    mode.add_argument("--apply", action="store_true", default=False, help="Backup and apply changes to DB.")
    args = parser.parse_args()

    db_path: Path = args.db_path.resolve()
    if not db_path.exists():
        print(json.dumps({"ok": False, "error": f"Database not found: {db_path}"}, indent=2))
        return 1

    policy = ContextPolicyEngine()
    apply_mode = bool(args.apply)

    if not apply_mode:
        # Strict read-only dry run on an isolated SQLite backup snapshot
        with tempfile.TemporaryDirectory(prefix="iris_wave1_dryrun_") as td:
            snap = Path(td) / "iris_dryrun.db"
            _backup_sqlite(db_path, snap, read_only_src=True)
            eng, SM = _make_session_factory(snap)
            try:
                with SM() as db:
                    report = _run_cleanup_and_migration(db, policy)
            finally:
                eng.dispose()
        out = {
            "ok": True,
            "mode": "dry-run",
            "live_db_touched": False,
            "db_path": str(db_path),
            **report,
        }
        print(json.dumps(out, indent=2))
        return 0

    # --apply mode: timestamped online backup first, then execute
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    backup_path = BACKUP_DIR / f"iris_pre_wave1_{ts}.db"
    _backup_sqlite(db_path, backup_path, read_only_src=False)

    eng, SM = _make_session_factory(db_path)
    try:
        with SM() as db:
            report = _run_cleanup_and_migration(db, policy)
    finally:
        eng.dispose()

    out = {
        "ok": True,
        "mode": "apply",
        "live_db_touched": True,
        "db_path": str(db_path),
        "backup_path": str(backup_path),
        **report,
    }
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
