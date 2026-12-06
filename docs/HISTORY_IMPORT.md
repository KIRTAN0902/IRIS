# Importing Historical ChatGPT & Gemini Chats into IRIS Brain

You can seed your local IRIS Knowledge Graph (`backend/iris.db`) with your past ChatGPT and Gemini conversations — **100% offline by default** (zero API quota), **grounded against your live parent-child graph hubs**, **chronologically ordered with automatic `SUPERSEDES` chaining**, and **strictly idempotent** (re-running on newer monthly exports skips already-imported sessions).

---

## 1. Exporting Your Chat History

### ChatGPT (Single File or 2026 Split Shards)
1. Open ChatGPT → **Settings → Data controls → Export data → Confirm export**.
2. Download the `.zip` archive from the email link.
3. Pass any of the following directly to `--chatgpt`:
   - The full `.zip` archive (supports both legacy `conversations.json` and 2026 split shards `conversations-000.json`, `conversations-001.json`, ...).
   - An extracted folder containing `conversations-*.json` shards (automatically merged and deduplicated by conversation `id`, keeping the latest `update_time`).
   - A single `conversations.json` file.
4. The parser walks each conversation's `mapping` tree in memory from `current_node` → `parent` to recover only the visible active branch and never stores platform-specific trees in SQLite.

### Gemini (Google Takeout — Avoid the Gems-Only Trap!)
1. Open [takeout.google.com](https://takeout.google.com) → click **Deselect all**.
2. Scroll to **My Activity** (NOT just "Gemini Gems"!) and check it.
3. Click **All activity data included** → deselect all → select **Gemini Apps** only.
4. Click **Multiple formats** → change **My Activity** format from `HTML` to **`JSON`** (`HTML` is also supported as a fallback).
5. Export and download the `.zip` (or extract `Takeout/My Activity/Gemini Apps/MyActivity.json`).

---

## 2. How Ontology-First Graph Mapping & `SUPERSEDES` Work

1. **Live Graph Skeleton Grounding**: Before importing, IRIS reads your active parent hubs (`goal:*`, `project:*`, `priority:*`, `person:*`, `task:*`) from `kb_nodes` and attaches extracted child nodes (`decision`, `fact`, `preference`, `habit_pattern`, `task`) directly to those exact canonical hub IDs via typed edges (`DECIDED_FOR`, `PART_OF`, `ADVANCES`, `BLOCKS`, `OBSERVED_IN`, `ASSOCIATED_WITH`) — avoiding duplicate hubs or drift into `project:general`.
2. **Chronological `SUPERSEDES` Chaining**: Sessions across ChatGPT and Gemini are sorted oldest-to-newest before writing. When a newer decision/fact/preference updates an earlier one on the same subject under the same parent hub, IRIS automatically calls `supersede_node` (`new_node -[SUPERSEDES]-> old_node`, `old.status = "superseded"`, `valid_to = now`).

---

## 3. Running the Importer CLI

Always run a `--dry-run` first to preview matched existing DB parent hubs, new hubs to create, estimated `SUPERSEDES` updates, and skipped duplicates (writes **0** rows to SQLite):

```powershell
# Dry-run on both exports
C:\kirtan\IRIS\backend\.venv\Scripts\python.exe C:\kirtan\IRIS\scripts\import_chat_history.py `
  --chatgpt "C:\Users\shahk\Downloads\chatgpt-export.zip" `
  --gemini "C:\Users\shahk\Downloads\takeout-gemini.zip" `
  --since 2025-01-01 `
  --dry-run
```

Run the live offline import:

```powershell
C:\kirtan\IRIS\backend\.venv\Scripts\python.exe C:\kirtan\IRIS\scripts\import_chat_history.py `
  --chatgpt "C:\Users\shahk\Downloads\chatgpt-export.zip" `
  --gemini "C:\Users\shahk\Downloads\takeout-gemini.zip" `
  --since 2025-01-01
```

### Optional Flags
- `--fingerprint-only`: Organizes all extracted parent/child nodes and edges into `kb_nodes` / `kb_edges` and records the SHA-256 `import_fingerprint` in `kb_episodes`, while storing a compact summary stub instead of megabytes of raw old chat transcript (re-running still skips 100% of duplicates).
- `--project-map path/to/map.json`: Map custom keywords to project slugs, e.g. `{"iris": ["iris", "fastapi", "sqlite-vec"]}`.
- `--limit 50`: Cap the number of newly imported sessions in one run.
- `--include-short`: Keep short 1-line exchanges (default skips `< 120` chars).
- `--distill`: Opt-in ontology-first `gemini-3.5-flash-lite` extraction grounded in your live graph skeleton. Transient secrets are automatically scrubbed on the temporary off-device prompt copy ONLY; local SQLite records remain untouched.
