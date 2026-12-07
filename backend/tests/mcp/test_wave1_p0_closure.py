"""Wave 1 P0 Closure Regression Suite (P0-1 through P0-6).

All tests run 100% offline against isolated ``tmp_path`` SQLite databases with
zero live API calls and zero writes to live ``backend/iris.db``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import app.models  # noqa: F401
from app.agent.agent import IrisAgent
from app.agent.registry import default_registry
from app.agent.tools.brain import QueryBrainParams, QueryBrainTool, render_brain_v2_context_pack
from app.api.routes.brain import router as brain_router
from app.core.config import Settings
from app.core.database import Base, get_db
from app.mcp.gateway import filter_layer1_noise
from app.mcp.hooks import sync_interaction_to_brain
from app.mcp.ingestion import IngestEnvelope, OntologyIngestionPipeline
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
from app.mcp.service import IrisBrainService
from app.models.ai_memory import AIMemory
from app.models.knowledge import KnowledgeJob
from app.models.knowledge_brain import KBEdge, KBEpisode, KBNode, ensure_kb_fts5
from app.models.user import User


def _make_isolated_db(tmp_path: Path, name: str = "wave1.db"):
    db_path = tmp_path / name
    eng = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
        echo=False,
    )

    @event.listens_for(eng, "connect")
    def _pragmas(dbapi_conn, _rec):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    Base.metadata.create_all(eng)
    with eng.begin() as conn:
        ensure_kb_fts5(conn)
    return eng, sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)


# ---------------------------------------------------------------------------
# P0-1: Kill Catch-All Raw-Utterance Fact Extraction
# ---------------------------------------------------------------------------


def test_p0_1_heuristic_extract_drops_raw_utterances_and_keeps_episodes(tmp_path: Path):
    eng, SM = _make_isolated_db(tmp_path, "p0_1.db")
    try:
        casual_samples = [
            "what do you know about Marketory?",
            "alright then stop nexus and remove outreach data",
            "I'm grabbing coffee until 5pm",
            "[USER] hey iris what is on my schedule today?\n[ASSISTANT] You have a focus block at 3pm.",
            "just checking in on things",
        ]
        for txt in casual_samples:
            assert KnowledgeOrganizer._heuristic_extract(txt) == [], f"Expected [] for: {txt!r}"

        with SM() as db:
            org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
            org.resolve_or_create_node(db, "project", "Marketory", status="active")
            db.commit()

            for txt in casual_samples:
                sync_interaction_to_brain(db, txt, source_type="iris_chat")

            l1_nodes = (
                db.query(KBNode)
                .filter(KBNode.node_type.in_(["fact", "preference", "decision", "knowledge"]))
                .all()
            )
            episodes = db.query(KBEpisode).all()
            assert len(l1_nodes) == 0, f"Unexpected L1 leaks: {[n.title for n in l1_nodes]}"
            assert len(episodes) == len(casual_samples)
    finally:
        eng.dispose()


# ---------------------------------------------------------------------------
# P0-2: Harden filter_layer1_noise to 9/9 Adversarial Score
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("node_type", "text", "expect_blocked"),
    [
        ("fact", "What do you know about Marketory?", True),
        ("fact", "how does marketory auth work", True),
        ("fact", "alright then stop nexus and remove outreach data", True),
        ("fact", "I'm grabbing coffee until 5pm", True),
        ("fact", "[USER] hi iris\n[ASSISTANT] hello kirtan", True),
        ("decision", "alright then stop nexus and remove outreach data", True),
        ("fact", "can you update your database to remove old records", True),
        ("preference", "Always use dark matte UI with zero gradients", False),
        ("fact", "Marketory targets Indian law firms with BSA compliance", False),
        ("decision", "We decided to use Postgres with pgvector for Marketory", False),
    ],
)
def test_p0_2_filter_layer1_noise_adversarial_matrix(node_type: str, text: str, expect_blocked: bool):
    blocked, reason = filter_layer1_noise(node_type, text, text)
    assert blocked is expect_blocked, f"type={node_type} text={text!r} blocked={blocked} reason={reason}"


# ---------------------------------------------------------------------------
# P0-3: Fix Unanchored Preference Dedup & Block DEGREE=0 Layer 1 Orphans
# ---------------------------------------------------------------------------


def test_p0_3_global_preference_dedups_under_self_and_blocks_l1_orphans(tmp_path: Path):
    eng, SM = _make_isolated_db(tmp_path, "p0_3.db")
    try:
        with SM() as db:
            pref_text = "from now on always use dark matte UI with zero gradients"
            sync_interaction_to_brain(db, pref_text, source_type="iris_chat")
            sync_interaction_to_brain(db, pref_text, source_type="iris_chat")

            prefs = db.query(KBNode).filter(KBNode.node_type == "preference").all()
            assert len(prefs) == 1, f"Expected 1 deduplicated preference, got {len(prefs)}"

            # Verify it is anchored to self:kirtan (DEGREE >= 1)
            self_node = db.query(KBNode).filter(KBNode.canonical_key == "self:kirtan").first()
            assert self_node is not None
            edge = (
                db.query(KBEdge)
                .filter(KBEdge.source_node_id == prefs[0].id, KBEdge.target_node_id == self_node.id)
                .first()
            )
            assert edge is not None

            # Unanchored Layer 1 fact with no project hub must be dropped (0 DEGREE=0 orphans)
            org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
            pipe = OntologyIngestionPipeline(organizer=org)
            res = pipe.ingest(
                db,
                IngestEnvelope(
                    source_type="iris_chat",
                    raw_content="Random standalone architectural fact with no project mention.",
                    structured_nodes=[
                        {
                            "node_type": "fact",
                            "title": "Standalone unanchored fact",
                            "summary": "Random standalone architectural fact with no project mention.",
                        }
                    ],
                ),
            )
            db.commit()

            assert res.reconciliation_stats.get("dropped_unanchored", 0) == 1
            facts = db.query(KBNode).filter(KBNode.node_type == "fact").all()
            assert len(facts) == 0
    finally:
        eng.dispose()


# ---------------------------------------------------------------------------
# P0-4: Stop resolve_or_create_node From Waking sleeping / archived Projects
# ---------------------------------------------------------------------------


def test_p0_4_sleeping_project_not_woken_by_resolve_or_capture_chat(tmp_path: Path):
    eng, SM = _make_isolated_db(tmp_path, "p0_4.db")
    try:
        with SM() as db:
            org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
            org.resolve_or_create_node(db, "project", "Marketory", status="sleeping", summary="Dormant")
            db.commit()

            # Direct resolve_or_create_node without explicit status must preserve sleeping
            resolved = org.resolve_or_create_node(db, "project", "Marketory", source_client="audit")
            db.commit()
            assert resolved.status == "sleeping"

        # POST /api/brain/capture-chat targeting a sleeping project must keep status == "sleeping"
        mini_app = FastAPI()
        mini_app.include_router(brain_router, prefix="/api")

        def _override_db():
            s = SM()
            try:
                yield s
            finally:
                s.close()

        mini_app.dependency_overrides[get_db] = _override_db
        client = TestClient(mini_app, client=("127.0.0.1", 50000))
        r = client.post(
            "/api/brain/capture-chat",
            json={
                "source_site": "chatgpt",
                "project": "Marketory",
                "page_title": "Dormant Architecture Notes",
                "url": "https://chatgpt.com/c/p0-4",
                "messages": [
                    {"role": "user", "content": "We decided to use Postgres with pgvector for Marketory."},
                    {"role": "assistant", "content": "Noted."},
                ],
                "save_as_handoff": True,
                "distill": False,
            },
        )
        assert r.status_code == 200

        with SM() as db:
            m_node = db.query(KBNode).filter(KBNode.canonical_key == "project:marketory").first()
            assert m_node is not None
            assert m_node.status == "sleeping"
    finally:
        eng.dispose()


# ---------------------------------------------------------------------------
# P0-5: Wire Brain v2 Reads (BrainGateway) Into iris_chat and iris_voice
# ---------------------------------------------------------------------------


def test_p0_5_query_brain_registered_and_voice_loads_brain_v2_context(tmp_path: Path, monkeypatch):
    # 1. Tool registration check
    tool = default_registry.get("query_brain")
    assert tool is not None
    assert isinstance(tool, QueryBrainTool)

    eng, SM = _make_isolated_db(tmp_path, "p0_5.db")
    try:
        with SM() as db:
            user = User(name="Kirtan", email="kirtan@example.com")
            db.add(user)
            db.flush()

            org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
            svc = IrisBrainService(organizer=org)
            org.resolve_or_create_node(db, "project", "IRIS", status="active", summary="Personal AI OS")
            org.resolve_or_create_node(db, "project", "Nexus", status="sleeping", summary="Paused experiment")
            svc.log_checkpoint(
                db,
                project="IRIS",
                milestone="Wave 1 P0 Closure",
                what_changed="Closed all 6 P0 backend leaks and wired Brain v2 into chat & voice.",
                source_client="antigravity",
            )
            db.commit()

            # 2. QueryBrainTool retrieves MCP checkpoints stored in kb_nodes
            res = asyncio.run(
                tool.run(db, user, QueryBrainParams(query="Wave 1 P0 Closure", project="IRIS"))
            )
            assert res.success is True
            titles = [n["title"] for n in (res.data or {}).get("nodes", [])]
            assert any("Wave 1 P0 Closure" in t for t in titles)

            # 3. Active context pack includes IRIS & checkpoint, omits sleeping Nexus
            pack = render_brain_v2_context_pack(db, max_chars=1200)
            assert "IRIS BRAIN (ACTIVE CONTEXT):" in pack
            assert "IRIS" in pack
            assert "Wave 1 P0 Closure" in pack
            assert "Nexus" not in pack

        # 4. _load_live_voice_context loads Brain v2 active context pack
        import app.api.routes.voice as voice_mod
        import app.core.database as db_mod

        monkeypatch.setattr(db_mod, "SessionLocal", SM)
        monkeypatch.setattr(voice_mod, "_LIVE_CONTEXT_CACHE", None)
        u, _uname, pm_text, _sit = voice_mod._load_live_voice_context(force_refresh=True)
        assert u is not None
        assert "IRIS BRAIN (ACTIVE CONTEXT):" in pm_text
        assert "Wave 1 P0 Closure" in pm_text
    finally:
        eng.dispose()


# ---------------------------------------------------------------------------
# P0-6: End Split-Brain Architecture (Brain v2 Sole Active Memory Store)
# ---------------------------------------------------------------------------


def test_p0_6_legacy_kg_v1_worker_disabled_by_default_and_chat_no_triple_write(tmp_path: Path, monkeypatch):
    # 1. Legacy KG v1 worker must default to disabled
    fresh_settings = Settings(_env_file=None)
    assert fresh_settings.enable_legacy_kg_v1_worker is False

    # 2. Chat turns must NOT triple-write ai_memories or knowledge_jobs
    eng, SM = _make_isolated_db(tmp_path, "p0_6.db")
    try:
        from app.ai.providers.mock import MockProvider

        monkeypatch.setattr("app.agent.agent.get_ai_provider", lambda: MockProvider())
        with SM() as db:
            user = User(name="Kirtan", email="kirtan@example.com")
            db.add(user)
            db.commit()
            db.refresh(user)

            agent = IrisAgent()
            out, _conv = asyncio.run(
                agent.run_turn(
                    db,
                    user,
                    "from now on always use dark matte UI with zero gradients",
                    defer_memory=False,
                )
            )
            assert out.content

            ai_mem_count = db.query(AIMemory).count()
            kg_v1_jobs = db.query(KnowledgeJob).count()
            kb_episodes = db.query(KBEpisode).count()
            kb_prefs = db.query(KBNode).filter(KBNode.node_type == "preference").count()

            assert ai_mem_count == 0, f"Expected 0 legacy ai_memories writes, got {ai_mem_count}"
            assert kg_v1_jobs == 0, f"Expected 0 legacy KG v1 knowledge_jobs writes, got {kg_v1_jobs}"
            assert kb_episodes >= 1
            assert kb_prefs == 1
    finally:
        eng.dispose()
