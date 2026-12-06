"""Tests for Phase 6 Read-Only 3D Spatial Brain Observatory & Graph Telemetry endpoints."""

from __future__ import annotations

import json
import math

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.mcp.ingestion import IngestEnvelope, OntologyIngestionPipeline
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
from app.mcp.service import IrisBrainService
from app.models.knowledge_brain import KBNode

RAW_GEMINI_KEY = "AIzaSyD3333444455556666abcdefghijklmnoP"
RAW_SECRET_TOKEN = "sk-proj-TopSecretVaultCredential99887766"


def _seed_sample_graph(db: Session) -> dict[str, str]:
    org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    pipe = OntologyIngestionPipeline(organizer=org)
    svc = IrisBrainService(organizer=org, pipeline=pipe)

    # 1. Operational project + decisions with SUPERSEDES chain
    d1 = svc.save_memory(
        db,
        content="Use gemini-3.8-live for IRIS voice.",
        scope="IRIS",
        kind="decision",
        title="Voice model: gemini-3.8-live",
        topic_key="voice_model",
        source_client="iris_chat",
    )
    d2 = svc.save_memory(
        db,
        content=f"Upgrade IRIS voice to gemini-4-live (tested with {RAW_GEMINI_KEY}).",
        scope="IRIS",
        kind="decision",
        title="Voice model: gemini-4-live",
        topic_key="voice_model",
        source_client="iris_voice",
    )

    # 2. Secret-tagged node
    sec = svc.save_memory(
        db,
        content=f"Master API secret is {RAW_SECRET_TOKEN}",
        scope="IRIS",
        kind="fact",
        title="Master Vault Secret",
        sensitivity="secret",
        source_client="iris",
    )

    # 3. Checkpoint + handoff + sync cursor + policy audit
    cp = svc.log_checkpoint(
        db,
        project="IRIS",
        milestone="Phase 6 3D Observatory",
        what_changed=["Added /api/brain/graph endpoints"],
        tests_status="passing",
        source_client="antigravity",
    )
    ho = svc.create_handoff(
        db,
        project="IRIS",
        title="Verify 3D Cortex UI",
        goal="Ensure 60 FPS WebGL rendering",
        decisions=["Use 3d-force-graph + UnrealBloomPass"],
        source_client="chatgpt_browser",
        target_client="antigravity",
    )
    svc.get_progress_delta(db, client_id="chatgpt_browser", project="IRIS", advance_cursor=True)

    return {
        "old_dec_id": d1["node_id"],
        "new_dec_id": d2["node_id"],
        "secret_id": sec["node_id"],
        "cp_id": cp["checkpoint_node_id"],
        "ho_id": ho["handoff_id"],
    }


def test_get_brain_graph_coords_and_screen_safe_secret_masking(
    client: TestClient, db: Session
) -> None:
    """GET /api/brain/graph returns finite 3D semantic coords, scrubs inline keys, and masks secret nodes."""
    ids = _seed_sample_graph(db)

    resp = client.get("/api/brain/graph?include_superseded=true")
    assert resp.status_code == 200
    data = resp.json()

    assert data["meta"]["total_nodes"] >= 4
    assert data["meta"]["total_edges"] >= 3
    assert data["meta"]["superseded_nodes"] == 0
    assert data["meta"]["has_semantic_coords"] is True

    # Every node has finite 3D coordinates (sx, sy, sz)
    for n in data["nodes"]:
        assert math.isfinite(n["sx"])
        assert math.isfinite(n["sy"])
        assert math.isfinite(n["sz"])

    # Screen-safe masking: secret node locked, inline API key scrubbed on outbound copy
    payload_str = json.dumps(data)
    assert RAW_GEMINI_KEY not in payload_str
    assert RAW_SECRET_TOKEN not in payload_str

    sec_node = next(n for n in data["nodes"] if n["id"] == ids["secret_id"])
    assert sec_node["sensitivity"] == "secret"
    assert "LOCKED BY POLICY" in sec_node["summary"]

    # Confirm local SQLite was NOT mutated
    db_sec = db.query(KBNode).filter(KBNode.id == ids["secret_id"]).first()
    db_dec = db.query(KBNode).filter(KBNode.id == ids["new_dec_id"]).first()
    assert db_sec is not None and RAW_SECRET_TOKEN in db_sec.summary
    assert db_dec is not None and RAW_GEMINI_KEY in db_dec.summary


def test_get_brain_graph_node_detail_edges_supersedes_and_episodes(
    client: TestClient, db: Session
) -> None:
    """GET /api/brain/graph/node/{id} returns edges, SUPERSEDES lineage, and scrubbed origin episodes."""
    ids = _seed_sample_graph(db)

    resp = client.get(f"/api/brain/graph/node/{ids['new_dec_id']}")
    assert resp.status_code == 200
    detail = resp.json()

    assert detail["id"] == ids["new_dec_id"]
    assert RAW_GEMINI_KEY not in json.dumps(detail)
    assert len(detail["outgoing_edges"]) >= 1
    assert any(h["previous_title"] == "Voice model: gemini-3.8-live" for h in detail["history"])
    assert len(detail["episodes"]) >= 1


def test_get_brain_graph_search_and_telemetry(client: TestClient, db: Session) -> None:
    """Search returns ranked matches + highlight IDs; telemetry returns full Observatory stats."""
    ids = _seed_sample_graph(db)

    s_resp = client.get("/api/brain/graph/search?q=gemini-4-live+voice&project=IRIS")
    assert s_resp.status_code == 200
    s_data = s_resp.json()
    assert len(s_data["matches"]) >= 1
    assert ids["new_dec_id"] in s_data["highlight_node_ids"]
    assert RAW_GEMINI_KEY not in json.dumps(s_data)
    assert RAW_SECRET_TOKEN not in json.dumps(s_data)

    t_resp = client.get("/api/brain/graph/telemetry")
    assert t_resp.status_code == 200
    t_data = t_resp.json()
    assert t_data["ontology_counts"]["nodes_by_class"].get("project", 0) >= 1
    assert t_data["stream_counts"].get("mcp_checkpoint", 0) >= 1
    assert len(t_data["sync_cursors"]) >= 1
    assert len(t_data["pending_handoffs"]) >= 1
    assert len(t_data["recent_checkpoints"]) >= 1
    assert len(t_data["recent_audit"]) >= 1
    assert t_data["db_status"]["total_nodes"] >= 5
    assert RAW_SECRET_TOKEN not in json.dumps(t_data)
