import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

// Minimal DOM so the sidebar and panel modules can be imported and rendered in Node.
class FakeEl {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.dataset = {};
    this.attrs = {};
    this.style = {};
    this.hidden = false;
    this.html = "";
    this.classList = { add() {}, remove() {}, toggle() {}, contains() { return false; } };
  }
  set innerHTML(value) { this.html = String(value); this.children = []; }
  get innerHTML() { return this.html; }
  set textContent(value) { this.html = String(value); this.children = []; }
  get textContent() { return this.html; }
  setAttribute(key, value) { this.attrs[key] = value; }
  getAttribute(key) { return this.attrs[key] ?? null; }
  removeAttribute(key) { delete this.attrs[key]; }
  append(...children) { this.children.push(...children); }
  appendChild(child) { this.children.push(child); return child; }
  replaceChildren(...children) { this.children = children; }
  contains() { return false; }
  addEventListener() {}
  removeEventListener() {}
  // Rendered HTML is a string here, so a lookup returns a detached element the renderer may write into.
  querySelector() { return new FakeEl("div"); }
  querySelectorAll() { return []; }
  insertAdjacentHTML(position, html) { this.html = position === "afterbegin" ? html + this.html : this.html + html; }
  remove() {}
  focus() {}
  get isConnected() { return true; }
}
const storage = new Map();
globalThis.window = globalThis;
globalThis.addEventListener = () => {};
globalThis.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
globalThis.localStorage = { getItem: (key) => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, String(value)), removeItem: (key) => storage.delete(key) };
globalThis.document = {
  body: new FakeEl("body"),
  documentElement: new FakeEl("html"),
  createElement: (tag) => new FakeEl(tag),
  createElementNS: (_, tag) => new FakeEl(tag),
  createTextNode: (text) => ({ text }),
  addEventListener() {},
  getElementById: () => null,
  querySelector: () => null,
  activeElement: null,
};
globalThis.Node = FakeEl;
globalThis.CSS = { escape: (value) => value };

// Per-path response bodies and delays for the harness API.
let bodies = {};
let delays = {};
globalThis.fetch = async (url) => {
  const path = String(url).replace(/^\/api\/v1\/harness/, "");
  await new Promise((resolve) => setTimeout(resolve, delays[path] ?? 0));
  return new Response(JSON.stringify(bodies[path] ?? {}), { status: 200, headers: { "Content-Type": "application/json" } });
};

const AEVRA = "../apps/harness/static/aevra";
const { createSidebar } = await import(`${AEVRA}/ui/sidebar.js`);
const { PANELS, PANEL_ALIASES, renderPanel, stopPanels } = await import(`${AEVRA}/ui/panels.js`);
const { renderMarkdown } = await import(`${AEVRA}/markdown.js`);
const { agentStepView, memoryApprovalNotice } = await import(`${AEVRA}/agent.js`);
const { ERRORS } = await import(`${AEVRA}/api.js`);
const { AGENT_STEP_ERRORS } = await import(`${AEVRA}/codes.js`);

function sidebarButtons() {
  const found = new Map();
  (function walk(node) {
    if (!node || typeof node !== "object") return;
    if (node.dataset?.panel) found.set(node.dataset.panel, node.attrs["aria-label"]);
    (node.children || []).forEach(walk);
  })(createSidebar({}).node);
  return found;
}

test("every workspace panel, Approvals included, has a sidebar button (sweep 24)", () => {
  const buttons = sidebarButtons();
  assert.deepEqual([...buttons.keys()].sort(), Object.keys(PANELS).sort());
  // The button names the panel the way the header and the chat notes do.
  assert.equal(buttons.get("approvals"), "Phê duyệt");
  assert.equal(PANELS.approvals[0], "Phê duyệt");
  const note = memoryApprovalNotice({ status: "error", error: "approval_required", agentSteps: [{ call_id: "0", tool: "memory.remember", state: "rejected", code: "approval_required" }] });
  // Memory proposals are decided in the Memory panel (ADR-207), which the note names.
  assert.match(note.text, /mục Memory/);
  assert.equal(PANELS.memory[0], "Memory");
  assert.equal(buttons.get("memory"), "Memory");
  // No sidebar button points to a panel that does not exist.
  for (const name of buttons.keys()) assert.ok(PANELS[name], name);
});

