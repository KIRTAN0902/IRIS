"""Standalone `stdio` MCP Server (`iris-brain`) backed by IrisBrainService.

Runs strictly as an on-demand `stdio` child process spawned by an MCP host
(Antigravity `agy`, ChatGPT Desktop, Claude Code) and exits cleanly when
`stdin` closes. All logging is routed strictly to `sys.stderr` and
`backend/iris_mcp.log` so `stdout` carries ONLY valid JSON-RPC frames.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable, Generator

from mcp.server import MCPServer
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

_BACKEND_DIR = Path(__file__).resolve().parents[2]
_LOG_FILE = _BACKEND_DIR / "iris_mcp.log"


def _configure_stdio_logging() -> logging.Logger:
    """Route all Python/SQLAlchemy/MCP logging strictly to stderr + rotating log file."""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in list(root.handlers):
        root.removeHandler(handler)

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setFormatter(fmt)
    root.addHandler(stderr_handler)

    try:
        file_handler = RotatingFileHandler(
            str(_LOG_FILE), maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8"
        )
        file_handler.setFormatter(fmt)
        root.addHandler(file_handler)
    except Exception:
        pass

    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    return logging.getLogger("iris.mcp.server")


def _build_session_factory(db_path: str | None = None) -> Callable[[], Session]:
    """Return a short-lived SQLAlchemy session factory for iris.db or an isolated test DB."""
    if not db_path:
        from app.core.database import SessionLocal

        return SessionLocal

    resolved = Path(db_path).resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    eng = create_engine(
        f"sqlite:///{resolved.as_posix()}",
        connect_args={"check_same_thread": False},
        echo=False,
    )

    @event.listens_for(eng, "connect")
    def _set_sqlite_pragmas(dbapi_connection, _connection_record):  # noqa: ANN001
        if dbapi_connection.__class__.__module__.startswith("sqlite3"):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()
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

    import app.models  # noqa: F401
    from app.core.database import Base

    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)


def create_mcp_server(
    client_id: str | None = None,
    *,
    db_path: str | None = None,
    session_factory: Callable[[], Session] | None = None,
) -> MCPServer:
    """Build and wire the `iris-brain` MCPServer with 8 tools, 1 resource template, and 2 prompts."""
    from app.mcp.organizer import EmbeddingService, KnowledgeOrganizer
    from app.mcp.policy import ContextPolicyEngine
    from app.mcp.service import IrisBrainService

    resolved_client = (client_id or os.environ.get("IRIS_MCP_CLIENT") or "unknown").strip() or "unknown"
    resolved_db_path = db_path or os.environ.get("IRIS_DB_PATH") or None
    make_session = session_factory or _build_session_factory(resolved_db_path)

    service = IrisBrainService(
        organizer=KnowledgeOrganizer(embedding_service=EmbeddingService()),
        policy=ContextPolicyEngine(),
    )

    @contextmanager
    def _session_scope() -> Generator[Session, None, None]:
        db = make_session()
        try:
            yield db
        finally:
            db.close()

    mcp = MCPServer(
        name="iris-brain",
        instructions=(
            "IRIS Brain local knowledge graph and cross-agent coordination server. "
            "Use iris_get_context_pack and iris_list_handoffs to orient at session start, "
            "iris_get_progress_delta to fetch only unseen checkpoints, and iris_log_checkpoint "
            "or iris_create_handoff to persist work."
        ),
        log_level="WARNING",
    )

    # ------------------------------------------------------------------
    # OUTBOUND TOOLS (Egress Policy-Gated)
    # ------------------------------------------------------------------

    @mcp.tool()
    def iris_get_context_pack(
        project: str | None = None,
        task_hint: str = "",
        max_tokens: int = 1500,
    ) -> dict[str, Any]:
        """Return a token-budgeted project hub context pack (or global active briefing if project is omitted)."""
        with _session_scope() as db:
            return service.get_context_pack(
                db,
                client_id=resolved_client,
                project=project,
                task_hint=task_hint,
                max_tokens=max_tokens,
            )

    @mcp.tool()
    def iris_get_progress_delta(
        project: str,
        include: list[str] | None = None,
        advance_cursor: bool = True,
    ) -> dict[str, Any]:
        """Return only checkpoints/episodes newer than this client's sync cursor for the project."""
        with _session_scope() as db:
            return service.get_progress_delta(
                db,
                client_id=resolved_client,
                project=project,
                include=include,
                advance_cursor=advance_cursor,
            )

    @mcp.tool()
    def iris_search_knowledge(
        query: str,
        project: str | None = None,
        limit: int = 8,
    ) -> dict[str, Any]:
        """Search IRIS's unified knowledge graph using hybrid FTS5 + sqlite-vec + graph traversal."""
        with _session_scope() as db:
            return service.search_knowledge(
                db,
                client_id=resolved_client,
                query=query,
                project=project,
                limit=limit,
            )

    @mcp.tool()
    def iris_list_handoffs(
        status: str = "pending",
        project: str | None = None,
    ) -> dict[str, Any]:
        """List handoff capsules filtered by status (pending|in_progress|completed) and optional project."""
        with _session_scope() as db:
            return service.list_handoffs(
                db,
                client_id=resolved_client,
                status=status,
                project=project,
            )

    @mcp.tool()
    def iris_claim_handoff(
        handoff_id: str,
        status: str = "in_progress",
    ) -> dict[str, Any]:
        """Claim or update a handoff capsule's status (pending -> in_progress -> completed)."""
        with _session_scope() as db:
            return service.claim_handoff(
                db,
                client_id=resolved_client,
                handoff_id=handoff_id,
                status=status,
            )

    # ------------------------------------------------------------------
    # INBOUND TOOLS (Unrestricted, Lossless)
    # ------------------------------------------------------------------

    @mcp.tool()
    def iris_create_handoff(
        project: str,
        title: str,
        goal: str,
        decisions: list[str],
        constraints: list[str] | None = None,
        rejected_ideas: list[str] | None = None,
        target_client: str = "antigravity",
        file_hints: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create a structured cross-agent handoff capsule attached to the canonical project hub."""
        with _session_scope() as db:
            return service.create_handoff(
                db,
                project=project,
                title=title,
                goal=goal,
                decisions=decisions,
                constraints=constraints,
                rejected_ideas=rejected_ideas,
                file_hints=file_hints,
                source_client=resolved_client,
                target_client=target_client,
            )

    @mcp.tool()
    def iris_log_checkpoint(
        project: str,
        milestone: str,
        what_changed: list[str] | str,
        files_changed: list[str] | None = None,
        tests_status: str = "unknown",
        blockers: list[str] | None = None,
        next_steps: list[str] | None = None,
    ) -> dict[str, Any]:
        """Log a milestone checkpoint attached to the canonical project hub for downstream delta sync."""
        with _session_scope() as db:
            return service.log_checkpoint(
                db,
                project=project,
                milestone=milestone,
                what_changed=what_changed,
                files_changed=files_changed,
                tests_status=tests_status,
                blockers=blockers,
                next_steps=next_steps,
                source_client=resolved_client,
            )

    @mcp.tool()
    def iris_save_memory(
        content: str,
        scope: str,
        kind: str = "fact",
        sensitivity: str = "operational",
        supersedes_node_id: str | None = None,
    ) -> dict[str, Any]:
        """Persist a memory node verbatim in local SQLite, optionally superseding an older node."""
        with _session_scope() as db:
            return service.save_memory(
                db,
                content=content,
                scope=scope,
                kind=kind,
                source_client=resolved_client,
                sensitivity=sensitivity,
                supersedes_node_id=supersedes_node_id,
            )

    @mcp.tool()
    def iris_curate_knowledge(
        node_id_or_key: str,
        action: str,
        title: str | None = None,
        summary: str | None = None,
        status: str | None = None,
        target_merge_id: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Directly curate a knowledge node: action='update' | 'set_status' (active|sleeping|tentative|archived) | 'merge'."""
        with _session_scope() as db:
            return service.curate_knowledge(
                db,
                node_id_or_key=node_id_or_key,
                action=action,
                title=title,
                summary=summary,
                status=status,
                target_merge_id=target_merge_id,
                reason=reason,
                source_client=resolved_client,
            )

    @mcp.tool()
    def iris_scan_codebase(
        repo_path: str,
        project: str | None = None,
        store_manifest: bool = True,
        preserve_status: bool = True,
    ) -> dict[str, Any]:
        """Deterministically scan a local repository into a compact structural blueprint and searchable file-to-symbol manifest."""
        with _session_scope() as db:
            return service.scan_codebase(
                db,
                client_id=resolved_client,
                repo_path=repo_path,
                project=project,
                store_manifest=store_manifest,
                preserve_status=preserve_status,
            )

    # ------------------------------------------------------------------
    # READ-ONLY RESOURCE TEMPLATE (Egress Policy-Gated)
    # ------------------------------------------------------------------

    @mcp.resource(
        "iris://project/{project}/brief",
        name="iris_project_brief",
        description="Read-only operational context brief for a canonical IRIS project.",
        mime_type="application/json",
    )
    def iris_project_brief(project: str) -> str:
        """Return an egress-policy-gated JSON brief for the requested project."""
        with _session_scope() as db:
            pack = service.get_context_pack(
                db,
                client_id=resolved_client,
                project=project,
                task_hint="",
                max_tokens=1500,
            )
            return json.dumps(pack, indent=2, default=str)

    # ------------------------------------------------------------------
    # MCP PROMPTS
    # ------------------------------------------------------------------

    @mcp.prompt()
    def iris_bootstrap(project: str) -> str:
        """Bootstrap a new agent session with canonical project context and pending handoffs."""
        return (
            f"Before making any changes on project '{project}', orient yourself using IRIS Brain:\n"
            f"1. Call `iris_get_context_pack(project=\"{project}\")` to load active priorities, "
            f"connected goals, recent checkpoints, and key decisions.\n"
            f"2. Call `iris_list_handoffs(status=\"pending\", project=\"{project}\")` to check "
            f"whether another agent left an actionable handoff capsule.\n"
            f"3. If you pick up a handoff, call `iris_claim_handoff(handoff_id=..., status=\"in_progress\")` "
            f"before starting work."
        )

    @mcp.prompt()
    def iris_handoff(project: str, target_client: str = "antigravity") -> str:
        """Distill the current session into a clean cross-agent handoff capsule."""
        return (
            f"Summarize the current session on project '{project}' for '{target_client}' by calling "
            f"`iris_create_handoff` once with:\n"
            f"- `project`: \"{project}\"\n"
            f"- `title`: concise action title\n"
            f"- `goal`: clear definition of done\n"
            f"- `decisions`: locked architectural/product decisions\n"
            f"- `constraints`: non-negotiable guardrails\n"
            f"- `rejected_ideas`: approaches already ruled out\n"
            f"- `file_hints`: key file paths to inspect first\n"
            f"- `target_client`: \"{target_client}\""
        )

    return mcp


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="IRIS Brain standalone stdio MCP server")
    parser.add_argument(
        "--client",
        default=os.environ.get("IRIS_MCP_CLIENT", "unknown"),
        help="Logical MCP client identifier for independent sync cursors and audit logs.",
    )
    parser.add_argument(
        "--db-path",
        default=os.environ.get("IRIS_DB_PATH") or None,
        help="Optional SQLite DB path override (used for isolated tests).",
    )
    args = parser.parse_args(argv)

    logger = _configure_stdio_logging()
    logger.info("Starting iris-brain stdio MCP server (client=%s)", args.client)
    server = create_mcp_server(client_id=args.client, db_path=args.db_path)
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
