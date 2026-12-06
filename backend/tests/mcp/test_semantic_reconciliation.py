"""Phase 7.2 tests: 3-stage semantic reconciliation (NOOP/MERGE/UPDATE/ADD), source authority,
sleeping/tentative lifecycle states, and direct curation APIs (PATCH / merge).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Generator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

import app.models  # noqa: F401
from app.api.routes.brain import router as brain_router
from app.core.database import Base, get_db
from app.mcp.ingestion import IngestEnvelope, OntologyIngestionPipeline
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
from app.mcp.policy import ContextPolicyEngine
from app.mcp.service import IrisBrainService
from app.models.knowledge_brain import KBEdge, KBEpisode, KBNode


@pytest.fixture()
def db_and_client(tmp_path: Path) -> Generator[tuple[Session, TestClient], None, None]:
    db_file = tmp_path / "phase72_reconcile.db"
    eng = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(eng, "connect")
    def _pragmas(dbapi_connection, _connection_record):  # noqa: ANN001
        cur = dbapi_connection.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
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
    SessionLocal = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)
    db = SessionLocal()

    app = FastAPI()
    app.include_router(brain_router, prefix="/api")

    def _override_get_db() -> Generator[Session, None, None]:
        s = SessionLocal()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _override_get_db
    client = TestClient(app)
    try:
        yield db, client
    finally:
        db.close()
        eng.dispose()


def _make_pipeline() -> OntologyIngestionPipeline:
    return OntologyIngestionPipeline(
        organizer=KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False)),
        policy=ContextPolicyEngine(),
    )


def test_multi_source_noop_deduplicates_and_links_both_episodes(db_and_client) -> None:
    """Near-identical fact from antigravity + chatgpt_browser -> NOOP, 1 node, both episodes linked."""
    db, _ = db_and_client
    pipe = _make_pipeline()

    r1 = pipe.ingest(
        db,
        IngestEnvelope(
            source_type="mcp_memory",
            source_client="antigravity",
            raw_content="NEXUS uses SQLite WAL for local marketing intelligence storage.",
            project_hint="NEXUS",
            structured_nodes=[
                {
                    "temp_id": "f1",
                    "node_type": "fact",
                    "title": "NEXUS local storage engine",
                    "summary": "NEXUS uses SQLite WAL for local marketing intelligence storage.",
                }
            ],
            structured_edges=[
                {"source_key": "f1", "target_key": "project:nexus", "relation_type": "BELONGS_TO"}
            ],
        ),
    )
    db.commit()
    assert r1.reconciliation_stats["added"] == 1

    # Near-duplicate phrasing from chatgpt_browser
    r2 = pipe.ingest(
        db,
        IngestEnvelope(
            source_type="browser_capture",
            source_client="chatgpt_browser",
            raw_content="NEXUS uses SQLite WAL for local marketing intelligence storage.",
            project_hint="NEXUS",
            structured_nodes=[
                {
                    "temp_id": "f2",
                    "node_type": "fact",
                    "title": "NEXUS local storage engine",
                    "summary": "NEXUS uses SQLite WAL for local marketing intelligence storage.",
                }
            ],
            structured_edges=[
                {"source_key": "f2", "target_key": "project:nexus", "relation_type": "BELONGS_TO"}
            ],
        ),
    )
    db.commit()

    assert r2.reconciliation_stats["noop"] == 1
    assert r2.reconciliation_stats["added"] == 0

    fact_nodes = db.query(KBNode).filter(KBNode.node_type == "fact", KBNode.status != "archived").all()
    assert len(fact_nodes) == 1
    node = fact_nodes[0]
    attrs = json.loads(node.attributes_json or "{}")
    assert "antigravity" in attrs.get("sources", [])
    assert "chatgpt_browser" in attrs.get("sources", [])

    # Both episodes link to the same surviving node
    ep1 = db.query(KBEpisode).filter(KBEpisode.id == r1.episode_id).first()
    ep2 = db.query(KBEpisode).filter(KBEpisode.id == r2.episode_id).first()
    assert ep1 is not None and node.id in json.loads(ep1.linked_node_ids_json)
    assert ep2 is not None and node.id in json.loads(ep2.linked_node_ids_json)


def test_multi_source_merge_combines_rationale_and_codebase_spec_with_history(db_and_client) -> None:
    """ChatGPT product rationale + Antigravity codebase detail -> MERGE into 1 enriched node + history."""
    db, client = db_and_client
    pipe = _make_pipeline()

    # 1. Product purpose from chatgpt_browser
    r1 = pipe.ingest(
        db,
        IngestEnvelope(
            source_type="browser_capture",
            source_client="chatgpt_browser",
            raw_content="NEXUS Attribution Engine tracks competitor pricing and campaign attribution for D2C brands.",
            project_hint="NEXUS",
            structured_nodes=[
                {
                    "temp_id": "f1",
                    "node_type": "fact",
                    "title": "NEXUS Attribution Engine",
                    "summary": "NEXUS Attribution Engine tracks competitor pricing and campaign attribution for D2C brands.",
                }
            ],
            structured_edges=[
                {"source_key": "f1", "target_key": "project:nexus", "relation_type": "BELONGS_TO"}
            ],
        ),
    )
    db.commit()
    assert r1.reconciliation_stats["added"] == 1

    # 2. Complementary codebase/module detail from antigravity MCP (also test mocked llm_merge_fn with secret scrubbing)
    seen_prompt_copies: list[tuple[str, str]] = []
    secret_key = "sk-proj-TransientSecretKey99887766554433"

    def _mock_llm_merge(existing_copy: str, incoming_copy: str) -> str:
        seen_prompt_copies.append((existing_copy, incoming_copy))
        return (
            "NEXUS Attribution Engine tracks competitor pricing and campaign attribution for D2C brands. "
            "It is implemented in backend/nexus/attribution.py using DuckDB workers."
        )

    r2 = pipe.ingest(
        db,
        IngestEnvelope(
            source_type="mcp_memory",
            source_client="antigravity",
            raw_content=(
                "NEXUS Attribution Engine is implemented in backend/nexus/attribution.py "
                f"using DuckDB workers (local test key {secret_key})."
            ),
            project_hint="NEXUS",
            structured_nodes=[
                {
                    "temp_id": "f2",
                    "node_type": "fact",
                    "title": "NEXUS Attribution Engine",
                    "summary": (
                        "NEXUS Attribution Engine is implemented in backend/nexus/attribution.py "
                        f"using DuckDB workers (local test key {secret_key})."
                    ),
                }
            ],
            structured_edges=[
                {"source_key": "f2", "target_key": "project:nexus", "relation_type": "BELONGS_TO"}
            ],
            llm_merge_fn=_mock_llm_merge,
        ),
    )
    db.commit()

    assert r2.reconciliation_stats["merged"] == 1
    assert len(seen_prompt_copies) == 1
    assert secret_key not in seen_prompt_copies[0][1]  # scrubbed on transient outbound prompt copy

    # Raw episode remains 100% lossless in SQLite
    ep2 = db.query(KBEpisode).filter(KBEpisode.id == r2.episode_id).first()
    assert ep2 is not None and secret_key in ep2.raw_content

    facts = db.query(KBNode).filter(KBNode.node_type == "fact", KBNode.status != "archived").all()
    assert len(facts) == 1
    merged = facts[0]
    assert "D2C brands" in merged.summary
    assert "backend/nexus/attribution.py" in merged.summary

    attrs = json.loads(merged.attributes_json or "{}")
    assert len(attrs.get("history", [])) >= 1
    assert "D2C brands" in attrs["history"][-1]["previous_summary"]
    assert "chatgpt_browser" in attrs.get("sources", [])
    assert "antigravity" in attrs.get("sources", [])

    # Inspector API exposes both sources cleanly
    resp = client.get(f"/api/brain/graph/node/{merged.id}")
    assert resp.status_code == 200
    detail = resp.json()
    assert "chatgpt_browser" in detail["sources"]
    assert "antigravity" in detail["sources"]


def test_source_authority_protects_codebase_spec_and_allows_iris_intent_update(db_and_client) -> None:
    """browser_capture cannot overwrite verified antigravity codebase spec; iris_chat updates intent cleanly."""
    db, _ = db_and_client
    pipe = _make_pipeline()

    # 1. Verified codebase spec from antigravity
    pipe.ingest(
        db,
        IngestEnvelope(
            source_type="mcp_checkpoint",
            source_client="antigravity",
            raw_content="NEXUS worker pipeline is implemented in backend/nexus/worker.py using SQLite WAL.",
            project_hint="NEXUS",
            structured_nodes=[
                {
                    "temp_id": "spec1",
                    "node_type": "fact",
                    "topic_key": "nexus_worker_pipeline",
                    "title": "NEXUS worker pipeline",
                    "summary": "Implemented in backend/nexus/worker.py using SQLite WAL.",
                }
            ],
            structured_edges=[
                {"source_key": "spec1", "target_key": "project:nexus", "relation_type": "BELONGS_TO"}
            ],
        ),
    )
    db.commit()

    # 2. Conflicting lower-authority browser_capture MUST NOT overwrite verified antigravity codebase spec
    r_browser = pipe.ingest(
        db,
        IngestEnvelope(
            source_type="browser_capture",
            source_client="chatgpt_browser",
            raw_content="NEXUS worker pipeline switched from SQLite WAL to Redis queues in backend/nexus/worker.py.",
            project_hint="NEXUS",
            structured_nodes=[
                {
                    "temp_id": "spec2",
                    "node_type": "fact",
                    "topic_key": "nexus_worker_pipeline",
                    "title": "NEXUS worker pipeline (Redis)",
                    "summary": "Switched from SQLite WAL to Redis queues for distributed fanout.",
                }
            ],
            structured_edges=[
                {"source_key": "spec2", "target_key": "project:nexus", "relation_type": "BELONGS_TO"}
            ],
        ),
    )
    db.commit()

    assert r_browser.reconciliation_stats["updated"] == 0
    assert r_browser.reconciliation_stats["merged"] == 1
    spec_node = db.query(KBNode).filter(KBNode.node_type == "fact", KBNode.status != "archived").first()
    assert spec_node is not None
    assert spec_node.source_client == "antigravity"
    assert spec_node.title == "NEXUS worker pipeline"
    assert "Implemented in backend/nexus/worker.py using SQLite WAL." in spec_node.summary

    # 3. Lifecycle/intent preference from browser_capture updated cleanly by higher-authority iris_voice
    pipe.ingest(
        db,
        IngestEnvelope(
            source_type="browser_capture",
            source_client="chatgpt_browser",
            raw_content="Company brand name preference is Marketory.",
            project_hint="NEXUS",
            structured_nodes=[
                {
                    "temp_id": "pref1",
                    "node_type": "preference",
                    "topic_key": "company_brand_name",
                    "title": "Company brand name: Marketory",
                    "summary": "Company brand name preference is Marketory.",
                }
            ],
            structured_edges=[
                {"source_key": "pref1", "target_key": "project:nexus", "relation_type": "BELONGS_TO"}
            ],
        ),
    )
    db.commit()

    r_voice = pipe.ingest(
        db,
        IngestEnvelope(
            source_type="iris_voice",
            source_client="iris_voice",
            raw_content="Company brand name is unfinalized; dropped Marketory as final name.",
            project_hint="NEXUS",
            structured_nodes=[
                {
                    "temp_id": "pref2",
                    "node_type": "preference",
                    "topic_key": "company_brand_name",
                    "title": "Company brand name: unfinalized",
                    "summary": "Company brand name is unfinalized; dropped Marketory as final name.",
                }
            ],
            structured_edges=[
                {"source_key": "pref2", "target_key": "project:nexus", "relation_type": "BELONGS_TO"}
            ],
        ),
    )
    db.commit()

    assert r_voice.reconciliation_stats["updated"] == 1
    pref_node = db.query(KBNode).filter(KBNode.node_type == "preference", KBNode.status != "archived").first()
    assert pref_node is not None
    assert pref_node.title == "Company brand name: unfinalized"
    assert pref_node.source_client == "iris_voice"
    assert len(json.loads(pref_node.attributes_json)["history"]) >= 1


def test_sleeping_and_tentative_lifecycle_and_curation_endpoints(db_and_client) -> None:
    """Sleeping project omitted from default context pack, recalled on search/explicit project; PATCH & merge scrub secrets."""
    db, client = db_and_client
    pipe = _make_pipeline()
    svc = IrisBrainService(organizer=pipe.organizer, policy=pipe.policy, pipeline=pipe)

    # Active project IRIS + sleeping project NEXUS with durable marketing intelligence child
    svc.save_memory(
        db,
        content="IRIS is Kirtan's active local-first personal AI OS.",
        scope="IRIS",
        kind="fact",
        title="IRIS core mission",
        source_client="iris_chat",
    )
    nexus_fact = svc.save_memory(
        db,
        content="NEXUS marketing intelligence platform analyzes competitor ad creatives and pricing.",
        scope="NEXUS",
        kind="fact",
        title="NEXUS marketing intelligence architecture",
        source_client="antigravity",
    )
    svc.curate_knowledge(
        db,
        node_id_or_key="project:nexus",
        action="set_status",
        status="sleeping",
        reason="Paused active outreach; keep for product/codebase reference",
        source_client="iris_chat",
    )

    # 1. Default global context pack (project=None) omits sleeping NEXUS
    global_pack = svc.get_context_pack(db, client_id="antigravity", project=None)
    assert global_pack["policy"]["allowed"] is True
    active_keys = {p["canonical_key"] for p in global_pack.get("active_projects", [])}
    assert "project:iris" in active_keys
    assert "project:nexus" not in active_keys
    assert "project:nexus" in global_pack.get("sleeping_projects_omitted", [])

    # 2. Explicit get_context_pack(project="nexus") recalls sleeping NEXUS with [SLEEPING PROJECT — REFERENCE]
    nexus_pack = svc.get_context_pack(db, client_id="antigravity", project="nexus")
    assert nexus_pack["policy"]["allowed"] is True
    assert nexus_pack["sleeping_reference"] is True
    assert "[SLEEPING" in nexus_pack["project"].get("lifecycle_flag", "")

    # 3. search_knowledge("NEXUS marketing intelligence") recalls sleeping NEXUS with [SLEEPING PROJECT — REFERENCE]
    search_res = svc.search_knowledge(
        db,
        client_id="antigravity",
        query="NEXUS marketing intelligence",
        limit=8,
    )
    assert search_res["policy"]["allowed"] is True
    matched_titles = [n["title"] for n in search_res["nodes"]]
    assert any("NEXUS" in t for t in matched_titles)
    sleeping_flagged = [
        n for n in search_res["nodes"] if "[SLEEPING" in str(n.get("lifecycle_flag") or "")
    ]
    assert len(sleeping_flagged) >= 1

    # 4. Graph API include_sleeping toggle
    g_with = client.get("/api/brain/graph?include_sleeping=true").json()
    assert any(n["canonical_key"] == "project:nexus" and n["status"] == "sleeping" for n in g_with["nodes"])
    g_without = client.get("/api/brain/graph?include_sleeping=false").json()
    assert not any(n["canonical_key"] == "project:nexus" for n in g_without["nodes"])

    # 5. PATCH /api/brain/graph/node/{id} updates status to tentative + preserves screen-safe secret scrubbing
    secret_tok = "AIzaSyA11223344556677889900aabbccddeeff"
    patch_resp = client.patch(
        f"/api/brain/graph/node/{nexus_fact['node_id']}",
        json={
            "title": "NEXUS marketing intelligence (tentative)",
            "summary": f"Marketing intelligence reference note with accidental key {secret_tok}",
            "status": "tentative",
            "reason": "Testing inline curation",
        },
    )
    assert patch_resp.status_code == 200
    patched = patch_resp.json()
    assert patched["ok"] is True
    assert patched["node"]["status"] == "tentative"
    assert secret_tok not in patched["node"]["summary"]
    assert "[REDACTED:" in patched["node"]["summary"]
    assert len(patched["node"]["history"]) >= 1

    # 6. POST /api/brain/graph/node/{id}/merge merges duplicate cleanly & archives source
    dup = svc.save_memory(
        db,
        content="NEXUS competitor pricing tracker covers Shopify storefronts.",
        scope="IRIS",
        kind="fact",
        title="NEXUS pricing tracker duplicate",
        source_client="chatgpt_browser",
    )
    merge_resp = client.post(
        f"/api/brain/graph/node/{dup['node_id']}/merge",
        json={"target_node_id": nexus_fact["node_id"], "reason": "Consolidate NEXUS notes"},
    )
    assert merge_resp.status_code == 200
    merged_data = merge_resp.json()
    assert merged_data["ok"] is True
    assert "Shopify storefronts" in merged_data["target_node"]["summary"]
    assert secret_tok not in merged_data["target_node"]["summary"]

    db.expire_all()
    archived_dup = db.query(KBNode).filter(KBNode.id == dup["node_id"]).first()
    assert archived_dup is not None and archived_dup.status == "archived"
