"""Tests for ChatGPT & Gemini historical chat importer, idempotency, and iris-sync skill."""

from __future__ import annotations

import json
import os
import zipfile
from pathlib import Path

import yaml
from sqlalchemy.orm import Session

from app.mcp.history_importer import (
    import_sessions,
    parse_chatgpt_export,
    parse_gemini_export,
)
from app.models.knowledge_brain import KBEpisode, KBNode

RAW_GEMINI_KEY = "AIzaSyD998877665544332211abcdefghijklmnop"


def _sample_chatgpt_conversations() -> list[dict]:
    """Conversation tree with system/tool nodes, an abandoned edit branch, and an active branch."""
    return [
        {
            "id": "conv-iris-001",
            "title": "IRIS SQLite WAL Architecture",
            "create_time": 1764892800.0,
            "current_node": "n_asst_active",
            "mapping": {
                "n_root": {
                    "id": "n_root",
                    "parent": None,
                    "message": {
                        "author": {"role": "system"},
                        "content": {"parts": ["You are a helpful assistant."]},
                    },
                },
                "n_user_1": {
                    "id": "n_user_1",
                    "parent": "n_root",
                    "message": {
                        "author": {"role": "user"},
                        "create_time": 1764892801.0,
                        "content": {"parts": ["Should IRIS use SQLite WAL + sqlite-vec locally?"]},
                    },
                },
                "n_tool_1": {
                    "id": "n_tool_1",
                    "parent": "n_user_1",
                    "message": {
                        "author": {"role": "tool"},
                        "content": {"parts": ["internal tool trace"]},
                    },
                },
                "n_asst_abandoned": {
                    "id": "n_asst_abandoned",
                    "parent": "n_user_1",
                    "message": {
                        "author": {"role": "assistant"},
                        "content": {"parts": ["ABANDONED BRANCH: Use an external Postgres daemon."]},
                    },
                },
                "n_asst_active": {
                    "id": "n_asst_active",
                    "parent": "n_tool_1",
                    "message": {
                        "author": {"role": "assistant"},
                        "create_time": 1764892810.0,
                        "content": {
                            "parts": [
                                "We decided to keep everything inside local iris.db with WAL mode, FTS5, and sqlite-vec for zero background RAM."
                            ]
                        },
                    },
                },
            },
        }
    ]


def test_chatgpt_tree_branch_parser_json_and_zip(tmp_path: Path) -> None:
    """Only the active current_node user/assistant path is parsed from both JSON and .zip."""
    json_file = tmp_path / "conversations.json"
    json_file.write_text(json.dumps(_sample_chatgpt_conversations()), encoding="utf-8")

    zip_file = tmp_path / "chatgpt_export.zip"
    with zipfile.ZipFile(zip_file, "w") as zf:
        zf.write(json_file, arcname="conversations.json")

    for src in (json_file, zip_file):
        sessions = parse_chatgpt_export(src)
        assert len(sessions) == 1
        s = sessions[0]
        assert s.external_id == "conv-iris-001"
        assert s.title == "IRIS SQLite WAL Architecture"
        assert [m["role"] for m in s.messages] == ["user", "assistant"]
        assert "ABANDONED BRANCH" not in s.raw_transcript
        assert "internal tool trace" not in s.raw_transcript
        assert "local iris.db with WAL mode" in s.raw_transcript


