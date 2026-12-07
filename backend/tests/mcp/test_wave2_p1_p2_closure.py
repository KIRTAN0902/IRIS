"""Wave 2 P1 & P2 Closure Regression Suite.

All tests run 100% offline against isolated ``tmp_path`` SQLite databases with
zero live API calls and zero writes to live ``backend/iris.db``.
"""

from __future__ import annotations

import inspect
import json
import time
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import app.models  # noqa: F401
from app.agent.agent import IRIS_CORE_PERSONA
from app.agent.registry import default_registry
from app.agent.tools.brain import ingest_clipboard_handoff_action
from app.api.routes.brain import router as brain_router
from app.core.database import Base, get_db
from app.mcp.codebase_scanner import CodebaseScanner, MAX_BLUEPRINT_CHARS
from app.mcp.gateway import BrainGateway
from app.mcp.hooks import sync_interaction_to_brain
from app.mcp.ingestion import IngestEnvelope, load_live_skeleton
from app.mcp.memory_commands import MemoryCommandEngine, _PENDING_PLANS, _UNDO_TOKENS
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
from app.mcp.service import IrisBrainService
from app.models.knowledge_brain import KBEdge, KBEpisode, KBNode, ensure_kb_fts5


def _make_isolated_db(tmp_path: Path, name: str = "wave2.db"):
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
# P1-1: Intent-Scoped Tool Schemas (<= 25 Tools, < 6,500 Tokens)
# ---------------------------------------------------------------------------


def test_p1_1_intent_scoped_tool_schemas_cap_and_legacy_hidden():
    queries = [
        "what should I focus on today?",
        "check my unread emails and draft a reply",
        "search the codebase for BrainGateway and create a clipboard handoff",
        "log my coffee expense and check my gym workout streak",
    ]
    legacy_hidden = {"save_memory", "search_memory", "forget_memory", "list_memories", "manage_knowledge", "search_knowledge"}

    for q in queries:
        specs = default_registry.get_schemas_for_intent(q, max_tools=25)
        names = {s["name"] for s in specs}
        approx_tokens = len(json.dumps(specs, default=str)) // 4

        assert len(specs) <= 25, f"Too many tools ({len(specs)}) for {q!r}"
        assert approx_tokens < 6500, f"Too many schema tokens ({approx_tokens}) for {q!r}"
        assert "query_brain" in names
        assert "curate_knowledge" in names
        assert not (names & legacy_hidden), f"Legacy tools leaked into LLM schemas: {names & legacy_hidden}"

    # Backward compatibility: legacy tools remain directly resolvable via get()/execute()
    assert default_registry.get("save_memory") is not None
    assert default_registry.get("search_knowledge") is not None


# ---------------------------------------------------------------------------
# P1-2: Idempotent /api/brain/capture-chat Through BrainGateway
# ---------------------------------------------------------------------------


def test_p1_2_capture_chat_replay_idempotent_and_preserves_sleeping(tmp_path: Path):
    eng, SM = _make_isolated_db(tmp_path, "p1_2.db")
    try:
        with SM() as db:
            org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
            org.resolve_or_create_node(db, "project", "Marketory", status="sleeping", summary="Dormant")
            db.commit()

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

        payload = {
            "source_site": "chatgpt",
            "project": "Marketory",
            "page_title": "Architecture Replay Test",
            "url": "https://chatgpt.com/c/replay-1",
            "messages": [
                {"role": "user", "content": "We decided to use Postgres with pgvector for Marketory."},
                {"role": "assistant", "content": "Solid choice."},
            ],
            "save_as_handoff": True,
            "distill": False,
        }
        r1 = client.post("/api/brain/capture-chat", json=payload)
        r2 = client.post("/api/brain/capture-chat", json=payload)
        assert r1.status_code == 200
        assert r2.status_code == 200
        assert r2.json().get("skipped_duplicate") is True

        with SM() as db:
            ep_count = db.query(KBEpisode).filter(KBEpisode.source_type == "browser_capture").count()
            ho_count = db.query(KBNode).filter(KBNode.node_type == "handoff").count()
            m_node = db.query(KBNode).filter(KBNode.canonical_key == "project:marketory").first()
            assert ep_count == 1
            assert ho_count == 1
            assert m_node is not None and m_node.status == "sleeping"
    finally:
        eng.dispose()


# ---------------------------------------------------------------------------
# P1-3: Persistent /memory Pending Confirmations & Undo Across Restart
# ---------------------------------------------------------------------------


