"""Tests for Phase 7 Two-Layer Identity & Concept Graph, Bridges, Analytics, and Progressive Expansion."""

from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.mcp.bridges import ensure_self_anchor, reconcile_knowledge_graph
from app.mcp.ingestion import IngestEnvelope, OntologyIngestionPipeline
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
from app.mcp.service import IrisBrainService
from app.models.knowledge_brain import KBEdge, KBNode


def _make_stack():
    org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    pipe = OntologyIngestionPipeline(organizer=org)
    svc = IrisBrainService(organizer=org, pipeline=pipe)
    return org, pipe, svc


def test_layer_separation_communities_and_bridge_betweenness(client: TestClient, db: Session) -> None:
    """Default GET /api/brain/graph hides Layer 2 execution nodes and computes communities + bridge betweenness."""
    org, pipe, svc = _make_stack()

    # Seed two projects bridged by shared tech (Python) & concept (Multi-Agent Orchestration)
    pipe.ingest(
        db,
        IngestEnvelope(
            source_type="iris_chat",
            source_client="iris_chat",
            project_hint="IRIS",
            raw_content="IRIS uses Python and Multi-Agent Orchestration for local-first automation.",
        ),
    )
    pipe.ingest(
        db,
        IngestEnvelope(
            source_type="iris_chat",
            source_client="iris_chat",
            project_hint="NETRA",
            raw_content="NETRA uses Python and Multi-Agent Orchestration for autonomous drone telemetry.",
        ),
    )
    db.commit()

    # Add Layer 2 execution items (goals, tasks, checkpoints) across both projects
    svc.log_checkpoint(
        db,
        project="IRIS",
        milestone="IRIS M1",
        what_changed=["Built FastAPI routes"],
        source_client="antigravity",
    )
    svc.log_checkpoint(
        db,
        project="NETRA",
        milestone="NETRA M1",
        what_changed=["Calibrated vision pipeline"],
        source_client="antigravity",
    )
    pipe.ingest(
        db,
        IngestEnvelope(
            source_type="goal_event",
            source_client="iris",
            project_hint="IRIS",
            raw_content="Ship IRIS Brain",
            structured_nodes=[{"temp_id": "g1", "node_type": "goal", "title": "Ship IRIS Brain"}],
            structured_edges=[{"source_key": "g1", "target_key": "project:iris", "relation_type": "TARGETS"}],
        ),
    )
    pipe.ingest(
        db,
        IngestEnvelope(
            source_type="task_event",
            source_client="iris",
            project_hint="NETRA",
            raw_content="Test NETRA telemetry",
            structured_nodes=[{"temp_id": "t1", "node_type": "task", "title": "Test NETRA telemetry"}],
            structured_edges=[{"source_key": "t1", "target_key": "project:netra", "relation_type": "PART_OF"}],
        ),
    )
    db.commit()

    # 1. Default view (include_execution=false) -> 0 Layer 2 nodes, includes self:kirtan + both projects + bridges
    resp = client.get("/api/brain/graph")
    assert resp.status_code == 200
    data = resp.json()
    node_types = {n["node_type"] for n in data["nodes"]}
    assert not (node_types & {"goal", "task", "checkpoint", "handoff", "priority", "blocker"})

    keys = {n["canonical_key"] for n in data["nodes"]}
    assert "self:kirtan" in keys
    assert "project:iris" in keys
    assert "project:netra" in keys
    assert "tech:python" in keys
    assert "concept:multi-agent-orchestration" in keys

    # Communities & bridge betweenness computed cleanly
    assert len(data["communities"]) >= 1
    python_node = next(n for n in data["nodes"] if n["canonical_key"] == "tech:python")
    assert python_node["betweenness"] > 0.0
    assert python_node["community_id"] >= 1
    assert python_node["community_label"]

    # 2. Progressive execution expansion for project:iris ONLY (not NETRA)
    exp = client.get("/api/brain/graph?expand_project_execution=project:iris")
    assert exp.status_code == 200
    exp_titles = {n["title"] for n in exp.json()["nodes"]}
    assert "IRIS M1" in exp_titles
    assert "Ship IRIS Brain" in exp_titles
    assert "NETRA M1" not in exp_titles
    assert "Test NETRA telemetry" not in exp_titles

    # 3. Full view (include_execution=true) includes both layers
    full = client.get("/api/brain/graph?include_execution=true")
    assert full.status_code == 200
    full_types = {n["node_type"] for n in full.json()["nodes"]}
    assert {"self", "project", "tech", "concept", "goal", "task", "checkpoint"}.issubset(full_types)


