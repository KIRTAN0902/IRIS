/**
 * IRIS Context Bridge — Manifest V3 Service Worker.
 * Routes 100% of localhost HTTP calls to IRIS Brain (`http://127.0.0.1:8000/api/brain/*`)
 * and manages the offline capture queue in `chrome.storage.local`.
 */

const IRIS_BASE = "http://127.0.0.1:8000/api/brain";
const QUEUE_KEY = "iris_offline_queue";
const TOKEN_KEY = "iris_api_token";

async function getApiToken() {
  try {
    const data = await chrome.storage.local.get(TOKEN_KEY);
    return typeof data[TOKEN_KEY] === "string" ? data[TOKEN_KEY].trim() : "";
  } catch {
    return "";
  }
}

async function getQueue() {
  const data = await chrome.storage.local.get(QUEUE_KEY);
  return Array.isArray(data[QUEUE_KEY]) ? data[QUEUE_KEY] : [];
}

async function setQueue(items) {
  await chrome.storage.local.set({ [QUEUE_KEY]: items });
}

async function fetchJson(path, options = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 8000);
  try {
    const token = await getApiToken();
    const authHeaders = token ? { Authorization: `Bearer ${token}` } : {};
    const resp = await fetch(`${IRIS_BASE}${path}`, {
      ...options,
      headers: {
        "Content-Type": "application/json",
        ...authHeaders,
        ...(options.headers || {}),
      },
      signal: controller.signal,
    });
    const text = await resp.text();
    let json = {};
    try {
      json = text ? JSON.parse(text) : {};
    } catch {
      json = { raw: text };
    }
    if (!resp.ok) {
      return { ok: false, status: resp.status, error: json.detail || json.error || `HTTP ${resp.status}`, data: json };
    }
    return { ok: true, status: resp.status, data: json };
  } catch (err) {
    return { ok: false, offline: true, error: String(err?.message || err) };
  } finally {
    clearTimeout(timer);
  }
}

async function flushOfflineQueue() {
  const queue = await getQueue();
  if (!queue.length) {
    return { ok: true, synced: 0, remaining: 0 };
  }
  const remaining = [];
  let synced = 0;
  for (let i = 0; i < queue.length; i++) {
    const item = queue[i];
    const res = await fetchJson("/capture-chat", {
      method: "POST",
      body: JSON.stringify(item),
    });
    if (res.ok) {
      synced += 1;
    } else {
      remaining.push(item, ...queue.slice(i + 1));
      break;
    }
  }
  await setQueue(remaining);
  return { ok: true, synced, remaining: remaining.length };
}

async function handleMessage(msg) {
  const type = msg?.type;

  if (type === "IRIS_HEALTH") {
    const res = await fetchJson("/health", { method: "GET" });
    const queue = await getQueue();
    if (res.ok) {
      // Opportunistically flush queued captures when IRIS comes back online.
      let flushed = 0;
      if (queue.length > 0) {
        const f = await flushOfflineQueue();
        flushed = f.synced || 0;
      }
      const afterQueue = await getQueue();
      return {
        ok: true,
        online: true,
        health: res.data,
        queue_length: afterQueue.length,
        flushed,
      };
    }
    return {
      ok: true,
      online: false,
      queue_length: queue.length,
      error: res.error,
    };
  }

  if (type === "IRIS_PROJECTS") {
    const res = await fetchJson("/projects", { method: "GET" });
    if (!res.ok) {
      return { ok: false, offline: Boolean(res.offline), projects: [], error: res.error };
    }
    return { ok: true, projects: Array.isArray(res.data) ? res.data : [] };
  }

  if (type === "IRIS_CAPTURE") {
    const payload = msg.payload || {};
    const res = await fetchJson("/capture-chat", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    if (res.ok) {
      return { ok: true, queued: false, ...res.data };
    }
    if (res.offline) {
      const queue = await getQueue();
      queue.push({ ...payload, queued_at: new Date().toISOString() });
      await setQueue(queue);
      return {
        ok: true,
        queued: true,
        queue_length: queue.length,
        message: "Queued locally — will sync when IRIS opens",
      };
    }
    return { ok: false, queued: false, error: res.error };
  }

  if (type === "IRIS_FLUSH_QUEUE") {
    return flushOfflineQueue();
  }

  if (type === "IRIS_INJECT_PREVIEW") {
    const payload = { ...(msg.payload || {}), advance_cursor: false };
    const res = await fetchJson("/inject-context", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    if (!res.ok) {
      return { ok: false, offline: Boolean(res.offline), error: res.error };
    }
    return { ok: true, ...res.data };
  }

  if (type === "IRIS_INJECT_COMMIT") {
    const base = msg.payload || {};
    const payload = {
      ...base,
      advance_cursor: base.mode === "delta" ? true : Boolean(base.advance_cursor),
    };
    const res = await fetchJson("/inject-context", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    if (!res.ok) {
      return { ok: false, offline: Boolean(res.offline), error: res.error };
    }
    return { ok: true, ...res.data };
  }

  if (type === "IRIS_APPROVE_SECRET") {
    const payload = msg.payload || {};
    const res = await fetchJson("/approvals", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    if (!res.ok) {
      return { ok: false, offline: Boolean(res.offline), error: res.error };
    }
    return { ok: true, ticket: res.data };
  }

  return { ok: false, error: `Unknown message type: ${String(type)}` };
}

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  handleMessage(message)
    .then((result) => sendResponse(result))
    .catch((err) => sendResponse({ ok: false, error: String(err?.message || err) }));
  return true;
});
