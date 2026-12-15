"""Offline Test Suite for Pass B Memory Evolution (Blocks 1-5).

Covers:
  - Block 1: Cross-type bi-temporal superseding across 2-hop hub subtrees,
    higher-specificity type preservation on merge, explicit ``supersede_node``
    project rename with edge relinking & invariant gate, and Pass D subtree-wide
    cross-type duplicate/contradiction detection.
  - Block 2: Goal anchoring at ingest time (standalone goal -> self:kirtan / domain,
    task--ADVANCES-->goal chain reachable from self:kirtan, hooks sync).
  - Block 3: Usage-weighted salience companion table, bounded [0.85, 1.25] multiplier,
    read-only SQLite safety (zero crashes), and preservation of relevance floor (0 false
    positives on unrelated queries).
  - Block 4: Tiered sleep-time structured-JSON LLM distillation with strict Pydantic
    schema, deterministic verification gate (confidence >= 0.65, speaker-prefix strip,
    noise filter, no floating hubs), and graceful fallback when distiller errors.
  - Block 5: ``pass_b_hygiene_cleanup.py`` --dry-run (100% read-only) and --apply
    (verified backup + all 4 Step 0 actions + invariant gate) on an isolated temp DB.

Zero live LLM calls; zero mutations to live backend/iris.db.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.core.database import Base, begin_immediate_write
from app.mcp.bridges import ensure_self_anchor
from app.mcp.consolidator import (
    DistillationBatch,
    DistilledCandidate,
    SleepTimeConsolidator,
    verify_distilled_candidate,
)
from app.mcp.gateway import BrainGateway
from app.mcp.hooks import sync_goal_to_brain, sync_task_to_brain
from app.mcp.ingestion import (
    COMPATIBLE_L1_SUPERSEDE_TYPES,
    IngestEnvelope,
    supersede_node,
)
from app.mcp.invariants import capture_graph_stats
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer, ensure_kb_fts5
from app.models.knowledge_brain import KBEdge, KBEpisode, KBNode
from app.mcp.salience import compute_salience_boost, get_salience_map, record_recalls
from app.utils.datetime import utcnow


def _make_memory_db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    with engine.connect() as conn:
        ensure_kb_fts5(conn)
        conn.commit()
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    return engine, SessionLocal()


def _make_gateway() -> BrainGateway:
    return BrainGateway(
        organizer=KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    )


# ---------------------------------------------------------------------------
# Block 1: Cross-Type Bi-Temporal Superseding & Project Alias Merging
# ---------------------------------------------------------------------------


def test_cross_type_merge_preserves_higher_specificity_type():
    engine, db = _make_memory_db()
    try:
        gw = _make_gateway()
        with begin_immediate_write(db):
            gw.ingest(
                db,
                IngestEnvelope(
                    source_type="iris_chat",
                    source_client="iris_chat",
                    raw_content="Remember about IRIS: always minimize the window on startup",
                    project_hint="IRIS",
                    structured_nodes=[
                        {
                            "node_type": "fact",
                            "title": "Minimize window on startup",
                            "summary": "Always minimize the IRIS desktop window on startup.",
                        }
                    ],
                ),
            )
            gw.ingest(
                db,
                IngestEnvelope(
                    source_type="iris_chat",
                    source_client="iris_voice",
                    raw_content="Preference for IRIS: minimize window on startup",
                    project_hint="IRIS",
                    structured_nodes=[
                        {
                            "node_type": "preference",
                            "title": "Minimize window on startup",
                            "summary": "Always minimize the IRIS desktop window on startup.",
                        }
                    ],
                ),
            )

        active = (
            db.query(KBNode)
            .filter(
                KBNode.node_type.in_(COMPATIBLE_L1_SUPERSEDE_TYPES),
                KBNode.status == "active",
            )
            .all()
        )
        assert len(active) == 1
        assert active[0].node_type == "preference"
        attrs = json.loads(active[0].attributes_json or "{}")
        assert "iris_voice" in (attrs.get("sources") or [])
    finally:
        db.close()
        engine.dispose()


def test_cross_type_update_supersedes_across_depth2_shelf():
    engine, db = _make_memory_db()
    try:
        gw = _make_gateway()
        org = gw.organizer
        with begin_immediate_write(db):
            self_node = ensure_self_anchor(db, org)
            proj = org.resolve_or_create_node(db, "project", "IRIS", canonical_key="project:iris")
            org.link_nodes(db, self_node.id, proj.id, "WORKS_ON")
            shelf = org.resolve_or_create_node(db, "feature", "Storage Engine", canonical_key="feature:iris-storage")
            org.link_nodes(db, proj.id, shelf.id, "HAS_FEATURE")
            old_fact = org.resolve_or_create_node(
                db,
                "fact",
                "IRIS primary database engine",
                canonical_key="fact:iris-db-engine",
                summary="IRIS backend uses PostgreSQL as its primary database engine.",
            )
            org.link_nodes(db, old_fact.id, shelf.id, "BELONGS_TO")

        with begin_immediate_write(db):
            res = gw.ingest(
                db,
                IngestEnvelope(
                    source_type="iris_chat",
                    source_client="iris_chat",
                    raw_content="Switched from PostgreSQL to SQLite for IRIS primary database engine.",
                    project_hint="IRIS",
                    structured_nodes=[
                        {
                            "node_type": "decision",
                            "title": "IRIS primary database engine",
                            "summary": "Switched from PostgreSQL to SQLite for IRIS primary database engine.",
                        }
                    ],
                ),
            )

        db.refresh(old_fact)
        assert old_fact.status == "superseded"
        old_attrs = json.loads(old_fact.attributes_json or "{}")
        assert "superseded_at" in old_attrs
        assert old_fact.id in res.superseded_node_ids

        # Containment edge expired via valid_to (NEVER deleted)
        old_edges = (
            db.query(KBEdge)
            .filter(
                KBEdge.source_node_id == old_fact.id,
                KBEdge.target_node_id == shelf.id,
            )
            .all()
        )
        assert len(old_edges) == 1
        assert old_edges[0].valid_to is not None

        # Active SUPERSEDES edge exists
        sup_edge = (
            db.query(KBEdge)
            .filter(
                KBEdge.target_node_id == old_fact.id,
                KBEdge.relation_type == "SUPERSEDES",
                KBEdge.valid_to.is_(None),
            )
            .first()
        )
        assert sup_edge is not None
    finally:
        db.close()
        engine.dispose()


def test_supersede_node_project_rename_relinks_and_preserves_invariants():
    engine, db = _make_memory_db()
    try:
        org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
        with begin_immediate_write(db):
            self_n = ensure_self_anchor(db, org)
            netra = org.resolve_or_create_node(db, "project", "NETRA", canonical_key="project:netra")
            netr = org.resolve_or_create_node(db, "project", "NETR", canonical_key="project:city-surveillance")
            org.link_nodes(db, self_n.id, netra.id, "WORKS_ON")
            org.link_nodes(db, self_n.id, netr.id, "WORKS_ON")

            fact = org.resolve_or_create_node(db, "fact", "NETRA YOLO detector", canonical_key="fact:netra-yolo", summary="Uses YOLOv8")
            ckpt = org.resolve_or_create_node(db, "checkpoint", "NETRA v1 milestone", canonical_key="checkpoint:netra-v1", summary="Done")
            org.link_nodes(db, fact.id, netra.id, "BELONGS_TO")
            org.link_nodes(db, ckpt.id, netra.id, "HAS_CHECKPOINT")

        with begin_immediate_write(db):
            report = supersede_node(
                db,
                "project:netra",
                "project:city-surveillance",
                reason="Rebranded NETRA to NETR",
                organizer=org,
            )

        assert report["ok"] is True
        assert report["edges_relinked"] >= 2
        db.refresh(netra)
        db.refresh(netr)
        assert netra.status == "superseded"
        assert "NETRA" in json.loads(netr.aliases_json or "[]")

        # Fact and checkpoint are now actively linked to project:city-surveillance
        fact_edge = (
            db.query(KBEdge)
            .filter(
                KBEdge.source_node_id == fact.id,
                KBEdge.target_node_id == netr.id,
                KBEdge.valid_to.is_(None),
            )
            .first()
        )
        assert fact_edge is not None

        sup_edge = (
            db.query(KBEdge)
            .filter(
                KBEdge.source_node_id == netr.id,
                KBEdge.target_node_id == netra.id,
                KBEdge.relation_type == "SUPERSEDES",
                KBEdge.valid_to.is_(None),
            )
            .first()
        )
        assert sup_edge is not None

        stats = capture_graph_stats(db)
        assert len(stats.unreachable_ids) == 0
        assert len(stats.degree_zero_ids) == 0
        assert stats.has_containment_cycle is False
    finally:
        db.close()
        engine.dispose()


def test_consolidator_pass_d_detects_cross_type_subtree_duplicates():
    engine, db = _make_memory_db()
    try:
        org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
        with begin_immediate_write(db):
            self_n = ensure_self_anchor(db, org)
            proj = org.resolve_or_create_node(db, "project", "NEXUS", canonical_key="project:nexus")
            org.link_nodes(db, self_n.id, proj.id, "WORKS_ON")
            shelf = org.resolve_or_create_node(db, "feature", "Specs", canonical_key="feature:nexus-specs")
            org.link_nodes(db, proj.id, shelf.id, "HAS_FEATURE")

            n1 = org.resolve_or_create_node(
                db,
                "fact",
                "NEXUS offline architecture specification",
                canonical_key="fact:nexus-spec",
                summary="NEXUS uses local SQLite storage with zero external cloud dependencies.",
            )
            n2 = org.resolve_or_create_node(
                db,
                "decision",
                "NEXUS offline architecture specification",
                canonical_key="decision:nexus-spec",
                summary="NEXUS uses local SQLite storage with zero external cloud dependencies.",
            )
            org.link_nodes(db, n1.id, proj.id, "BELONGS_TO")
            org.link_nodes(db, n2.id, shelf.id, "DECIDED_FOR")

        consolidator = SleepTimeConsolidator(organizer=org)
        out = consolidator.run(db, dry_run=True, duplicate_cosine_threshold=0.80)
        assert out["stats"]["pass_d_duplicates"]["duplicate_alerts_created"] >= 1
    finally:
        db.close()
        engine.dispose()


# ---------------------------------------------------------------------------
# Block 2: Goal Anchoring at Ingest Time
# ---------------------------------------------------------------------------


def test_goal_and_task_goal_chain_anchored_to_self_or_domain():
    engine, db = _make_memory_db()
    try:
        gw = _make_gateway()
        org = gw.organizer
        with begin_immediate_write(db):
            self_n = ensure_self_anchor(db, org)
            acad = org.resolve_or_create_node(db, "domain", "Academics", canonical_key="domain:academics")
            org.link_nodes(db, self_n.id, acad.id, "HAS_DOMAIN")

        # 1. Standalone goal with area="academics" via sync_goal_to_brain
        g_acad = SimpleNamespace(
            id=101,
            name="Score 9.5 CGPA in Semester 6",
            description="Complete semester exams with top grades",
            status="active",
            area="academics",
            target_value=9.5,
            current_value=8.9,
            unit="CGPA",
            deadline=None,
        )
        sync_goal_to_brain(db, g_acad)

        # 2. Standalone personal goal with no matching domain -> self:kirtan
        with begin_immediate_write(db):
            gw.ingest(
                db,
                IngestEnvelope(
                    source_type="goal_event",
                    source_client="iris",
                    raw_content="[goal_created] Run a 10K marathon",
                    structured_nodes=[
                        {
                            "temp_id": "g1",
                            "node_type": "goal",
                            "title": "Run a 10K marathon",
                            "summary": "Build stamina to run 10K under 50 minutes",
                        },
                        {
                            "temp_id": "t1",
                            "node_type": "task",
                            "title": "Run 5K morning jog",
                            "summary": "Morning jog training",
                        },
                    ],
                    structured_edges=[
                        {"source_key": "t1", "target_key": "g1", "relation_type": "ADVANCES"}
                    ],
                ),
            )

        stats = capture_graph_stats(db)
        assert len(stats.unreachable_ids) == 0, f"Unreachable nodes found: {stats.unreachable_ids}"

        # Confirm academics goal anchored to domain:academics
        acad_goal = db.query(KBNode).filter(KBNode.title == "Score 9.5 CGPA in Semester 6").first()
        assert acad_goal is not None
        acad_edge = (
            db.query(KBEdge)
            .filter(
                KBEdge.source_node_id == acad_goal.id,
                KBEdge.target_node_id == acad.id,
                KBEdge.relation_type == "TARGETS",
                KBEdge.valid_to.is_(None),
            )
            .first()
        )
        assert acad_edge is not None
    finally:
        db.close()
        engine.dispose()


# ---------------------------------------------------------------------------
# Block 3: Usage-Weighted Salience & Read-Only Safety
# ---------------------------------------------------------------------------


def test_salience_boost_bounds_and_ranking_without_false_positives(tmp_path: Path):
    # 1. Pure math bounds check [0.85, 1.25]
    now = utcnow()
    assert 0.85 <= compute_salience_boost(0, None, 0.0, updated_at=now - timedelta(days=500), now=now) <= 1.25
    assert 0.85 <= compute_salience_boost(10000, now, 1.0, updated_at=now, now=now) <= 1.25
    hot = compute_salience_boost(25, now, 1.0, updated_at=now, now=now)
    stale = compute_salience_boost(0, None, 0.8, updated_at=now - timedelta(days=240), now=now)
    assert hot > stale
    assert hot <= 1.25
    assert stale >= 0.85

    # 2. Writable DB: recall count increments & relevance floor preserves 0 false positives
    db_file = tmp_path / "salience_test.db"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    with engine.connect() as conn:
        ensure_kb_fts5(conn)
        conn.commit()
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = SessionLocal()
    try:
        gw = _make_gateway()
        org = gw.organizer
        with begin_immediate_write(db):
            self_n = ensure_self_anchor(db, org)
            proj = org.resolve_or_create_node(db, "project", "IRIS", canonical_key="project:iris")
            org.link_nodes(db, self_n.id, proj.id, "WORKS_ON")
            n1 = org.resolve_or_create_node(
                db,
                "fact",
                "IRIS uses FastAPI backend",
                canonical_key="fact:iris-fastapi",
                summary="IRIS backend runs on FastAPI with SQLite WAL mode.",
            )
            org.link_nodes(db, n1.id, proj.id, "BELONGS_TO")

        res = gw.query(db, "FastAPI SQLite WAL backend", limit=5)
        assert len(res.nodes) >= 1
        smap = get_salience_map(db, [n1.id])
        assert smap.get(n1.id, {}).get("recall_count", 0) >= 1

        # Negative / absent query must still return [] even after recall boost
        neg = gw.query(db, "quantum banana telescope xylophone", limit=5)
        assert neg.nodes == []
    finally:
        db.close()
        engine.dispose()

    # 3. Read-only SQLite connection must NEVER crash on query or record_recalls
    ro_engine = create_engine(
        f"sqlite:///file:{db_file.as_posix()}?mode=ro&uri=true",
        connect_args={"check_same_thread": False, "uri": True},
    )
    ROSession = sessionmaker(bind=ro_engine, autoflush=False, autocommit=False)
    ro_db = ROSession()
    try:
        gw = _make_gateway()
        assert record_recalls(ro_db, ["nonexistent-id"]) == 0
        ro_res = gw.query(ro_db, "FastAPI SQLite WAL backend", limit=5)
        assert len(ro_res.nodes) >= 1
    finally:
        ro_db.close()
        ro_engine.dispose()


# ---------------------------------------------------------------------------
# Block 4: Tiered Sleep-Time Structured-JSON LLM Distillation
# ---------------------------------------------------------------------------


def test_sleep_llm_distillation_gate_and_fallback():
    engine, db = _make_memory_db()
    try:
        org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
        with begin_immediate_write(db):
            self_n = ensure_self_anchor(db, org)
            proj = org.resolve_or_create_node(db, "project", "IRIS", canonical_key="project:iris")
            org.link_nodes(db, self_n.id, proj.id, "WORKS_ON")

            ep = KBEpisode(
                source_type="iris_chat",
                source_client="iris_chat",
                project_key="project:iris",
                raw_content="You said: For IRIS we decided to use SQLite FTS5 for hybrid search.",
            )
            db.add(ep)
            db.flush()

        # Verify deterministic gate directly
        low_conf = DistilledCandidate(
            title="Uncertain guess",
            summary="Maybe use Redis someday.",
            node_type="fact",
            project_or_domain="project:iris",
            confidence=0.40,
        )
        ok_low, reason_low, _ = verify_distilled_candidate(db, low_conf, organizer=org)
        assert ok_low is False
        assert reason_low == "low_confidence"

        # Injectable mock JSON-mode distiller returning 1 valid, 1 low-conf, 1 noisy, 1 unknown hub
        def fake_distiller(_scrubbed: str) -> str:
            payload = DistillationBatch(
                items=[
                    DistilledCandidate(
                        title="You said: IRIS uses SQLite FTS5 hybrid search",
                        summary="Gemini said: IRIS uses SQLite FTS5 combined with cosine RRF for hybrid search.",
                        node_type="decision",
                        project_or_domain="IRIS",
                        confidence=0.92,
                    ),
                    DistilledCandidate(
                        title="Low confidence rumor",
                        summary="Might switch to something else.",
                        node_type="fact",
                        project_or_domain="IRIS",
                        confidence=0.50,
                    ),
                    DistilledCandidate(
                        title="Hands-free mode is activated",
                        summary="Hands-free mode is activated right now.",
                        node_type="fact",
                        project_or_domain="IRIS",
                        confidence=0.95,
                    ),
                    DistilledCandidate(
                        title="Prefers dark mode in all editors",
                        summary="Kirtan always prefers dark mode across coding editors.",
                        node_type="preference",
                        project_or_domain="NonExistentFloatingProject999",
                        confidence=0.88,
                    ),
                ]
            )
            return payload.model_dump_json()

        consolidator = SleepTimeConsolidator(organizer=org)
        res = consolidator.run(db, dry_run=False, llm_distiller=fake_distiller)
        assert res["ok"] is True
        assert res["stats"]["pass_a_distillation"]["nodes_added"] >= 2
        assert res["stats"]["pass_a_distillation"]["noise_filtered"] >= 1

        # Verify speaker prefixes stripped & no floating NonExistentFloatingProject999 hub minted
        minted = db.query(KBNode).filter(KBNode.title.ilike("%NonExistentFloatingProject999%")).first()
        assert minted is None

        fts_node = db.query(KBNode).filter(KBNode.title == "IRIS uses SQLite FTS5 hybrid search").first()
        assert fts_node is not None
        assert not fts_node.summary.lower().startswith("gemini said")

        # Verify graceful fallback when distiller raises an error
        with begin_immediate_write(db):
            db.add(
                KBEpisode(
                    source_type="iris_chat",
                    source_client="iris_chat",
                    project_key="project:iris",
                    raw_content="We decided to keep offline embeddings deterministic.",
                )
            )
            db.flush()

        def failing_distiller(_scrubbed: str) -> str:
            raise RuntimeError("simulated quota exceeded")

        res2 = consolidator.run(db, dry_run=False, llm_distiller=failing_distiller)
        assert res2["ok"] is True
    finally:
        db.close()
        engine.dispose()


# ---------------------------------------------------------------------------
# Block 5: pass_b_hygiene_cleanup.py (--dry-run & --apply on isolated DB)
# ---------------------------------------------------------------------------


def test_pass_b_hygiene_cleanup_dry_run_and_apply(tmp_path: Path):
    repo_root = Path(__file__).resolve().parents[3]
    scripts_dir = repo_root / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import pass_b_hygiene_cleanup as hygiene

    db_path = tmp_path / "iris_hygiene_fixture.db"
    backup_dir = tmp_path / "backups"
    engine = create_engine(f"sqlite:///{db_path.as_posix()}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    with engine.connect() as conn:
        ensure_kb_fts5(conn)
        conn.commit()
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = SessionLocal()
    try:
        org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
        with begin_immediate_write(db):
            self_n = ensure_self_anchor(db, org)
            netra = org.resolve_or_create_node(db, "project", "NETRA", canonical_key="project:netra")
            netr = org.resolve_or_create_node(db, "project", "NETR", canonical_key="project:city-surveillance")
            nexus = org.resolve_or_create_node(db, "project", "NEXUS", canonical_key="project:nexus")
            acad = org.resolve_or_create_node(db, "domain", "Academics", canonical_key="domain:academics")
            for hub in (netra, netr, nexus):
                org.link_nodes(db, self_n.id, hub.id, "WORKS_ON")
            org.link_nodes(db, self_n.id, acad.id, "HAS_DOMAIN")

            # NETRA child fact
            nf = org.resolve_or_create_node(db, "fact", "NETRA camera pipeline", canonical_key="fact:netra-cam", summary="Processes CCTV feeds")
            org.link_nodes(db, nf.id, netra.id, "BELONGS_TO")

            # 4 cross-type duplicate pairs
            p1_a = org.resolve_or_create_node(db, "priority", "Sleep by 11 PM", canonical_key="priority:sleep", summary="Sleep constraint 11 PM")
            p1_b = org.resolve_or_create_node(db, "fact", "Sleep by 11 PM", canonical_key="fact:sleep", summary="Sleep constraint 11 PM")
            p2_a = org.resolve_or_create_node(db, "preference", "Minimize window on start", canonical_key="preference:min-win", summary="Minimize window")
            p2_b = org.resolve_or_create_node(db, "fact", "Minimize window on start", canonical_key="fact:min-win", summary="Minimize window")
            p3_a = org.resolve_or_create_node(db, "preference", "User name is Kirtan", canonical_key="preference:name-kirtan", summary="Name is Kirtan")
            p3_b = org.resolve_or_create_node(db, "fact", "User name is Kirtan", canonical_key="fact:name-kirtan", summary="Name is Kirtan")
            p4_a = org.resolve_or_create_node(db, "decision", "NEXUS architecture spec", canonical_key="decision:nexus-spec", summary="NEXUS spec")
            p4_b = org.resolve_or_create_node(db, "fact", "NEXUS architecture spec", canonical_key="fact:nexus-spec", summary="NEXUS spec")
            for n in (p1_a, p1_b, p2_a, p2_b, p3_a, p3_b):
                org.link_nodes(db, n.id, self_n.id, "BELONGS_TO")
            for n in (p4_a, p4_b):
                org.link_nodes(db, n.id, nexus.id, "BELONGS_TO")

            # Browser scrape & ephemeral hands-free noise
            scrape = org.resolve_or_create_node(db, "decision", "You said: test prompt", canonical_key="decision:scrape-1", summary="Gemini said: response")
            hf = org.resolve_or_create_node(db, "fact", "Hands-free mode is activated", canonical_key="fact:hf-1", summary="Hands-free mode is activated")
            org.link_nodes(db, scrape.id, self_n.id, "BELONGS_TO")
            org.link_nodes(db, hf.id, self_n.id, "BELONGS_TO")

            # 2 disconnected goal islands
            org.resolve_or_create_node(db, "goal", "Graduate with 9.2 CGPA", canonical_key="goal:cgpa", summary="Academic semester goal")
            org.resolve_or_create_node(db, "goal", "Ship IRIS v3", canonical_key="goal:ship-v3", summary="Personal milestone")

            # Immutable episode
            db.add(KBEpisode(source_type="iris_chat", source_client="iris_chat", raw_content="immutable log"))
            db.flush()
    finally:
        db.close()
        engine.dispose()

    # 1. --dry-run MUST NOT mutate fixture DB
    dry_report = hygiene.execute_cli(db_path, apply=False)
    assert dry_report["mode"] == "dry_run"
    assert dry_report["netra_superseded"] is True
    assert len(dry_report["cross_type_pairs_deduped"]) == 4
    assert len(dry_report["noise_nodes_archived"]) == 2
    assert len(dry_report["goals_anchored"]) == 2
    assert dry_report["after_unreachable"] == 0

    conn = sqlite3.connect(str(db_path))
    try:
        status_after_dry = conn.execute(
            "SELECT status FROM kb_nodes WHERE canonical_key = 'project:netra'"
        ).fetchone()[0]
        assert status_after_dry == "active"
    finally:
        conn.close()

    # 2. --apply creates verified backup and commits all 4 actions cleanly
    apply_report = hygiene.execute_cli(db_path, apply=True, backup_dir=backup_dir)
    assert apply_report["mode"] == "apply"
    assert apply_report["backup"]["verified"] is True
    assert Path(apply_report["backup"]["path"]).is_file()
    assert apply_report["after_unreachable"] == 0

    conn = sqlite3.connect(str(db_path))
    try:
        assert conn.execute("SELECT status FROM kb_nodes WHERE canonical_key = 'project:netra'").fetchone()[0] == "superseded"
        assert conn.execute("SELECT status FROM kb_nodes WHERE canonical_key = 'decision:scrape-1'").fetchone()[0] == "archived"
        assert conn.execute("SELECT status FROM kb_nodes WHERE canonical_key = 'fact:hf-1'").fetchone()[0] == "archived"
        # Immutable kb_episodes untouched
        assert conn.execute("SELECT COUNT(*) FROM kb_episodes").fetchone()[0] == 1
    finally:
        conn.close()
