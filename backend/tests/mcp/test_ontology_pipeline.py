"""Tests for Phase 5: Single-Ontology Governance & Unified Multi-Stream Ingestion Pipeline."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.api.routes.voice import schedule_voice_turn_ingest
from app.core.database import Base
from app.mcp.ingestion import IngestEnvelope, OntologyIngestionPipeline
from app.mcp.ontology import OntologyValidationError, OntologyValidator, get_default_ontology
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
from app.mcp.service import IrisBrainService
from app.models.knowledge_brain import KBEdge, KBEpisode, KBNode
from app.models.project import Project
from app.schemas.task import TaskCreate
from app.services import task_service


def _make_pipeline() -> OntologyIngestionPipeline:
    return OntologyIngestionPipeline(
        organizer=KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    )


def test_ontology_validation_enforces_domain_range_classes_and_acyclic_supersedes(db: Session) -> None:
    """Valid triples commit; invalid triples, unknown classes, cross-class and cyclic SUPERSEDES are rejected."""
    validator = OntologyValidator(get_default_ontology())
    pipe = _make_pipeline()

    # Valid triples
    assert validator.validate_edge("task", "PART_OF", "project")[0] is True
    assert validator.validate_edge("decision", "DECIDED_FOR", "project")[0] is True
    assert validator.validate_edge("blocker", "BLOCKS", "task")[0] is True
    assert validator.validate_edge("decision", "SUPERSEDES", "decision")[0] is True

    # Invalid triples & unknown class
    assert validator.validate_edge("person", "HAS_CHECKPOINT", "task")[0] is False
    assert validator.validate_edge("task", "SUPERSEDES", "project")[0] is False
    with pytest.raises(OntologyValidationError):
        validator.normalize_node_type("random_blob")

    # Ingest envelope mixing valid + invalid nodes & edges
    res = pipe.ingest(
        db,
        IngestEnvelope(
            source_type="iris_chat",
            source_client="iris_chat",
            raw_content="Validation test",
            structured_nodes=[
                {"temp_id": "p", "node_type": "project", "title": "IRIS"},
                {"temp_id": "t", "node_type": "task", "title": "Wire ontology"},
                {"temp_id": "per", "node_type": "person", "title": "Kirtan"},
                {"temp_id": "bad", "node_type": "random_blob", "title": "Invalid node"},
            ],
            structured_edges=[
                {"source_key": "t", "target_key": "p", "relation_type": "PART_OF"},
                {"source_key": "per", "target_key": "t", "relation_type": "HAS_CHECKPOINT"},
                {"source_key": "t", "target_key": "p", "relation_type": "SUPERSEDES"},
            ],
        ),
    )
    db.commit()

    assert len(res.rejected_nodes) == 1
    assert len(res.rejected_edges) == 2
    assert res.edges_created == 1
    # Confirm 0 illegal rows in kb_edges
    illegal = db.query(KBEdge).filter(KBEdge.relation_type.in_(["HAS_CHECKPOINT", "SUPERSEDES"])).all()
    assert len(illegal) == 0

    # Cyclic SUPERSEDES check: A -> B succeeds, then B -> A is rejected
    a = pipe.organizer.resolve_or_create_node(db, "decision", "Dec A", canonical_key="decision:a")
    b = pipe.organizer.resolve_or_create_node(db, "decision", "Dec B", canonical_key="decision:b")
    db.flush()
    assert validator.check_supersedes_acyclic(db, a.id, b.id) is True
    pipe.organizer.supersede_node(db, b.id, a.id)
    db.flush()
    assert validator.check_supersedes_acyclic(db, b.id, a.id) is False


def test_cross_stream_convergence_onto_single_project_hub(
    client: TestClient, db: Session, user_id: int
) -> None:
    """5 distinct streams (domain, voice, chat, MCP checkpoint, browser capture) converge on ONE project:iris hub."""
    pipe = _make_pipeline()
    svc = IrisBrainService(organizer=pipe.organizer, pipeline=pipe)

    # 1. Domain project + task hook
    proj = Project(user_id=user_id, name="IRIS", area="STARTUP", status="ACTIVE")
    db.add(proj)
    db.commit()
    db.refresh(proj)
    task_service.create_task(
        db,
        user_id,
        TaskCreate(title="Unify ontology pipeline", area="STARTUP", priority="HIGH", project_id=proj.id),
    )

    proj_hub = db.query(KBNode).filter(KBNode.canonical_key == "project:iris").first()
    assert proj_hub is not None

    # 2. iris_voice turn
    pipe.ingest(
        db,
        IngestEnvelope(
            source_type="iris_voice",
            source_client="iris_voice",
            raw_content="[USER] For IRIS, we decided to switch voice model to gemini-4-live.",
        ),
    )
    db.commit()

    # 3. iris_chat turn adding a priority constraint
    pipe.ingest(
        db,
        IngestEnvelope(
            source_type="iris_chat",
            source_client="iris_chat",
            raw_content="Priority for IRIS: zero latency regression on live voice audio.",
        ),
    )
    db.commit()

    # 4. MCP checkpoint from antigravity
    svc.log_checkpoint(
        db,
        project="IRIS",
        milestone="Phase 5 Ontology Pipeline",
        what_changed=["Added ontology.yaml and OntologyIngestionPipeline"],
        tests_status="passing",
        source_client="antigravity",
    )

    # 5. Browser capture from chatgpt_browser
    resp = client.post(
        "/api/brain/capture-chat",
        json={
            "source_site": "chatgpt",
            "url": "https://chatgpt.com/c/phase5",
            "page_title": "IRIS Ontology Spec",
            "project": "IRIS",
            "messages": [
                {"role": "user", "content": "Unify all 6 IRIS streams."},
                {"role": "assistant", "content": "We decided to enforce ontology.yaml before commit."},
            ],
            "save_as_handoff": True,
        },
    )
    assert resp.status_code == 200

    # Assert ONE and ONLY ONE project:iris hub node exists
    projects = db.query(KBNode).filter(KBNode.node_type == "project").all()
    assert len(projects) == 1
    assert projects[0].id == proj_hub.id

    # Every edge in kb_edges passes OntologyValidator
    validator = OntologyValidator(get_default_ontology())
    nodes_by_id = {n.id: n for n in db.query(KBNode).all()}
    for edge in db.query(KBEdge).all():
        ok, reason = validator.validate_edge(
            nodes_by_id[edge.source_node_id].node_type,
            edge.relation_type,
            nodes_by_id[edge.target_node_id].node_type,
        )
        assert ok, f"Invalid edge committed: {reason}"

    # Unified context pack returns cross-stream context in one call
    pack = svc.get_context_pack(db, client_id="chatgpt_browser", project="iris")
    assert pack["policy"]["allowed"] is True
    assert pack["project"]["id"] == proj_hub.id
    assert len(pack["latest_checkpoints"]) >= 1
    assert len(pack["pending_handoffs"]) >= 1
    assert len(pack["recent_tasks"]) >= 1
    assert len(pack["decisions"]) >= 1


def test_cross_stream_temporal_supersedes_functional_topic(db: Session) -> None:
    """Decision via iris_chat on topic_key='voice_model' is auto-superseded by later iris_voice / mcp_memory."""
    pipe = _make_pipeline()
    svc = IrisBrainService(organizer=pipe.organizer, pipeline=pipe)

    # 1. Decision created via iris_chat
    r1 = pipe.ingest(
        db,
        IngestEnvelope(
            source_type="iris_chat",
            source_client="iris_chat",
            raw_content="Use gemini-3.8-live for IRIS voice.",
            project_hint="IRIS",
            structured_nodes=[
                {
                    "temp_id": "d1",
                    "node_type": "decision",
                    "topic_key": "voice_model",
                    "title": "Voice model: gemini-3.8-live",
                    "summary": "Use gemini-3.8-live for IRIS voice.",
                }
            ],
            structured_edges=[
                {"source_key": "d1", "target_key": "project:iris", "relation_type": "DECIDED_FOR"}
            ],
        ),
    )
    db.commit()
    old_id = next(nid for k, nid in r1.nodes_by_key.items() if k.startswith("decision:"))

    # 2. Later update via mcp_memory on the SAME topic_key='voice_model' updates in-place with history
    r2 = svc.save_memory(
        db,
        content="Use gemini-4-live for IRIS voice.",
        scope="IRIS",
        kind="decision",
        title="Voice model: gemini-4-live",
        topic_key="voice_model",
        source_client="iris_voice",
    )
    assert r2["node_id"] == old_id

    live_node = db.query(KBNode).filter(KBNode.id == old_id).first()
    assert live_node is not None and live_node.status == "active"
    assert live_node.title == "Voice model: gemini-4-live"
    attrs = json.loads(live_node.attributes_json or "{}")
    assert any(h["previous_title"] == "Voice model: gemini-3.8-live" for h in attrs.get("history") or [])


@pytest.mark.asyncio
async def test_live_voice_non_blocking_turn_hook_and_clean_drain(tmp_path: Path) -> None:
    """schedule_voice_turn_ingest runs async without blocking and drains cleanly on disconnect."""
    db_file = tmp_path / "voice_hook.db"
    eng = create_engine(f"sqlite:///{db_file.as_posix()}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    LocalSession = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)

    # Seed project:iris hub so voice turn links directly to it
    s = LocalSession()
    try:
        KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False)).resolve_or_create_node(
            s, "project", "IRIS", canonical_key="project:iris"
        )
        s.commit()
    finally:
        s.close()

    pending: set[asyncio.Task] = set()
    task = schedule_voice_turn_ingest(
        user_text="For IRIS, we decided to use Kokoro TTS as local fallback.",
        assistant_text="Got it, saved Kokoro TTS fallback decision for IRIS.",
        pending_tasks=pending,
        db_factory=LocalSession,
    )
    assert task is not None
    await asyncio.gather(*list(pending), return_exceptions=True)
    assert len(pending) == 0

    s2 = LocalSession()
    try:
        ep = s2.query(KBEpisode).filter(KBEpisode.source_type == "iris_voice").first()
        assert ep is not None
        assert "Kokoro TTS" in ep.raw_content
        assert ep.project_key == "project:iris"
    finally:
        s2.close()
        eng.dispose()


def test_lossless_inbound_with_egress_policy_scrubbing(db: Session) -> None:
    """API key in iris_voice is stored verbatim (not blocked by OntologyValidator), scrubbed on egress."""
    pipe = _make_pipeline()
    svc = IrisBrainService(organizer=pipe.organizer, pipeline=pipe)
    raw_key = "AIzaSyD7777888899990000abcdefghijklmNO"

    res = pipe.ingest(
        db,
        IngestEnvelope(
            source_type="iris_voice",
            source_client="iris_voice",
            raw_content=f"We decided to test IRIS voice with local key {raw_key}.",
            project_hint="IRIS",
        ),
    )
    db.commit()
    assert res.episode_id is not None

    ep = db.query(KBEpisode).filter(KBEpisode.id == res.episode_id).first()
    assert ep is not None and raw_key in ep.raw_content

    pack = svc.get_context_pack(db, client_id="chatgpt_browser", project="iris")
    assert pack["policy"]["allowed"] is True
    assert pack["policy"]["decision"] == "allow_redacted"
    assert raw_key not in json.dumps(pack)


def test_get_brain_ontology_introspection_endpoint(client: TestClient, db: Session) -> None:
    """GET /api/brain/ontology returns canonical classes, relations, and accurate live counts."""
    pipe = _make_pipeline()
    pipe.ingest(
        db,
        IngestEnvelope(
            source_type="iris_chat",
            source_client="iris_chat",
            raw_content="We decided to enable ontology introspection for IRIS.",
            project_hint="IRIS",
        ),
    )
    db.commit()

    resp = client.get("/api/brain/ontology")
    assert resp.status_code == 200
    data = resp.json()
    assert data["name"] == "iris-unified-ontology"
    assert "decision" in data["classes"]
    assert data["classes"]["decision"]["functional_by_parent_topic"] is True
    assert data["classes"]["priority"]["functional_by_parent_topic"] is True
    assert data["classes"]["preference"]["functional_by_parent_topic"] is True
    assert "SUPERSEDES" in data["relations"]
    assert data["relations"]["SUPERSEDES"]["same_class"] is True
    assert data["relations"]["SUPERSEDES"]["acyclic"] is True
    assert data["live_counts"]["nodes_by_class"].get("project", 0) >= 1
    assert data["live_counts"]["total_edges"] >= 1