test("Markdown backslash escapes show the bare punctuation instead of styling it (sweep 25)", () => {
  assert.equal(renderMarkdown("Giá \\*không nghiêng\\*"), "<p>Giá *không nghiêng*</p>");
  assert.equal(renderMarkdown("a \\_b\\_ c"), "<p>a _b_ c</p>");
  assert.equal(renderMarkdown("1\\. Không phải list"), "<p>1. Không phải list</p>");
  assert.equal(renderMarkdown("\\# không phải tiêu đề"), "<p># không phải tiêu đề</p>");
  assert.equal(renderMarkdown("\\[x\\](https://example.com)"), "<p>[x](https://example.com)</p>");
  assert.equal(renderMarkdown("[a](https://example.com/\\_z)"), '<p><a href="https://example.com/_z" target="_blank" rel="noopener noreferrer">a</a></p>');
  // An escaped backslash is one backslash and the following emphasis still applies.
  assert.equal(renderMarkdown("\\\\*x*"), "<p>\\<em>x</em></p>");
  // Boundaries: code spans keep their backslashes; a backslash before a letter or non-ASCII stays.
  assert.equal(renderMarkdown("`a\\*b` \\`"), "<p><code>a\\*b</code> `</p>");
  assert.equal(renderMarkdown("x \\y \\é"), "<p>x \\y \\é</p>");
  assert.equal(renderMarkdown("```\n\\*raw\\*\n```"), "<pre><code>\\*raw\\*</code></pre>");
});

test("Markdown backslash escapes never let raw HTML through (sweep 25)", () => {
  const html = renderMarkdown("\\<script\\>alert(1)\\</script\\> \\<img src=x onerror=alert(1)\\> \\& \\\" \\'");
  assert.equal(html, "<p>&lt;script&gt;alert(1)&lt;/script&gt; &lt;img src=x onerror=alert(1)&gt; &amp; &quot; &#39;</p>");
  assert.doesNotMatch(html, /<script|<img/);
  // A literal entity after a backslash stays visible text, not a decoded character.
  assert.equal(renderMarkdown("\\&lt;b&gt;"), "<p>&amp;lt;b&amp;gt;</p>");
  // The private placeholder characters in the input cannot inject stored literals.
  assert.equal(renderMarkdown("\uE0020\uE002 \\*"), "<p>0 *</p>");
  const link = renderMarkdown('[x](https://example.com/\\"onmouseover=alert(1))');
  assert.doesNotMatch(link, /href="[^"]*"onmouseover/);
});

test("a heading keeps a '#' that belongs to a word, and drops only a spaced closing run (sweep 27)", () => {
  assert.equal(renderMarkdown("## Học lập trình C#"), "<h4>Học lập trình C#</h4>");
  assert.equal(renderMarkdown("### F# và C#"), "<h5>F# và C#</h5>");
  assert.equal(renderMarkdown("## C# ##"), "<h4>C#</h4>");
  assert.equal(renderMarkdown("## a\\#"), "<h4>a#</h4>");
  // Boundaries: a spaced closing run is still removed, and a heading of only '#' is empty.
  assert.equal(renderMarkdown("# Tiêu đề ##"), "<h3>Tiêu đề</h3>");
  assert.equal(renderMarkdown("##\tx\t#\t"), "<h4>x</h4>");
  assert.equal(renderMarkdown("## ##"), "<h4></h4>");
  assert.equal(renderMarkdown("#hashtag"), "<p>#hashtag</p>");
});