def test_p1_3_memory_plan_and_undo_survive_restart_and_match_sleeping(tmp_path: Path):
    eng, SM = _make_isolated_db(tmp_path, "p1_3.db")
    try:
        with SM() as db:
            org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
            p_nex = org.resolve_or_create_node(db, "project", "Nexus", status="active")
            d_llm = org.resolve_or_create_node(db, "decision", "Voice LLM", summary="Using Gemini 2.5")
            org.link_nodes(db, d_llm.id, p_nex.id, "DECIDED_FOR")
            db.commit()

            eng_a = MemoryCommandEngine(organizer=org)
            r_sleep = eng_a.execute_command(db, "/memory put Nexus on sleep")
            assert r_sleep["ok"] is True
            undo_tok = r_sleep["undo_token"]
            assert undo_tok

            # Removal preview must match the now-sleeping Nexus hub
            r_rem = eng_a.execute_command(db, "/memory remove all Nexus data")
            assert r_rem["state"] == "confirmation_required"
            plan_id = r_rem["plan_id"]
            assert plan_id
            assert len(_PENDING_PLANS) == 0
            assert len(_UNDO_TOKENS) == 0

            # Simulate server restart: fresh engine instance + clear any in-mem dicts
            _PENDING_PLANS.clear()
            _UNDO_TOKENS.clear()
            eng_b = MemoryCommandEngine(organizer=org)

            r_conf = eng_b.confirm_memory_plan(db, plan_id)
            assert r_conf["ok"] is True and r_conf["state"] == "applied"
            assert db.query(KBNode).filter(KBNode.canonical_key == "project:nexus").first().status == "archived"

            # Undo the sleep action via the fresh engine instance
            r_undo = eng_b.undo_memory_action(db, undo_tok)
            assert r_undo["ok"] is True and r_undo["state"] == "reverted"
            assert db.query(KBNode).filter(KBNode.canonical_key == "project:nexus").first().status == "active"
    finally:
        eng.dispose()


# ---------------------------------------------------------------------------
# P1-4 & P1-9: Hooks & Clipboard Route Through BrainGateway + begin_immediate_write
# ---------------------------------------------------------------------------


def test_p1_4_and_p1_9_hooks_and_clipboard_use_brain_gateway(tmp_path: Path):
    import app.mcp.hooks as hooks_mod

    assert hasattr(hooks_mod, "_hook_gateway")
    assert isinstance(hooks_mod._hook_gateway, BrainGateway)
    src = inspect.getsource(hooks_mod.sync_interaction_to_brain)
    assert "begin_immediate_write" in src
    assert "logger.warning" in src

    eng, SM = _make_isolated_db(tmp_path, "p1_4.db")
    try:
        with SM() as db:
            org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
            org.resolve_or_create_node(db, "project", "DormantRepo", status="sleeping")
            db.commit()

            res = ingest_clipboard_handoff_action(
                db,
                project="DormantRepo",
                title="Clipboard Spec",
                clipboard_text="We decided to keep DormantRepo sleeping.",
            )
            assert res["ok"] is True
            assert res["episode_id"] is not None
            # Sleeping status preserved via BrainGateway
            assert db.query(KBNode).filter(KBNode.canonical_key == "project:dormantrepo").first().status == "sleeping"

            sync_interaction_to_brain(db, "from now on always use crisp tables", source_type="iris_chat")
            assert db.query(KBNode).filter(KBNode.node_type == "preference").count() == 1
    finally:
        eng.dispose()


# ---------------------------------------------------------------------------
# P1-6: CodebaseScanner Fast (<2s), <=12k Chars, Self-Anchor & Sleeping Preservation
# ---------------------------------------------------------------------------


def test_p1_6_codebase_scanner_cap_speed_anchor_and_sleeping(tmp_path: Path):
    fake_repo = tmp_path / "repo"
    fake_repo.mkdir()
    for i in range(40):
        (fake_repo / f"mod_{i}.py").write_text(
            f'"""Module {i}."""\nclass Service{i}:\n    def run_{i}(self, x, y):\n        return x + y\n',
            encoding="utf-8",
        )
    # Ignored directory must be skipped
    (fake_repo / "backups").mkdir()
    (fake_repo / "backups" / "huge.py").write_text("x = 1\n" * 5000, encoding="utf-8")

    eng, SM = _make_isolated_db(tmp_path, "p1_6.db")
    try:
        with SM() as db:
            org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
            org.resolve_or_create_node(db, "project", "SleepingApp", status="sleeping")
            db.commit()

            scanner = CodebaseScanner(organizer=org)
            t0 = time.perf_counter()
            bp = scanner.scan(db=db, repo_path=str(fake_repo), project="SleepingApp", store_manifest=True, preserve_status=True)
            elapsed = time.perf_counter() - t0

            bp_json = json.dumps(bp, default=str)
            assert elapsed < 2.0, f"Scan took {elapsed:.2f}s"
            assert len(bp_json) <= MAX_BLUEPRINT_CHARS, f"Blueprint too large: {len(bp_json)} chars"
            assert "huge.py" not in bp_json

            # Sleeping status preserved on existing project
            p_node = db.query(KBNode).filter(KBNode.canonical_key == "project:sleepingapp").first()
            assert p_node is not None and p_node.status == "sleeping"

            # New scanned project hub automatically links to self:kirtan
            scanner.scan(db=db, repo_path=str(fake_repo), project="BrandNewApp", store_manifest=True)
            new_p = db.query(KBNode).filter(KBNode.canonical_key == "project:brandnewapp").first()
            self_node = db.query(KBNode).filter(KBNode.canonical_key == "self:kirtan").first()
            assert new_p is not None and self_node is not None
            edge = (
                db.query(KBEdge)
                .filter(KBEdge.source_node_id == self_node.id, KBEdge.target_node_id == new_p.id)
                .first()
            )
            assert edge is not None
    finally:
        eng.dispose()


