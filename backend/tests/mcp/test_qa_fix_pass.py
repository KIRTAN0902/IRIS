"""Offline verification tests for QA Fix Pass (Mesh idempotent pairing + Chat auto-titling)."""

from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.core.database import Base, get_db
from app.main import create_app
from app.models.ai_conversation import AIConversation
from app.models.mesh_pairing import MeshPairing
from app.models.user import User


def _make_isolated_app(tmp_path, db_name: str):
    db_file = tmp_path / db_name
    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    with SessionLocal() as db:
        user = User(name="Kirtan", email="kirtan@local.test", timezone="Asia/Kolkata")
        db.add(user)
        db.commit()
        db.refresh(user)
        db.expunge(user)

    app = create_app()

    def _override_db():
        with SessionLocal() as db:
            yield db

    app.dependency_overrides[get_db] = _override_db
    return engine, SessionLocal, app, user


def _auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {settings.get_effective_api_token()}"}


def test_mesh_pair_code_is_idempotent_while_active_and_avoids_409_conflict(tmp_path):
    engine, SessionLocal, app, user = _make_isolated_app(tmp_path, "qa_mesh_pair.db")
    try:
        # Pre-seed an active paired device with the same device_id to verify no UNIQUE 409 collision
        with SessionLocal() as db:
            db.add(
                MeshPairing(
                    user_id=user.id,
                    device_id="phone_existing_1",
                    device_name="Existing Phone",
                    device_type="phone_mobile",
                    pairing_token="tok_existing_active",
                    is_active=True,
                )
            )
            db.commit()

        with TestClient(app) as client:
            r1 = client.post(
                "/api/mesh/pair/code",
                json={"device_id": "phone_existing_1", "device_name": "Mobile Phone", "device_type": "phone_mobile"},
                headers=_auth_headers(),
            )
            assert r1.status_code == 200, r1.text
            d1 = r1.json()
            assert len(d1["pairing_code"]) == 6

            # Calling POST /api/mesh/pair/code a second time while active returns the exact same code (200, no 409)
            r2 = client.post(
                "/api/mesh/pair/code",
                json={"device_id": "phone_existing_1", "device_name": "Mobile Phone", "device_type": "phone_mobile"},
                headers=_auth_headers(),
            )
            assert r2.status_code == 200, r2.text
            d2 = r2.json()
            assert d2["pairing_code"] == d1["pairing_code"]
            assert d2["token"] == d1["token"]

            # Explicit force_new=True mints a fresh token with 200 OK
            r3 = client.post(
                "/api/mesh/pair/code",
                json={"device_id": "phone_existing_1", "force_new": True},
                headers=_auth_headers(),
            )
            assert r3.status_code == 200, r3.text
            assert r3.json()["token"] != d1["token"]
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_chat_fast_path_auto_titles_generic_conversation_and_redacts_secrets(tmp_path):
    engine, SessionLocal, app, _user = _make_isolated_app(tmp_path, "qa_chat_title.db")
    try:
        with TestClient(app) as client:
            # 1. Create generic "Conversation" and send fast-path "what time is it"
            c_resp = client.post("/api/chat/conversations", json={"title": "Conversation"}, headers=_auth_headers())
            assert c_resp.status_code == 201
            cid = c_resp.json()["id"]

            m_resp = client.post(
                f"/api/chat/conversations/{cid}/messages",
                json={"content": "what time is it"},
                headers=_auth_headers(),
            )
            assert m_resp.status_code == 200, m_resp.text
            assert m_resp.json()["fast_path"] is True

            with SessionLocal() as db:
                conv = db.query(AIConversation).filter(AIConversation.id == cid).first()
                assert conv is not None
                assert conv.title == "What time is it"

            # 2. Verify secret-bearing prompt is scrubbed before persisting title
            c2 = client.post("/api/chat/conversations", json={"title": "Conversation"}, headers=_auth_headers())
            cid2 = c2.json()["id"]
            fake_tok = "sk-" + "proj-" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"
            m2 = client.post(
                f"/api/chat/conversations/{cid2}/messages",
                json={"content": f"/memory remove {fake_tok}"},
                headers=_auth_headers(),
            )
            assert m2.status_code == 200, m2.text

            with SessionLocal() as db:
                conv2 = db.query(AIConversation).filter(AIConversation.id == cid2).first()
                assert conv2 is not None
                assert conv2.title != "Conversation"
                assert fake_tok not in conv2.title
                assert len(conv2.title) <= 52
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