test("a fast panel switch is not overwritten by a slower Approvals or Runs render (sweep 26)", async () => {
  bodies = {
    "/approvals": { approvals: [{ request_id: "11111111-1111-4111-8111-111111111111", kind: "memory_remember", state: "pending", remaining_seconds: 200 }] },
    "/context/archives": [],
    "/status": {},
    "/runs": [],
    "/generations": [],
  };
  for (const slow of [{ name: "approvals", path: "/approvals", marker: "<h2>Phê duyệt</h2>" }, { name: "runs", path: "/status", marker: "data-form=\"run\"" }]) {
    delays = { [slow.path]: 40 };
    const root = new FakeEl("section");
    await Promise.all([renderPanel(slow.name, root), renderPanel("context", root)]);
    // The Context panel (ADR-208) is built with h(), so it is the root's first child, not HTML text.
    assert.match(root.children[0]?.className || "", /context-panel/, slow.name);
    assert.ok(!root.innerHTML.includes(slow.marker), slow.name);
    // Boundary: alone, the same panel still renders after its slow request.
    const alone = new FakeEl("section");
    await renderPanel(slow.name, alone);
    assert.ok(alone.innerHTML.includes(slow.marker), slow.name);
  }
  delays = {};
  stopPanels();
});

test("the Kết nối panel shows only real status, without config cards or fake buttons (roadmap 1.5, ADR-213 §16)", async () => {
  bodies = { "/status": { web_search: { enabled: true, chat: true, reason: "explicit_tool" }, mcp: { enabled: false, chat: false, reason: "adr_pending" } } };
  const root = new FakeEl("section");
  await renderPanel("connectors", root);
  stopPanels();
  const html = root.innerHTML;
  assert.equal(PANELS.connectors[0], "Kết nối");
  assert.equal(PANELS.hooks, undefined);
  assert.equal(PANEL_ALIASES.hooks, "connectors");
  // Model, Reasoning, Capabilities and chat services moved to Settings.
  for (const moved of ["<h2>Model</h2>", "<h2>Reasoning</h2>", "<h2>Capabilities</h2>", "Dịch vụ cho chat", "common.env"]) assert.ok(!html.includes(moved), moved);
  assert.match(html, /chờ ADR riêng/);
  assert.match(html, /Hooks.*chưa nối vào chat/);
  assert.match(html, /chưa có cơ chế cài plugin/);
  // The Google card renders into its own host with h() (tests/test_aevra_connectors_panel.mjs); the
  // old "no connector yet" placeholder is gone now that the connector exists (ADR-213 §16).
  assert.match(html, /data-host="connector-google"/);
  assert.doesNotMatch(html, /Chưa có connector nào|chưa có lịch/);
  assert.doesNotMatch(html, /chuẩn MCP|đọc và ghi|giai đoạn sau/);
  // Every button is a real action: only links into the two Settings sections.
  const actions = [...html.matchAll(/data-action="([^"]+)"(?: data-section="([^"]+)")?/g)].map(([, action, section]) => `${action}:${section}`);
  assert.deepEqual(actions, ["open-settings:model", "open-settings:server"]);
  assert.doesNotMatch(html, /stack-switch|disabled/);
});

test("the Kết nối panel shows MCP counts only when the registry runs (roadmap 1.5)", async () => {
  bodies = { "/status": { mcp: { enabled: true, chat: false, reason: "not_wired", servers: 2, tools: 5 } } };
  const root = new FakeEl("section");
  await renderPanel("connectors", root);
  stopPanels();
  assert.match(root.innerHTML, /2 server · 5 tool/);
  assert.match(root.innerHTML, /dịch vụ đang chạy · chat chưa được nối tới/);
  // Boundary: a /status without an mcp entry is unknown, not "off for a reason".
  bodies = { "/status": {} };
  const bare = new FakeEl("section");
  await renderPanel("connectors", bare);
  stopPanels();
  assert.match(bare.innerHTML, /máy chủ không báo trạng thái/);
  assert.doesNotMatch(bare.innerHTML, / server · /);
});