# ---------------------------------------------------------------------------
# P1-7: Distinct Tech Bridges (React vs TypeScript) Never Collide
# ---------------------------------------------------------------------------


def test_p1_7_distinct_tech_bridges_do_not_collide(tmp_path: Path):
    eng, SM = _make_isolated_db(tmp_path, "p1_7.db")
    try:
        with SM() as db:
            org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
            gw = BrainGateway(organizer=org)
            gw.ingest(
                db,
                IngestEnvelope(
                    source_type="iris_chat",
                    project_hint="WebApp",
                    structured_nodes=[
                        {"node_type": "tech", "title": "React", "summary": "Frontend UI library"},
                        {"node_type": "tech", "title": "TypeScript", "summary": "Typed JavaScript"},
                        {"node_type": "tech", "title": "FastAPI", "summary": "Python ASGI framework"},
                    ],
                ),
            )
            db.commit()

            tech_nodes = db.query(KBNode).filter(KBNode.node_type == "tech").all()
            keys = {n.canonical_key for n in tech_nodes}
            assert {"tech:react", "tech:typescript", "tech:fastapi"}.issubset(keys)
            assert len(tech_nodes) == 3
    finally:
        eng.dispose()


# ---------------------------------------------------------------------------
# P1-8: Global Context Pack Omits Sleeping Projects Completely
# ---------------------------------------------------------------------------


def test_p1_8_global_context_pack_omits_sleeping_project_names(tmp_path: Path):
    eng, SM = _make_isolated_db(tmp_path, "p1_8.db")
    try:
        with SM() as db:
            org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
            svc = IrisBrainService(organizer=org)
            org.resolve_or_create_node(db, "project", "IRIS", status="active", summary="Active core")
            m_node = org.resolve_or_create_node(db, "project", "Marketory", status="sleeping", summary="Dormant startup")
            d_node = org.resolve_or_create_node(db, "decision", "Marketory pricing", summary="15k/mo")
            org.link_nodes(db, d_node.id, m_node.id, "DECIDED_FOR")
            db.commit()

            global_pack = svc.get_context_pack(db, project=None, client_id="test_cli")
            global_str = json.dumps(global_pack, default=str).lower()
            assert "marketory" not in global_str
            assert global_pack["sleeping_projects_omitted"] == 1

            explicit_pack = svc.get_context_pack(db, project="marketory", client_id="test_cli")
            explicit_str = json.dumps(explicit_pack, default=str, ensure_ascii=False)
            assert "Marketory" in explicit_str
            assert "[SLEEPING PROJECT — REFERENCE]" in explicit_str
    finally:
        eng.dispose()


# ---------------------------------------------------------------------------
# P2-1, P2-2, P2-4: Unified Persona, Archived Skeleton Filter, Neighbor Scrubbing
# ---------------------------------------------------------------------------


def test_p2_1_p2_2_p2_4_persona_skeleton_and_neighbor_scrubbing(tmp_path: Path):
    # P2-1: Unified persona shared by chat & voice
    import app.api.routes.voice as voice_mod

    assert "IRIS_CORE_PERSONA" in inspect.getsource(voice_mod.voice_live_websocket)
    assert "{user_name}" in IRIS_CORE_PERSONA

    eng, SM = _make_isolated_db(tmp_path, "p2.db")
    try:
        with SM() as db:
            org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
            p_act = org.resolve_or_create_node(db, "project", "ActiveHub", status="active")
            org.resolve_or_create_node(db, "project", "ArchivedHub", status="archived")
            secret_nb = org.resolve_or_create_node(
                db,
                "fact",
                "API key sk-proj-1234567890abcdefghijklmnop",
                sensitivity="secret",
            )
            org.link_nodes(db, secret_nb.id, p_act.id, "BELONGS_TO")
            db.commit()

            # P2-2: load_live_skeleton excludes archived hubs
            skel = load_live_skeleton(db)
            skel_keys = {h["canonical_key"] for h in skel}
            assert "project:activehub" in skel_keys
            assert "project:archivedhub" not in skel_keys
            p_act_id = p_act.id

        # P2-4: /api/brain/nodes/{id} masks secret neighbor title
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
        r = client.get(f"/api/brain/graph/node/{p_act_id}")
        assert r.status_code == 200
        body = json.dumps(r.json())
        assert "sk-proj-1234567890" not in body
        assert "[PROTECTED SECRET NODE]" in body
    finally:
        eng.dispose()
