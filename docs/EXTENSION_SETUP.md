# IRIS Context Bridge — Brave & Edge Extension Setup

`C:\kirtan\IRIS\extension` is a pure Manifest V3 unpacked extension (zero build step) that connects **ChatGPT**, **Gemini**, and **Claude** web tabs directly to your local IRIS Brain (`http://127.0.0.1:8000/api/brain`).

## 1. Load Unpacked in Brave or Edge

1. Open your browser and navigate to:
   - **Brave**: `brave://extensions`
   - **Edge**: `edge://extensions`
2. Enable **Developer mode** (top-right in Brave, left sidebar in Edge).
3. Click **Load unpacked** and select:
   ```text
   C:\kirtan\IRIS\extension
   ```
4. Confirm **IRIS Context Bridge v1.0.0** appears enabled with zero errors.

## 2. Architecture & Security Guarantees

- **Zero Content-Script Localhost Fetches**: `content.js` never calls `fetch("http://127.0.0.1:8000/...")`; 100% of localhost calls route through `background.js` via `chrome.runtime.sendMessage`.
- **Unrestricted Inbound (`Take Context`)**: Captures full transcripts verbatim into local SQLite (`kb_episodes` + `kb_nodes`) with zero blocking. If IRIS Desktop is closed, captures queue safely in `chrome.storage.local` (`iris_offline_queue`) and auto-sync when IRIS opens.
- **Strict Egress-Only 2-Tier Policy (`Inject Context`)**:
  - **Tier 1 (`operational`)**: Auto-allows immediately and scrubs accidental inline secrets (`[REDACTED:<TYPE>]`) on the outbound copy only.
  - **Tier 2 (`secrets`)**: Holds with 0 bytes leaked until you approve a single-use ticket (via the drawer's **Approve Secret Share Once** button or by telling IRIS *"Approve sharing my API key with ChatGPT once"*).

## 3. End-to-End Walkthrough

1. Open [chatgpt.com](https://chatgpt.com) and have a design discussion.
2. Click the floating **IRIS** pill (bottom-right) → **Take Context** → select your project (e.g. `IRIS`) → keep **Create Handoff for Antigravity (agy)** checked → click **Capture Full Chat**.
3. In Antigravity (`agy`), claim the handoff via MCP (`iris_list_handoffs` → `iris_claim_handoff`), implement the changes, and log a milestone with `iris_log_checkpoint`.
4. Return to ChatGPT → click **IRIS** → **Inject Context** → **Progress Delta** → click **Preview** (does not advance cursor) → click **Inject into Chat** (advances cursor and inserts formatted Markdown directly into the prompt box).