def test_upward_bridge_extraction_from_checkpoint_and_inspector_evidence(
    client: TestClient, db: Session
) -> None:
    """Logging an agy checkpoint mentioning SQLite WAL & FastAPI materializes Layer 1 bridges & evidence."""
    _org, _pipe, svc = _make_stack()

    svc.log_checkpoint(
        db,
        project="IRIS",
        milestone="WAL + FastAPI Bridge",
        what_changed=["Wired SQLite WAL and FastAPI loopback routes"],
        tests_status="passing",
        source_client="antigravity",
    )

    # Layer 1 tech bridges automatically materialized & linked to project:iris
    assert db.query(KBNode).filter(KBNode.canonical_key == "tech:sqlite-wal").first() is not None
    assert db.query(KBNode).filter(KBNode.canonical_key == "tech:fastapi").first() is not None

    # Inspecting project:iris surfaces the checkpoint under evidence.attached_execution
    proj = db.query(KBNode).filter(KBNode.canonical_key == "project:iris").first()
    assert proj is not None
    detail = client.get(f"/api/brain/graph/node/{proj.id}").json()
    cp_titles = [c["title"] for c in detail["evidence"]["attached_execution"]["checkpoints"]]
    assert "WAL + FastAPI Bridge" in cp_titles


def test_zero_floating_goal_orphans_anchored_to_self(db: Session) -> None:
    """Ingesting a personal goal with no project anchors cleanly to self:kirtan (0 orphans)."""
    _org, pipe, _svc = _make_stack()

    pipe.ingest(
        db,
        IngestEnvelope(
            source_type="goal_event",
            source_client="iris",
            raw_content="Read 20 books this year",
            structured_nodes=[{"node_type": "goal", "title": "Read 20 books this year"}],
        ),
    )
    db.commit()

    goal = db.query(KBNode).filter(KBNode.node_type == "goal").first()
    self_node = db.query(KBNode).filter(KBNode.canonical_key == "self:kirtan").first()
    assert goal is not None and self_node is not None

    link = (
        db.query(KBEdge)
        .filter(
            or_(
                (KBEdge.source_node_id == goal.id) & (KBEdge.target_node_id == self_node.id),
                (KBEdge.source_node_id == self_node.id) & (KBEdge.target_node_id == goal.id),
            )
        )
        .first()
    )
    assert link is not None


def test_reconcile_knowledge_graph_is_idempotent(db: Session) -> None:
    """Running reconcile_knowledge_graph twice produces identical counts (0 duplicates)."""
    org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    org.resolve_or_create_node(db, "project", "IRIS", summary="Local Python FastAPI + SQLite WAL assistant")
    org.resolve_or_create_node(db, "goal", "First paying customers", summary="Reach initial revenue")
    db.commit()

    first = reconcile_knowledge_graph(db)
    assert first["orphans_anchored"] >= 1
    assert "tech:python" in first["bridges_materialized"]
    assert "tech:fastapi" in first["bridges_materialized"]

    second = reconcile_knowledge_graph(db)
    assert second["before_nodes"] == second["after_nodes"]
    assert second["before_edges"] == second["after_edges"]
    assert second["orphans_anchored"] == 0


