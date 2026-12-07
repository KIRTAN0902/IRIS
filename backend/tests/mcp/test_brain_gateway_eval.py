"""Deterministic Offline Golden Retrieval, Noise-Gate & Deduplication Benchmark for BrainGateway.

Covers 34 labeled cases on isolated ``tmp_path`` SQLite databases with zero live API quota:
1. Intent Routing Accuracy & Recall@5 across all 6 intents (18 golden queries)
2. Lifecycle & Leak Guardrails: archived zero-leak, sleeping omission/reference tagging, tentative, secrets (5 cases)
3. Pre-Dedup Layer 1 Noise Gate & Cross-Project Bridge Dedup (6 cases)
4. 4-Way Reconciliation Precision (ADD/NOOP/MERGE/UPDATE) + L2 Norm & Atomic FTS5 Sync (5 cases)
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.mcp.gateway import (
    BrainGateway,
    INTENT_EXACT_IDENTIFIER,
    INTENT_EXECUTION_STATUS,
    INTENT_PROJECT_BRIEF,
    INTENT_RELATIONAL_BRIDGE,
    INTENT_SEMANTIC_RECALL,
    INTENT_TEMPORAL_HISTORY,
    filter_layer1_noise,
)
from app.mcp.ingestion import IngestEnvelope, OntologyIngestionPipeline
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
from app.mcp.policy import ContextPolicyEngine
from app.models.knowledge_brain import KBEdge, KBEpisode, KBNode, MCPSyncCursor


@pytest.fixture()
def gateway_env(tmp_path: Path):
    """Create an isolated tmp_path SQLite DB seeded with a realistic multi-project IRIS Brain graph."""
    db_file = tmp_path / "gateway_eval.db"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = SessionLocal()

    organizer = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    policy = ContextPolicyEngine()
    pipeline = OntologyIngestionPipeline(organizer=organizer, policy=policy)
    gateway = BrainGateway(organizer=organizer, policy=policy, pipeline=pipeline)

    t0 = datetime(2026, 10, 1, 10, 0, 0)

    # --- Tier 1 Project Hubs ---
    iris = organizer.resolve_or_create_node(
        db, "project", "IRIS", canonical_key="project:iris",
        summary="Local-first personal AI OS with unified knowledge graph and MCP brain.",
        importance=0.95, status="active", source_client="antigravity",
    )
    netr = organizer.resolve_or_create_node(
        db, "project", "NETR", canonical_key="project:netr",
        summary="Legal intelligence and evidence verification workspace for Indian statutes.",
        importance=0.90, status="active", source_client="antigravity",
    )
    nexus = organizer.resolve_or_create_node(
        db, "project", "NEXUS", canonical_key="project:nexus",
        summary="Multi-agent context mesh for autonomous workflow coordination.",
        importance=0.88, status="active", source_client="antigravity",
    )
    marketory = organizer.resolve_or_create_node(
        db, "project", "Marketory", canonical_key="project:marketory",
        summary="Paused marketing automation SaaS prototype kept for reference.",
        importance=0.70, status="sleeping", source_client="iris_chat",
    )

    # --- Shared Tier 2 Tech & Concept Bridge Nodes ---
    tech_vec = organizer.resolve_or_create_node(
        db, "tech", "sqlite-vec", canonical_key="tech:sqlite-vec",
        summary="Local SQLite vector similarity extension using vec_distance_cosine.",
        importance=0.82, source_client="antigravity",
    )
    tech_fastapi = organizer.resolve_or_create_node(
        db, "tech", "FastAPI", canonical_key="tech:fastapi",
        summary="High-performance Python ASGI backend framework.",
        importance=0.80, source_client="antigravity",
    )
    concept_hybrid = organizer.resolve_or_create_node(
        db, "concept", "Hybrid Vector Search", canonical_key="concept:hybrid-vector-search",
        summary="Combines FTS5 BM25 lexical search with cosine vector retrieval via RRF.",
        importance=0.80, source_client="antigravity",
    )

    organizer.link_nodes(db, iris.id, tech_vec.id, "USES_TECH")
    organizer.link_nodes(db, netr.id, tech_vec.id, "USES_TECH")
    organizer.link_nodes(db, iris.id, tech_fastapi.id, "USES_TECH")
    organizer.link_nodes(db, netr.id, tech_fastapi.id, "USES_TECH")
    organizer.link_nodes(db, iris.id, concept_hybrid.id, "APPLIES_CONCEPT")
    organizer.link_nodes(db, nexus.id, concept_hybrid.id, "APPLIES_CONCEPT")

    # --- Layer 1 Decisions, Facts & Knowledge ---
    # 1. Temporal history node: voice model upgraded from gemini-3.8-live -> gemini-4-live
    voice_dec = organizer.resolve_or_create_node(
        db, "decision", "IRIS Voice Model", canonical_key="decision:iris-voice-model",
        summary="IRIS initially used gemini-3.8-live for realtime voice sessions.",
        attributes={"topic_key": "voice-model"},
        importance=0.90, source_client="antigravity",
    )
    organizer.link_nodes(db, voice_dec.id, iris.id, "DECIDED_FOR")
    organizer.update_node_in_place_with_history(
        db,
        voice_dec,
        "IRIS Voice Model: gemini-4-live",
        "Upgraded IRIS realtime voice pipeline to gemini-4-live for lower latency and barge-in stability.",
        source_client="antigravity",
        timestamp=t0 + timedelta(days=10),
        reason="Switched from gemini-3.8-live to gemini-4-live for lower latency",
    )

    # 2. Temporal history on sleeping project Marketory (why did we drop Marketory?)
    organizer.update_node_in_place_with_history(
        db,
        marketory,
        "Marketory",
        "Paused Marketory to focus full engineering bandwidth on IRIS and NETR.",
        source_client="iris_chat",
        timestamp=t0 + timedelta(days=15),
        reason="Dropped active Marketory sprint to prioritize IRIS Brain",
        new_status="sleeping",
    )
    marketory_fact = organizer.resolve_or_create_node(
        db, "fact", "Marketory Pricing Funnel", canonical_key="fact:marketory-pricing-funnel",
        summary="Marketory used a freemium self-serve onboarding funnel with Stripe webhooks.",
        importance=0.65, status="active", source_client="iris_chat",
    )
    organizer.link_nodes(db, marketory_fact.id, marketory.id, "BELONGS_TO")

    # 3. Exact identifier nodes: BSA 63(4)(c), backend/app/mcp/gateway.py, kb_nodes_fts
    bsa_node = organizer.resolve_or_create_node(
        db, "knowledge", "BSA 63(4)(c) Electronic Evidence Certificate",
        canonical_key="knowledge:netr-bsa-63-4-c",
        summary="Section BSA 63(4)(c) requires a signed hash certificate for admissible electronic records in NETR.",
        importance=0.88, source_client="antigravity",
    )
    organizer.link_nodes(db, bsa_node.id, netr.id, "BELONGS_TO")

    gw_spec = organizer.resolve_or_create_node(
        db, "knowledge", "Gateway Module backend/app/mcp/gateway.py",
        canonical_key="knowledge:iris-gateway-module",
        summary="Central BrainGateway module at backend/app/mcp/gateway.py enforcing kb_nodes_fts and RRF.",
        importance=0.85, source_client="antigravity",
    )
    organizer.link_nodes(db, gw_spec.id, iris.id, "BELONGS_TO")

    # 4. Semantic recall nodes (how-to / conceptual)
    overlap_node = organizer.resolve_or_create_node(
        db, "knowledge", "Multi-Source Overlap Reconciliation",
        canonical_key="knowledge:iris-multi-source-overlap",
        summary="Multi-source overlap is handled via 3-stage cosine candidate search, authority ranking, and 4-way NOOP/MERGE/UPDATE/ADD reconciliation.",
        importance=0.87, source_client="antigravity",
    )
    organizer.link_nodes(db, overlap_node.id, iris.id, "BELONGS_TO")

    nexus_arch = organizer.resolve_or_create_node(
        db, "decision", "NEXUS Event Mesh Topology",
        canonical_key="decision:nexus-event-mesh",
        summary="NEXUS uses an asynchronous pub-sub context mesh with deterministic replay logs.",
        importance=0.86, source_client="antigravity",
    )
    organizer.link_nodes(db, nexus_arch.id, nexus.id, "DECIDED_FOR")

    # 5. Tentative node
    tentative_dec = organizer.resolve_or_create_node(
        db, "decision", "NEXUS Rust Worker Prototype",
        canonical_key="decision:nexus-rust-worker",
        summary="Tentative plan to evaluate a Rust worker pool for NEXUS background indexing.",
        importance=0.60, status="tentative", source_client="iris_chat",
    )
    organizer.link_nodes(db, tentative_dec.id, nexus.id, "DECIDED_FOR")

    # 6. Archived node (must NEVER leak into normal queries)
    archived_node = organizer.resolve_or_create_node(
        db, "fact", "Archived Legacy MongoDB Cluster",
        canonical_key="fact:archived-legacy-mongodb",
        summary="Deprecated MongoDB cluster ZQ-9999 that was permanently archived and removed.",
        importance=0.50, status="archived", source_client="iris_chat",
    )
    organizer.link_nodes(db, archived_node.id, iris.id, "BELONGS_TO")

    # 7. Secret node (must be withheld unless include_secrets=True)
    secret_node = organizer.resolve_or_create_node(
        db, "fact", "IRIS Production API Key",
        canonical_key="fact:iris-prod-api-key",
        summary="Production bearer token sk-secret-eval-token-99887766 for external sync.",
        sensitivity="secret", importance=0.90, status="active", source_client="iris_chat",
    )
    organizer.link_nodes(db, secret_node.id, iris.id, "BELONGS_TO")

    # --- Layer 2 Execution Nodes & Sync Cursors ---
    ho_node = organizer.resolve_or_create_node(
        db, "handoff", "Handoff: Wire BrainGateway into MCP",
        canonical_key="handoff:iris-wire-gateway",
        summary="Pending handoff to consolidate retrieval behind BrainGateway.",
        importance=0.90, status="pending", source_client="antigravity",
    )
    organizer.link_nodes(db, ho_node.id, iris.id, "BELONGS_TO")

    task_node = organizer.resolve_or_create_node(
        db, "task", "Benchmark Intent Routing Recall@5",
        canonical_key="task:iris-benchmark-routing",
        summary="Open task to verify 100% Recall@5 across all 6 BrainGateway intents.",
        importance=0.85, status="active", source_client="antigravity",
    )
    organizer.link_nodes(db, task_node.id, iris.id, "TARGETS")

    cp_node = organizer.resolve_or_create_node(
        db, "checkpoint", "Checkpoint: Phase 7.4 Gateway Refactor",
        canonical_key="checkpoint:iris-phase74",
        summary="Completed initial BrainGateway scaffold and unit checks.",
        importance=0.75, status="active", source_client="antigravity",
    )
    organizer.link_nodes(db, cp_node.id, iris.id, "BELONGS_TO")

    db.add(
        MCPSyncCursor(
            client_id="antigravity",
            project_key="project:iris",
            last_episode_id=42,
            updated_at=t0 + timedelta(days=20),
        )
    )
    db.commit()

    yield db, gateway, organizer

    db.close()
    engine.dispose()


# ===========================================================================
# 1. Intent Routing Accuracy & Recall@5 (18 Labeled Golden Queries — All 6 Intents)
# ===========================================================================

GOLDEN_INTENT_CASES = [
    # project_brief (3 cases)
    ("provide the nexus context", None, INTENT_PROJECT_BRIEF, "project_brief_hub_lookup", "project:nexus"),
    ("brief me on netr", None, INTENT_PROJECT_BRIEF, "project_brief_hub_lookup", "project:netr"),
    ("active workspace overview", None, INTENT_PROJECT_BRIEF, "project_brief_hub_lookup", "project:iris"),
    # exact_identifier (4 cases)
    ("BSA 63(4)(c)", None, INTENT_EXACT_IDENTIFIER, "fts5_exact_identifier", "knowledge:netr-bsa-63-4-c"),
    ("gemini-3.8-live", None, INTENT_EXACT_IDENTIFIER, "fts5_exact_identifier", "decision:iris-voice-model"),
    ("sqlite-vec", None, INTENT_EXACT_IDENTIFIER, "fts5_exact_identifier", "tech:sqlite-vec"),
    ("backend/app/mcp/gateway.py", None, INTENT_EXACT_IDENTIFIER, "fts5_exact_identifier", "knowledge:iris-gateway-module"),
    # temporal_history (3 cases)
    ("what did we use before gemini-4?", None, INTENT_TEMPORAL_HISTORY, "temporal_history_projection", "decision:iris-voice-model"),
    ("why did we drop Marketory?", None, INTENT_TEMPORAL_HISTORY, "temporal_history_projection", "project:marketory"),
    ("history of IRIS voice model", None, INTENT_TEMPORAL_HISTORY, "temporal_history_projection", "decision:iris-voice-model"),
    # relational_bridge (3 cases)
    ("what tech do IRIS and NETR share?", None, INTENT_RELATIONAL_BRIDGE, "relational_bridge_traversal", "tech:sqlite-vec"),
    ("which projects use FastAPI?", None, INTENT_RELATIONAL_BRIDGE, "relational_bridge_traversal", "tech:fastapi"),
    ("what concepts do IRIS and NEXUS share?", None, INTENT_RELATIONAL_BRIDGE, "relational_bridge_traversal", "concept:hybrid-vector-search"),
    # execution_status (3 cases)
    ("what handoffs or tasks are open?", None, INTENT_EXECUTION_STATUS, "execution_layer2_status", "handoff:iris-wire-gateway"),
    ("show pending handoffs for IRIS", None, INTENT_EXECUTION_STATUS, "execution_layer2_status", "handoff:iris-wire-gateway"),
    ("latest checkpoints and open tasks", None, INTENT_EXECUTION_STATUS, "execution_layer2_status", "task:iris-benchmark-routing"),
    # semantic_recall (2 cases)
    ("how did I handle multi-source overlap?", None, INTENT_SEMANTIC_RECALL, "rrf_hybrid_semantic_recall", "knowledge:iris-multi-source-overlap"),
    ("explain the asynchronous pub-sub context mesh topology", None, INTENT_SEMANTIC_RECALL, "rrf_hybrid_semantic_recall", "decision:nexus-event-mesh"),
]


@pytest.mark.parametrize(
    "query_text,proj_key,expected_intent,expected_strategy,expected_key",
    GOLDEN_INTENT_CASES,
)
def test_golden_intent_routing_and_recall_at_5(
    gateway_env,
    query_text: str,
    proj_key: str | None,
    expected_intent: str,
    expected_strategy: str,
    expected_key: str,
) -> None:
    db, gateway, _org = gateway_env
    res = gateway.query(db, query_text, project_key=proj_key, limit=5)

    assert res.intent == expected_intent
    assert res.diagnostics["strategy_used"] == expected_strategy
    assert res.diagnostics["latency_ms"] >= 0.0

    top5_keys = [n["canonical_key"] for n in res.nodes[:5]]
    assert expected_key in top5_keys, f"Recall@5 miss for '{query_text}': got {top5_keys}"

    # Zero archived nodes ever leaked across all 18 golden queries
    assert all(n["status"] != "archived" for n in res.nodes)

    if expected_intent == INTENT_TEMPORAL_HISTORY:
        assert len(res.history_entries) >= 1
        # Verify chronological ordering of projected history entries
        timestamps = [str(h.get("replaced_at") or "") for h in res.history_entries]
        assert timestamps == sorted(timestamps)

    if expected_intent == INTENT_EXECUTION_STATUS:
        assert len(res.diagnostics.get("sync_cursors") or []) >= 1
        assert res.diagnostics["sync_cursors"][0]["last_episode_id"] == 42


# ===========================================================================
# 2. Lifecycle & Leak Guardrails (5 Cases)
# ===========================================================================

def test_archived_nodes_never_leak_even_on_exact_query(gateway_env) -> None:
    db, gateway, _org = gateway_env
    for q in ("Archived Legacy MongoDB Cluster", "ZQ-9999", "how did we use MongoDB cluster?"):
        res = gateway.query(db, q, limit=8)
        keys = [n["canonical_key"] for n in res.nodes]
        assert "fact:archived-legacy-mongodb" not in keys
        assert all(n["status"] != "archived" for n in res.nodes)


def test_sleeping_project_omitted_from_global_brief(gateway_env) -> None:
    db, gateway, _org = gateway_env
    res = gateway.query(db, "active workspace overview", limit=10)
    assert res.intent == INTENT_PROJECT_BRIEF
    keys = [n["canonical_key"] for n in res.nodes]
    assert "project:marketory" not in keys
    assert "fact:marketory-pricing-funnel" not in keys
    assert "project:marketory" in res.diagnostics["sleeping_omitted"]


def test_sleeping_project_included_with_reference_tag_on_targeted_brief_and_semantic_recall(gateway_env) -> None:
    db, gateway, _org = gateway_env
    # Targeted project_brief
    res_brief = gateway.query(db, "provide the marketory context", limit=8)
    assert res_brief.intent == INTENT_PROJECT_BRIEF
    by_key = {n["canonical_key"]: n for n in res_brief.nodes}
    assert "project:marketory" in by_key
    assert by_key["project:marketory"]["lifecycle_flag"] == "[SLEEPING PROJECT — REFERENCE]"
    assert by_key["project:marketory"]["is_sleeping_reference"] is True
    assert "fact:marketory-pricing-funnel" in by_key
    assert by_key["fact:marketory-pricing-funnel"]["lifecycle_flag"] == "[SLEEPING PROJECT — REFERENCE]"

    # Semantic recall auto-includes sleeping reference with tag
    res_sem = gateway.query(db, "how did the freemium onboarding funnel with Stripe webhooks work?", limit=5)
    assert res_sem.intent == INTENT_SEMANTIC_RECALL
    sem_by_key = {n["canonical_key"]: n for n in res_sem.nodes}
    assert "fact:marketory-pricing-funnel" in sem_by_key
    assert sem_by_key["fact:marketory-pricing-funnel"]["lifecycle_flag"] == "[SLEEPING PROJECT — REFERENCE]"


def test_tentative_flag_preserved(gateway_env) -> None:
    db, gateway, _org = gateway_env
    res = gateway.query(db, "provide the nexus context", limit=10)
    by_key = {n["canonical_key"]: n for n in res.nodes}
    assert "decision:nexus-rust-worker" in by_key
    assert by_key["decision:nexus-rust-worker"]["lifecycle_flag"] == "[TENTATIVE]"
    assert by_key["decision:nexus-rust-worker"]["is_tentative"] is True


def test_secret_nodes_withheld_by_default(gateway_env) -> None:
    db, gateway, _org = gateway_env
    res = gateway.query(db, "what is the IRIS production API key bearer token?", limit=8, include_secrets=False)
    keys = [n["canonical_key"] for n in res.nodes]
    assert "fact:iris-prod-api-key" not in keys
    assert res.withheld_secrets_count >= 1


# ===========================================================================
# 3. Pre-Dedup Layer 1 Noise Gate & Cross-Project Bridge Dedup (6 Cases)
# ===========================================================================

@pytest.mark.parametrize(
    "noisy_text,expected_subreason",
    [
        ("yeah then what do you have regarding the marketory?", "interrogative_question"),
        ("Kirtan has a deep work block until 8 pm", "ephemeral_schedule_block"),
        ("ok sounds good", "conversational_filler"),
    ],
)
def test_noise_gate_rejects_non_durable_layer1_but_keeps_episode_provenance(
    gateway_env,
    noisy_text: str,
    expected_subreason: str,
) -> None:
    db, gateway, _org = gateway_env
    is_noise, reason = filter_layer1_noise("fact", noisy_text, noisy_text)
    assert is_noise is True
    assert reason == expected_subreason

    before_facts = db.query(KBNode).filter(KBNode.node_type == "fact").count()
    res = gateway.ingest(
        db,
        IngestEnvelope(
            source_type="iris_chat",
            source_client="iris_chat",
            raw_content=noisy_text,
            project_hint="IRIS",
            structured_nodes=[
                {"node_type": "fact", "title": noisy_text, "summary": noisy_text}
            ],
        ),
    )
    db.commit()

    after_facts = db.query(KBNode).filter(KBNode.node_type == "fact").count()
    assert after_facts == before_facts
    assert res.reconciliation_stats["filtered_noise"] == 1
    assert res.episode_id is not None
    # Raw provenance is preserved losslessly in kb_episodes
    ep = db.query(KBEpisode).filter(KBEpisode.id == res.episode_id).first()
    assert ep is not None and ep.raw_content == noisy_text


def test_noise_gate_allows_durable_layer1_fact(gateway_env) -> None:
    db, gateway, _org = gateway_env
    text_val = "IRIS enforces egress-only secret scrubbing while keeping local SQLite writes lossless."
    res = gateway.ingest(
        db,
        IngestEnvelope(
            source_type="mcp_memory",
            source_client="antigravity",
            raw_content=text_val,
            project_hint="IRIS",
            structured_nodes=[
                {"node_type": "fact", "title": "Egress-Only Secret Scrubbing", "summary": text_val}
            ],
        ),
    )
    db.commit()
    assert res.reconciliation_stats["filtered_noise"] == 0
    assert res.reconciliation_stats["added"] == 1


def test_cross_project_tech_bridge_dedup_links_single_canonical_node(gateway_env) -> None:
    db, gateway, _org = gateway_env
    # Ingest variant names for FastAPI and sqlite-vec under NEXUS (already linked to IRIS & NETR)
    res = gateway.ingest(
        db,
        IngestEnvelope(
            source_type="mcp_memory",
            source_client="antigravity",
            raw_content="NEXUS uses FastAPI framework and sqlite vec for local search.",
            project_hint="NEXUS",
            structured_nodes=[
                {"node_type": "tech", "title": "FastAPI framework", "summary": "FastAPI ASGI server"},
                {"node_type": "tech", "title": "sqlite vec", "summary": "sqlite-vec vector extension"},
            ],
        ),
    )
    db.commit()

    fastapi_nodes = db.query(KBNode).filter(KBNode.node_type == "tech", KBNode.title.ilike("%fastapi%")).all()
    vec_nodes = db.query(KBNode).filter(KBNode.node_type == "tech", KBNode.canonical_key == "tech:sqlite-vec").all()
    assert len(fastapi_nodes) == 1
    assert len(vec_nodes) == 1
    assert res.reconciliation_stats["noop"] >= 2

    # Verify NEXUS now shares both bridges with IRIS
    rel_res = gateway.query(db, "what tech do IRIS and NEXUS share?", limit=8)
    assert rel_res.intent == INTENT_RELATIONAL_BRIDGE
    shared_keys = {n["canonical_key"] for n in rel_res.nodes}
    assert "tech:fastapi" in shared_keys
    assert "tech:sqlite-vec" in shared_keys


def test_cross_project_concept_bridge_dedup(gateway_env) -> None:
    db, gateway, _org = gateway_env
    gateway.ingest(
        db,
        IngestEnvelope(
            source_type="mcp_memory",
            source_client="antigravity",
            raw_content="NETR applies hybrid vector search for legal case retrieval.",
            project_hint="NETR",
            structured_nodes=[
                {
                    "node_type": "concept",
                    "title": "Hybrid Vector Search",
                    "summary": "Hybrid vector retrieval combining FTS5 and cosine embeddings.",
                }
            ],
        ),
    )
    db.commit()
    concept_nodes = db.query(KBNode).filter(
        KBNode.node_type == "concept", KBNode.canonical_key == "concept:hybrid-vector-search"
    ).all()
    assert len(concept_nodes) == 1


# ===========================================================================
# 4. 4-Way Reconciliation Precision + L2 Normalization & Atomic FTS5 Sync (5 Cases)
# ===========================================================================

def _assert_unit_l2_and_fts_synced(db, node: KBNode) -> None:
    assert node.embedding_blob is not None
    vec = np.frombuffer(node.embedding_blob, dtype=np.float32)
    norm = float(np.linalg.norm(vec))
    assert abs(norm - 1.0) < 1e-4, f"Expected unit L2 norm, got {norm}"
    row = db.execute(
        text("SELECT title, summary FROM kb_nodes_fts WHERE node_id = :nid"),
        {"nid": node.id},
    ).fetchone()
    assert row is not None
    assert row[0] == node.title
    assert row[1] == (node.summary or "")


def test_reconciliation_add_with_unit_l2_and_atomic_fts(gateway_env) -> None:
    db, gateway, _org = gateway_env
    res = gateway.ingest(
        db,
        IngestEnvelope(
            source_type="mcp_memory",
            source_client="antigravity",
            raw_content="NEXUS enforces deterministic backpressure limits on worker queues.",
            project_hint="NEXUS",
            structured_nodes=[
                {
                    "node_type": "decision",
                    "title": "NEXUS Queue Backpressure",
                    "summary": "NEXUS enforces deterministic backpressure limits on worker queues.",
                    "topic_key": "queue-backpressure",
                }
            ],
        ),
    )
    db.commit()
    assert res.reconciliation_stats["added"] == 1
    nid = next(nid for k, nid in res.nodes_by_key.items() if k.startswith("decision:"))
    node = db.query(KBNode).filter(KBNode.id == nid).first()
    assert node is not None
    _assert_unit_l2_and_fts_synced(db, node)


def test_reconciliation_noop_on_duplicate_fact(gateway_env) -> None:
    db, gateway, _org = gateway_env
    stmt = "NETR validates SHA-256 checksums for every uploaded PDF exhibit."
    r1 = gateway.ingest(
        db,
        IngestEnvelope(
            source_type="mcp_memory",
            source_client="antigravity",
            raw_content=stmt,
            project_hint="NETR",
            structured_nodes=[{"node_type": "fact", "title": "NETR PDF Checksums", "summary": stmt}],
        ),
    )
    db.commit()
    assert r1.reconciliation_stats["added"] == 1

    r2 = gateway.ingest(
        db,
        IngestEnvelope(
            source_type="mcp_memory",
            source_client="iris_chat",
            raw_content=stmt,
            project_hint="NETR",
            structured_nodes=[{"node_type": "fact", "title": "NETR PDF Checksums", "summary": stmt}],
        ),
    )
    db.commit()
    assert r2.reconciliation_stats["noop"] == 1
    assert r2.reconciliation_stats["added"] == 0


def test_reconciliation_merge_complementary_details_atomically(gateway_env) -> None:
    db, gateway, _org = gateway_env
    r1 = gateway.ingest(
        db,
        IngestEnvelope(
            source_type="mcp_memory",
            source_client="antigravity",
            raw_content="NETR citation parser extracts section numbers from court orders.",
            project_hint="NETR",
            structured_nodes=[
                {
                    "node_type": "knowledge",
                    "title": "NETR Citation Parser",
                    "summary": "NETR citation parser extracts section numbers from court orders.",
                }
            ],
        ),
    )
    db.commit()
    assert r1.reconciliation_stats["added"] == 1

    r2 = gateway.ingest(
        db,
        IngestEnvelope(
            source_type="browser_capture",
            source_client="chatgpt_browser",
            raw_content="NETR citation parser also normalizes Supreme Court reporter volume codes.",
            project_hint="NETR",
            structured_nodes=[
                {
                    "node_type": "knowledge",
                    "title": "NETR Citation Parser",
                    "summary": "NETR citation parser also normalizes Supreme Court reporter volume codes.",
                }
            ],
        ),
    )
    db.commit()
    assert r2.reconciliation_stats["merged"] == 1
    nid = next(nid for k, nid in r2.nodes_by_key.items() if k.startswith("knowledge:"))
    node = db.query(KBNode).filter(KBNode.id == nid).first()
    assert node is not None
    assert "Supreme Court reporter" in (node.summary or "")
    _assert_unit_l2_and_fts_synced(db, node)


def test_reconciliation_update_in_place_records_history_and_syncs_fts(gateway_env) -> None:
    db, gateway, _org = gateway_env
    r1 = gateway.ingest(
        db,
        IngestEnvelope(
            source_type="mcp_memory",
            source_client="antigravity",
            raw_content="NETR uses OCR engine v1.0 for scanned FIR documents.",
            project_hint="NETR",
            structured_nodes=[
                {
                    "node_type": "decision",
                    "title": "NETR OCR Engine",
                    "summary": "NETR uses OCR engine v1.0 for scanned FIR documents.",
                    "topic_key": "ocr-engine",
                }
            ],
        ),
    )
    db.commit()
    assert r1.reconciliation_stats["added"] == 1

    r2 = gateway.ingest(
        db,
        IngestEnvelope(
            source_type="mcp_memory",
            source_client="antigravity",
            raw_content="Switched NETR to OCR engine v2.5 with table-layout preservation.",
            project_hint="NETR",
            structured_nodes=[
                {
                    "node_type": "decision",
                    "title": "NETR OCR Engine v2.5",
                    "summary": "Switched NETR to OCR engine v2.5 with table-layout preservation.",
                    "topic_key": "ocr-engine",
                }
            ],
        ),
    )
    db.commit()
    assert r2.reconciliation_stats["updated"] == 1
    nid = next(nid for k, nid in r2.nodes_by_key.items() if k.startswith("decision:"))
    node = db.query(KBNode).filter(KBNode.id == nid).first()
    assert node is not None
    _assert_unit_l2_and_fts_synced(db, node)

    # Temporal query immediately surfaces v1.0 history alongside v2.5 current truth
    hist_res = gateway.query(db, "what did we use before OCR engine v2.5?", limit=5)
    assert hist_res.intent == INTENT_TEMPORAL_HISTORY
    assert any("v1.0" in (h.get("previous_summary") or "") for h in hist_res.history_entries)


def test_project_scoped_dedup_isolates_facts_across_projects(gateway_env) -> None:
    db, gateway, _org = gateway_env
    # Identical topic_key under two different projects MUST NOT collide or merge across hubs
    r_iris = gateway.ingest(
        db,
        IngestEnvelope(
            source_type="mcp_memory",
            source_client="antigravity",
            raw_content="IRIS uses port 8000 for local backend API.",
            project_hint="IRIS",
            structured_nodes=[
                {
                    "node_type": "decision",
                    "title": "Local Backend Port",
                    "summary": "IRIS uses port 8000 for local backend API.",
                    "topic_key": "backend-port",
                }
            ],
        ),
    )
    r_nexus = gateway.ingest(
        db,
        IngestEnvelope(
            source_type="mcp_memory",
            source_client="antigravity",
            raw_content="NEXUS uses port 9100 for local backend API.",
            project_hint="NEXUS",
            structured_nodes=[
                {
                    "node_type": "decision",
                    "title": "Local Backend Port",
                    "summary": "NEXUS uses port 9100 for local backend API.",
                    "topic_key": "backend-port",
                }
            ],
        ),
    )
    db.commit()
    assert r_iris.reconciliation_stats["added"] == 1
    assert r_nexus.reconciliation_stats["added"] == 1
    iris_nid = next(nid for k, nid in r_iris.nodes_by_key.items() if k.startswith("decision:"))
    nexus_nid = next(nid for k, nid in r_nexus.nodes_by_key.items() if k.startswith("decision:"))
    assert iris_nid != nexus_nid
