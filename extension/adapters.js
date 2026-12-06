/**
 * IRIS Context Bridge — Site DOM Adapters (Pure JS, testable in Node & Browser).
 * Supports ChatGPT (chatgpt.com), Gemini (gemini.google.com), and Claude (claude.ai).
 */

(function (root) {
  "use strict";

  function detectSite(hostname) {
    const host = String(hostname || "").toLowerCase();
    if (host.includes("chatgpt.com") || host.includes("chat.openai.com")) return "chatgpt";
    if (host.includes("gemini.google.com")) return "gemini";
    if (host.includes("claude.ai")) return "claude";
    return "unknown";
  }

  function extractFormattedText(el) {
    if (!el) return "";
    // Preserve fenced code blocks cleanly when <pre><code> nodes exist
    if (typeof el.querySelectorAll === "function" && typeof el.cloneNode === "function") {
      const clone = el.cloneNode(true);
      const pres = clone.querySelectorAll("pre");
      for (const pre of pres) {
        const codeEl = pre.querySelector ? pre.querySelector("code") : null;
        const codeText = (codeEl ? codeEl.textContent : pre.textContent) || "";
        let lang = "";
        const cls = (codeEl && codeEl.className) || "";
        const m = String(cls).match(/language-([a-z0-9_+-]+)/i);
        if (m) lang = m[1];
        pre.textContent = `\n\`\`\`${lang}\n${codeText.replace(/\n+$/, "")}\n\`\`\`\n`;
      }
      return String(clone.innerText || clone.textContent || "").trim();
    }
    return String(el.innerText || el.textContent || "").trim();
  }

  function extractConversation(doc, site) {
    if (!doc || typeof doc.querySelectorAll !== "function") return [];
    const messages = [];
    const pushTurn = (role, el) => {
      const content = extractFormattedText(el);
      if (content) {
        messages.push({ role, content });
      }
    };

    if (site === "chatgpt") {
      const roleNodes = Array.from(doc.querySelectorAll("[data-message-author-role]"));
      if (roleNodes.length > 0) {
        for (const node of roleNodes) {
          const role = (node.getAttribute("data-message-author-role") || "assistant").toLowerCase();
          pushTurn(role === "user" ? "user" : "assistant", node);
        }
        return messages;
      }
      const turns = Array.from(doc.querySelectorAll('article[data-testid^="conversation-turn"]'));
      turns.forEach((turn, idx) => {
        pushTurn(idx % 2 === 0 ? "user" : "assistant", turn);
      });
      if (messages.length > 0) return messages;
    }

    if (site === "gemini") {
      const nodes = Array.from(
        doc.querySelectorAll("user-query, model-response, .query-text, .model-response-text, message-content")
      );
      const seen = new Set();
      for (const node of nodes) {
        // Avoid double-counting nested children inside user-query / model-response
        if (node.closest && (node.closest("user-query") && node.tagName.toLowerCase() !== "user-query" && seen.has(node.closest("user-query")))) {
          continue;
        }
        if (node.closest && (node.closest("model-response") && node.tagName.toLowerCase() !== "model-response" && seen.has(node.closest("model-response")))) {
          continue;
        }
        seen.add(node);
        const tag = String(node.tagName || "").toLowerCase();
        const cls = String(node.className || "").toLowerCase();
        const isUser = tag === "user-query" || cls.includes("query-text");
        pushTurn(isUser ? "user" : "assistant", node);
      }
      if (messages.length > 0) return messages;
    }

    if (site === "claude") {
      const nodes = Array.from(
        doc.querySelectorAll('[data-testid="user-message"], .font-claude-message, [data-is-streaming]')
      );
      for (const node of nodes) {
        const testId = node.getAttribute ? node.getAttribute("data-testid") : "";
        const isUser = testId === "user-message";
        pushTurn(isUser ? "user" : "assistant", node);
      }
      if (messages.length > 0) return messages;
    }

    // Generic fallback so capture never silently returns empty if DOM classes shift
    const fallback = Array.from(doc.querySelectorAll("main article, main [role='listitem'], main p"));
    if (fallback.length > 0) {
      const combined = fallback.map((n) => extractFormattedText(n)).filter(Boolean).join("\n\n");
      if (combined) {
        messages.push({ role: "assistant", content: combined });
      }
    }
    return messages;
  }

  function findPromptInput(doc, site) {
    if (!doc || typeof doc.querySelector !== "function") return null;
    const selectorMap = {
      chatgpt: [
        "#prompt-textarea",
        'div[contenteditable="true"][id="prompt-textarea"]',
        'textarea[data-id="root"]',
        'div[contenteditable="true"][role="textbox"]',
      ],
      gemini: [
        '.ql-editor[contenteditable="true"]',
        'rich-textarea [contenteditable="true"]',
        'div[contenteditable="true"][aria-label*="prompt" i]',
        'div[contenteditable="true"][role="textbox"]',
      ],
      claude: [
        '.ProseMirror[contenteditable="true"]',
        'div[data-placeholder][contenteditable="true"]',
        'div[contenteditable="true"][role="textbox"]',
      ],
    };

    const candidates = [
      ...(selectorMap[site] || []),
      'div[contenteditable="true"][role="textbox"]',
      'div[contenteditable="true"]',
      "textarea",
    ];
    for (const sel of candidates) {
      const el = doc.querySelector(sel);
      if (el) return el;
    }
    return null;
  }

  function injectTextIntoInput(el, text) {
    if (!el || typeof text !== "string") return false;
    const tag = String(el.tagName || "").toUpperCase();
    if (typeof el.focus === "function") {
      el.focus();
    }

    if (tag === "TEXTAREA" || tag === "INPUT") {
      const existing = el.value ? `${el.value}\n\n` : "";
      const nextVal = `${existing}${text}`;
      const proto =
        typeof HTMLTextAreaElement !== "undefined" && tag === "TEXTAREA"
          ? HTMLTextAreaElement.prototype
          : null;
      const descriptor = proto ? Object.getOwnPropertyDescriptor(proto, "value") : null;
      if (descriptor && typeof descriptor.set === "function") {
        descriptor.set.call(el, nextVal);
      } else {
        el.value = nextVal;
      }
      if (typeof el.dispatchEvent === "function") {
        const Ev = typeof Event !== "undefined" ? Event : function (t, o) { return { type: t, ...o }; };
        el.dispatchEvent(new Ev("input", { bubbles: true }));
        el.dispatchEvent(new Ev("change", { bubbles: true }));
      }
      return true;
    }

    // Contenteditable editors (ProseMirror, Quill, React/Lexical)
    const existingText = String(el.innerText || el.textContent || "").trim();
    const combined = existingText ? `${existingText}\n\n${text}` : text;

    if (typeof el.ownerDocument?.execCommand === "function" && typeof window !== "undefined") {
      try {
        const inserted = el.ownerDocument.execCommand("insertText", false, existingText ? `\n\n${text}` : text);
        if (inserted) {
          el.dispatchEvent(new Event("input", { bubbles: true }));
          return true;
        }
      } catch {
        // Fall through to direct textContent update
      }
    }

    el.textContent = combined;
    if (typeof el.dispatchEvent === "function") {
      const InputEv =
        typeof InputEvent !== "undefined"
          ? InputEvent
          : typeof Event !== "undefined"
          ? Event
          : function (t, o) { return { type: t, ...o }; };
      el.dispatchEvent(new InputEv("input", { bubbles: true, inputType: "insertText", data: text }));
    }
    return true;
  }

  const api = {
    detectSite,
    extractConversation,
    findPromptInput,
    injectTextIntoInput,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  root.IrisAdapters = api;
})(typeof globalThis !== "undefined" ? globalThis : this);
