---
name: iris-sync
description: Automatically syncs Antigravity (agy) coding sessions with the local IRIS Brain MCP server—claiming pending ChatGPT/Gemini handoffs at session start and logging concise verified checkpoints at session finish. Use whenever the `iris` MCP server is mounted.
---

# IRIS Brain Sync Workflow

When the `iris` MCP server is available, keep IRIS Brain synchronized with zero manual copy-paste.

## 1. Session Start / Build Pickup
1. Map the active workspace folder to a canonical project slug (e.g., `C:\kirtan\IRIS` -> `iris`, `NETRA_Demonstrator` -> `netra`). If unsure, call `iris_list_handoffs(status="pending")` without a project filter.
2. Call `iris_list_handoffs(status="pending", project="<slug>")` to check for handoff capsules captured from ChatGPT, Gemini, Claude, or clipboard.
3. If a relevant pending handoff exists, call `iris_claim_handoff(handoff_id="<id>", status="in_progress")`.
4. Call `iris_get_context_pack(project="<slug>", task_hint="<brief task>")` to load active priorities, connected goals, recent checkpoints, and locked decisions before editing code.

## 2. Session Finish / Post-Verification Checkpoint
1. After tests or builds pass, call `iris_log_checkpoint` with concise factual bullets (never paste raw file dumps):
   - `project`: canonical slug
   - `milestone`: short milestone title
   - `what_changed`: list of 2-5 concise bullets
   - `files_changed`: list of modified/created paths
   - `tests_status`: e.g. `"passing"` or `"780 passed"`
   - `blockers`: open blockers (or `[]`)
   - `next_steps`: immediate follow-ups (or `[]`)
2. If you claimed a handoff in this session, close it with `iris_claim_handoff(handoff_id="<id>", status="completed")`.