def test_gemini_takeout_json_and_html_clustering(tmp_path: Path) -> None:
    """4 flat Takeout entries spanning two sessions > 30 min apart cluster into 2 coherent episodes."""
    json_entries = [
        {
            "title": "Prompted Design IRIS Brain schema",
            "time": "2026-12-01T10:00:00Z",
            "safeHtmlItem": [{"html": "<p>Use <b>kb_nodes</b> and <pre><code>CREATE TABLE kb_edges</code></pre></p>"}],
        },
        {
            "title": "Prompted Add FTS5 virtual table",
            "time": "2026-12-01T10:12:00Z",
            "safeHtmlItem": [{"html": "<p>Sync kb_nodes_fts on every node upsert.</p>"}],
        },
        # > 30 minutes later -> Session 2
        {
            "title": "Prompted Build Brave MV3 extension",
            "time": "2026-12-01T12:00:00Z",
            "safeHtmlItem": [{"html": "<p>Route all localhost calls through background.js.</p>"}],
        },
        {
            "title": "Prompted Add offline queue in chrome.storage.local",
            "time": "2026-12-01T12:10:00Z",
            "safeHtmlItem": [{"html": "<p>Flush queue automatically when IRIS opens.</p>"}],
        },
    ]
    json_path = tmp_path / "MyActivity.json"
    json_path.write_text(json.dumps(json_entries), encoding="utf-8")

    sessions_json = parse_gemini_export(json_path, session_gap_minutes=30)
    assert len(sessions_json) == 2
    assert len(sessions_json[0].messages) == 4  # 2 user + 2 assistant
    assert len(sessions_json[1].messages) == 4
    assert "```" in sessions_json[0].raw_transcript
    assert "CREATE TABLE kb_edges" in sessions_json[0].raw_transcript

    # HTML fallback fixture
    html_doc = """
    <html><body>
      <div class="outer-cell">
        <div class="content-cell">Prompted Design IRIS Brain schema<br>Dec 1, 2026, 10:00:00 AM UTC<br><p>Use kb_nodes table.</p></div>
      </div>
      <div class="outer-cell">
        <div class="content-cell">Prompted Add FTS5 index<br>Dec 1, 2026, 10:15:00 AM UTC<br><p>Keep FTS5 synced.</p></div>
      </div>
      <div class="outer-cell">
        <div class="content-cell">Prompted Build Brave extension<br>Dec 1, 2026, 12:30:00 PM UTC<br><p>Use Shadow DOM.</p></div>
      </div>
      <div class="outer-cell">
        <div class="content-cell">Prompted Add offline queue<br>Dec 1, 2026, 12:40:00 PM UTC<br><p>Store in chrome.storage.local.</p></div>
      </div>
    </body></html>
    """
    html_path = tmp_path / "MyActivity.html"
    html_path.write_text(html_doc, encoding="utf-8")

    sessions_html = parse_gemini_export(html_path, session_gap_minutes=30)
    assert len(sessions_html) == 2
    assert len(sessions_html[0].messages) == 4
    assert len(sessions_html[1].messages) == 4


def test_lossless_inbound_and_scrubbed_distill_prompt(db: Session, tmp_path: Path) -> None:
    """Distill prompt receives redacted key while SQLite kb_episodes.raw_content stays 100% verbatim."""
    convs = _sample_chatgpt_conversations()
    convs[0]["mapping"]["n_asst_active"]["message"]["content"]["parts"] = [
        f"We decided to keep local key {RAW_GEMINI_KEY} inside .env and never leak it externally."
    ]
    json_file = tmp_path / "with_secret.json"
    json_file.write_text(json.dumps(convs), encoding="utf-8")
    sessions = parse_chatgpt_export(json_file)

    seen_prompts: list[str] = []

    def fake_distill(scrubbed_text: str) -> list[dict]:
        seen_prompts.append(scrubbed_text)
        return [
            {
                "node_type": "decision",
                "title": "Keep secrets local",
                "summary": "Keep API keys in local .env only.",
            }
        ]

    stats = import_sessions(
        db,
        sessions,
        project_map={"iris": ["iris", "sqlite"]},
        distill=True,
        distill_fn=fake_distill,
    )
    assert stats["imported"] == 1
    assert len(seen_prompts) == 1
    assert RAW_GEMINI_KEY not in seen_prompts[0]
    assert "[REDACTED:" in seen_prompts[0] and "API_KEY]" in seen_prompts[0]

    # Local SQLite episode preserves raw secret 100% verbatim
    ep = db.query(KBEpisode).filter(KBEpisode.source_type == "history_import").first()
    assert ep is not None
    assert RAW_GEMINI_KEY in ep.raw_content
    assert ep.project_key == "project:iris"


