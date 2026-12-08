"""Offline tests for the Emergent-Depth Knowledge Graph & Librarian Orchestrator."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.api.routes.brain import router as brain_router
from app.core.database import Base, get_db
from app.mcp.bridges import ensure_self_anchor
from app.mcp.codebase_scanner import CodebaseScanner
from app.mcp.consolidator import SleepTimeConsolidator
from app.mcp.gateway import BrainGateway
from app.mcp.ingestion import IngestEnvelope
from app.mcp.librarian import (
    LibrarianOrchestrator,
    build_library_catalog,
    classify_edge_role,
    compute_graph_depths,
    would_create_cycle,
)
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
from app.mcp.policy import ContextPolicyEngine
from app.models.knowledge_brain import KBEdge, KBNode, ensure_kb_fts5


@pytest.fixture()
def isolated_db(tmp_path: Path):
    db_file = tmp_path / "librarian_test.db"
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


def test_dynamic_depth_zero_tier_cap(isolated_db):
    db, _ = isolated_db
    organizer, _policy, _gateway, librarian = _make_stack()

    kirtan = ensure_self_anchor(db, organizer)

    # Depth 1 simple preference
    pref = organizer.resolve_or_create_node(
        db,
        "preference",
        "Dark matte UI",
        canonical_key="preference:dark-matte-ui",
        summary="Prefer dark matte minimalist UI without neon gradients.",
    )
    organizer.link_nodes(db, kirtan.id, pref.id, "HAS_PREFERENCE")

    # 4-hop software branch: kirtan -> IRIS -> Voice Pipeline -> AudioWorklet -> ring-buffer flush
    iris = librarian.create_shelf(db, kirtan, "IRIS", shelf_type="project")
    voice = librarian.create_shelf(db, iris, "Voice Pipeline", shelf_type="feature")
    worklet = librarian.create_shelf(db, voice, "AudioWorklet", shelf_type="topic")
    ring_fact = organizer.resolve_or_create_node(
        db,
        "fact",
        "Ring-buffer flush on barge-in",
        canonical_key="fact:ring-buffer-flush",
        summary="AudioWorklet flushes the ring buffer immediately on user barge-in.",
    )
    organizer.link_nodes(db, worklet.id, ring_fact.id, "HAS_FACT")

    # 5-hop life domain branch: kirtan -> Health & Fitness -> Gym Workouts -> Forearms -> Wrist Roller -> Grip Cue
    health = librarian.create_shelf(db, kirtan, "Health & Fitness", shelf_type="domain")
    gym = librarian.create_shelf(db, health, "Gym Workouts", shelf_type="pillar")
    forearms = librarian.create_shelf(db, gym, "Forearms", shelf_type="topic")
    wrist = librarian.create_shelf(db, forearms, "Wrist Roller", shelf_type="topic")
    grip_tip = organizer.resolve_or_create_node(
        db,
        "fact",
        "Slow eccentric wrist roller",
        canonical_key="fact:slow-eccentric-wrist-roller",
        summary="Control the lowering phase for 3 seconds on every wrist roller rep.",
    )
    organizer.link_nodes(db, wrist.id, grip_tip.id, "HAS_FACT")
    db.commit()

    depths = compute_graph_depths(db)
    assert depths[kirtan.id]["depth"] == 0
    assert depths[pref.id]["depth"] == 1
    assert depths[iris.id]["depth"] == 1
    assert depths[voice.id]["depth"] == 2
    assert depths[worklet.id]["depth"] == 3
    assert depths[ring_fact.id]["depth"] == 4
    assert depths[ring_fact.id]["shelf_path"] == [
        kirtan.title,
        "IRIS",
        "Voice Pipeline",
        "AudioWorklet",
        "Ring-buffer flush on barge-in",
    ]
    # Prove zero hardcoded tier cap (depth 5+)
    assert depths[health.id]["depth"] == 1
    assert depths[gym.id]["depth"] == 2
    assert depths[forearms.id]["depth"] == 3
    assert depths[wrist.id]["depth"] == 4
    assert depths[grip_tip.id]["depth"] == 5

    catalog = build_library_catalog(db, max_chars=3200)
    assert len(catalog) <= 3200
    assert "project:iris" in catalog
    assert "domain:health-fitness" in catalog
    assert "Ring-buffer flush" not in catalog  # Leaf clutter omitted


def test_create_shelf_dedup_and_cycle_guard(isolated_db):
    db, _ = isolated_db
    organizer, _policy, _gateway, librarian = _make_stack()

    kirtan = ensure_self_anchor(db, organizer)
    iris = librarian.create_shelf(db, kirtan, "IRIS", shelf_type="project")
    s1 = librarian.create_shelf(db, iris, "Voice Pipeline", shelf_type="feature")
    s2 = librarian.create_shelf(db, iris, "Voice", shelf_type="feature")
    assert s1.id == s2.id, "Near-identical sibling shelves ('Voice' vs 'Voice Pipeline') must deduplicate"

    sub = librarian.create_shelf(db, s1, "AudioWorklet", shelf_type="topic")
    db.commit()

    # Cycle guard must detect attempting to make iris a child of sub (iris -> s1 -> sub -> iris)
    assert would_create_cycle(db, sub.id, iris.id) is True
    assert would_create_cycle(db, iris.id, sub.id) is False
    with pytest.raises(ValueError, match="Containment cycle"):
        librarian.create_shelf(db, sub, "IRIS", shelf_type="project")


def test_cross_link_shared_tech_without_distorting_depth(isolated_db):
    db, _ = isolated_db
    organizer, _policy, _gateway, librarian = _make_stack()

    kirtan = ensure_self_anchor(db, organizer)
    iris = librarian.create_shelf(db, kirtan, "IRIS", shelf_type="project")
    netr = librarian.create_shelf(db, kirtan, "NETR", shelf_type="project")
    iris_api = librarian.create_shelf(db, iris, "Backend API", shelf_type="feature")
    netr_api = librarian.create_shelf(db, netr, "Backend API", shelf_type="feature")
    netr_sub = librarian.create_shelf(db, netr_api, "Auth Middleware", shelf_type="topic")

    tech1, e1 = librarian.cross_link(db, "FastAPI", iris_api, relation_type="USES_TECH")
    tech2, e2 = librarian.cross_link(db, "FastAPI", netr_sub, relation_type="USES_TECH")
    db.commit()

    assert tech1.id == tech2.id
    assert classify_edge_role(e1.relation_type) == "associative"
    assert classify_edge_role(e2.relation_type) == "associative"

    depths = compute_graph_depths(db)
    assert depths[iris_api.id]["depth"] == 2
    assert depths[netr_api.id]["depth"] == 2
    assert depths[netr_sub.id]["depth"] == 3
    # Associative bridge depth = min(owning_shelf_depth) + 1 = 2 + 1 = 3
    assert depths[tech1.id]["depth"] == 3


def test_split_shelf_preserves_sleeping_and_reverts_cleanly(isolated_db):
    db, _ = isolated_db
    organizer, _policy, _gateway, librarian = _make_stack()

    kirtan = ensure_self_anchor(db, organizer)
    iris = librarian.create_shelf(db, kirtan, "IRIS", shelf_type="project")
    sleeping_proj = organizer.resolve_or_create_node(
        db,
        "project",
        "Legacy App",
        canonical_key="project:legacy-app",
        status="sleeping",
    )
    organizer.link_nodes(db, kirtan.id, sleeping_proj.id, "WORKS_ON")

    # Add 12 flat leaves on IRIS across Voice, Brain, and UI topics + 1 tech satellite
    flat_specs = [
        ("Voice barge-in handler", "AudioWorklet flushes PCM playback on voice barge-in"),
        ("Kokoro TTS synthesis", "Local Kokoro voice TTS audio pipeline"),
        ("Whisper STT streaming", "Live microphone audio speech recognition"),
        ("VAD silence threshold", "Voice activity detection tuning for mic input"),
        ("FTS5 index sync", "Brain memory SQLite FTS5 parity and vector search"),
        ("Ontology validator", "Knowledge graph ontology classes and edge validation"),
        ("Sleep consolidator", "Nightly memory consolidation and orphan healing"),
        ("MCP handoff capsule", "Brain MCP handoff sync across AI clients"),
        ("Three.js star canvas", "React WebGL observatory canvas for 3D graph UI"),
        ("Inspector metadata card", "Frontend UI inspector drawer with dark mode layout"),
        ("Tailwind matte tokens", "CSS dark matte UI theme for brain observatory"),
        ("Electron desktop shell", "Desktop window frame and frontend tray integration"),
    ]
    for i, (t, s) in enumerate(flat_specs):
        leaf = organizer.resolve_or_create_node(
            db,
            "fact",
            t,
            canonical_key=f"fact:flat-{i}",
            summary=s,
        )
        organizer.link_nodes(db, leaf.id, iris.id, "BELONGS_TO")

    # Add 10 flat leaves on sleeping project to prove it is NEVER touched or woken
    for i in range(10):
        s_leaf = organizer.resolve_or_create_node(
            db,
            "fact",
            f"Legacy note {i}",
            canonical_key=f"fact:legacy-{i}",
            summary=f"Old legacy note number {i}",
        )
        organizer.link_nodes(db, s_leaf.id, sleeping_proj.id, "BELONGS_TO")

    librarian.cross_link(db, "React", iris, relation_type="USES_TECH")
    db.commit()

    # Sleeping project must be skipped and remain sleeping
    sleep_res = librarian.split_shelf(db, sleeping_proj, max_direct_leaves=8, dry_run=False)
    assert sleep_res["skipped"] is True
    assert sleeping_proj.status == "sleeping"

    edges_before = sorted(
        (e.source_node_id, e.target_node_id, e.relation_type)
        for e in db.query(KBEdge).filter(KBEdge.valid_to.is_(None)).all()
    )
    node_count_before = db.query(KBNode).count()

    # Blind offline call (shelf_groups=None) must be non-mutating / alert-only
    blind_plan = librarian.split_shelf(db, iris, max_direct_leaves=8, dry_run=False)
    assert blind_plan["needs_split"] is True
    assert blind_plan["status"] == "manual_curation_required"
    assert blind_plan["applied"] is False
    assert db.query(KBNode).count() == node_count_before

    # Explicit curated shelf_groups dry-run must make zero mutations
    curated_groups = {
        "Voice Pipeline": [f"fact:flat-{i}" for i in range(4)],
        "Brain & Memory": [f"fact:flat-{i}" for i in range(4, 8)],
        "Observatory UI": [f"fact:flat-{i}" for i in range(8, 12)],
    }
    dry_plan = librarian.split_shelf(db, iris, max_direct_leaves=8, shelf_groups=curated_groups, dry_run=True)
    assert dry_plan["needs_split"] is True
    assert len(dry_plan["proposed_shelves"]) == 3
    assert db.query(KBNode).count() == node_count_before

    # Apply explicit curated split
    apply_res = librarian.split_shelf(db, iris, max_direct_leaves=8, shelf_groups=curated_groups, dry_run=False)
    db.commit()
    assert apply_res["applied"] is True
    assert apply_res["undo_token"].startswith("libundo-")
    assert len(apply_res["shelves_created"]) >= 2
    assert apply_res["leaves_moved"] == 12
    assert db.query(KBNode).count() == node_count_before + len(apply_res["shelves_created"])

    # Verify Undo snapshot exists in kb_memory_plans and fully reverts
    plan_row = db.execute(
        text("SELECT kind FROM kb_memory_plans WHERE token_id = :tid"),
        {"tid": apply_res["undo_token"]},
    ).fetchone()
    assert plan_row is not None and plan_row[0] == "undo"

    revert_res = librarian.revert_reorganization(db, apply_res["undo_token"])
    db.commit()
    assert revert_res["reverted"] is True
    assert db.query(KBNode).count() == node_count_before
    edges_after = sorted(
        (e.source_node_id, e.target_node_id, e.relation_type)
        for e in db.query(KBEdge).filter(KBEdge.valid_to.is_(None)).all()
    )
    assert edges_after == edges_before


def test_recursive_gateway_query_and_hot_path_ingest(isolated_db):
    db, _ = isolated_db
    organizer, policy, gateway, librarian = _make_stack()

    kirtan = ensure_self_anchor(db, organizer)
    # Hot-path ingest with explicit shelf_path (4-hop life domain + software project)
    res_health = gateway.ingest(
        db,
        IngestEnvelope(
            source_type="chat",
            source_client="iris_chat",
            raw_content="Wrist roller builds forearm endurance during gym workouts.",
            shelf_path=["Health & Fitness", "Gym Workouts", "Forearms"],
            structured_nodes=[
                {
                    "node_type": "fact",
                    "title": "Wrist roller protocol",
                    "summary": "3 sets of slow wrist roller reps at the end of forearm training.",
                }
            ],
        ),
    )
    assert res_health.node_ids

    res_iris = gateway.ingest(
        db,
        IngestEnvelope(
            source_type="chat",
            source_client="iris_chat",
            raw_content="IRIS Voice Pipeline uses AudioWorklet for low-latency playback.",
            project_hint="IRIS",
            shelf_path=["IRIS", "Voice Pipeline"],
            structured_nodes=[
                {
                    "node_type": "decision",
                    "title": "Use AudioWorklet for voice playback",
                    "summary": "AudioWorklet ring buffer eliminates audio stutter on barge-in.",
                }
            ],
        ),
    )
    assert res_iris.node_ids

    # Attach tech satellite to Voice Pipeline shelf
    voice_shelf = db.query(KBNode).filter(KBNode.canonical_key == "feature:iris-voice-pipeline").first()
    assert voice_shelf is not None
    librarian.cross_link(db, "AudioWorklet", voice_shelf, relation_type="USES_TECH")

    # Add a sleeping project that must be omitted from global briefs
    sleep_p = organizer.resolve_or_create_node(
        db, "project", "Sleeping Vault", canonical_key="project:sleeping-vault", status="sleeping"
    )
    organizer.link_nodes(db, kirtan.id, sleep_p.id, "WORKS_ON")
    db.commit()

    # Recursive query for domain:health-fitness
    q_health = gateway.query(db, "what do you know about my health and fitness?", limit=10)
    titles_health = {n["title"] for n in q_health.nodes}
    assert "Health & Fitness" in titles_health
    assert "Wrist roller protocol" in titles_health
    assert q_health.diagnostics.get("shelf_groups")

    # Recursive query for project:iris
    q_iris = gateway.query(db, "give me the IRIS context", limit=10)
    titles_iris = {n["title"] for n in q_iris.nodes}
    assert "IRIS" in titles_iris
    assert "Voice Pipeline" in titles_iris
    assert "AudioWorklet" in titles_iris
    assert "IRIS → Voice Pipeline" in (q_iris.diagnostics.get("hierarchy_brief") or "")

    # Global active brief must still omit sleeping project
    q_global = gateway.query(db, "active workspace overview", limit=15)
    assert "project:sleeping-vault" in q_global.diagnostics.get("sleeping_omitted", [])
    assert all(n["canonical_key"] != "project:sleeping-vault" for n in q_global.nodes)


def test_codebase_scanner_emits_feature_to_tech(isolated_db, tmp_path: Path):
    db, _ = isolated_db
    repo = tmp_path / "mini_repo"
    (repo / "backend" / "app" / "api" / "routes").mkdir(parents=True)
    (repo / "backend" / "app" / "mcp").mkdir(parents=True)
    (repo / "brain-ui" / "src").mkdir(parents=True)

    (repo / "backend" / "app" / "api" / "routes" / "health.py").write_text(
        "from fastapi import APIRouter\nrouter = APIRouter()\n@router.get('/health')\ndef ok(): return {'ok': True}\n",
        encoding="utf-8",
    )
    (repo / "backend" / "app" / "mcp" / "brain_core.py").write_text(
        "import sqlite3\nclass BrainCore:\n    pass\n",
        encoding="utf-8",
    )
    (repo / "brain-ui" / "src" / "App.tsx").write_text(
        "import React from 'react';\nexport function App() { return null; }\n",
        encoding="utf-8",
    )

    organizer = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    scanner = CodebaseScanner(organizer=organizer)
    t0 = time.perf_counter()
    bp = scanner.scan(repo, project="MiniRepo", db=db, store_manifest=True)
    elapsed = time.perf_counter() - t0

    assert elapsed < 2.0
    assert len(json.dumps(bp, default=str)) <= 12_000

    # Verify project -> feature -> tech structure
    features = db.query(KBNode).filter(KBNode.node_type == "feature").all()
    feature_titles = {f.title for f in features}
    assert "Core API" in feature_titles
    assert "Brain & Memory" in feature_titles
    assert "Desktop / UI" in feature_titles

    tech_nodes = {n.canonical_key: n for n in db.query(KBNode).filter(KBNode.node_type == "tech").all()}
    assert "tech:fastapi" in tech_nodes
    assert "tech:react" in tech_nodes

    # FastAPI should be linked to Core API feature shelf (not flat on project:minirepo)
    core_api = next(f for f in features if f.title == "Core API")
    edge_hit = (
        db.query(KBEdge)
        .filter(
            KBEdge.source_node_id == core_api.id,
            KBEdge.target_node_id == tech_nodes["tech:fastapi"].id,
            KBEdge.relation_type == "USES_TECH",
        )
        .first()
    )
    assert edge_hit is not None


def test_brain_graph_api_depth_shelf_path_and_edge_role(isolated_db):
    db, SessionLocal = isolated_db
    organizer, _policy, _gateway, librarian = _make_stack()

    kirtan = ensure_self_anchor(db, organizer)
    iris = librarian.create_shelf(db, kirtan, "IRIS", shelf_type="project")
    voice = librarian.create_shelf(db, iris, "Voice Pipeline", shelf_type="feature")
    tech, _ = librarian.cross_link(db, "FastAPI", voice, relation_type="USES_TECH")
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
    client = TestClient(app)
    resp = client.get("/api/brain/graph")
    assert resp.status_code == 200
    payload = resp.json()

    nodes_by_id = {n["id"]: n for n in payload["nodes"]}
    assert nodes_by_id[kirtan.id]["depth"] == 0
    assert nodes_by_id[iris.id]["depth"] == 1
    assert nodes_by_id[voice.id]["depth"] == 2
    assert nodes_by_id[voice.id]["is_shelf"] is True
    assert nodes_by_id[voice.id]["shelf_path"] == [kirtan.title, "IRIS", "Voice Pipeline"]
    assert nodes_by_id[tech.id]["depth"] == 3

    edge_roles = {e["relation_type"]: e["edge_role"] for e in payload["edges"]}
    assert edge_roles.get("HAS_FEATURE") == "containment"
    assert edge_roles.get("USES_TECH") == "associative"


def test_consolidator_pass_e_librarian_dry_run_and_apply(isolated_db):
    db, _ = isolated_db
    organizer, policy, gateway, librarian = _make_stack()

    kirtan = ensure_self_anchor(db, organizer)
    iris = librarian.create_shelf(db, kirtan, "IRIS", shelf_type="project")
    for i in range(10):
        leaf = organizer.resolve_or_create_node(
            db,
            "fact",
            f"Voice audio note {i}" if i < 5 else f"React UI layout note {i}",
            canonical_key=f"fact:pass-e-{i}",
            summary="AudioWorklet voice pipeline" if i < 5 else "React frontend observatory UI",
        )
        organizer.link_nodes(db, leaf.id, iris.id, "BELONGS_TO")
    db.commit()

    consolidator = SleepTimeConsolidator(organizer=organizer, policy=policy, gateway=gateway)
    dry = consolidator.run(db, dry_run=True, max_direct_leaves=8)
    assert dry["stats"]["pass_e_librarian"]["crowded_hubs_found"] == 1
    assert dry["stats"]["pass_e_librarian"]["hubs_split"] == 0

    applied = consolidator.run(db, dry_run=False, max_direct_leaves=8)
    assert applied["stats"]["pass_e_librarian"]["crowded_hubs_found"] == 1
    assert applied["stats"]["pass_e_librarian"]["hubs_split"] == 0
    assert applied["stats"]["pass_e_librarian"]["leaves_moved"] == 0
    assert applied["stats"]["pass_e_librarian"]["undo_tokens"] == []
    alerts = consolidator.list_alerts(db, status="open")
    assert any(a["kind"] == "crowded_hub" for a in alerts)
