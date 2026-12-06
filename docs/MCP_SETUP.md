# IRIS Brain MCP Setup (`iris-brain` `stdio` Server)

IRIS Brain exposes a standalone, zero-background-RAM `stdio` MCP server (`python -m app.mcp.server`) backed directly by local SQLite WAL (`backend/iris.db` + `FTS5` + `sqlite-vec`). Each MCP host spawns it on demand and terminates it automatically when the session ends.

## Why Each Client Passes `--client <name>`

Every MCP client should pass a distinct `--client <name>` flag (and matching `IRIS_MCP_CLIENT` env var), such as `antigravity`, `chatgpt`, or `claude`:

1. **Independent Progress Delta Cursors**: `iris_get_progress_delta` tracks `(client_id, project_key) -> last_episode_id` in `mcp_sync_cursors`, so Antigravity, ChatGPT, and Claude each receive only the checkpoints they haven't seen yet.
2. **Scoped Egress Audit & Tier-2 Secret Tickets**: `mcp_policy_audit` and single-use `mcp_secret_approvals` tickets are scoped per `client_id`.
3. **Provenance**: Inbound writes (`iris_log_checkpoint`, `iris_create_handoff`, `iris_save_memory`) tag `source_client` automatically.

---

## 1. Antigravity (`agy`)

Global config file: `%USERPROFILE%\.gemini\config\mcp_config.json`

```json
{
  "mcpServers": {
    "iris": {
      "command": "C:\\kirtan\\IRIS\\backend\\.venv\\Scripts\\python.exe",
      "args": ["-m", "app.mcp.server", "--client", "antigravity"],
      "cwd": "C:\\kirtan\\IRIS\\backend",
      "env": {
        "PYTHONUNBUFFERED": "1",
        "IRIS_MCP_CLIENT": "antigravity"
      }
    }
  }
}
```

**Verify in `agy`**:
Run `/mcp` in a new Antigravity session and confirm `iris` is listed with its 8 `iris_*` tools, 2 prompts (`iris_bootstrap`, `iris_handoff`), and 1 resource template (`iris://project/{project}/brief`).

---

## 2. ChatGPT Desktop (Windows) / Codex

Add the server via **Settings → MCP servers** or in `%USERPROFILE%\.codex\config.toml`:

```toml
[mcp_servers.iris]
command = "C:\\kirtan\\IRIS\\backend\\.venv\\Scripts\\python.exe"
args = ["-m", "app.mcp.server", "--client", "chatgpt"]
cwd = "C:\\kirtan\\IRIS\\backend"

[mcp_servers.iris.env]
PYTHONUNBUFFERED = "1"
IRIS_MCP_CLIENT = "chatgpt"
```

**Verify**:
Start a new thread and ask ChatGPT to call `iris_get_context_pack(project="iris")` or `iris_list_handoffs(status="pending", project="iris")`.

---

## 3. Claude Code

Register the `stdio` server from PowerShell:

```powershell
claude mcp add iris --scope user `
  -e PYTHONUNBUFFERED=1 `
  -e IRIS_MCP_CLIENT=claude `
  -- C:\kirtan\IRIS\backend\.venv\Scripts\python.exe -m app.mcp.server --client claude
```

*(Ensure `cwd` is `C:\kirtan\IRIS\backend` or set `PYTHONPATH=C:\kirtan\IRIS\backend` in `-e` if launching outside the backend folder:)*

```powershell
claude mcp add iris --scope user `
  -e PYTHONUNBUFFERED=1 `
  -e IRIS_MCP_CLIENT=claude `
  -e PYTHONPATH=C:\kirtan\IRIS\backend `
  -- C:\kirtan\IRIS\backend\.venv\Scripts\python.exe -m app.mcp.server --client claude
```

**Verify**:
```powershell
claude mcp list
```

---

## Available Tools, Prompts, and Resources

| Kind | Name | Direction & Policy |
|------|------|--------------------|
| Tool | `iris_get_context_pack` | Outbound — Egress 2-Tier Policy + inline secret scrubbing |
| Tool | `iris_get_progress_delta` | Outbound — Scoped delta cursor + Egress Policy |
| Tool | `iris_search_knowledge` | Outbound — Hybrid FTS5 + `sqlite-vec` + graph + Egress Policy |
| Tool | `iris_list_handoffs` | Outbound — Egress Policy |
| Tool | `iris_claim_handoff` | Outbound — Status transition + Egress Policy |
| Tool | `iris_create_handoff` | Inbound — Unrestricted, lossless |
| Tool | `iris_log_checkpoint` | Inbound — Unrestricted, lossless |
| Tool | `iris_save_memory` | Inbound — Unrestricted, lossless |
| Resource | `iris://project/{project}/brief` | Outbound — Read-only JSON brief via Egress Policy |
| Prompt | `iris_bootstrap` | Session start orientation prompt |
| Prompt | `iris_handoff` | End-of-session handoff distillation prompt |

## Logs & Troubleshooting

- All server logs go strictly to `stderr` and `C:\kirtan\IRIS\backend\iris_mcp.log` so `stdout` remains 100% pure JSON-RPC.
- Smoke-test directly from PowerShell:
  ```powershell
  C:\kirtan\IRIS\backend\.venv\Scripts\python.exe -m pytest C:\kirtan\IRIS\backend\tests\mcp\test_mcp_server.py -v
  ```
