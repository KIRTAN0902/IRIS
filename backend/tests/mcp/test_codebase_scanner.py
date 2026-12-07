"""Deterministic offline tests for CodebaseScanner, BrainGateway manifest lookup, and iris_scan_codebase."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.mcp.codebase_scanner import CodebaseScanner
from app.mcp.gateway import BrainGateway, INTENT_EXACT_IDENTIFIER
from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
from app.mcp.policy import ContextPolicyEngine
from app.mcp.service import IrisBrainService
from app.models.knowledge_brain import KBEpisode, KBNode


def _build_mock_repo(root: Path) -> Path:
    """Create a realistic multi-language mock repository on tmp_path."""
    root.mkdir(parents=True, exist_ok=True)
    # .gitignore
    (root / ".gitignore").write_text("ignored_dir/\n*.log\n", encoding="utf-8")

    # Ignored junk that MUST never appear in scan output
    (root / "ignored_dir").mkdir(parents=True)
    (root / "ignored_dir" / "secret_notes.py").write_text("class ShouldNotExist: pass\n", encoding="utf-8")
    (root / "debug.log").write_text("log line\n", encoding="utf-8")
    (root / "node_modules" / "leftpad").mkdir(parents=True)
    (root / "node_modules" / "leftpad" / "index.js").write_text(
        "export function leftpadJunk() { return 'junk'; }\n", encoding="utf-8"
    )

    # .env (contains fake secret value that MUST NEVER leak!) & .env.example
    (root / ".env").write_text(
        "STRIPE_SECRET_KEY=sk-super-secret-value-DO-NOT-LEAK-99999\n"
        "GEMINI_API_KEY=AIzaFakeSecretValueDoNotLeak12345\n",
        encoding="utf-8",
    )
    (root / ".env.example").write_text(
        "DATABASE_URL=sqlite:///./app.db\n"
        "GEMINI_API_KEY=\n",
        encoding="utf-8",
    )

    # Backend Python: FastAPI routes, Pydantic + SQLAlchemy models, service class, MCP tool
    (root / "backend" / "app" / "routes").mkdir(parents=True)
    (root / "backend" / "app" / "routes" / "orders.py").write_text(
        '"""Order HTTP endpoints and OrderService."""\n'
        "import os\n"
        "from fastapi import APIRouter\n"
        "from pydantic import BaseModel\n\n"
        "router = APIRouter()\n"
        'API_KEY = os.getenv("GEMINI_API_KEY")\n\n'
        "class OrderCreate(BaseModel):\n"
        "    sku: str\n"
        "    quantity: int\n\n"
        "class OrderRecord(Base):\n"
        '    __tablename__ = "orders"\n'
        "    id: int\n"
        "    sku: str\n\n"
        "class OrderService:\n"
        '    """Core order processing engine."""\n'
        "    def create_order(self, payload: OrderCreate) -> dict:\n"
        "        return {'ok': True}\n\n"
        '@router.get("/api/orders")\n'
        "def list_orders():\n"
        "    return []\n\n"
        '@router.post("/api/orders")\n'
        "def post_order(payload: OrderCreate):\n"
        "    return payload\n",
        encoding="utf-8",
    )

    # Frontend TypeScript React component
    (root / "frontend" / "src" / "pages").mkdir(parents=True)
    (root / "frontend" / "src" / "pages" / "OrdersDashboard.tsx").write_text(
        'import React from "react";\n'
        "export interface OrderItem { id: string; sku: string; }\n"
        "export function OrdersDashboard() {\n"
        "  const base = import.meta.env.VITE_API_BASE;\n"
        '  fetch("/api/orders");\n'
        '  return <Route path="/orders" element={<div />} />;\n'
        "}\n",
        encoding="utf-8",
    )

    # SQL Schema
    (root / "db").mkdir(parents=True)
    (root / "db" / "schema.sql").write_text(
        "CREATE TABLE IF NOT EXISTS audit_logs (\n"
        "    id INTEGER PRIMARY KEY,\n"
        "    event_type TEXT NOT NULL,\n"
        "    created_at TEXT\n"
        ");\n"
        "CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(title, body);\n"
        "CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_logs(created_at);\n",
        encoding="utf-8",
    )

    # Manifests, docs, scripts
    (root / "requirements.txt").write_text("fastapi==0.115.0\nsqlalchemy>=2.0\nsqlite-vec\n", encoding="utf-8")
    (root / "package.json").write_text(
        json.dumps({"dependencies": {"react": "^19.0.0"}, "devDependencies": {"vite": "^6.0.0"}, "scripts": {"dev": "vite"}}),
        encoding="utf-8",
    )
    (root / "README.md").write_text(
        "# Nexus Commerce Engine\n\nOrder processing and audit trail microservice.\n\n## Architecture\nFastAPI + React.\n",
        encoding="utf-8",
    )
    (root / "start.ps1").write_text("# Start Nexus dev stack\nuvicorn backend.app.main:app\n", encoding="utf-8")
    return root


@pytest.fixture()
def scanner_env(tmp_path: Path):
    repo_dir = _build_mock_repo(tmp_path / "mock_nexus_repo")
    db_file = tmp_path / "scanner_test.db"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = SessionLocal()

    organizer = KnowledgeOrganizer(embedding_service=EmbeddingService(allow_remote=False))
    policy = ContextPolicyEngine()
    service = IrisBrainService(organizer=organizer, policy=policy)
    scanner = CodebaseScanner(organizer=organizer)

    yield db, repo_dir, scanner, service, organizer

    db.close()
    engine.dispose()


def test_full_multi_language_extraction_and_secret_safety(scanner_env) -> None:
    db, repo_dir, scanner, _service, _org = scanner_env
    bp = scanner.scan(repo_dir, project="nexus", db=db, store_manifest=True)

    # 1. Routes extracted
    route_paths = {r["path_or_name"] for r in bp["api_routes_and_tools"]}
    assert "/api/orders" in route_paths
    methods = {(r["method_or_type"], r["handler"]) for r in bp["api_routes_and_tools"]}
    assert ("GET", "list_orders") in methods
    assert ("POST", "post_order") in methods

    # 2. Python classes & data models extracted
    model_names = {m["name"] for m in bp["data_models_and_tables"]}
    assert {"OrderCreate", "orders", "audit_logs", "docs_fts", "idx_audit_ts"}.issubset(model_names)
    py_mods = {m["file"]: m for m in bp["core_modules_and_symbols"]}
    assert "backend/app/routes/orders.py" in py_mods
    assert any("OrderService" in c for c in py_mods["backend/app/routes/orders.py"]["classes"])

    # 3. TypeScript React component, interface, and route extracted
    fe_by_file = {c["file"]: c for c in bp["frontend_pages_and_components"]}
    assert "frontend/src/pages/OrdersDashboard.tsx" in fe_by_file
    assert "OrdersDashboard" in fe_by_file["frontend/src/pages/OrdersDashboard.tsx"]["exports"]
    assert "OrderItem" in fe_by_file["frontend/src/pages/OrdersDashboard.tsx"]["interfaces"]
    assert "/orders" in fe_by_file["frontend/src/pages/OrdersDashboard.tsx"]["routes"]

    # 4. Env variable NAMES extracted (never values!)
    env_keys = set(bp["entrypoints_and_env_keys"]["env_keys"])
    assert {"GEMINI_API_KEY", "DATABASE_URL", "STRIPE_SECRET_KEY", "VITE_API_BASE"}.issubset(env_keys)

    # 5. Stack detected
    assert "FastAPI" in bp["dependencies_and_stack"]["frameworks"]
    assert "React" in bp["dependencies_and_stack"]["frameworks"]
    assert "sqlite-vec" in bp["dependencies_and_stack"]["databases"]
    assert "Vite" in bp["dependencies_and_stack"]["build_tools"]

    # 6. Strict secret & ignore exclusion (zero leaks in blueprint OR stored kb_episodes!)
    serialized = json.dumps(bp)
    assert "sk-super-secret-value-DO-NOT-LEAK-99999" not in serialized
    assert "AIzaFakeSecretValueDoNotLeak12345" not in serialized
    assert "leftpadJunk" not in serialized
    assert "ShouldNotExist" not in serialized
    assert "node_modules" not in serialized

    ep = db.query(KBEpisode).filter(KBEpisode.source_type == "codebase_scan").first()
    assert ep is not None
    assert "sk-super-secret-value-DO-NOT-LEAK-99999" not in (ep.raw_content or "")
    assert "sk-super-secret-value-DO-NOT-LEAK-99999" not in (ep.structured_json or "")


def test_incremental_delta_detection(scanner_env) -> None:
    db, repo_dir, scanner, _service, _org = scanner_env

    # First scan
    bp1 = scanner.scan(repo_dir, project="nexus", db=db, store_manifest=True)
    assert bp1["project_meta"]["delta_since_last_scan"]["is_first_scan"] is True
    fp1 = bp1["project_meta"]["repo_fingerprint"]
    total = bp1["project_meta"]["total_files_scanned"]

    # Second scan with zero changes
    bp2 = scanner.scan(repo_dir, project="nexus", db=db, store_manifest=True)
    d2 = bp2["project_meta"]["delta_since_last_scan"]
    assert d2["is_first_scan"] is False
    assert d2["changed_count"] == 0
    assert d2["added_count"] == 0
    assert d2["deleted_count"] == 0
    assert d2["unchanged_count"] == total
    assert bp2["project_meta"]["repo_fingerprint"] == fp1

    # Modify 1 file and re-scan
    orders_file = repo_dir / "backend" / "app" / "routes" / "orders.py"
    orders_file.write_text(orders_file.read_text(encoding="utf-8") + "\n# updated\n", encoding="utf-8")
    bp3 = scanner.scan(repo_dir, project="nexus", db=db, store_manifest=True)
    d3 = bp3["project_meta"]["delta_since_last_scan"]
    assert d3["changed_count"] == 1
    assert d3["changed_files"] == ["backend/app/routes/orders.py"]
    assert bp3["project_meta"]["repo_fingerprint"] != fp1


def test_sleeping_status_preserved_and_manifest_searchable_via_gateway(scanner_env) -> None:
    db, repo_dir, _scanner, service, organizer = scanner_env

    # Seed project:nexus as a sleeping project
    organizer.resolve_or_create_node(
        db,
        "project",
        "NEXUS",
        canonical_key="project:nexus",
        summary="Sleeping cold-reference commerce project.",
        status="sleeping",
        importance=0.85,
        source_client="iris_chat",
    )
    db.commit()

    node_count_before = db.query(KBNode).count()

    # Scan via IrisBrainService.scan_codebase (outbound policy-gated)
    res = service.scan_codebase(
        db,
        client_id="antigravity",
        repo_path=str(repo_dir),
        project="nexus",
        store_manifest=True,
        preserve_status=True,
    )
    assert res["policy"]["allowed"] is True
    assert res["project_meta"]["project_status"] == "sleeping"

    # Verify sleeping status is preserved AND zero extra file nodes were created in kb_nodes
    proj = db.query(KBNode).filter(KBNode.canonical_key == "project:nexus").first()
    assert proj is not None and proj.status == "sleeping"
    assert db.query(KBNode).count() == node_count_before

    # Verify exact symbol & file path lookups resolve immediately via BrainGateway (exact_identifier)
    gw = BrainGateway(organizer=organizer)
    for query_text, expected_file in (
        ("OrderService", "backend/app/routes/orders.py"),
        ("OrdersDashboard", "frontend/src/pages/OrdersDashboard.tsx"),
        ("backend/app/routes/orders.py", "backend/app/routes/orders.py"),
    ):
        qres = gw.query(db, query_text, limit=5)
        assert qres.intent == INTENT_EXACT_IDENTIFIER
        matches = qres.diagnostics.get("manifest_matches") or []
        assert any(m["file"] == expected_file for m in matches), f"Expected {expected_file} in {matches}"
        assert any(
            n["canonical_key"] == "project:nexus"
            and n.get("lifecycle_flag") == "[SLEEPING PROJECT — REFERENCE]"
            for n in qres.nodes
        )
