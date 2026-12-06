# IRIS // CORTEX — 3D Spatial Brain Observatory

`C:\kirtan\IRIS\brain-ui` is a standalone Vite + React + TypeScript + Three.js (`3d-force-graph`) 3D spatial observatory for IRIS's unified SQLite WAL + `sqlite-vec` + `FTS5` Knowledge Graph. It is completely isolated from IRIS's main Electron/React UI (`frontend/`) and runs on port `5179`.

## Quick Launch

1. Ensure IRIS Desktop (or the local FastAPI backend on `http://127.0.0.1:8000`) is running.
2. Double-click or run:
   ```powershell
   C:\kirtan\IRIS\start-brain-ui.bat
   ```
   This checks backend reachability, starts Vite on `http://127.0.0.1:5179`, and opens your browser.

## Keyboard Shortcuts

- **`Ctrl + K`**: Focus **Hybrid Neural Search** (`FTS5` + `sqlite-vec` + 1-hop graph illumination).
- **`R`**: Reset 3D camera to cosmic overview.
- **`Esc`**: Close Synapse Inspector and clear active search highlights.
- **Click any node**: Smoothly glide the camera to that node and open its Synapse Inspector (connections, `SUPERSEDES` temporal lineage, origin episodes).

## Layout Modes

- **Constellation (3D Force Physics)**: Live 3D force layout with glowing hub cores, animated synaptic particles, and 1-hop neighborhood isolation.
- **Semantic XYZ (Vector Space)**: Pins every node to its centered 3D SVD/PCA projection (`sx`, `sy`, `sz`) derived from `kb_nodes.embedding_blob` inside a translucent glowing `X / Y / Z` spatial cage.

## Screen-Safe Security Architecture

- All `/api/brain/graph*` endpoints are loopback-only (`127.0.0.1` / `::1`).
- Operational node summaries/attributes are scrubbed on egress via `ContextPolicyEngine.scrub_outbound_payload` without mutating SQLite.
- `sensitivity="secret"` nodes render as crimson locked geometry with their summary/attributes masked as `[PROTECTED SECRET NODE — LOCKED BY POLICY]`.