def test_dry_run_and_strict_idempotency(db: Session, tmp_path: Path) -> None:
    """Dry-run writes 0 rows; live import writes once; second run skips 100% as duplicates."""
    json_file = tmp_path / "conversations.json"
    json_file.write_text(json.dumps(_sample_chatgpt_conversations()), encoding="utf-8")
    sessions = parse_chatgpt_export(json_file)

    # 1. Dry-run writes 0 rows
    dry = import_sessions(db, sessions, dry_run=True)
    assert dry["dry_run"] is True
    assert dry["would_import"] == 1
    assert dry["imported"] == 0
    assert db.query(KBEpisode).count() == 0
    assert db.query(KBNode).count() == 0

    # 2. First live import
    first = import_sessions(db, sessions, project_map={"iris": ["iris"]})
    assert first["imported"] == 1
    assert first["skipped_duplicates"] == 0
    assert db.query(KBEpisode).filter(KBEpisode.source_type == "history_import").count() == 1

    # 3. Re-running exact same import skips 100%
    second = import_sessions(db, sessions, project_map={"iris": ["iris"]})
    assert second["imported"] == 0
    assert second["skipped_duplicates"] == 1
    assert db.query(KBEpisode).filter(KBEpisode.source_type == "history_import").count() == 1


def test_iris_sync_skill_frontmatter_and_mcp_tool_references() -> None:
    """Global iris-sync skill and tracked docs mirror have valid YAML frontmatter & exact tool names."""
    global_skill = Path(os.environ["USERPROFILE"]) / ".gemini" / "config" / "skills" / "iris-sync" / "SKILL.md"
    repo_mirror = Path(__file__).resolve().parents[3] / "docs" / "agy_iris_sync_skill.md"

    for path in (global_skill, repo_mirror):
        assert path.exists(), f"Missing skill file: {path}"
        content = path.read_text(encoding="utf-8")
        assert content.startswith("---")
        parts = content.split("---", 2)
        assert len(parts) >= 3
        fm = yaml.safe_load(parts[1])
        assert fm["name"] == "iris-sync"
        assert isinstance(fm["description"], str) and len(fm["description"]) > 20
        for tool_name in (
            "iris_list_handoffs",
            "iris_claim_handoff",
            "iris_get_context_pack",
            "iris_log_checkpoint",
        ):
            assert tool_name in content


def test_split_chatgpt_export_shards_zip_and_directory_deduplication(tmp_path: Path) -> None:
    """Split conversations-000.json + conversations-001.json merge cleanly and deduplicate by id."""
    shard0 = _sample_chatgpt_conversations()
    shard0[0]["update_time"] = 1764892900.0

    # Shard 1 has a newer version of conv-iris-001 PLUS a second distinct conversation
    newer_conv1 = json.loads(json.dumps(shard0[0]))
    newer_conv1["update_time"] = 1764899999.0
    newer_conv1["mapping"]["n_asst_active"]["message"]["content"]["parts"] = [
        "UPDATED SHARD VERSION: Use local iris.db WAL + sqlite-vec with ontology grounding."
    ]
    conv2 = {
        "id": "conv-iris-002",
        "title": "IRIS Extension Architecture",
        "create_time": 1764900000.0,
        "update_time": 1764900100.0,
        "current_node": "c2_a",
        "mapping": {
            "c2_u": {
                "id": "c2_u",
                "parent": None,
                "message": {"author": {"role": "user"}, "content": {"parts": ["Build MV3 extension."]}},
            },
            "c2_a": {
                "id": "c2_a",
                "parent": "c2_u",
                "message": {"author": {"role": "assistant"}, "content": {"parts": ["Route calls via background.js."]}},
            },
        },
    }
    shard1 = [newer_conv1, conv2]

    export_dir = tmp_path / "split_export"
    export_dir.mkdir()
    (export_dir / "conversations-000.json").write_text(json.dumps(shard0), encoding="utf-8")
    (export_dir / "conversations-001.json").write_text(json.dumps(shard1), encoding="utf-8")

    split_zip = tmp_path / "split_export.zip"
    with zipfile.ZipFile(split_zip, "w") as zf:
        zf.write(export_dir / "conversations-000.json", arcname="conversations-000.json")
        zf.write(export_dir / "conversations-001.json", arcname="conversations-001.json")

    for src in (export_dir, split_zip):
        sessions = parse_chatgpt_export(src)
        assert len(sessions) == 2
        by_id = {s.external_id: s for s in sessions}
        assert set(by_id.keys()) == {"conv-iris-001", "conv-iris-002"}
        assert "UPDATED SHARD VERSION" in by_id["conv-iris-001"].raw_transcript
        assert "ABANDONED BRANCH" not in by_id["conv-iris-001"].raw_transcript


