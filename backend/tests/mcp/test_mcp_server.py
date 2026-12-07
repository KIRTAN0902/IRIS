"""End-to-end tests spawning the real `python -m app.mcp.server` stdio subprocess."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp import Client, StdioServerParameters

_BACKEND_DIR = Path(__file__).resolve().parents[2]


def _server_params(client_id: str, db_path: Path) -> StdioServerParameters:
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    env["IRIS_MCP_CLIENT"] = client_id
    env["IRIS_DB_PATH"] = str(db_path)
    env["GEMINI_API_KEY"] = ""
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "app.mcp.server", "--client", client_id, "--db-path", str(db_path)],
        cwd=str(_BACKEND_DIR),
        env=env,
    )


def _extract_tool_json(result: Any) -> dict[str, Any]:
    """Extract dict payload from an MCP CallToolResult (structuredContent or JSON text)."""
    structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict):
        return structured
    for block in getattr(result, "content", []) or []:
        text = getattr(block, "text", None)
        if text:
            return json.loads(text)
    raise AssertionError(f"Could not parse MCP tool result: {result!r}")


@pytest.mark.asyncio
async def test_stdio_handshake_purity_tools_prompts_and_resource_template(tmp_path: Path) -> None:
    """Real stdio subprocess initializes cleanly and exposes all 8 tools, 2 prompts, 1 resource template."""
    db_file = tmp_path / "mcp_handshake.db"

    async with Client(_server_params("antigravity", db_file)) as client:
        tools_res = await client.list_tools()
        tool_names = {t.name for t in tools_res.tools}
        expected_tools = {
            "iris_get_context_pack",
            "iris_get_progress_delta",
            "iris_search_knowledge",
            "iris_list_handoffs",
            "iris_claim_handoff",
            "iris_create_handoff",
            "iris_log_checkpoint",
            "iris_save_memory",
            "iris_curate_knowledge",
            "iris_scan_codebase",
        }
        assert expected_tools == tool_names

        prompts_res = await client.list_prompts()
        prompt_names = {p.name for p in prompts_res.prompts}
        assert {"iris_bootstrap", "iris_handoff"}.issubset(prompt_names)

        templates_res = await client.list_resource_templates()
        templates = getattr(templates_res, "resource_templates", None) or getattr(
            templates_res, "resourceTemplates", []
        )
        template_uris = {
            getattr(rt, "uri_template", None) or getattr(rt, "uriTemplate", None)
            for rt in templates
        }
        assert "iris://project/{project}/brief" in template_uris

        # Also read the resource template end-to-end
        brief_res = await client.read_resource("iris://project/iris/brief")
        assert brief_res.contents
        brief_payload = json.loads(brief_res.contents[0].text)
        assert brief_payload["policy"]["allowed"] is True
        assert brief_payload["project"]["canonical_key"] == "project:iris"


@pytest.mark.asyncio
async def test_stdio_cross_client_scoped_progress_delta_and_redaction(tmp_path: Path) -> None:
    """Antigravity logs 3 checkpoints (with accidental key); ChatGPT sees scrubbed deltas & cursor progression."""
    db_file = tmp_path / "mcp_delta.db"
    raw_api_key = "AIzaSyD11223344556677889900abcdefghijkl"

    # 1. Antigravity logs cp #1 and cp #2 (with accidental inline API key)
    async with Client(_server_params("antigravity", db_file)) as agy:
        r1 = _extract_tool_json(
            await agy.call_tool(
                "iris_log_checkpoint",
                {
                    "project": "iris",
                    "milestone": "CP-1 WAL Setup",
                    "what_changed": ["Enabled WAL mode", "Added kb_nodes table"],
                    "files_changed": ["backend/app/core/database.py"],
                    "tests_status": "passing",
                },
            )
        )
        r2 = _extract_tool_json(
            await agy.call_tool(
                "iris_log_checkpoint",
                {
                    "project": "iris",
                    "milestone": "CP-2 Local Env",
                    "what_changed": [f"Tested key {raw_api_key} locally"],
                    "tests_status": "passing",
                },
            )
        )
        assert r1["episode_id"] < r2["episode_id"]

    # 2. ChatGPT reads delta -> receives cp #1 & cp #2 with inline key scrubbed
    async with Client(_server_params("chatgpt", db_file)) as gpt:
        d1 = _extract_tool_json(
            await gpt.call_tool("iris_get_progress_delta", {"project": "iris"})
        )
        assert d1["policy"]["allowed"] is True
        assert d1["policy"]["decision"] == "allow_redacted"
        assert d1["delta_count"] == 2
        serialized = json.dumps(d1)
        assert raw_api_key not in serialized
        assert "[REDACTED:" in serialized and "API_KEY]" in serialized

    # 3. Antigravity logs cp #3 -> ChatGPT reads projected delta -> receives ONLY cp #3
    async with Client(_server_params("antigravity", db_file)) as agy:
        r3 = _extract_tool_json(
            await agy.call_tool(
                "iris_log_checkpoint",
                {
                    "project": "iris",
                    "milestone": "CP-3 MCP Server",
                    "what_changed": ["Implemented stdio MCPServer"],
                    "tests_status": "passing",
                },
            )
        )

    async with Client(_server_params("chatgpt", db_file)) as gpt:
        d2 = _extract_tool_json(
            await gpt.call_tool(
                "iris_get_progress_delta",
                {"project": "iris", "include": ["milestone", "what_changed"]},
            )
        )
        assert d2["policy"]["allowed"] is True
        assert d2["delta_count"] == 1
        assert d2["deltas"][0]["episode_id"] == r3["episode_id"]
        assert d2["deltas"][0]["milestone"] == "CP-3 MCP Server"
        assert "Implemented stdio MCPServer" in d2["deltas"][0]["what_changed"]


@pytest.mark.asyncio
async def test_stdio_full_handoff_lifecycle(tmp_path: Path) -> None:
    """ChatGPT creates a handoff; Antigravity lists, claims, logs checkpoint, and completes it."""
    db_file = tmp_path / "mcp_handoff.db"

    async with Client(_server_params("chatgpt", db_file)) as gpt:
        ho = _extract_tool_json(
            await gpt.call_tool(
                "iris_create_handoff",
                {
                    "project": "iris",
                    "title": "Wire Phase 2 MCP stdio server",
                    "goal": "Expose IrisBrainService over stdio with 8 tools",
                    "decisions": ["Use MCPServer stdio", "Egress-only policy gate"],
                    "constraints": ["Zero background daemons"],
                    "rejected_ideas": ["Always-on HTTP daemon"],
                    "target_client": "antigravity",
                    "file_hints": ["backend/app/mcp/server.py"],
                },
            )
        )
        handoff_id = ho["handoff_id"]
        assert handoff_id
        assert ho["status"] == "pending"

    async with Client(_server_params("antigravity", db_file)) as agy:
        listed = _extract_tool_json(
            await agy.call_tool("iris_list_handoffs", {"status": "pending", "project": "iris"})
        )
        assert listed["count"] == 1
        assert listed["handoffs"][0]["id"] == handoff_id

        claimed = _extract_tool_json(
            await agy.call_tool(
                "iris_claim_handoff", {"handoff_id": handoff_id, "status": "in_progress"}
            )
        )
        assert claimed["handoff"]["status"] == "in_progress"
        assert claimed["handoff"]["attributes"]["claimed_by"] == "antigravity"

        cp = _extract_tool_json(
            await agy.call_tool(
                "iris_log_checkpoint",
                {
                    "project": "iris",
                    "milestone": "Completed handoff work",
                    "what_changed": ["Built server.py and verified stdio"],
                    "tests_status": "passing",
                },
            )
        )
        assert cp["checkpoint_node_id"]

        completed = _extract_tool_json(
            await agy.call_tool(
                "iris_claim_handoff", {"handoff_id": handoff_id, "status": "completed"}
            )
        )
        assert completed["handoff"]["status"] == "completed"


@pytest.mark.asyncio
async def test_stdio_tier2_secret_block_and_audit(tmp_path: Path) -> None:
    """Secret memory is saved lossless inbound, then blocked with 0 bytes leaked on unapproved stdio read."""
    db_file = tmp_path / "mcp_secret.db"
    secret_value = "sk-proj-UltraConfidentialToken9988776655"

    # Inbound save (unrestricted, lossless)
    async with Client(_server_params("antigravity", db_file)) as agy:
        saved = _extract_tool_json(
            await agy.call_tool(
                "iris_save_memory",
                {
                    "content": f"Production secret api key: {secret_value}",
                    "scope": "iris",
                    "kind": "fact",
                    "sensitivity": "secret",
                },
            )
        )
        assert saved["node_id"]
        assert saved["sensitivity"] == "secret"

    # Outbound credential query without ticket -> DENIED, 0 bytes leaked
    async with Client(_server_params("chatgpt", db_file)) as gpt:
        res = _extract_tool_json(
            await gpt.call_tool(
                "iris_search_knowledge",
                {"query": "production secret api key credentials", "project": "iris"},
            )
        )
        assert res["policy"]["allowed"] is False
        assert res["policy"]["tier"] == "secrets"
        assert res["policy"]["decision"] == "deny_secret_unapproved"
        assert secret_value not in json.dumps(res)

    # Confirm lossless storage AND audit log row directly in SQLite
    con = sqlite3.connect(str(db_file))
    try:
        stored_summary = con.execute(
            "SELECT summary FROM kb_nodes WHERE id = ?", (saved["node_id"],)
        ).fetchone()
        assert stored_summary and secret_value in stored_summary[0]

        audit_row = con.execute(
            "SELECT client_id, operation, tier, decision FROM mcp_policy_audit "
            "WHERE client_id = 'chatgpt' AND decision = 'deny_secret_unapproved'"
        ).fetchone()
        assert audit_row == ("chatgpt", "search_knowledge", "secrets", "deny_secret_unapproved")
    finally:
        con.close()