def test_in_place_temporal_update_zero_duplicate_stars_and_history_log(
    client: TestClient, db: Session
) -> None:
    """Updating a functional decision on the same topic updates 1 living node in-place with history."""
    import json

    _org, _pipe, svc = _make_stack()

    r1 = svc.save_memory(
        db,
        content="Voice pipeline uses gemini-3.8-live.",
        scope="IRIS",
        kind="decision",
        title="Voice model: gemini-3.8-live",
        topic_key="voice_model",
        source_client="iris_chat",
    )
    r2 = svc.save_memory(
        db,
        content="Voice pipeline upgraded to gemini-4-live.",
        scope="IRIS",
        kind="decision",
        title="Voice model: gemini-4-live",
        topic_key="voice_model",
        source_client="iris_voice",
    )

    # Same living node ID — 0 duplicate stars, 0 SUPERSEDES triangle edges
    assert r1["node_id"] == r2["node_id"]
    decisions = db.query(KBNode).filter(KBNode.node_type == "decision").all()
    assert len(decisions) == 1
    assert decisions[0].title == "Voice model: gemini-4-live"
    assert decisions[0].status == "active"

    attrs = json.loads(decisions[0].attributes_json or "{}")
    assert len(attrs.get("history") or []) == 1
    assert attrs["history"][0]["previous_title"] == "Voice model: gemini-3.8-live"

    assert db.query(KBEdge).filter(KBEdge.relation_type == "SUPERSEDES").count() == 0

    # Graph API exposes history_count=1 and detail endpoint exposes scrubbed history
    g = client.get("/api/brain/graph").json()
    dec_g = next(n for n in g["nodes"] if n["id"] == r1["node_id"])
    assert dec_g["history_count"] == 1

    detail = client.get(f"/api/brain/graph/node/{r1['node_id']}").json()
    assert len(detail["history"]) == 1
    assert detail["history"][0]["previous_title"] == "Voice model: gemini-3.8-live"


def test_reconcile_folds_legacy_supersedes_chains_idempotently(db: Session) -> None:
    """Legacy active -[SUPERSEDES]-> old chains fold cleanly into history and archive old node."""
    import json

    org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    old_n = org.resolve_or_create_node(
        db, "decision", "Voice model: gemini-3.8-live", summary="Old model"
    )
    new_n = org.resolve_or_create_node(
        db, "decision", "Voice model: gemini-4-live", summary="New model"
    )
    org.supersede_node(db, old_n.id, new_n.id)
    db.commit()

    first = reconcile_knowledge_graph(db)
    assert first["supersedes_folded"] == 1
    db.refresh(old_n)
    db.refresh(new_n)
    assert old_n.status == "archived"
    attrs = json.loads(new_n.attributes_json or "{}")
    assert any(h["previous_title"] == "Voice model: gemini-3.8-live" for h in attrs.get("history") or [])

    # Second run is 100% idempotent
    second = reconcile_knowledge_graph(db)
    assert second["supersedes_folded"] == 0
    assert second["before_nodes"] == second["after_nodes"]


def test_graph_api_tier_and_primary_project_key_metadata(client: TestClient, db: Session) -> None:
    """GET /api/brain/graph returns tier 0 (self), tier 1 (project), and tier 2 with primary_project_key."""
    _org, pipe, _svc = _make_stack()

    pipe.ingest(
        db,
        IngestEnvelope(
            source_type="iris_chat",
            source_client="iris_chat",
            project_hint="IRIS",
            raw_content="IRIS uses FastAPI for local routes.",
        ),
    )
    db.commit()

    g = client.get("/api/brain/graph").json()
    by_key = {n["canonical_key"]: n for n in g["nodes"]}

    assert by_key["self:kirtan"]["tier"] == 0
    assert by_key["project:iris"]["tier"] == 1
    assert by_key["tech:fastapi"]["tier"] == 2
    assert by_key["tech:fastapi"]["primary_project_key"] == "project:iris"
