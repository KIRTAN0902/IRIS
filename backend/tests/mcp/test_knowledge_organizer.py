"""Tests for KnowledgeOrganizer, entity resolution, SUPERSEDES lineage, and hybrid retrieval."""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
from app.mcp.service import IrisBrainService
from app.models.knowledge_brain import KBEdge, KBNode
from app.models.project import Project
from app.schemas.task import TaskCreate
from app.services import task_service


def _make_organizer() -> KnowledgeOrganizer:
    return KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))


def test_entity_resolution_deduplicates_project_hub(db: Session) -> None:
    """'IRIS', 'iris', and 'IRIS App' must resolve to ONE canonical project:iris hub."""
    org = _make_organizer()

    n1 = org.resolve_or_create_node(db, "project", "IRIS")
    n2 = org.resolve_or_create_node(db, "project", "iris")
    n3 = org.resolve_or_create_node(db, "project", "IRIS App")
    db.commit()

    assert n1.id == n2.id == n3.id
    assert n1.canonical_key == "project:iris"

    all_projects = db.query(KBNode).filter(KBNode.node_type == "project").all()
    assert len(all_projects) == 1
    assert "IRIS" in n1.aliases_json
    assert "IRIS App" in n1.aliases_json


def test_multi_stream_organization_into_single_project_hub(db: Session, user_id: int) -> None:
    """Task completion, priority constraint, chat decision, and agy checkpoint all attach to project:iris."""
    org = _make_organizer()
    svc = IrisBrainService(organizer=org)

    # 1. Existing IRIS project + task completion via real IRIS task_service (bridged via ref_table/ref_id)
    proj = Project(user_id=user_id, name="IRIS", area="STARTUP", status="ACTIVE")
    db.add(proj)
    db.commit()
    db.refresh(proj)

    task = task_service.create_task(
        db,
        user_id,
        TaskCreate(title="Ship WAL migration", area="STARTUP", priority="HIGH", project_id=proj.id),
    )
    task_service.complete_task(db, user_id, task.id, actual_duration=25)

    # Verify ref_table/ref_id bridge without duplicate project hubs
    task_node = db.query(KBNode).filter(KBNode.ref_table == "tasks", KBNode.ref_id == str(task.id)).first()
    assert task_node is not None
    assert task_node.status == "completed"

    # 2. Priority constraint
    svc.sync_task_or_priority_event(
        db,
        event_type="priority_updated",
        title="Zero regressions on FastAPI voice routes",
        project="IRIS App",
        goal="Launch IRIS Brain Phase 1",
        metadata={"priority": "CRITICAL"},
    )

    # 3. IRIS chat decision
    org.ingest_interaction_turn(
        db,
        source_type="iris_chat",
        source_client="iris",
        text_content="We decided to use SQLite WAL with hybrid FTS5 and vector retrieval.",
        project_hint="iris",
    )
    db.commit()

    # 4. Antigravity checkpoint
    svc.log_checkpoint(
        db,
        project="IRIS",
        milestone="Phase 1 schema & organizer",
        what_changed="Added kb_nodes, kb_edges, kb_episodes, and FTS5 index.",
        files_changed=["backend/app/models/knowledge_brain.py"],
        tests_status="passing",
        source_client="antigravity",
    )

    # Confirm still ONE project hub node
    project_nodes = db.query(KBNode).filter(KBNode.node_type == "project").all()
    assert len(project_nodes) == 1
    assert project_nodes[0].canonical_key == "project:iris"

    # Pull 1-hop context pack
    pack = svc.get_context_pack(db, client_id="chatgpt", project="IRIS", task_hint="WAL migration")
    assert pack["policy"]["allowed"] is True
    assert pack["project"]["canonical_key"] == "project:iris"
    assert len(pack["active_priorities"]) >= 1
    assert len(pack["latest_checkpoints"]) >= 1
    assert len(pack["decisions"]) >= 1
    assert len(pack["recent_tasks"]) >= 1
    assert len(pack["habit_patterns"]) >= 1


def test_supersedes_edge_preserves_lineage_and_prioritizes_active_node(db: Session) -> None:
    """Replacing gemini-3.8-live with gemini-4-live keeps SUPERSEDES lineage and ranks active higher."""
    org = _make_organizer()
    svc = IrisBrainService(organizer=org)

    old_res = svc.save_memory(
        db,
        content="Voice pipeline uses gemini-3.8-live for realtime audio.",
        scope="IRIS",
        kind="decision",
        title="Voice model: gemini-3.8-live",
    )
    new_res = svc.save_memory(
        db,
        content="Voice pipeline upgraded to gemini-4-live for realtime audio.",
        scope="IRIS",
        kind="decision",
        title="Voice model: gemini-4-live",
        supersedes_node_id=old_res["node_id"],
    )

    old_node = db.query(KBNode).filter(KBNode.id == old_res["node_id"]).first()
    new_node = db.query(KBNode).filter(KBNode.id == new_res["node_id"]).first()
    assert old_node is not None and new_node is not None
    assert old_node.status == "superseded"
    assert old_node.importance <= 0.15

    sup_edge = (
        db.query(KBEdge)
        .filter(
            KBEdge.source_node_id == new_node.id,
            KBEdge.target_node_id == old_node.id,
            KBEdge.relation_type == "SUPERSEDES",
        )
        .first()
    )
    assert sup_edge is not None

    # Hybrid retrieval should rank active gemini-4-live ahead of superseded gemini-3.8-live
    res = org.hybrid_graph_retrieve(db, "voice pipeline realtime audio model", project_key="IRIS", limit=5, hops=1)
    ids = [n["id"] for n in res["nodes"]]
    assert new_node.id in ids
    if old_node.id in ids:
        assert ids.index(new_node.id) < ids.index(old_node.id)


def test_hybrid_graph_retrieval_expands_connected_neighbors(db: Session) -> None:
    """Query matching a project/decision seed pulls 1-hop connected nodes via kb_edges."""
    org = _make_organizer()

    proj = org.resolve_or_create_node(db, "project", "IRIS", summary="Personal AI OS")
    blocker = org.resolve_or_create_node(
        db,
        "priority",
        "Zero external database servers",
        summary="Everything must stay embedded inside local iris.db.",
        importance=0.9,
    )
    checkpoint = org.resolve_or_create_node(
        db,
        "checkpoint",
        "Quantum Telemetry Calibration",
        summary="Calibrated quantum telemetry flux sensors.",
        importance=0.8,
    )
    org.link_nodes(db, checkpoint.id, proj.id, "HAS_CHECKPOINT")
    org.link_nodes(db, blocker.id, proj.id, "BELONGS_TO")
    db.commit()

    # Query directly matches 'Quantum Telemetry Calibration', which connects to IRIS hub (1-hop)
    res = org.hybrid_graph_retrieve(db, "quantum telemetry flux", limit=3, hops=1)
    returned_ids = {n["id"] for n in res["nodes"]}
    assert checkpoint.id in returned_ids
    assert proj.id in returned_ids
    assert len(res["edges"]) >= 1
