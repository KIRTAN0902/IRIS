"""Pass B One-Time Live DB Hygiene Cleanup Script (Step 0).

Default mode is ``--dry-run`` (100% read-only via a temporary SQLite online-backup
snapshot so the live ``iris.db`` is NEVER touched during dry-run inspection).

With ``--apply``:
  1. Creates a verified WAL-safe online backup via ``DatabaseBackupService``.
  2. Executes all 4 cleanup actions inside ``begin_immediate_write(db)`` and
     validates ``assert_graph_invariants(db, before_stats)`` before committing
     (automatic rollback on any invariant violation).

4 Exact Cleanup Actions:
  1. Supersede ``project:netra`` -> ``project:city-surveillance`` ("NETR").
  2. Deduplicate the 4 cross-type duplicate pairs (sleep constraint, minimize
     window, user name, NEXUS spec) — keeping higher-specificity node types.
  3. Archive raw "You said..." / "Gemini said..." browser-scrape nodes and
     ephemeral "hands-free mode is activated" nodes (preserving ``kb_episodes``).
  4. Anchor disconnected ``goal:*`` islands to ``domain:academics`` or ``self:kirtan``.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_BACKEND_DIR = _REPO_ROOT / "backend"
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from sqlalchemy import create_engine, or_
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import begin_immediate_write
from app.mcp.bridges import ensure_self_anchor
from app.mcp.ingestion import (
    _expire_node_active_edges,
    supersede_node,
)
from app.mcp.invariants import assert_graph_invariants, capture_graph_stats
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer, _sync_node_fts
from app.models.knowledge_brain import KBEdge, KBNode
from app.services.db_backup import DEFAULT_DB_PATH, DatabaseBackupService
from app.utils.datetime import utcnow

_NOISE_SCRAPE_RE = re.compile(
    r"^\s*(?:you\s+said|gemini\s+said|chatgpt\s+said|claude\s+said)\b",
    re.I,
)
_EPHEMERAL_HANDSFREE_RE = re.compile(
    r"hands[\s-]*free\s+mode\s+is\s+activated",
    re.I,
)
_ACADEMIC_GOAL_RE = re.compile(
    r"\b(?:academic|academics|college|exam|exams|gpa|cgpa|semester|study|course|degree|university|thesis)\b",
    re.I,
)

# (pair_name, keyword_tokens, preferred_types_in_order, superseded_types)
_CROSS_TYPE_DUPLICATE_SPECS: tuple[tuple[str, tuple[str, ...], tuple[str, ...], tuple[str, ...]], ...] = (
    (
        "sleep_constraint",
        ("sleep",),
        ("priority", "preference", "decision"),
        ("fact", "knowledge"),
    ),
    (
        "minimize_window",
        ("minimize", "window"),
        ("preference", "decision"),
        ("fact", "knowledge"),
    ),
    (
        "user_name",
        ("kirtan", "name"),
        ("preference", "identity"),
        ("fact", "knowledge"),
    ),
    (
        "nexus_spec",
        ("nexus",),
        ("decision",),
        ("fact", "knowledge"),
    ),
)


def _node_matches_keywords(node: KBNode, keywords: tuple[str, ...]) -> bool:
    hay = f"{node.canonical_key} {node.title} {node.summary or ''}".lower()
    if len(keywords) == 1:
        return keywords[0] in hay
    return all(kw in hay for kw in keywords)


def run_hygiene_cleanup(db: Session, *, organizer: KnowledgeOrganizer | None = None) -> dict[str, Any]:
    """Execute all 4 Step 0 hygiene actions inside a single transactional invariant gate.

    Caller MUST wrap in ``begin_immediate_write(db)`` (or call ``apply_hygiene_to_db``).
    """
    org = organizer or KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    ts = utcnow()
    before_stats = capture_graph_stats(db)

    summary: dict[str, Any] = {
        "netra_superseded": False,
        "cross_type_pairs_deduped": [],
        "noise_nodes_archived": [],
        "goals_anchored": [],
        "before_unreachable": len(before_stats.unreachable_ids),
        "before_orphans": len(before_stats.degree_zero_ids),
    }

    # ------------------------------------------------------------------
    # Action 1: Supersede project:netra -> project:city-surveillance ("NETR")
    # ------------------------------------------------------------------
    netra = (
        db.query(KBNode)
        .filter(KBNode.canonical_key == "project:netra", KBNode.status.notin_(("archived", "superseded")))
        .first()
    )
    netr = (
        db.query(KBNode)
        .filter(
            KBNode.canonical_key == "project:city-surveillance",
            KBNode.status.notin_(("archived", "superseded")),
        )
        .first()
    )
    if netra is not None and netr is not None:
        # Allow L2 anchors previously on netra to legally move onto netr in our outer gate
        for _l2_id, hubs in before_stats.l2_project_hub_map.items():
            if netra.id in hubs:
                hubs.add(netr.id)
        res = supersede_node(
            db,
            netra.canonical_key,
            netr.canonical_key,
            reason="Rebranded NETRA to NETR",
            organizer=org,
            now=ts,
        )
        summary["netra_superseded"] = True
        summary["netra_detail"] = res

    # ------------------------------------------------------------------
    # Action 2: Deduplicate the 4 cross-type duplicate pairs
    # ------------------------------------------------------------------
    active_nodes = (
        db.query(KBNode)
        .filter(KBNode.status.notin_(("archived", "superseded")))
        .all()
    )
    for pair_name, keywords, preferred_types, superseded_types in _CROSS_TYPE_DUPLICATE_SPECS:
        matches = [n for n in active_nodes if _node_matches_keywords(n, keywords)]
        preferred = [n for n in matches if n.node_type in preferred_types]
        redundant = [n for n in matches if n.node_type in superseded_types]
        if not preferred or not redundant:
            continue
        # Pick highest-priority preferred type
        preferred.sort(key=lambda n: preferred_types.index(n.node_type))
        keeper = preferred[0]
        for dup in redundant:
            if dup.id == keeper.id or dup.status in ("archived", "superseded"):
                continue
            supersede_node(
                db,
                dup.canonical_key,
                keeper.canonical_key,
                reason=f"Pass B hygiene cross-type dedup ({pair_name})",
                organizer=org,
                now=ts,
            )
            summary["cross_type_pairs_deduped"].append(
                {
                    "pair": pair_name,
                    "superseded_key": dup.canonical_key,
                    "kept_key": keeper.canonical_key,
                }
            )

    # ------------------------------------------------------------------
    # Action 3: Archive raw browser-scrape & ephemeral hands-free nodes
    # (NEVER delete kb_episodes)
    # ------------------------------------------------------------------
    refreshed_active = (
        db.query(KBNode)
        .filter(
            KBNode.status.notin_(("archived", "superseded")),
            KBNode.node_type.in_(("fact", "decision", "preference", "knowledge")),
        )
        .all()
    )
    for node in refreshed_active:
        title_txt = node.title or ""
        sum_txt = node.summary or ""
        is_scrape = bool(_NOISE_SCRAPE_RE.search(title_txt) or _NOISE_SCRAPE_RE.search(sum_txt))
        is_handsfree = bool(_EPHEMERAL_HANDSFREE_RE.search(title_txt) or _EPHEMERAL_HANDSFREE_RE.search(sum_txt))
        if not (is_scrape or is_handsfree):
            continue

        try:
            attrs = json.loads(node.attributes_json or "{}")
        except Exception:
            attrs = {}
        attrs["archived_at"] = ts.isoformat()
        attrs["archived_reason"] = (
            "ephemeral_handsfree_noise" if is_handsfree else "raw_browser_scrape_noise"
        )
        node.attributes_json = json.dumps(attrs, default=str)
        node.status = "archived"
        node.updated_at = ts
        _expire_node_active_edges(db, node.id, now=ts)
        db.flush()
        _sync_node_fts(db, node)
        summary["noise_nodes_archived"].append(
            {
                "canonical_key": node.canonical_key,
                "node_type": node.node_type,
                "reason": attrs["archived_reason"],
            }
        )

    # ------------------------------------------------------------------
    # Action 4: Anchor disconnected goal:* islands to domain:academics / self:kirtan
    # ------------------------------------------------------------------
    self_node = ensure_self_anchor(db, org)
    academics_domain = (
        db.query(KBNode)
        .filter(
            KBNode.canonical_key == "domain:academics",
            KBNode.status.notin_(("archived", "superseded")),
        )
        .first()
    )
    mid_stats = capture_graph_stats(db)
    active_goals = (
        db.query(KBNode)
        .filter(
            KBNode.node_type == "goal",
            KBNode.status.notin_(("archived", "superseded")),
        )
        .all()
    )
    for goal in active_goals:
        # Check if unreachable OR has no active edge to a project/domain/self hub
        goal_edges = (
            db.query(KBEdge)
            .filter(
                KBEdge.valid_to.is_(None),
                KBEdge.relation_type != "SUPERSEDES",
                or_(KBEdge.source_node_id == goal.id, KBEdge.target_node_id == goal.id),
            )
            .all()
        )
        nbr_ids = {
            (e.target_node_id if e.source_node_id == goal.id else e.source_node_id)
            for e in goal_edges
        }
        has_hub = False
        if nbr_ids:
            has_hub = (
                db.query(KBNode.id)
                .filter(
                    KBNode.id.in_(nbr_ids),
                    KBNode.node_type.in_(("project", "domain", "self")),
                    KBNode.status.notin_(("archived", "superseded")),
                )
                .first()
                is not None
            )
        if has_hub and goal.id not in mid_stats.unreachable_ids:
            continue

        hay = f"{goal.title} {goal.summary or ''} {goal.attributes_json or ''}"
        target_hub = academics_domain if (academics_domain is not None and _ACADEMIC_GOAL_RE.search(hay)) else self_node
        org.link_nodes(db, goal.id, target_hub.id, "TARGETS", weight=0.9)
        summary["goals_anchored"].append(
            {
                "goal_key": goal.canonical_key,
                "anchored_to": target_hub.canonical_key,
            }
        )

    db.flush()
    assert_graph_invariants(db, before_stats)
    after_stats = capture_graph_stats(db)
    summary["after_unreachable"] = len(after_stats.unreachable_ids)
    summary["after_orphans"] = len(after_stats.degree_zero_ids)
    return summary


def _open_session(db_path: Path) -> tuple[Any, Session]:
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    return engine, SessionLocal()


def execute_cli(db_path: Path, *, apply: bool = False, backup_dir: Path | None = None) -> dict[str, Any]:
    """Run Pass B hygiene cleanup in ``--dry-run`` (default, read-only snapshot) or ``--apply`` mode."""
    resolved_db = Path(db_path).resolve()
    if not resolved_db.is_file():
        raise FileNotFoundError(f"Database file not found: {resolved_db}")

    if not apply:
        # 100% read-only dry-run via temporary online-backup snapshot
        with tempfile.TemporaryDirectory(prefix="iris_pass_b_dryrun_") as tmpdir:
            snap_path = Path(tmpdir) / "snapshot.db"
            src = sqlite3.connect(f"file:{resolved_db.as_posix()}?mode=ro", uri=True)
            dst = sqlite3.connect(str(snap_path))
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()

            engine, db = _open_session(snap_path)
            try:
                with begin_immediate_write(db):
                    report = run_hygiene_cleanup(db)
                report["mode"] = "dry_run"
                report["db_path"] = str(resolved_db)
                report["backup"] = None
                return report
            finally:
                db.close()
                engine.dispose()

    # --apply mode: create verified online backup first, then run inside transactional invariant gate
    backup_svc = DatabaseBackupService(db_path=resolved_db, backup_dir=backup_dir)
    backup_info = backup_svc.create_backup(tag="pre_pass_b_hygiene")

    engine, db = _open_session(resolved_db)
    try:
        with begin_immediate_write(db):
            report = run_hygiene_cleanup(db)
        report["mode"] = "apply"
        report["db_path"] = str(resolved_db)
        report["backup"] = backup_info
        return report
    finally:
        db.close()
        engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Pass B Step 0 live DB hygiene cleanup (defaults to read-only --dry-run)."
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help="Path to SQLite iris.db (default: backend/iris.db)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply changes to the target DB after creating a verified online backup.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Explicitly run in read-only dry-run mode (default when --apply is omitted).",
    )
    args = parser.parse_args(argv)

    do_apply = bool(args.apply) and not bool(args.dry_run)
    report = execute_cli(args.db, apply=do_apply)
    print(json.dumps(report, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
