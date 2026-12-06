/**
 * IRIS Context Bridge — Content Script (Isolated Shadow DOM UI).
 * IMPORTANT: Contains ZERO direct HTTP calls to the local server.
 * All HTTP traffic routes through `background.js` via `chrome.runtime.sendMessage`.
 */

(function () {
  "use strict";

  if (globalThis.__IRIS_CONTEXT_BRIDGE_MOUNTED__) return;
  globalThis.__IRIS_CONTEXT_BRIDGE_MOUNTED__ = true;

  const adapters = globalThis.IrisAdapters;
  if (!adapters) return;

  const SITE = adapters.detectSite(window.location.hostname);
  if (SITE === "unknown") return;

  const CLIENT_ID = `${SITE}_browser`;

  function sendBg(message) {
    return new Promise((resolve) => {
      try {
        chrome.runtime.sendMessage(message, (resp) => {
          if (chrome.runtime.lastError) {
            resolve({ ok: false, offline: true, error: chrome.runtime.lastError.message });
            return;
          }
          resolve(resp || { ok: false, error: "Empty response" });
        });
      } catch (err) {
        resolve({ ok: false, offline: true, error: String(err?.message || err) });
      }
    });
  }

  // Mount isolated Shadow DOM host
  const host = document.createElement("div");
  host.id = "iris-context-bridge-root";
  host.style.cssText = "all: initial; position: fixed; z-index: 2147483647; bottom: 20px; right: 20px;";
  document.documentElement.appendChild(host);
  const shadow = host.attachShadow({ mode: "open" });

  shadow.innerHTML = `
    <style>
      :host { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Roboto, sans-serif; color: #e2e8f0; }
      * { box-sizing: border-box; }
      .pill {
        display: inline-flex; align-items: center; gap: 8px;
        background: rgba(15, 23, 42, 0.92); color: #f8fafc;
        border: 1px solid rgba(129, 140, 248, 0.45);
        border-radius: 9999px; padding: 9px 15px; cursor: pointer;
        font-size: 13px; font-weight: 600; letter-spacing: 0.02em;
        box-shadow: 0 10px 28px rgba(0, 0, 0, 0.42);
        backdrop-filter: blur(12px); transition: transform 0.15s ease, border-color 0.15s ease;
      }
      .pill:hover { transform: translateY(-1px); border-color: #818cf8; }
      .dot { width: 8px; height: 8px; border-radius: 50%; background: #64748b; display: inline-block; }
      .dot.online { background: #22c55e; box-shadow: 0 0 8px #22c55e; }
      .dot.offline { background: #f59e0b; }
      .drawer {
        position: fixed; top: 16px; right: 16px; bottom: 16px; width: 390px; max-width: calc(100vw - 32px);
        background: rgba(15, 23, 42, 0.96); border: 1px solid rgba(148, 163, 184, 0.22);
        border-radius: 16px; box-shadow: 0 24px 60px rgba(0, 0, 0, 0.55);
        backdrop-filter: blur(16px); display: none; flex-direction: column; overflow: hidden;
      }
      .drawer.open { display: flex; }
      .header {
        display: flex; align-items: center; justify-content: space-between;
        padding: 14px 16px; border-bottom: 1px solid rgba(148, 163, 184, 0.16);
      }
      .title-wrap { display: flex; flex-direction: column; gap: 3px; }
      .title { font-size: 14px; font-weight: 700; color: #f8fafc; }
      .status-line { display: flex; align-items: center; gap: 6px; font-size: 11px; color: #94a3b8; }
      .icon-btn {
        background: rgba(30, 41, 59, 0.9); color: #cbd5e1; border: 1px solid rgba(148, 163, 184, 0.2);
        border-radius: 8px; padding: 5px 9px; font-size: 11px; cursor: pointer;
      }
      .icon-btn:hover { background: rgba(51, 65, 85, 0.95); color: #fff; }
      .tabs { display: grid; grid-template-columns: 1fr 1fr; padding: 10px 14px 0; gap: 8px; }
      .tab {
        background: rgba(30, 41, 59, 0.6); color: #94a3b8; border: 1px solid transparent;
        border-radius: 10px; padding: 8px 10px; font-size: 12px; font-weight: 600; cursor: pointer;
      }
      .tab.active {
        background: rgba(99, 102, 241, 0.2); color: #e0e7ff;
        border-color: rgba(129, 140, 248, 0.5);
      }
      .body { flex: 1; overflow-y: auto; padding: 14px 16px; display: flex; flex-direction: column; gap: 12px; }
      .panel { display: none; flex-direction: column; gap: 11px; }
      .panel.active { display: flex; }
      label { font-size: 11px; font-weight: 600; color: #94a3b8; display: block; margin-bottom: 4px; }
      select, input[type="text"], textarea {
        width: 100%; background: rgba(30, 41, 59, 0.85); color: #f1f5f9;
        border: 1px solid rgba(148, 163, 184, 0.24); border-radius: 9px;
        padding: 8px 10px; font-size: 12.5px; outline: none; font-family: inherit;
      }
      select:focus, input[type="text"]:focus, textarea:focus { border-color: #818cf8; }
      .row { display: flex; align-items: center; gap: 8px; }
      .check-row { display: flex; align-items: center; gap: 8px; font-size: 12px; color: #cbd5e1; cursor: pointer; }
      .check-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; }
      .btn {
        width: 100%; border: none; border-radius: 10px; padding: 10px 12px;
        font-size: 13px; font-weight: 600; cursor: pointer; transition: opacity 0.15s ease;
      }
      .btn:disabled { opacity: 0.5; cursor: not-allowed; }
      .btn-primary { background: linear-gradient(135deg, #6366f1, #4f46e5); color: #fff; }
      .btn-secondary { background: rgba(30, 41, 59, 0.95); color: #e2e8f0; border: 1px solid rgba(148, 163, 184, 0.28); }
      .btn-warn { background: rgba(245, 158, 11, 0.2); color: #fde68a; border: 1px solid rgba(245, 158, 11, 0.45); }
      .badge {
        display: inline-flex; align-items: center; gap: 6px; padding: 5px 9px;
        border-radius: 8px; font-size: 11px; font-weight: 600;
      }
      .badge.ok { background: rgba(34, 197, 94, 0.16); color: #86efac; border: 1px solid rgba(34, 197, 94, 0.35); }
      .badge.redacted { background: rgba(245, 158, 11, 0.18); color: #fde68a; border: 1px solid rgba(245, 158, 11, 0.4); }
      .badge.blocked { background: rgba(239, 68, 68, 0.18); color: #fca5a5; border: 1px solid rgba(239, 68, 68, 0.45); }
      .preview-box {
        background: rgba(2, 6, 23, 0.72); border: 1px solid rgba(148, 163, 184, 0.2);
        border-radius: 10px; padding: 10px; font-size: 11.5px; line-height: 1.45;
        white-space: pre-wrap; max-height: 220px; overflow-y: auto; color: #e2e8f0;
        font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      }
      .toast {
        font-size: 12px; padding: 9px 11px; border-radius: 9px;
        background: rgba(30, 41, 59, 0.92); border: 1px solid rgba(129, 140, 248, 0.35);
        color: #e0e7ff; display: none;
      }
      .toast.show { display: block; }
    </style>

    <button class="pill" id="iris-pill" title="Open IRIS Context Bridge">
      <span class="dot" id="pill-dot"></span>
      <span>IRIS</span>
    </button>

    <div class="drawer" id="iris-drawer">
      <div class="header">
        <div class="title-wrap">
          <div class="title">IRIS Context Bridge</div>
          <div class="status-line">
            <span class="dot" id="hdr-dot"></span>
            <span id="hdr-status">Checking IRIS...</span>
          </div>
        </div>
        <div class="row">
          <button class="icon-btn" id="btn-sync-queue" style="display:none;">Sync Queue</button>
          <button class="icon-btn" id="btn-refresh">Refresh</button>
          <button class="icon-btn" id="btn-close">✕</button>
        </div>
      </div>

      <div class="tabs">
        <button class="tab active" data-tab="take">Take Context</button>
        <button class="tab" data-tab="inject">Inject Context</button>
      </div>

      <div class="body">
        <div class="toast" id="toast"></div>

        <!-- TAB 1: TAKE CONTEXT -->
        <div class="panel active" id="panel-take">
          <div>
            <label for="take-project-select">Project</label>
            <select id="take-project-select"></select>
          </div>
          <div id="take-custom-wrap" style="display:none;">
            <label for="take-project-custom">New Project Name</label>
            <input type="text" id="take-project-custom" placeholder="e.g. iris" />
          </div>
          <div>
            <label for="take-goal">Goal Override (optional)</label>
            <input type="text" id="take-goal" placeholder="What should Antigravity do next?" />
          </div>
          <label class="check-row">
            <input type="checkbox" id="take-handoff" checked />
            <span>Create Handoff for Antigravity (agy)</span>
          </label>
          <button class="btn btn-primary" id="btn-capture">Capture Full Chat</button>
        </div>

        <!-- TAB 2: INJECT CONTEXT -->
        <div class="panel" id="panel-inject">
          <div>
            <label for="inject-mode">Context Mode</label>
            <select id="inject-mode">
              <option value="delta">Progress Delta (unseen checkpoints)</option>
              <option value="brief">Project Brief (goals, priorities, decisions)</option>
              <option value="query">Specific Query (hybrid graph search)</option>
            </select>
          </div>
          <div>
            <label for="inject-project-select">Project</label>
            <select id="inject-project-select"></select>
          </div>
          <div id="inject-custom-wrap" style="display:none;">
            <label for="inject-project-custom">Custom Project Name</label>
            <input type="text" id="inject-project-custom" placeholder="e.g. iris" />
          </div>
          <div id="inject-query-wrap" style="display:none;">
            <label for="inject-query">Query / Task Hint</label>
            <input type="text" id="inject-query" placeholder="What do you need from IRIS?" />
          </div>
          <div id="inject-delta-fields">
            <label>Include Delta Fields</label>
            <div class="check-grid">
              <label class="check-row"><input type="checkbox" class="delta-field" value="what_changed" checked /><span>what_changed</span></label>
              <label class="check-row"><input type="checkbox" class="delta-field" value="tests_status" checked /><span>tests_status</span></label>
              <label class="check-row"><input type="checkbox" class="delta-field" value="blockers" checked /><span>blockers</span></label>
              <label class="check-row"><input type="checkbox" class="delta-field" value="next_steps" checked /><span>next_steps</span></label>
            </div>
          </div>

          <div class="row">
            <button class="btn btn-secondary" id="btn-preview">Preview</button>
            <button class="btn btn-primary" id="btn-inject" disabled>Inject into Chat</button>
          </div>

          <div id="policy-badge-wrap" style="display:none;"></div>
          <button class="btn btn-warn" id="btn-approve-once" style="display:none;">Approve Secret Share Once</button>
          <div class="preview-box" id="preview-box" style="display:none;"></div>
        </div>
      </div>
    </div>
  `;

  const $ = (id) => shadow.getElementById(id);
  const pill = $("iris-pill");
  const drawer = $("iris-drawer");
  const toastEl = $("toast");
  let lastPreview = null;
  let projectsCache = [];

  function showToast(msg) {
    toastEl.textContent = msg;
    toastEl.classList.add("show");
    clearTimeout(toastEl._t);
    toastEl._t = setTimeout(() => toastEl.classList.remove("show"), 5000);
  }

  function populateProjectSelect(selectEl, customWrap) {
    const prev = selectEl.value;
    selectEl.innerHTML = "";
    for (const p of projectsCache) {
      const opt = document.createElement("option");
      opt.value = p.slug || p.title;
      opt.textContent = `${p.title} (${p.checkpoints || 0} cp • ${p.pending_handoffs || 0} ho)`;
      selectEl.appendChild(opt);
    }
    const customOpt = document.createElement("option");
    customOpt.value = "__custom__";
    customOpt.textContent = "+ Type new project...";
    selectEl.appendChild(customOpt);

    if (prev && Array.from(selectEl.options).some((o) => o.value === prev)) {
      selectEl.value = prev;
    } else if (projectsCache.length > 0) {
      selectEl.value = projectsCache[0].slug || projectsCache[0].title;
    } else {
      selectEl.value = "__custom__";
    }
    customWrap.style.display = selectEl.value === "__custom__" ? "block" : "none";
  }

  function resolveProject(selectEl, customInput) {
    if (selectEl.value === "__custom__") {
      return (customInput.value || "").trim() || "iris";
    }
    return selectEl.value || "iris";
  }

  async function refreshStatusAndProjects() {
    const h = await sendBg({ type: "IRIS_HEALTH" });
    const online = Boolean(h.online);
    const qLen = Number(h.queue_length || 0);
    $("pill-dot").className = `dot ${online ? "online" : "offline"}`;
    $("hdr-dot").className = `dot ${online ? "online" : "offline"}`;
    $("hdr-status").textContent = online
      ? `IRIS Online${qLen > 0 ? ` • ${qLen} queued` : ""}`
      : `IRIS Offline${qLen > 0 ? ` • ${qLen} queued` : ""}`;
    $("btn-sync-queue").style.display = qLen > 0 ? "inline-block" : "none";
    if (h.flushed > 0) {
      showToast(`Synced ${h.flushed} queued capture(s) to IRIS.`);
    }

    if (online) {
      const p = await sendBg({ type: "IRIS_PROJECTS" });
      if (p.ok && Array.isArray(p.projects)) {
        projectsCache = p.projects;
      }
    }
    populateProjectSelect($("take-project-select"), $("take-custom-wrap"));
    populateProjectSelect($("inject-project-select"), $("inject-custom-wrap"));
  }

  // Toggle drawer
  pill.addEventListener("click", () => {
    drawer.classList.add("open");
    refreshStatusAndProjects();
  });
  $("btn-close").addEventListener("click", () => drawer.classList.remove("open"));
  $("btn-refresh").addEventListener("click", refreshStatusAndProjects);
  $("btn-sync-queue").addEventListener("click", async () => {
    const res = await sendBg({ type: "IRIS_FLUSH_QUEUE" });
    showToast(res.synced > 0 ? `Synced ${res.synced} queued capture(s).` : "IRIS is still offline.");
    refreshStatusAndProjects();
  });

  // Tabs
  shadow.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      shadow.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
      shadow.querySelectorAll(".panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      $(`panel-${btn.dataset.tab}`).classList.add("active");
    });
  });

  $("take-project-select").addEventListener("change", () => {
    $("take-custom-wrap").style.display =
      $("take-project-select").value === "__custom__" ? "block" : "none";
  });
  $("inject-project-select").addEventListener("change", () => {
    $("inject-custom-wrap").style.display =
      $("inject-project-select").value === "__custom__" ? "block" : "none";
  });

  function updateInjectModeUI() {
    const mode = $("inject-mode").value;
    $("inject-delta-fields").style.display = mode === "delta" ? "block" : "none";
    $("inject-query-wrap").style.display = mode === "delta" ? "none" : "block";
    lastPreview = null;
    $("btn-inject").disabled = true;
  }
  $("inject-mode").addEventListener("change", updateInjectModeUI);

  // Capture Full Chat (Unrestricted Inbound)
  $("btn-capture").addEventListener("click", async () => {
    const messages = adapters.extractConversation(document, SITE);
    if (!messages.length) {
      showToast("No conversation turns detected on this page.");
      return;
    }
    const project = resolveProject($("take-project-select"), $("take-project-custom"));
    const payload = {
      source_site: SITE,
      url: window.location.href,
      page_title: document.title || `${SITE} chat`,
      project,
      messages,
      save_as_handoff: $("take-handoff").checked,
      target_client: "antigravity",
      goal_override: ($("take-goal").value || "").trim(),
      distill: false,
    };
    const res = await sendBg({ type: "IRIS_CAPTURE", payload });
    if (res.ok && res.queued) {
      showToast("Queued locally — will sync when IRIS opens");
    } else if (res.ok) {
      const hoMsg = res.handoff_id ? " • Handoff ready for agy" : "";
      showToast(`Captured ${res.messages_captured} turns -> ${res.project_key}${hoMsg}`);
    } else {
      showToast(`Capture failed: ${res.error || "Unknown error"}`);
    }
    refreshStatusAndProjects();
  });

  function buildInjectPayload() {
    const mode = $("inject-mode").value;
    const project = resolveProject($("inject-project-select"), $("inject-project-custom"));
    const query = ($("inject-query").value || "").trim();
    const include =
      mode === "delta"
        ? ["milestone", ...Array.from(shadow.querySelectorAll(".delta-field:checked")).map((c) => c.value)]
        : null;
    return {
      client_id: CLIENT_ID,
      project,
      mode,
      query,
      include,
      max_tokens: 1500,
    };
  }

  function renderPolicyBadge(res) {
    const wrap = $("policy-badge-wrap");
    wrap.style.display = "block";
    $("btn-approve-once").style.display = "none";
    if (!res.allowed) {
      wrap.innerHTML = `<span class="badge blocked">Tier-2 Secret Held • Approval Required</span>`;
      $("btn-approve-once").style.display = "block";
      return;
    }
    if (res.redacted_count > 0) {
      wrap.innerHTML = `<span class="badge redacted">Redacted ${res.redacted_count} secret(s) on egress</span>`;
    } else {
      wrap.innerHTML = `<span class="badge ok">Operational • Auto-Allowed</span>`;
    }
  }

  // Preview (advance_cursor: false)
  $("btn-preview").addEventListener("click", async () => {
    const payload = buildInjectPayload();
    if (payload.mode === "query" && !payload.query) {
      showToast("Enter a query first.");
      return;
    }
    const res = await sendBg({ type: "IRIS_INJECT_PREVIEW", payload });
    if (!res.ok) {
      showToast(res.offline ? "IRIS Desktop is offline." : `Preview error: ${res.error}`);
      return;
    }
    lastPreview = res;
    renderPolicyBadge(res);
    const box = $("preview-box");
    box.style.display = "block";
    box.textContent = res.allowed
      ? res.formatted_text || "(No matching updates)"
      : res.meta?.message || "Tier-2 secret access denied; approval required.";
    $("btn-inject").disabled = !res.allowed || !res.formatted_text;
  });

  // Approve Once (Tier-2 Ticket)
  $("btn-approve-once").addEventListener("click", async () => {
    const project = resolveProject($("inject-project-select"), $("inject-project-custom"));
    const res = await sendBg({
      type: "IRIS_APPROVE_SECRET",
      payload: { client_id: CLIENT_ID, scope_hint: `project:${project.toLowerCase()}`, ttl_seconds: 300, max_reads: 1 },
    });
    if (res.ok) {
      showToast("Single-use approval ticket minted. Click Preview again.");
      $("btn-approve-once").style.display = "none";
    } else {
      showToast(`Approval failed: ${res.error || "IRIS offline"}`);
    }
  });

  // Inject into Chat (commits cursor for delta mode)
  $("btn-inject").addEventListener("click", async () => {
    const payload = buildInjectPayload();
    const res = await sendBg({ type: "IRIS_INJECT_COMMIT", payload });
    if (!res.ok || !res.allowed) {
      showToast(res.error || "Injection blocked by policy.");
      return;
    }
    const inputEl = adapters.findPromptInput(document, SITE);
    if (!inputEl) {
      showToast("Could not locate chat prompt input on this page.");
      return;
    }
    adapters.injectTextIntoInput(inputEl, res.formatted_text);
    showToast("Context injected into chat prompt.");
    drawer.classList.remove("open");
  });

  // Initial lightweight status check on page load
  refreshStatusAndProjects();
})();
