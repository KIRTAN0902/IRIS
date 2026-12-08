"""Pass A Memory Hardening & Graph Invariant Gate tests (100% isolated tmp_path SQLite)."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.routes.brain import router as brain_router
from app.core.database import Base, begin_immediate_write, get_db
from app.mcp.bridges import ensure_self_anchor
from app.mcp.consolidator import SleepTimeConsolidator
from app.mcp.gateway import BrainGateway
from app.mcp.invariants import GraphInvariantViolation, assert_graph_invariants, capture_graph_stats
from app.mcp.librarian import LibrarianOrchestrator
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
from app.mcp.policy import ContextPolicyEngine
from app.models.knowledge_brain import KBEdge, KBEpisode, KBNode, ensure_kb_fts5
from app.utils.datetime import utcnow


@pytest.fixture()
def isolated_db(tmp_path: Path):
    db_file = tmp_path / "hardening_test.db"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
        future=True,
    )
    Base.metadata.create_all(bind=engine)
    with engine.begin() as conn:
        ensure_kb_fts5(conn)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = SessionLocal()
    try:
        yield db, SessionLocal
    finally:
        db.close()
        engine.dispose()


def _make_stack():
    organizer = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    policy = ContextPolicyEngine()
    gateway = BrainGateway(organizer=organizer, policy=policy)
    librarian = LibrarianOrchestrator(organizer=organizer)
    return organizer, policy, gateway, librarian


def test_invariants_block_and_rollback_regressions(isolated_db):
    db, _ = isolated_db
    organizer, _policy, _gateway, librarian = _make_stack()
    kirtan = ensure_self_anchor(db, organizer)
    iris = librarian.create_shelf(db, kirtan, "IRIS", shelf_type="project")
    fact = organizer.resolve_or_create_node(db, "fact", "WAL mode", canonical_key="fact:wal-mode")
    organizer.link_nodes(db, iris.id, fact.id, "HAS_FACT")
    cp = organizer.resolve_or_create_node(db, "checkpoint", "CP1", canonical_key="checkpoint:cp-1")
    organizer.link_nodes(db, iris.id, cp.id, "HAS_CHECKPOINT")
    db.commit()

    # 1. New Layer-1 degree-0 orphan must raise & roll back
    with pytest.raises(GraphInvariantViolation):
        with begin_immediate_write(db):
            before = capture_graph_stats(db)
            organizer.resolve_or_create_node(db, "fact", "Orphan fact", canonical_key="fact:orphan-1")
            assert_graph_invariants(db, before)
    assert db.query(KBNode).filter(KBNode.canonical_key == "fact:orphan-1").first() is None

    # 2. New unreachable island must raise & roll back
    with pytest.raises(GraphInvariantViolation):
        with begin_immediate_write(db):
            before = capture_graph_stats(db)
            a = organizer.resolve_or_create_node(db, "fact", "Island A", canonical_key="fact:island-a")
            b = organizer.resolve_or_create_node(db, "fact", "Island B", canonical_key="fact:island-b")
            organizer.link_nodes(db, a.id, b.id, "RELATES_TO")
            assert_graph_invariants(db, before)
    assert db.query(KBNode).filter(KBNode.canonical_key == "fact:island-a").first() is None

    # 3. Containment cycle must raise & roll back
    with pytest.raises(GraphInvariantViolation):
        with begin_immediate_write(db):
            before = capture_graph_stats(db)
            feat = librarian.create_shelf(db, iris, "Brain", shelf_type="feature")
            organizer.link_nodes(db, feat.id, iris.id, "CONTAINS")
            assert_graph_invariants(db, before)
    assert db.query(KBNode).filter(KBNode.canonical_key == "feature:iris-brain").first() is None

    # 4. Detached Layer-2 checkpoint must raise & roll back
    with pytest.raises(GraphInvariantViolation):
        with begin_immediate_write(db):
            before = capture_graph_stats(db)
            cp_edge = (
                db.query(KBEdge)
                .filter(KBEdge.source_node_id == iris.id, KBEdge.target_node_id == cp.id)
                .first()
            )
            cp_edge.valid_to = utcnow()
            assert_graph_invariants(db, before)
    still_active = (
        db.query(KBEdge)
        .filter(KBEdge.source_node_id == iris.id, KBEdge.target_node_id == cp.id, KBEdge.valid_to.is_(None))
        .first()
    )
    assert still_active is not None


def test_split_shelf_curated_only_preserves_l2_and_bitemporal_edges(isolated_db):
    db, _ = isolated_db
    organizer, _policy, _gateway, librarian = _make_stack()
    kirtan = ensure_self_anchor(db, organizer)
    iris = librarian.create_shelf(db, kirtan, "IRIS", shelf_type="project")

    for i in range(6):
        n = organizer.resolve_or_create_node(db, "fact", f"Voice {i}", canonical_key=f"fact:v-{i}")
        organizer.link_nodes(db, iris.id, n.id, "HAS_FACT")
    cp = organizer.resolve_or_create_node(db, "checkpoint", "CP Main", canonical_key="checkpoint:cp-main")
    organizer.link_nodes(db, iris.id, cp.id, "HAS_CHECKPOINT")
    ho = organizer.resolve_or_create_node(db, "handoff", "HO Main", canonical_key="handoff:ho-main")
    organizer.link_nodes(db, iris.id, ho.id, "HAS_HANDOFF")
    db.commit()

    # Blind call (shelf_groups=None) -> 0 mutations
    node_count_before = db.query(KBNode).count()
    blind = librarian.split_shelf(db, iris, max_direct_leaves=4, dry_run=False)
    assert blind["applied"] is False
    assert blind["status"] == "manual_curation_required"
    assert db.query(KBNode).count() == node_count_before

    # Curated call -> moves L1 leaves only, keeps L2 checkpoint/handoff on iris, expires old edges
    curated = {
        "Voice Core": ["fact:v-0", "fact:v-1", "fact:v-2", "checkpoint:cp-main"],
        "Voice UI": ["fact:v-3", "fact:v-4", "fact:v-5", "handoff:ho-main"],
    }
    res = librarian.split_shelf(db, iris, max_direct_leaves=4, shelf_groups=curated, dry_run=False)
    db.commit()
    assert res["applied"] is True
    assert res["leaves_moved"] == 6

    # L2 nodes remain directly anchored to iris
    cp_edge = db.query(KBEdge).filter(
        KBEdge.source_node_id == iris.id, KBEdge.target_node_id == cp.id, KBEdge.valid_to.is_(None)
    ).first()
    ho_edge = db.query(KBEdge).filter(
        KBEdge.source_node_id == iris.id, KBEdge.target_node_id == ho.id, KBEdge.valid_to.is_(None)
    ).first()
    assert cp_edge is not None and ho_edge is not None

    # Replaced edges were expired (valid_to IS NOT NULL), not hard-deleted
    expired_count = db.query(KBEdge).filter(KBEdge.valid_to.is_not(None)).count()
    assert expired_count == 6

    # Clean undo
    rev = librarian.revert_reorganization(db, res["undo_token"])
    db.commit()
    assert rev["reverted"] is True
    assert db.query(KBEdge).filter(KBEdge.valid_to.is_(None), KBEdge.source_node_id == iris.id).count() >= 8


def test_consolidator_pass_e_advisory_only(isolated_db):
    db, _ = isolated_db
    organizer, policy, gateway, librarian = _make_stack()
    kirtan = ensure_self_anchor(db, organizer)
    iris = librarian.create_shelf(db, kirtan, "IRIS", shelf_type="project")
    for i in range(18):
        n = organizer.resolve_or_create_node(db, "fact", f"Item {i}", canonical_key=f"fact:c-{i}")
        organizer.link_nodes(db, iris.id, n.id, "HAS_FACT")
    db.commit()

    consolidator = SleepTimeConsolidator(organizer=organizer, policy=policy, gateway=gateway)
    nodes_before = db.query(KBNode).count()
    out = consolidator.run(db, dry_run=False, max_direct_leaves=15)
    assert out["stats"]["pass_e_librarian"]["crowded_hubs_found"] == 1
    assert out["stats"]["pass_e_librarian"]["hubs_split"] == 0
    assert db.query(KBNode).count() == nodes_before
    assert any(a["kind"] == "crowded_hub" for a in consolidator.list_alerts(db, status="open"))


def test_brain_api_graph_excludes_expired_and_capture_chat_strips_chrome(isolated_db):
    db, SessionLocal = isolated_db
    organizer, _policy, _gateway, librarian = _make_stack()
    kirtan = ensure_self_anchor(db, organizer)
    iris = librarian.create_shelf(db, kirtan, "IRIS", shelf_type="project")
    f1 = organizer.resolve_or_create_node(db, "fact", "Active fact", canonical_key="fact:active-1")
    e_active = organizer.link_nodes(db, iris.id, f1.id, "HAS_FACT")
    f2 = organizer.resolve_or_create_node(db, "fact", "Old fact", canonical_key="fact:old-1")
    e_expired = organizer.link_nodes(db, iris.id, f2.id, "HAS_FACT")
    e_expired.valid_to = utcnow()
    db.commit()

    app = FastAPI()
    app.include_router(brain_router, prefix="/api")

    def _override_db():
        s = SessionLocal()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _override_db
    client = TestClient(app, client=("127.0.0.1", 50000))

    graph_resp = client.get("/api/brain/graph")
    assert graph_resp.status_code == 200
    edge_ids = {e["id"] for e in graph_resp.json()["edges"]}
    assert e_active.id in edge_ids
    assert e_expired.id not in edge_ids

    cap_resp = client.post(
        "/api/brain/capture-chat",
        json={
            "project": "IRIS",
            "source_site": "gemini",
            "page_title": "Voice Chat",
            "save_as_handoff": True,
            "messages": [
                {"role": "user", "content": "You said:\nWe decided to use SQLite WAL for IRIS."},
                {"role": "assistant", "content": "Gemini said:\nHands-free mode is activated."},
            ],
        },
    )
    assert cap_resp.status_code == 200
    assert db.query(KBEpisode).count() >= 1

    # No Layer-1 node should contain "hands-free mode is activated" or "You said:"
    all_titles = [n.title.lower() for n in db.query(KBNode).all()]
    assert not any("hands-free mode is activated" in t for t in all_titles)
    assert not any(t.startswith("you said") for t in all_titles)
