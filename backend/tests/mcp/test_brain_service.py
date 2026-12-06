"""Tests for IrisBrainService delta cursors, handoff lifecycle, and concurrent WAL access."""

from __future__ import annotations

import threading
from pathlib import Path

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import Base
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
from app.mcp.service import IrisBrainService


def _make_service() -> IrisBrainService:
    return IrisBrainService(
        organizer=KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    )


def test_scoped_progress_delta_across_three_checkpoints(db: Session) -> None:
    """Delta cursor advances cleanly per client across 3 checkpoints."""
    svc = _make_service()

    cp1 = svc.log_checkpoint(
        db, project="IRIS", milestone="M1", what_changed="Added WAL pragmas", source_client="antigravity"
    )
    cp2 = svc.log_checkpoint(
        db, project="IRIS", milestone="M2", what_changed="Added KnowledgeOrganizer", source_client="antigravity"
    )

    # First read by chatgpt gets M1 and M2
    d1 = svc.get_progress_delta(db, client_id="chatgpt", project="IRIS")
    assert d1["policy"]["allowed"] is True
    assert d1["delta_count"] == 2
    assert [d["episode_id"] for d in d1["deltas"]] == [cp1["episode_id"], cp2["episode_id"]]
    assert d1["new_cursor"] == cp2["episode_id"]

    # Immediate re-read with no new checkpoints returns 0 deltas
    d2 = svc.get_progress_delta(db, client_id="chatgpt", project="IRIS")
    assert d2["delta_count"] == 0
    assert d2["previous_cursor"] == cp2["episode_id"]

    # Third checkpoint arrives -> chatgpt gets ONLY M3; a new client (claude) gets all 3
    cp3 = svc.log_checkpoint(
        db, project="IRIS", milestone="M3", what_changed="Added Policy Engine", source_client="antigravity"
    )
    d3 = svc.get_progress_delta(db, client_id="chatgpt", project="IRIS")
    assert d3["delta_count"] == 1
    assert d3["deltas"][0]["episode_id"] == cp3["episode_id"]

    d_claude = svc.get_progress_delta(db, client_id="claude", project="IRIS")
    assert d_claude["delta_count"] == 3


def test_handoff_lifecycle_pending_to_in_progress_to_completed(db: Session) -> None:
    """Handoffs transition pending -> in_progress -> completed cleanly."""
    svc = _make_service()

    ho = svc.create_handoff(
        db,
        project="IRIS",
        title="Implement MCP stdio server",
        goal="Expose IrisBrainService tools over stdio MCP",
        decisions=["Use SQLite WAL", "Enforce policy on outbound only"],
        constraints=["Zero background daemons"],
        source_client="chatgpt",
        target_client="antigravity",
    )
    hid = ho["handoff_id"]
    assert hid is not None
    assert ho["status"] == "pending"
    assert len(ho["decision_node_ids"]) == 2

    pending = svc.list_handoffs(db, client_id="antigravity", status="pending", project="IRIS")
    assert pending["count"] == 1
    assert pending["handoffs"][0]["id"] == hid

    claimed = svc.claim_handoff(db, client_id="antigravity", handoff_id=hid, status="in_progress")
    assert claimed["policy"]["allowed"] is True
    assert claimed["handoff"]["status"] == "in_progress"
    assert claimed["handoff"]["attributes"]["claimed_by"] == "antigravity"

    done = svc.claim_handoff(db, client_id="antigravity", handoff_id=hid, status="completed")
    assert done["handoff"]["status"] == "completed"

    remaining = svc.list_handoffs(db, client_id="antigravity", status="pending", project="IRIS")
    assert remaining["count"] == 0


def test_concurrent_two_connection_sqlite_wal_read_write(tmp_path: Path) -> None:
    """Two independent SQLite WAL connections concurrently reading & writing succeed with 0 lock errors."""
    db_file = tmp_path / "wal_concurrency.db"
    eng = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(eng, "connect")
    def _pragmas(dbapi_conn, _rec):  # noqa: ANN001
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    Base.metadata.create_all(eng)
    LocalSession = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)

    # Confirm WAL mode is active
    with eng.connect() as conn:
        mode = conn.execute(text("PRAGMA journal_mode")).scalar()
        assert str(mode).lower() == "wal"

    svc = _make_service()
    errors: list[Exception] = []

    def writer() -> None:
        s = LocalSession()
        try:
            for i in range(5):
                svc.log_checkpoint(
                    s,
                    project="IRIS",
                    milestone=f"WAL-{i}",
                    what_changed=f"Concurrent write {i}",
                    source_client="antigravity",
                )
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            s.close()

    def reader() -> None:
        s = LocalSession()
        try:
            for _ in range(5):
                pack = svc.get_context_pack(s, client_id="chatgpt", project="IRIS")
                assert pack["policy"]["allowed"] is True
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            s.close()

    t1 = threading.Thread(target=writer)
    t2 = threading.Thread(target=reader)
    t1.start()
    t2.start()
    t1.join(timeout=15)
    t2.join(timeout=15)

    assert not errors, f"Concurrent WAL errors: {errors}"

    verify_session = LocalSession()
    try:
        delta = svc.get_progress_delta(verify_session, client_id="verifier", project="IRIS")
        assert delta["delta_count"] == 5
    finally:
        verify_session.close()
        eng.dispose()
