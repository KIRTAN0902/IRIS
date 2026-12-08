"""Wave 3A Autonomy & Resilience Regression Suite (4 Pillars).

All tests run 100% offline against isolated ``tmp_path`` SQLite databases with
zero live API calls and zero writes to live ``backend/iris.db``.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import numpy as np
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker

import app.models  # noqa: F401
from app.agent.registry import default_registry
from app.api.routes.brain import router as brain_router
from app.core.database import Base, get_db
from app.mcp.consolidator import SleepTimeConsolidator
from app.mcp.gateway import BrainGateway
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
from app.models.knowledge_brain import KBEdge, KBEpisode, KBNode, ensure_kb_fts5
from app.models.task import Task
from app.models.user import User
from app.services.autonomy_daemon import run_autonomy_tick_sync
from app.services.db_backup import DatabaseBackupService
from app.services.proactive_briefing import MAX_BRIEFING_CHARS, ProactiveBriefingService
from app.services.telemetry import TelemetryService
from app.utils.datetime import utcnow


def _make_isolated_db(tmp_path: Path, name: str = "wave3a.db"):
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
    return db_path, eng, sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)


# ---------------------------------------------------------------------------
# Pillar 1: Sleep-Time Consolidator & Self-Healer
# ---------------------------------------------------------------------------


def test_pillar1_consolidator_dry_run_and_apply_all_4_passes(tmp_path: Path):
    db_path, eng, SM = _make_isolated_db(tmp_path, "p1_consolidator.db")
    try:
        now = utcnow()
        with SM() as db:
            org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
            proj = org.resolve_or_create_node(db, "project", "IRIS", status="active")

            # Pass A seed: unconsolidated episode with durable preference
            ep = KBEpisode(
                source_type="iris_chat",
                source_client="iris_chat",
                project_key=proj.canonical_key,
                raw_content="I always prefer concise structured bullet summaries for IRIS.",
                structured_json="{}",
                linked_node_ids_json="[]",
                created_at=now,
            )
            db.add(ep)

            # Pass B seeds:
            # 1) DEGREE=0 Layer 1 orphan
            orphan = org.resolve_or_create_node(
                db, "fact", "Stray orphan fact", canonical_key="fact:stray-orphan-1", summary="Unlinked fact"
            )
            # 2) Unnormalized vector on proj (norm = 5.0)
            bad_vec = np.ones(org.embeddings.dim, dtype=np.float32) * 5.0
            proj.embedding_blob = bad_vec.tobytes()

            # 3) FTS5 desync (delete proj from kb_nodes_fts)
            db.flush()
            db.execute(text("DELETE FROM kb_nodes_fts WHERE node_id = :nid"), {"nid": proj.id})
            proj_id = proj.id

            # Pass C seeds:
            # 1) Old completed Layer 2 checkpoint (> 30 days)
            old_cp = org.resolve_or_create_node(
                db, "checkpoint", "Old completed milestone", canonical_key="checkpoint:old-1", status="completed"
            )
            old_cp.created_at = now - timedelta(days=45)
            old_cp.updated_at = now - timedelta(days=45)
            org.link_nodes(db, old_cp.id, proj.id, "HAS_CHECKPOINT")

            # 2) Unclaimed handoff > 24h
            stale_ho = org.resolve_or_create_node(
                db, "handoff", "Unclaimed Wave 3 Handoff", canonical_key="handoff:stale-1", status="pending"
            )
            stale_ho.created_at = now - timedelta(hours=36)
            stale_ho.updated_at = now - timedelta(hours=36)
            org.link_nodes(db, stale_ho.id, proj.id, "HAS_HANDOFF")

            # Pass D seeds: near-duplicate Layer 1 siblings under proj (cosine >= 0.80)
            dup_a = org.resolve_or_create_node(
                db,
                "fact",
                "IRIS uses SQLite WAL mode with sqlite-vec for storage",
                canonical_key="fact:dup-a",
                summary="IRIS uses SQLite WAL mode with sqlite-vec for local storage",
            )
            dup_b = org.resolve_or_create_node(
                db,
                "fact",
                "IRIS uses SQLite WAL mode with sqlite-vec for local storage engine",
                canonical_key="fact:dup-b",
                summary="IRIS uses SQLite WAL mode with sqlite-vec for local storage engine",
            )
            org.link_nodes(db, dup_a.id, proj.id, "BELONGS_TO")
            org.link_nodes(db, dup_b.id, proj.id, "BELONGS_TO")
            db.commit()

            # 4) Inject synthetic dangling edge via raw sqlite3 connection (foreign_keys=OFF by default)
            import sqlite3

            raw_conn = sqlite3.connect(str(db_path))
            try:
                raw_conn.execute(
                    "INSERT INTO kb_edges (id, source_node_id, target_node_id, relation_type, weight, valid_from, metadata_json) "
                    "VALUES ('dangling-edge-1', ?, 'nonexistent-node-id', 'BELONGS_TO', 1.0, ?, '{}')",
                    (proj_id, now.isoformat()),
                )
                raw_conn.commit()
            finally:
                raw_conn.close()

            consolidator = SleepTimeConsolidator(organizer=org)

            # Dry run must perform ZERO mutations
            dry = consolidator.run(db, dry_run=True, now=now)
            assert dry["dry_run"] is True
            assert dry["stats"]["pass_a_distillation"]["candidates_found"] >= 1
            assert dry["stats"]["pass_b_self_heal"]["orphans_archived"] == 1
            assert dry["stats"]["pass_b_self_heal"]["fts_repaired"] >= 1
            assert dry["stats"]["pass_b_self_heal"]["vectors_renormalized"] >= 1
            assert dry["stats"]["pass_b_self_heal"]["dangling_edges_removed"] == 1
            assert dry["stats"]["pass_c_stale_decay"]["completed_l2_archived"] == 1
            assert dry["stats"]["pass_c_stale_decay"]["stale_handoffs_flagged"] == 1
            assert (
                dry["stats"]["pass_d_duplicates"]["duplicate_alerts_created"]
                + dry["stats"]["pass_d_duplicates"]["contradiction_alerts_created"]
            ) >= 1
            assert db.query(KBNode).filter(KBNode.id == orphan.id).first().status == "active"

            # Apply run executes all 4 passes cleanly
            applied = consolidator.run(db, dry_run=False, now=now)
            assert applied["ok"] is True and applied["dry_run"] is False
            assert db.query(KBNode).filter(KBNode.id == orphan.id).first().status == "archived"
            assert db.query(KBNode).filter(KBNode.id == old_cp.id).first().status == "archived"
            # Layer 1 near-duplicates are NEVER silently deleted
            assert db.query(KBNode).filter(KBNode.id == dup_a.id).first().status == "active"
            assert db.query(KBNode).filter(KBNode.id == dup_b.id).first().status == "active"
            # Dangling edge removed
            assert db.query(KBEdge).filter(KBEdge.id == "dangling-edge-1").first() is None
            # Vector renormalized to unit length
            reloaded_proj = db.query(KBNode).filter(KBNode.id == proj.id).first()
            norm = float(np.linalg.norm(np.frombuffer(reloaded_proj.embedding_blob, dtype=np.float32)))
            assert abs(norm - 1.0) < 1e-3
            # FTS5 repaired
            fts_row = db.execute(
                text("SELECT node_id FROM kb_nodes_fts WHERE node_id = :nid"), {"nid": proj.id}
            ).fetchone()
            assert fts_row is not None
            # Alerts persisted & resolvable
            alerts = consolidator.list_alerts(db, status="open")
            kinds = {a["kind"] for a in alerts}
            assert "stale_handoff" in kinds
            assert ("duplicate_candidate" in kinds) or ("contradiction" in kinds)

            res_al = consolidator.resolve_alert(db, alerts[0]["id"], status="resolved")
            assert res_al["ok"] is True and res_al["status"] == "resolved"
    finally:
        eng.dispose()


# ---------------------------------------------------------------------------
# Pillar 2: Proactive Briefings & Handoff Nudge Engine
# ---------------------------------------------------------------------------


def test_pillar2_briefings_omit_sleeping_scrub_secrets_and_are_idempotent(tmp_path: Path):
    _db_path, eng, SM = _make_isolated_db(tmp_path, "p2_briefing.db")
    try:
        now = utcnow()
        with SM() as db:
            user = User(name="Kirtan", email="kirtan@example.com")
            db.add(user)
            db.flush()

            org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
            org.resolve_or_create_node(db, "project", "IRIS", status="active", summary="Core OS")
            org.resolve_or_create_node(db, "project", "Marketory", status="sleeping", summary="Dormant startup")
            ho = org.resolve_or_create_node(
                db,
                "handoff",
                "Finish API token sk-proj-9999999999999999999999999",
                canonical_key="handoff:ho-1",
                status="pending",
            )
            ho.created_at = now - timedelta(hours=10)
            db.add(
                Task(
                    user_id=user.id,
                    title="Ship Wave 3A",
                    status="TODO",
                    priority="HIGH",
                    deadline=now - timedelta(hours=4),
                )
            )
            db.commit()

            svc = ProactiveBriefingService(organizer=org)
            b1 = svc.generate_briefing(db, kind="morning", now=now)
            b2 = svc.generate_briefing(db, kind="morning", now=now)

            assert b1["deduplicated"] is False
            assert b2["deduplicated"] is True
            assert b1["id"] == b2["id"]
            assert len(b1["body"]) <= MAX_BRIEFING_CHARS
            assert "IRIS" in b1["body"]
            assert "Marketory" not in b1["body"]
            assert b1["payload"]["sleeping_projects_omitted"] == 1
            assert "sk-proj-9999999999999999999999999" not in b1["body"]

            # Proactive nudges are idempotent per day
            n1 = svc.evaluate_nudges(db, handoff_hours=6, now=now)
            n2 = svc.evaluate_nudges(db, handoff_hours=6, now=now)
            assert n1["created_count"] == 2  # 1 handoff_nudge + 1 overdue_alert
            assert n2["created_count"] == 0

            badge = svc.render_unread_nudge_badge(db)
            assert "1 pending MCP handoff" in badge
            assert "1 overdue task" in badge

            unread = svc.list_notifications(db, status="unread")
            ack = svc.acknowledge_notification(db, unread[0]["id"])
            assert ack["ok"] is True and ack["status"] == "acknowledged"
    finally:
        eng.dispose()


# ---------------------------------------------------------------------------
# Pillar 3: Automated Versioned Online Backup & Verified Restore
# ---------------------------------------------------------------------------


def test_pillar3_backup_verify_prune_and_restore(tmp_path: Path):
    db_path, eng, SM = _make_isolated_db(tmp_path, "p3_backup.db")
    backup_dir = tmp_path / "backups"
    try:
        with SM() as db:
            org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
            org.resolve_or_create_node(db, "project", "IRIS", status="active", summary="Original state")
            db.commit()

        b_svc = DatabaseBackupService(db_path=db_path, backup_dir=backup_dir, max_auto_backups=2)

        # Create manual backup (must never be pruned) + 3 auto backups (prune to 2)
        b_manual = b_svc.create_backup(tag="manual")
        assert b_manual["verified"] is True
        assert len(b_manual["sha256"]) == 64
        assert b_manual["kb_nodes_count"] == 1

        b_svc.create_backup(tag="auto")
        b_svc.create_backup(tag="auto")
        b_auto3 = b_svc.create_backup(tag="auto")
        assert b_auto3["pruned_auto_backups"] == 1

        listed = b_svc.list_backups(verify=True)
        tags = [b["tag"] for b in listed]
        assert tags.count("manual") == 1
        assert tags.count("auto") == 2

        # Delete the node from live DB, then restore from manual backup
        with SM() as db:
            db.query(KBNode).delete()
            db.commit()
            assert db.query(KBNode).count() == 0

        res = b_svc.restore_backup(b_manual["path"], confirm=True)
        assert res["ok"] is True and res["verified"] is True
        assert res["pre_restore_backup"] is not None
        assert Path(res["pre_restore_backup"]).is_file()

        with SM() as db:
            restored = db.query(KBNode).filter(KBNode.canonical_key == "project:iris").first()
            assert restored is not None and restored.summary == "Original state"
    finally:
        eng.dispose()


# ---------------------------------------------------------------------------
# Pillar 4: Telemetry, Autonomy Tick & API Routes (+ <= 25 Tool Cap Check)
# ---------------------------------------------------------------------------


def test_pillar4_telemetry_routes_autonomy_tick_and_tool_cap(tmp_path: Path):
    db_path, eng, SM = _make_isolated_db(tmp_path, "p4_telemetry.db")
    try:
        # Wave 2 constraint: LLM tool schemas remain <= 25 tools/turn
        assert len(default_registry.get_schemas_for_intent("brief me on IRIS", max_tools=25)) <= 25

        with SM() as db:
            org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
            gw = BrainGateway(organizer=org)
            org.resolve_or_create_node(db, "project", "IRIS", status="active")
            db.commit()

            # BrainGateway.query automatically records safe gateway_query telemetry
            gw.query(db, query="brief me on IRIS", limit=5)

            tel = TelemetryService()
            tel.record_event(
                db,
                event_type="chat_turn",
                name="AI",
                latency_ms=120.5,
                success=True,
                tool_schema_count=13,
                meta={"source": "AI", "raw_secret_dropped": "sk-proj-1234567890abcdefghijklmnop"},
            )
            tel.record_event(db, event_type="tool_call", name="query_brain", latency_ms=8.2, success=True)
            tel.record_event(db, event_type="tool_call", name="bad_tool", latency_ms=15.0, success=False)

            # Verify no secret leaked into iris_telemetry_events
            rows_raw = [tuple(r) for r in db.execute(text("SELECT meta_json, name FROM iris_telemetry_events")).fetchall()]
            assert "sk-proj-1234567890" not in json.dumps(rows_raw)

            summary = tel.get_summary(
                db,
                window_hours=24,
                db_path=db_path,
                backup_service=DatabaseBackupService(db_path=db_path, backup_dir=tmp_path / "baks"),
            )
            assert summary["chat_turns"]["count"] == 1
            assert summary["chat_turns"]["avg_tool_schemas"] == 13.0
            assert summary["tool_calls"]["total"] == 2
            assert summary["tool_calls"]["success_rate"] == 0.5
            assert summary["tool_calls"]["top_failing"][0]["tool"] == "bad_tool"
            assert "project_brief" in summary["gateway_intents"]

            # Autonomy tick runs cleanly offline
            tick = run_autonomy_tick_sync(
                db,
                backup_service=DatabaseBackupService(db_path=db_path, backup_dir=tmp_path / "baks"),
            )
            assert tick["backup"] is not None
            assert tick["consolidation"] is not None

        # Verify all new Wave 3A /api/brain/* endpoints respond cleanly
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

        assert client.post("/api/brain/maintenance/consolidate", json={"dry_run": True}).status_code == 200
        assert client.get("/api/brain/maintenance/alerts").status_code == 200
        r_brf = client.get("/api/brain/briefing/daily?kind=morning")
        assert r_brf.status_code == 200
        r_nudges = client.get("/api/brain/nudges")
        assert r_nudges.status_code == 200
        if r_nudges.json()["nudges"]:
            nid = r_nudges.json()["nudges"][0]["id"]
            assert client.post(f"/api/brain/nudges/{nid}/ack", json={"status": "acknowledged"}).status_code == 200
        assert client.get("/api/brain/backups").status_code == 200
        r_tel = client.get("/api/brain/telemetry/summary?window_hours=24")
        assert r_tel.status_code == 200
        assert r_tel.json()["chat_turns"]["count"] == 1
    finally:
        eng.dispose()