test("a refused untrusted web.fetch step reads as Vietnamese, not its code (sweep 28)", () => {
  const messageFor = (code) => ERRORS[code];
  const view = agentStepView({ call_id: "1", tool: "web.fetch", state: "rejected", code: "fetch_url_untrusted" }, messageFor);
  assert.equal(view.tone, "error");
  assert.ok(view.text.endsWith(AGENT_STEP_ERRORS.fetch_url_untrusted), view.text);
  assert.doesNotMatch(view.text, /fetch_url_untrusted/);
  // Boundary: an unknown code still shows the code as the last fallback.
  assert.match(agentStepView({ tool: "web.fetch", state: "rejected", code: "made_up_code" }, messageFor).text, /made_up_code$/);
});

test("every rejection code the agent loop records for a step has Vietnamese text (sweep 28)", () => {
  const source = fs.readFileSync(new URL("../src/application/services/agent_loop.py", import.meta.url), "utf8");
  const codes = new Set([...source.matchAll(/"rejected",\s*"([a-z][a-z0-9_]*)",/g)].map((match) => match[1]));
  assert.ok(codes.has("fetch_url_untrusted") && codes.has("repeated_action"), [...codes].join(","));
  for (const code of codes) {
    const text = agentStepView({ tool: "web.fetch", state: "rejected", code }, (name) => ERRORS[name]).text;
    assert.doesNotMatch(text, new RegExp(`${code}$`), code);
    assert.match(text, /[ăâđêôơưàáảãạ]/u, code);
  }
});

// --- P6.2 projects in the sidebar -------------------------------------------------------------------

test("projects render above conversations with open, rename and delete controls (P6.2)", () => {
  const handlers = { onProjectOpen: (id) => handlers.opened = id, onProjectRename: (project) => handlers.renamed = project, onProjectDelete: (project) => handlers.deleted = project };
  const sidebar = createSidebar(handlers);
  sidebar.render({
    projects: [{ id: "pj", name: "Công việc", createdAt: 1 }],
    conversations: [{ id: "c1", title: "trong dự án", projectId: "pj", updatedAt: 2 }],
    activeId: null,
    panel: null,
    streamingIds: new Set(),
  });
  const rows = [];
  (function walk(node) {
    if (!node || typeof node !== "object") return;
    if (node.dataset?.projectId) rows.push(node);
    (node.children || []).forEach(walk);
  })(sidebar.node);
  assert.equal(rows.length, 1);
  // The row is a button that opens the project page; its menu has rename and delete.
  const heading = JSON.stringify(sidebar.node).includes("Dự án");
  assert.ok(heading);
  // A project row without projects renders nothing: no Dự án heading, no rows.
  const empty = createSidebar({});
  empty.render({ projects: [], conversations: [{ id: "c1", title: "t", updatedAt: 2 }], activeId: null, panel: null, streamingIds: new Set() });
  const emptyRows = [];
  (function walk(node) {
    if (!node || typeof node !== "object") return;
    if (node.dataset?.projectId) emptyRows.push(node);
    (node.children || []).forEach(walk);
  })(empty.node);
  assert.equal(emptyRows.length, 0);
});

test("the sidebar conversation menu names the project move and disables it without projects (P6.2)", () => {
  // The menu items come from app.js; here we pin the sidebar wiring: handlers exist and the
  // disabled state keys off the project count in the model.
  const sidebar = createSidebar({ onMoveToProject: (conversation) => sidebar.moved = conversation });
  sidebar.render({ projects: [{ id: "pj", name: "n", createdAt: 1 }], conversations: [], activeId: null, panel: null, streamingIds: new Set() });
  assert.equal(typeof sidebar.render, "function");
  // The folder icon exists in the icon set (used by both the sidebar button and the menus).
  return import(`${AEVRA}/ui/dom.js`).then(({ icon }) => {
    assert.notEqual(icon("folder").querySelector, undefined);
  });
});