def test_live_parent_child_skeleton_grounding_attaches_to_existing_hubs(db: Session) -> None:
    """Extracted child nodes attach to EXACT existing project:iris and person:tirthraj IDs (0 duplicates, 0 general drift)."""
    from datetime import datetime
    from app.mcp.history_importer import ImportedSession
    from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
    from app.models.knowledge_brain import KBEdge

    org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    goal_node = org.resolve_or_create_node(db, "goal", "Ship IRIS", canonical_key="goal:ship-iris")
    proj_node = org.resolve_or_create_node(
        db, "project", "IRIS", canonical_key="project:iris", aliases=["IRIS OS"]
    )
    person_node = org.resolve_or_create_node(db, "person", "Tirthraj", canonical_key="person:tirthraj")
    db.commit()

    sess = ImportedSession(
        source="chatgpt",
        external_id="conv-skeleton-001",
        title="Sync with Tirthraj on IRIS OS",
        started_at=datetime(2026, 11, 10, 10, 0, 0),
        messages=[
            {"role": "user", "content": "Tirthraj and I reviewed IRIS OS architecture for the Ship IRIS milestone."},
            {
                "role": "assistant",
                "content": "We decided to keep IRIS OS completely local on SQLite WAL with zero background daemons.",
            },
        ],
    )

    stats = import_sessions(db, [sess])
    assert stats["imported"] == 1
    assert stats["matched_existing_hubs"].get("project:iris") == 1
    assert stats["matched_existing_hubs"].get("person:tirthraj") == 1

    # 0 duplicate project/person hubs and 0 drift into project:general
    assert db.query(KBNode).filter(KBNode.canonical_key == "project:general").count() == 0
    assert db.query(KBNode).filter(KBNode.node_type == "project").count() == 1
    assert db.query(KBNode).filter(KBNode.node_type == "person").count() == 1

    # Child decision node attached directly to EXACT existing project:iris and person:tirthraj IDs
    dec = db.query(KBNode).filter(KBNode.node_type == "decision").first()
    assert dec is not None
    edges_to_proj = (
        db.query(KBEdge)
        .filter(KBEdge.source_node_id == dec.id, KBEdge.target_node_id == proj_node.id)
        .all()
    )
    edges_to_person = (
        db.query(KBEdge)
        .filter(KBEdge.source_node_id == dec.id, KBEdge.target_node_id == person_node.id)
        .all()
    )
    edges_to_goal = (
        db.query(KBEdge)
        .filter(KBEdge.source_node_id == dec.id, KBEdge.target_node_id == goal_node.id)
        .all()
    )
    assert len(edges_to_proj) >= 1
    assert len(edges_to_person) >= 1
    assert len(edges_to_goal) >= 1


def test_chronological_supersedes_chaining_on_out_of_order_sessions(db: Session) -> None:
    """Out-of-order Nov & Sept sessions are sorted chronologically and chained via nov -[SUPERSEDES]-> sept."""
    from datetime import datetime
    from app.mcp.history_importer import ImportedSession
    from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
    from app.models.knowledge_brain import KBEdge

    org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    org.resolve_or_create_node(db, "project", "IRIS", canonical_key="project:iris")
    db.commit()

    # Deliberately supply November BEFORE September
    nov_session = ImportedSession(
        source="chatgpt",
        external_id="conv-voice-nov",
        title="IRIS voice model upgrade",
        started_at=datetime(2026, 11, 15, 14, 0, 0),
        messages=[
            {"role": "user", "content": "Upgrade IRIS voice pipeline model."},
            {"role": "assistant", "content": "We decided to use gemini-4-live for IRIS voice realtime audio streaming."},
        ],
    )
    sept_session = ImportedSession(
        source="chatgpt",
        external_id="conv-voice-sept",
        title="IRIS voice model selection",
        started_at=datetime(2026, 9, 10, 9, 0, 0),
        messages=[
            {"role": "user", "content": "Pick initial IRIS voice pipeline model."},
            {"role": "assistant", "content": "We decided to use gemini-3.8-live for IRIS voice realtime audio streaming."},
        ],
    )

    stats = import_sessions(db, [nov_session, sept_session])
    assert stats["imported"] == 2
    assert stats["supersedes_count"] >= 1

    # Phase 7.1: 1 topic = 1 living node updated in-place chronologically (Sept -> Nov) with history
    decisions = db.query(KBNode).filter(KBNode.node_type == "decision").all()
    assert len(decisions) == 1
    live_node = decisions[0]
    assert live_node.status == "active"
    assert "gemini-4-live" in live_node.summary

    attrs = json.loads(live_node.attributes_json or "{}")
    history = attrs.get("history") or []
    assert len(history) >= 1
    assert any("gemini-3.8-live" in (h.get("previous_summary") or "") for h in history)


