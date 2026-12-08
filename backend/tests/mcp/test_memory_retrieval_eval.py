"""25-Question Golden Retrieval Eval Harness (deterministic offline tmp_path SQLite)."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.mcp.bridges import ensure_self_anchor
from app.mcp.gateway import BrainGateway
from app.mcp.librarian import LibrarianOrchestrator
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
from app.mcp.policy import ContextPolicyEngine
from app.models.knowledge_brain import ensure_kb_fts5


@pytest.fixture()
def eval_env(tmp_path: Path):
    db_file = tmp_path / "retrieval_eval.db"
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

    organizer = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    policy = ContextPolicyEngine()
    gateway = BrainGateway(organizer=organizer, policy=policy)
    librarian = LibrarianOrchestrator(organizer=organizer)

    kirtan = ensure_self_anchor(db, organizer)
    iris = librarian.create_shelf(db, kirtan, "IRIS", shelf_type="project")
    netr = librarian.create_shelf(db, kirtan, "NETR", shelf_type="project")
    nexus = organizer.resolve_or_create_node(
        db, "project", "NEXUS", canonical_key="project:nexus", status="sleeping",
        summary="Sleeping multi-agent orchestration prototype",
    )
    organizer.link_nodes(db, kirtan.id, nexus.id, "WORKS_ON")

    # Curated IRIS features + leaves
    voice = librarian.create_shelf(db, iris, "Voice Pipeline", shelf_type="feature")
    brain = librarian.create_shelf(db, iris, "Brain & Memory", shelf_type="feature")

    v1 = organizer.resolve_or_create_node(
        db, "decision", "AudioWorklet ring-buffer barge-in", canonical_key="decision:audioworklet-bargein",
        summary="Flush AudioWorklet ring-buffer immediately on VAD barge-in.",
    )
    organizer.link_nodes(db, voice.id, v1.id, "HAS_DECISION")
    v2 = organizer.resolve_or_create_node(
        db, "fact", "Kokoro local TTS synthesis", canonical_key="fact:kokoro-tts",
        summary="Kokoro 82M runs offline for IRIS speech synthesis.",
    )
    organizer.link_nodes(db, voice.id, v2.id, "HAS_FACT")

    b1 = organizer.resolve_or_create_node(
        db, "decision", "kb_memory_plans undo tokens", canonical_key="decision:kb-memory-plans",
        summary="Store reversible libundo-token snapshots in kb_memory_plans.",
    )
    organizer.link_nodes(db, brain.id, b1.id, "HAS_DECISION")
    b2 = organizer.resolve_or_create_node(
        db, "fact", "sqlite_vec_cosine FTS5 RRF", canonical_key="fact:sqlite-vec-rrf",
        summary="Hybrid retrieval fuses sqlite_vec_cosine and FTS5 BM25 via RRF.",
    )
    organizer.link_nodes(db, brain.id, b2.id, "HAS_FACT")

    # NETR leaves + exact identifier
    n1 = organizer.resolve_or_create_node(
        db, "fact", "BSA 63(4)(c) hash certificate", canonical_key="fact:bsa-63-4-c",
        summary="NETR generates SHA-256 chain-of-custody compliant with BSA 63(4)(c).",
    )
    organizer.link_nodes(db, netr.id, n1.id, "HAS_FACT")
    n2 = organizer.resolve_or_create_node(
        db, "decision", "YOLOv8 RTSP stream detector", canonical_key="decision:netr-yolo-rtsp",
        summary="NETR processes CCTV RTSP streams with YOLOv8 and OpenCV.",
    )
    organizer.link_nodes(db, netr.id, n2.id, "HAS_DECISION")

    # Sleeping NEXUS leaf
    nx1 = organizer.resolve_or_create_node(
        db, "fact", "NEXUS mesh router spec", canonical_key="fact:nexus-router",
        summary="Legacy sleeping NEXUS routing specification.", status="sleeping",
    )
    organizer.link_nodes(db, nexus.id, nx1.id, "HAS_FACT")

    # Shared tech bridges
    librarian.cross_link(db, "FastAPI", iris, relation_type="USES_TECH")
    librarian.cross_link(db, "FastAPI", netr, relation_type="USES_TECH")
    librarian.cross_link(db, "SQLite WAL", iris, relation_type="USES_TECH")
    librarian.cross_link(db, "SQLite WAL", netr, relation_type="USES_TECH")

    # Life domains & preferences
    health = librarian.create_shelf(db, kirtan, "Health & Fitness", shelf_type="domain")
    p1 = organizer.resolve_or_create_node(
        db, "preference", "Morning black espresso", canonical_key="preference:morning-espresso",
        summary="Kirtan prefers double-shot black espresso before deep coding.",
    )
    organizer.link_nodes(db, kirtan.id, p1.id, "HAS_PREFERENCE")
    h1 = organizer.resolve_or_create_node(
        db, "habit_pattern", "Forearm wrist-roller routine", canonical_key="habit:forearm-roller",
        summary="Kirtan trains forearm grip and wrist-roller 3x weekly.",
    )
    organizer.link_nodes(db, health.id, h1.id, "HAS_HABIT")
    p2 = organizer.resolve_or_create_node(
        db, "preference", "Local-first privacy rule", canonical_key="preference:local-first-privacy",
        summary="Never send raw private notes to cloud LLMs without scrubbing.",
    )
    organizer.link_nodes(db, kirtan.id, p2.id, "HAS_PREFERENCE")

    db.commit()
    try:
        yield db, gateway
    finally:
        db.close()
        engine.dispose()


def test_25_question_golden_retrieval_eval(eval_env):
    db, gateway = eval_env

    # (query, project_scope, expected_any_keys, forbidden_keys)
    positive_cases = [
        # 1. Project briefs (5)
        ("What is IRIS?", "IRIS", {"project:iris", "feature:iris-voice-pipeline"}, set()),
        ("Summarize IRIS Voice Pipeline", "IRIS", {"feature:iris-voice-pipeline", "decision:audioworklet-bargein", "fact:kokoro-tts"}, set()),
        ("Summarize IRIS Brain & Memory", "IRIS", {"feature:iris-brain-memory", "decision:kb-memory-plans", "fact:sqlite-vec-rrf"}, set()),
        ("What is NETR?", "NETR", {"project:netr", "decision:netr-yolo-rtsp", "fact:bsa-63-4-c"}, set()),
        ("Tell me about NETR CCTV detection", "NETR", {"decision:netr-yolo-rtsp", "project:netr"}, set()),
        # 2. Cross-project tech/concept bridges (4)
        ("Which projects use FastAPI?", None, {"tech:fastapi", "project:iris", "project:netr"}, set()),
        ("Which projects use SQLite WAL?", None, {"tech:sqlite-wal", "project:iris", "project:netr"}, set()),
        ("FastAPI backend architecture", None, {"tech:fastapi"}, set()),
        ("SQLite WAL database concurrency", None, {"tech:sqlite-wal"}, set()),
        # 3. Personal preferences & life domains (4)
        ("What coffee does Kirtan prefer?", None, {"preference:morning-espresso"}, set()),
        ("Kirtan forearm wrist-roller routine", None, {"habit:forearm-roller", "domain:health-fitness"}, set()),
        ("What is Kirtan's privacy preference?", None, {"preference:local-first-privacy"}, set()),
        ("Health & Fitness habits", None, {"domain:health-fitness", "habit:forearm-roller"}, set()),
        # 4. Exact identifiers & technical terms (4)
        ("BSA 63(4)(c)", None, {"fact:bsa-63-4-c"}, set()),
        ("kb_memory_plans", None, {"decision:kb-memory-plans"}, set()),
        ("sqlite_vec_cosine", None, {"fact:sqlite-vec-rrf"}, set()),
        ("AudioWorklet ring-buffer", None, {"decision:audioworklet-bargein"}, set()),
        # 5. Sleeping-project isolation (4: 2 global omit, 2 explicit include)
        ("Tell me about active architecture", None, {"project:iris"}, {"project:nexus", "fact:nexus-router"}),
        ("List active projects and tech", None, {"project:iris", "project:netr"}, {"project:nexus", "fact:nexus-router"}),
        ("What is NEXUS?", "NEXUS", {"project:nexus"}, set()),
        ("NEXUS mesh router spec", None, {"project:nexus", "fact:nexus-router"}, set()),
    ]

    negative_queries = [
        "cryptocurrency trading bot",
        "nonexistent_module_xyz",
        "french pastry recipe",
        "quantum gravity collider",
    ]

    limit = 5
    hits = 0
    for q, proj, expected_any, forbidden in positive_cases:
        res = gateway.query(db, q, project_key=proj, limit=limit).to_dict()
        nodes = res["nodes"]
        assert len(nodes) <= limit, f"Query '{q}' exceeded limit={limit}: {len(nodes)}"
        keys = {n["canonical_key"] for n in nodes}
        if keys & expected_any:
            hits += 1
        assert not (keys & forbidden), f"Sleeping/forbidden leak on '{q}': {keys & forbidden}"

    recall_at_5 = hits / len(positive_cases)
    assert recall_at_5 >= 0.90, f"Recall@5 too low: {recall_at_5:.2f}"

    for nq in negative_queries:
        res = gateway.query(db, nq, project_key=None, limit=8).to_dict()
        assert len(res["nodes"]) == 0, f"Negative query '{nq}' returned false positives: {[n['canonical_key'] for n in res['nodes']]}"
