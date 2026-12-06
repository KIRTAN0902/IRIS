"""Idempotent one-shot CLI to curate NEXUS (sleeping) and Marketory (tentative) state in IRIS Brain.

Usage:
    python scripts/curate_nexus_state.py --dry-run
    python scripts/curate_nexus_state.py --apply
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_BACKEND_DIR = _REPO_ROOT / "backend"
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from sqlalchemy import create_engine, event, or_
from sqlalchemy.orm import Session, sessionmaker

import app.models  # noqa: F401
from app.core.database import Base, begin_immediate_write
from app.mcp.bridges import ensure_self_anchor
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
from app.models.knowledge_brain import KBEdge, KBNode

_OUTREACH_PHRASES = (
    "founder acquisition",
    "first paying customers",
    "cold outreach",
    "validation campaign",
)

_NEXUS_SLEEPING_SUMMARY = (
    "Kirtan's paused marketing intelligence product retained for product framing and codebase reference."
)
_MARKETORY_TENTATIVE_SUMMARY = (
    "Company brand name unfinalized (Marketory previously considered; not finalized)"
)


def _open_session(db_path: Path) -> Session:
    resolved = db_path.resolve()
    eng = create_engine(
        f"sqlite:///{resolved.as_posix()}",
        connect_args={"check_same_thread": False},
        echo=False,
    )

    @event.listens_for(eng, "connect")
    def _set_pragmas(dbapi_connection, _connection_record):  # noqa: ANN001
        if dbapi_connection.__class__.__module__.startswith("sqlite3"):
            cur = dbapi_connection.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=5000")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()
            try:
                import sqlite_vec

                dbapi_connection.enable_load_extension(True)
                sqlite_vec.load(dbapi_connection)
                dbapi_connection.enable_load_extension(False)
            except Exception:
                try:
                    dbapi_connection.enable_load_extension(False)
                except Exception:
                    pass

    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)()


def plan_and_apply_nexus_curation(db: Session, *, apply: bool = False) -> dict[str, Any]:
    organizer = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))

    all_nodes = db.query(KBNode).all()
    active_nodes = [n for n in all_nodes if n.status != "archived"]

    # 1. Identify outreach-specific NEXUS clutter to archive
    clutter_nodes: list[KBNode] = []
    for n in active_nodes:
        hay = f"{n.title} {n.summary or ''} {n.canonical_key}".lower()
        if any(phrase in hay for phrase in _OUTREACH_PHRASES):
            clutter_nodes.append(n)
    clutter_ids = {n.id for n in clutter_nodes}

    # 2. Check existing canonical project:nexus
    canonical_nexus = db.query(KBNode).filter(KBNode.canonical_key == "project:nexus").first()

    # 3. Find durable NEXUS product/architecture/tech/knowledge nodes attached to clutter hubs
    reattach_candidates: list[KBNode] = []
    if clutter_ids:
        clutter_edges = (
            db.query(KBEdge)
            .filter(
                KBEdge.valid_to.is_(None),
                or_(
                    KBEdge.source_node_id.in_(clutter_ids),
                    KBEdge.target_node_id.in_(clutter_ids),
                ),
            )
            .all()
        )
        nb_ids = {
            (e.target_node_id if e.source_node_id in clutter_ids else e.source_node_id)
            for e in clutter_edges
        } - clutter_ids
        if nb_ids:
            for nb in db.query(KBNode).filter(KBNode.id.in_(nb_ids), KBNode.status != "archived").all():
                if nb.node_type in ("knowledge", "decision", "fact", "tech", "concept", "preference"):
                    reattach_candidates.append(nb)

    # 4. Find existing Marketory references
    marketory_nodes = [
        n
        for n in active_nodes
        if "marketory" in f"{n.title} {n.summary or ''} {n.canonical_key}".lower()
    ]

    report: dict[str, Any] = {
        "mode": "apply" if apply else "dry-run",
        "archive_outreach_clutter": [
            {
                "id": n.id,
                "canonical_key": n.canonical_key,
                "node_type": n.node_type,
                "title": n.title,
                "current_status": n.status,
                "planned_status": "archived",
            }
            for n in clutter_nodes
        ],
        "canonical_nexus": {
            "exists": canonical_nexus is not None,
            "canonical_key": "project:nexus",
            "title": "NEXUS",
            "current_status": canonical_nexus.status if canonical_nexus else None,
            "planned_status": "sleeping",
            "planned_summary": _NEXUS_SLEEPING_SUMMARY,
            "anchor_edge": "self:kirtan -[WORKS_ON]-> project:nexus",
        },
        "reattach_to_project_nexus": [
            {
                "id": n.id,
                "canonical_key": n.canonical_key,
                "node_type": n.node_type,
                "title": n.title,
            }
            for n in reattach_candidates
        ],
        "marketory_tentative": (
            [
                {
                    "action": "update_existing",
                    "id": n.id,
                    "canonical_key": n.canonical_key,
                    "title": n.title,
                    "current_status": n.status,
                    "planned_status": "tentative",
                    "planned_summary": _MARKETORY_TENTATIVE_SUMMARY,
                }
                for n in marketory_nodes
            ]
            if marketory_nodes
            else [
                {
                    "action": "create_tentative_note",
                    "canonical_key": "fact:brand-name-marketory",
                    "node_type": "fact",
                    "title": "Company brand name (Marketory unfinalized)",
                    "planned_status": "tentative",
                    "planned_summary": _MARKETORY_TENTATIVE_SUMMARY,
                }
            ]
        ),
    }

    if not apply:
        return report

    with begin_immediate_write(db):
        self_node = ensure_self_anchor(db, organizer)

        # 1. Archive outreach clutter
        for n in clutter_nodes:
            organizer.curate_node(
                db,
                n.id,
                action="set_status",
                status="archived",
                reason="Archived paused NEXUS outreach/validation clutter",
                source_client="iris_chat",
            )

        # 2. Ensure canonical project:nexus in sleeping status
        nexus_node = organizer.resolve_or_create_node(
            db,
            "project",
            "NEXUS",
            canonical_key="project:nexus",
            summary=_NEXUS_SLEEPING_SUMMARY,
            importance=0.8,
            status="sleeping",
            source_client="iris_chat",
        )
        if nexus_node.status != "sleeping":
            organizer.curate_node(
                db,
                nexus_node.id,
                action="set_status",
                status="sleeping",
                reason="NEXUS paused as cold-reference project",
                source_client="iris_chat",
            )
        organizer.link_nodes(db, self_node.id, nexus_node.id, "WORKS_ON", weight=0.9)

        # 3. Re-attach durable product/codebase nodes to project:nexus
        for nb in reattach_candidates:
            rel = "USES" if nb.node_type == "tech" else "BELONGS_TO"
            if nb.node_type == "tech":
                organizer.link_nodes(db, nexus_node.id, nb.id, rel, weight=0.9)
            else:
                organizer.link_nodes(db, nb.id, nexus_node.id, rel, weight=0.9)

        # 4. Mark Marketory tentative
        if marketory_nodes:
            for mn in marketory_nodes:
                organizer.curate_node(
                    db,
                    mn.id,
                    action="update",
                    summary=_MARKETORY_TENTATIVE_SUMMARY,
                    status="tentative",
                    reason="Brand name not finalized",
                    source_client="iris_chat",
                )
        else:
            m_node = organizer.resolve_or_create_node(
                db,
                "fact",
                "Company brand name (Marketory unfinalized)",
                canonical_key="fact:brand-name-marketory",
                summary=_MARKETORY_TENTATIVE_SUMMARY,
                importance=0.55,
                status="tentative",
                source_client="iris_chat",
            )
            organizer.link_nodes(db, m_node.id, nexus_node.id, "BELONGS_TO", weight=0.8)

    report["applied"] = True
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Curate NEXUS (sleeping) and Marketory (tentative) state.")
    parser.add_argument(
        "--db-path",
        default=str(_BACKEND_DIR / "iris.db"),
        help="Path to iris.db SQLite database (default: backend/iris.db).",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--dry-run", action="store_true", help="Preview planned changes without writing.")
    mode_group.add_argument("--apply", action="store_true", help="Apply curation changes to the database.")
    args = parser.parse_args(argv)

    db = _open_session(Path(args.db_path))
    try:
        report = plan_and_apply_nexus_curation(db, apply=bool(args.apply))
    finally:
        db.close()

    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