def test_lean_fingerprint_only_mode_and_idempotency(db: Session, tmp_path: Path) -> None:
    """fingerprint_only=True populates graph nodes/edges without storing raw transcript and deduplicates 100%."""
    json_file = tmp_path / "conversations.json"
    json_file.write_text(json.dumps(_sample_chatgpt_conversations()), encoding="utf-8")
    sessions = parse_chatgpt_export(json_file)

    first = import_sessions(db, sessions, project_map={"iris": ["iris"]}, fingerprint_only=True)
    assert first["imported"] == 1
    assert first["fingerprint_only"] is True
    assert db.query(KBNode).filter(KBNode.canonical_key == "project:iris").count() == 1
    assert db.query(KBNode).filter(KBNode.node_type == "decision").count() >= 1

    ep = db.query(KBEpisode).filter(KBEpisode.source_type == "history_import").first()
    assert ep is not None
    assert ep.raw_content.startswith("[fingerprint-only import:")
    assert "local iris.db with WAL mode" not in ep.raw_content

    # Re-running the exact same import skips 100% as duplicates
    second = import_sessions(db, sessions, project_map={"iris": ["iris"]}, fingerprint_only=True)
    assert second["imported"] == 0
    assert second["skipped_duplicates"] == 1


def test_ontology_distill_receives_live_skeleton_and_scrubbed_prompt(db: Session, tmp_path: Path) -> None:
    """2-arg distill_fn receives live graph skeleton AND scrubbed prompt while SQLite stores verbatim."""
    from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer

    org = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    org.resolve_or_create_node(db, "project", "IRIS", canonical_key="project:iris")
    db.commit()

    convs = _sample_chatgpt_conversations()
    convs[0]["mapping"]["n_asst_active"]["message"]["content"]["parts"] = [
        f"We decided to store {RAW_GEMINI_KEY} only in local .env for IRIS."
    ]
    json_file = tmp_path / "distill_secret.json"
    json_file.write_text(json.dumps(convs), encoding="utf-8")
    sessions = parse_chatgpt_export(json_file)

    captured: dict = {}

    def ontology_distill(scrubbed_text: str, skeleton: list[dict]) -> dict:
        captured["text"] = scrubbed_text
        captured["skeleton_keys"] = [h["canonical_key"] for h in skeleton]
        return {
            "parent_hubs": [{"canonical_key": "project:iris", "node_type": "project", "title": "IRIS"}],
            "nodes": [
                {
                    "node_type": "decision",
                    "topic_key": "env-secrets-policy",
                    "title": "Keep API keys in local .env",
                    "summary": "Keep API keys in local .env only.",
                    "parent_key": "project:iris",
                    "relation": "DECIDED_FOR",
                    "supersedes_topic_key": None,
                }
            ],
            "skip_trivial": False,
        }

    stats = import_sessions(db, sessions, distill=True, distill_fn=ontology_distill, fingerprint_only=False)
    assert stats["imported"] == 1
    assert "project:iris" in captured["skeleton_keys"]
    assert RAW_GEMINI_KEY not in captured["text"]
    assert "[REDACTED:" in captured["text"]

    ep = db.query(KBEpisode).filter(KBEpisode.source_type == "history_import").first()
    assert ep is not None and RAW_GEMINI_KEY in ep.raw_content
