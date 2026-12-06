import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const extDir = path.resolve(__dirname, "..");
const require = createRequire(import.meta.url);
const adapters = require(path.join(extDir, "adapters.js"));

function makeEl({
  tagName = "DIV",
  id = "",
  className = "",
  attrs = {},
  textContent = "",
  children = [],
  parent = null,
} = {}) {
  const events = [];
  const el = {
    tagName,
    id,
    className,
    attrs: { ...attrs },
    textContent,
    innerText: textContent,
    value: "",
    children,
    parent,
    focused: false,
    events,
    getAttribute(name) {
      return this.attrs[name] ?? null;
    },
    closest(selector) {
      let cur = this;
      while (cur) {
        if (cur.tagName.toLowerCase() === selector.toLowerCase()) return cur;
        cur = cur.parent;
      }
      return null;
    },
    querySelectorAll(sel) {
      const out = [];
      const walk = (node) => {
        for (const ch of node.children || []) {
          if (sel === "pre" && ch.tagName.toLowerCase() === "pre") out.push(ch);
          walk(ch);
        }
      };
      walk(this);
      return out;
    },
    querySelector(sel) {
      if (sel === "code") {
        return (this.children || []).find((c) => c.tagName.toLowerCase() === "code") || null;
      }
      return null;
    },
    cloneNode() {
      const clonedChildren = (this.children || []).map((c) => c.cloneNode());
      const copy = makeEl({
        tagName: this.tagName,
        id: this.id,
        className: this.className,
        attrs: this.attrs,
        textContent: this.textContent,
        children: clonedChildren,
      });
      // Re-aggregate textContent if pre blocks get modified
      Object.defineProperty(copy, "innerText", {
        get() {
          if (copy.children.length > 0) {
            return copy.children.map((c) => c.textContent).join("\n");
          }
          return copy.textContent;
        },
      });
      return copy;
    },
    focus() {
      this.focused = true;
    },
    dispatchEvent(ev) {
      this.events.push(ev.type || ev);
      return true;
    },
  };
  for (const c of children) c.parent = el;
  return el;
}

test("detectSite identifies chatgpt, gemini, claude, and unknown hosts", () => {
  assert.equal(adapters.detectSite("chatgpt.com"), "chatgpt");
  assert.equal(adapters.detectSite("gemini.google.com"), "gemini");
  assert.equal(adapters.detectSite("claude.ai"), "claude");
  assert.equal(adapters.detectSite("example.com"), "unknown");
});

test("extractConversation parses ChatGPT multi-turn DOM including code blocks", () => {
  const code = makeEl({ tagName: "CODE", className: "language-python", textContent: "print('hi')" });
  const pre = makeEl({ tagName: "PRE", textContent: "print('hi')", children: [code] });
  const p = makeEl({ tagName: "P", textContent: "Use this snippet:" });

  const turn1 = makeEl({ attrs: { "data-message-author-role": "user" }, textContent: "How do I print in Python?" });
  const turn2 = makeEl({
    attrs: { "data-message-author-role": "assistant" },
    textContent: "Use this snippet: print('hi')",
    children: [p, pre],
  });

  const doc = {
    querySelectorAll(sel) {
      if (sel === "[data-message-author-role]") return [turn1, turn2];
      return [];
    },
  };

  const msgs = adapters.extractConversation(doc, "chatgpt");
  assert.equal(msgs.length, 2);
  assert.equal(msgs[0].role, "user");
  assert.equal(msgs[1].role, "assistant");
  assert.match(msgs[1].content, /```python[\s\S]*print\('hi'\)[\s\S]*```/);
});

test("extractConversation parses Gemini and Claude DOM fixtures cleanly", () => {
  const gUser = makeEl({ tagName: "USER-QUERY", textContent: "Plan Phase 3" });
  const gModel = makeEl({ tagName: "MODEL-RESPONSE", textContent: "Build MV3 extension." });
  const geminiDoc = {
    querySelectorAll() {
      return [gUser, gModel];
    },
  };
  const gMsgs = adapters.extractConversation(geminiDoc, "gemini");
  assert.deepEqual(
    gMsgs.map((m) => m.role),
    ["user", "assistant"]
  );

  const cUser = makeEl({ attrs: { "data-testid": "user-message" }, textContent: "Review policy" });
  const cAsst = makeEl({ className: "font-claude-message", textContent: "Policy is egress-only." });
  const claudeDoc = {
    querySelectorAll() {
      return [cUser, cAsst];
    },
  };
  const cMsgs = adapters.extractConversation(claudeDoc, "claude");
  assert.deepEqual(
    cMsgs.map((m) => m.role),
    ["user", "assistant"]
  );
});

test("findPromptInput and injectTextIntoInput work on textarea and contenteditable elements", () => {
  const textarea = makeEl({ tagName: "TEXTAREA", id: "prompt-textarea" });
  const docA = {
    querySelector(sel) {
      return sel === "#prompt-textarea" ? textarea : null;
    },
  };
  const foundA = adapters.findPromptInput(docA, "chatgpt");
  assert.equal(foundA, textarea);
  assert.equal(adapters.injectTextIntoInput(foundA, "## IRIS Update\n- Done"), true);
  assert.equal(textarea.focused, true);
  assert.equal(textarea.value, "## IRIS Update\n- Done");
  assert.ok(textarea.events.includes("input"));

  const editable = makeEl({ tagName: "DIV", className: "ProseMirror" });
  const docB = {
    querySelector(sel) {
      return sel === '.ProseMirror[contenteditable="true"]' ? editable : null;
    },
  };
  const foundB = adapters.findPromptInput(docB, "claude");
  assert.equal(foundB, editable);
  assert.equal(adapters.injectTextIntoInput(foundB, "Context payload"), true);
  assert.equal(editable.focused, true);
  assert.equal(editable.textContent, "Context payload");
  assert.ok(editable.events.includes("input"));
});

test("content.js contains ZERO direct fetch() calls to localhost or 127.0.0.1", () => {
  const contentSrc = fs.readFileSync(path.join(extDir, "content.js"), "utf8");
  assert.equal(/\bfetch\s*\(/i.test(contentSrc), false, "content.js must not call fetch() directly");
  assert.equal(/127\.0\.0\.1|localhost:8000/i.test(contentSrc), false, "content.js must route via background.js");
});
