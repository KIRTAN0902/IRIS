"""Phase 7.3 tests: `/memory` slash command engine (switch/update, sleep, removal confirm + undo)
and autonomous CurateKnowledgeTool fuzzy resolution & safe archive preview.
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
from app.agent.tools.brain import CurateKnowledgeParams, CurateKnowledgeTool
from app.api.deps import current_user
from app.api.routes.chat import router as chat_router
from app.api.routes.memory_commands import router as memory_cmd_router
from app.core.database import Base, get_db
from app.mcp.ingestion import IngestEnvelope, OntologyIngestionPipeline
from app.mcp.memory_commands import MemoryCommandEngine
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
from app.mcp.policy import ContextPolicyEngine
from app.mcp.service import IrisBrainService
from app.models.ai_conversation import AIConversation
from app.models.knowledge_brain import KBNode
from app.models.user import User


@pytest.fixture()
def env(tmp_path: Path) -> Generator[tuple[Session, TestClient, User], None, None]:
    db_file = tmp_path / "phase73_memory_cmds.db"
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

    user = User(name="Kirtan", email="kirtan@local.iris", timezone="Asia/Kolkata")
    db.add(user)
    db.commit()
    db.refresh(user)

    app = FastAPI()
    app.include_router(chat_router, prefix="/api")
    app.include_router(memory_cmd_router, prefix="/api")

    def _override_db() -> Generator[Session, None, None]:
        s = SessionLocal()
        try:
            yield s
        finally:
            s.close()

    def _override_user() -> User:
        return user

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[current_user] = _override_user
    client = TestClient(app)

    try:
        yield db, client, user
    finally:
        db.close()
        eng.dispose()


def _make_svc() -> IrisBrainService:
    org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    pol = ContextPolicyEngine()
    pipe = OntologyIngestionPipeline(organizer=org, policy=pol)
    return IrisBrainService(organizer=org, policy=pol, pipeline=pipe)


def test_memory_command_switch_in_place_update_and_undo(env) -> None:
    """`/memory we have switched from gemini 3.8 flash to gemini 4` updates in-place + history and supports Undo."""
    db, client, _ = env
    svc = _make_svc()

    saved = svc.save_memory(
        db,
        content="IRIS uses gemini-3.8-flash for real-time voice synthesis.",
        scope="IRIS",
        kind="decision",
        title="Voice model: gemini-3.8-flash",
        topic_key="voice_model",
        source_client="antigravity",
    )
    node_id = saved["node_id"]

    # Execute via HTTP /api/memory/command
    resp = client.post(
        "/api/memory/command",
        json={"instruction": "/memory we have switched from gemini 3.8 flash to gemini 4"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["state"] == "applied"
    assert data["undo_token"]
    assert len(data["changes"]) == 1
    assert data["changes"][0]["action"] == "UPDATED"

    db.expire_all()
    decisions = db.query(KBNode).filter(KBNode.node_type == "decision", KBNode.status != "archived").all()
    assert len(decisions) == 1  # 0 duplicate stars
    node = decisions[0]
    assert node.id == node_id
    assert "gemini-4" in node.title.lower() or "gemini 4" in node.title.lower()
    hist = json.loads(node.attributes_json or "{}").get("history", [])
    assert len(hist) >= 1
    assert "gemini-3.8-flash" in hist[-1]["previous_title"].lower()

    # Undo restores exact prior state cleanly
    undo_resp = client.post(f"/api/memory/undo/{data['undo_token']}", json={})
    assert undo_resp.status_code == 200
    undo_data = undo_resp.json()
    assert undo_data["state"] == "reverted"

    db.expire_all()
    restored = db.query(KBNode).filter(KBNode.id == node_id).first()
    assert restored is not None
    assert restored.title == "Voice model: gemini-3.8-flash"
    assert "gemini-3.8-flash" in restored.summary


def test_memory_command_sleep_project_and_search_recall(env) -> None:
    """`/memory nexus project is stopped and on sleep mode now onwards` sleeps NEXUS while keeping codebase searchable."""
    db, client, user = env
    svc = _make_svc()

    svc.save_memory(
        db,
        content="IRIS is the active local-first personal AI OS.",
        scope="IRIS",
        kind="fact",
        title="IRIS mission",
        source_client="iris_chat",
    )
    svc.save_memory(
        db,
        content="NEXUS codebase uses DuckDB and FastAPI for marketing intelligence.",
        scope="NEXUS",
        kind="fact",
        title="NEXUS codebase architecture",
        source_client="antigravity",
    )

    # Also test direct `/memory` interception via POST /api/chat/conversations/{id}/messages
    conv = AIConversation(user_id=user.id, title="Memory curation test")
    db.add(conv)
    db.commit()
    db.refresh(conv)

    chat_resp = client.post(
        f"/api/chat/conversations/{conv.id}/messages",
        json={"content": "/memory nexus project is stopped and on sleep mode now onwards"},
    )
    assert chat_resp.status_code == 200
    msg = chat_resp.json()
    assert msg["source"] == "MEMORY_COMMAND"
    assert msg["memory_action"]["state"] == "applied"
    assert msg["memory_action"]["changes"][0]["action"] == "SLEEPING"

    db.expire_all()
    nexus_proj = db.query(KBNode).filter(KBNode.canonical_key == "project:nexus").first()
    assert nexus_proj is not None and nexus_proj.status == "sleeping"

    # Global get_context_pack(project=None) omits sleeping NEXUS (integer count only)
    pack = svc.get_context_pack(db, client_id="antigravity", project=None)
    assert pack.get("sleeping_projects_omitted") == 1
    assert all(p["canonical_key"] != "project:nexus" for p in pack.get("active_projects", []))

    # search_knowledge("nexus") still recalls its codebase knowledge with [SLEEPING] flag
    search = svc.search_knowledge(db, client_id="antigravity", query="nexus codebase", limit=8)
    assert any("NEXUS codebase" in n["title"] for n in search["nodes"])
    assert any("[SLEEPING" in str(n.get("lifecycle_flag") or "") for n in search["nodes"])


def test_memory_command_removal_preview_confirm_and_undo(env) -> None:
    """Removal command returns confirmation_required with 0 mutations; unrelated IRIS untouched; confirm & undo work."""
    db, client, _ = env
    svc = _make_svc()

    # Seed outreach hub + linked goal + unrelated IRIS node
    outreach_proj = svc.organizer.resolve_or_create_node(
        db,
        "project",
        "NEXUS Outreach Program",
        canonical_key="project:nexus-outreach",
        summary="Cold outreach campaign for founder acquisition.",
        source_client="iris_chat",
    )
    outreach_goal = svc.organizer.resolve_or_create_node(
        db,
        "goal",
        "First paying customers",
        canonical_key="goal:first-paying-customers",
        summary="Close initial founder validation customers.",
        source_client="iris_chat",
    )
    svc.organizer.link_nodes(db, outreach_goal.id, outreach_proj.id, "TARGETS")

    iris_fact = svc.save_memory(
        db,
        content="IRIS runs SQLite WAL with sqlite-vec for local knowledge graph.",
        scope="IRIS",
        kind="fact",
        title="IRIS SQLite WAL storage",
        source_client="antigravity",
    )
    db.commit()

    # 1. Run removal command -> MUST require confirmation and perform 0 DB mutations
    resp = client.post(
        "/api/memory/command",
        json={
            "instruction": "/memory iris we have terminated the outreach program completely so you also remove data related to it"
        },
    )
    assert resp.status_code == 200
    plan = resp.json()
    assert plan["state"] == "confirmation_required"
    assert plan["plan_id"]

    proposed_ids = {p["node_id"] for p in plan["proposed_actions"]}
    assert outreach_proj.id in proposed_ids
    assert outreach_goal.id in proposed_ids
    assert iris_fact["node_id"] not in proposed_ids  # unrelated IRIS node NOT targeted

    # Verify 0 DB mutations before confirmation
    db.expire_all()
    assert db.query(KBNode).filter(KBNode.id == outreach_proj.id).first().status == "active"
    assert db.query(KBNode).filter(KBNode.id == outreach_goal.id).first().status == "active"

    # 2. Confirm archive
    confirm_resp = client.post(
        f"/api/memory/command/{plan['plan_id']}/confirm",
        json={"selected_node_ids": [outreach_proj.id, outreach_goal.id]},
    )
    assert confirm_resp.status_code == 200
    confirmed = confirm_resp.json()
    assert confirmed["state"] == "applied"
    assert confirmed["undo_token"]
    assert len(confirmed["changes"]) == 2

    db.expire_all()
    assert db.query(KBNode).filter(KBNode.id == outreach_proj.id).first().status == "archived"
    assert db.query(KBNode).filter(KBNode.id == outreach_goal.id).first().status == "archived"
    assert db.query(KBNode).filter(KBNode.id == iris_fact["node_id"]).first().status == "active"

    # 3. Undo restores archived outreach nodes cleanly
    undo_resp = client.post(f"/api/memory/undo/{confirmed['undo_token']}", json={})
    assert undo_resp.status_code == 200
    assert undo_resp.json()["state"] == "reverted"

    db.expire_all()
    assert db.query(KBNode).filter(KBNode.id == outreach_proj.id).first().status == "active"
    assert db.query(KBNode).filter(KBNode.id == outreach_goal.id).first().status == "active"


@pytest.mark.asyncio
async def test_autonomous_curate_knowledge_tool_fuzzy_resolution_and_preview(env) -> None:
    """CurateKnowledgeTool resolves fuzzy titles/keys without raw UUIDs and safely previews archives."""
    db, _, user = env
    svc = _make_svc()
    svc.save_memory(
        db,
        content="NEXUS marketing intelligence platform.",
        scope="NEXUS",
        kind="fact",
        title="NEXUS overview",
        source_client="antigravity",
    )

    tool = CurateKnowledgeTool()

    # Fuzzy project resolution ("NEXUS" without raw UUID)
    res_sleep = await tool.run(
        db,
        user,
        CurateKnowledgeParams(
            node_id_or_key="NEXUS",
            action="set_status",
            status="sleeping",
            reason="User said NEXUS is paused",
        ),
    )
    assert res_sleep.success is True
    db.expire_all()
    assert db.query(KBNode).filter(KBNode.canonical_key == "project:nexus").first().status == "sleeping"

    # Safe preview_archive does NOT mutate nodes
    res_prev = await tool.run(
        db,
        user,
        CurateKnowledgeParams(node_id_or_key="NEXUS", action="preview_archive"),
    )
    assert res_prev.success is True
    assert res_prev.data["preview_only"] is True
    assert res_prev.data["count"] >= 1
    db.expire_all()
    assert db.query(KBNode).filter(KBNode.canonical_key == "project:nexus").first().status == "sleeping"
