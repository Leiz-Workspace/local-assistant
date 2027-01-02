import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

// Minimal DOM: element trees with text, attributes, listeners and focus, enough for the h() builder,
// the Memory panel, the AEVRA.md settings view and the chat view.
class FakeEl {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.parent = null;
    this.dataset = {};
    this.attrs = {};
    this.listeners = {};
    this.className = "";
    this.ownText = "";
    this.style = {};
    // Element properties h() sets directly, with the browser's defaults.
    this.disabled = false;
    this.hidden = false;
    this.checked = false;
    this.selected = false;
    this.value = "";
    this.classList = { add() {}, remove() {}, toggle() {}, contains() { return false; } };
  }
  set textContent(value) { this.ownText = String(value); this.children = []; }
  get textContent() { return this.ownText + this.children.map((child) => child.textContent ?? child.text ?? "").join(""); }
  set innerHTML(value) { this.textContent = value; }
  get innerHTML() { return this.textContent; }
  setAttribute(key, value) { this.attrs[key] = String(value); if (key === "id") this.id = String(value); }
  getAttribute(key) { return this.attrs[key] ?? null; }
  hasAttribute(key) { return Object.hasOwn(this.attrs, key); }
  removeAttribute(key) { delete this.attrs[key]; }
  append(...children) { children.forEach((child) => { if (child && typeof child === "object") child.parent = this; this.children.push(child); }); }
  appendChild(child) { this.append(child); return child; }
  replaceChildren(...children) {
    if (this.children.some((child) => child.contains?.(document.activeElement))) document.activeElement = document.body;
    this.children.forEach((child) => { if (child && typeof child === "object") child.parent = null; });
    this.children = [];
    this.append(...children);
  }
  addEventListener(event, handler) { (this.listeners[event] ||= []).push(handler); }
  removeEventListener() {}
  dispatch(event, extra = {}) { (this.listeners[event] || []).forEach((handler) => handler({ target: this, preventDefault() {}, stopPropagation() {}, ...extra })); }
  contains(node) {
    for (let cursor = node; cursor; cursor = cursor.parent) if (cursor === this) return true;
    return false;
  }
  // Supports the selectors the modules use: #id and [data-focus="x"] (optionally :not([disabled])).
  querySelector(selector) {
    const id = /^#([\w-]+)$/.exec(selector);
    const focus = /^\[data-focus="([^"]+)"\]/.exec(selector);
    return find(this, (node) => (id ? node.id === id[1] : focus ? node.dataset?.focus === focus[1] && !(selector.includes(":not([disabled])") && node.disabled) : false))[0] || null;
  }
  querySelectorAll() { return []; }
  focus() { document.activeElement = this; }
  click() { this.dispatch("click"); }
  remove() {}
  get isConnected() { return true; }
}

function find(node, predicate, out = []) {
  if (!node || typeof node !== "object") return out;
  if (node instanceof FakeEl && predicate(node)) out.push(node);
  (node.children || []).forEach((child) => find(child, predicate, out));
  return out;
}

globalThis.window = globalThis;
globalThis.addEventListener = () => {};
globalThis.Node = FakeEl;
globalThis.document = {
  body: new FakeEl("body"),
  documentElement: new FakeEl("html"),
  createElement: (tag) => new FakeEl(tag),
  createElementNS: (_, tag) => new FakeEl(tag),
  createTextNode: (text) => ({ text: String(text) }),
  addEventListener() {},
  getElementById: () => null,
  activeElement: null,
};
globalThis.document.activeElement = globalThis.document.body;
const storage = new Map();
globalThis.localStorage = { getItem: (key) => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, String(value)), removeItem: (key) => storage.delete(key) };
globalThis.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
globalThis.indexedDB = { open() { throw new Error("indexeddb_unavailable"); } };
globalThis.CSS = { escape: (value) => value };

// The harness API: per "METHOD path" bodies or failures; every request is recorded with its body.
let bodies = {};
let failures = {};
let requests = [];
let streamBody = "";
const STATUS = { session_required: 401, workspace_not_found: 404, workspace_unavailable: 503, instructions_changed: 409, memory_entry_changed: 409, instructions_too_large: 413, memory_entry_duplicate: 409 };
globalThis.fetch = async (url, options = {}) => {
  const path = String(url).replace(/^\/api\/v1\/harness/, "");
  const method = options.method || "GET";
  const key = `${method} ${path}`;
  requests.push({ method, path, body: options.body ? JSON.parse(options.body) : undefined });
  if (path === "/chat/stream") return new Response(streamBody, { status: 200, headers: { "Content-Type": "text/event-stream" } });
  const failure = failures[key];
  if (failure) return new Response(JSON.stringify({ detail: { code: failure } }), { status: STATUS[failure] || 503, headers: { "Content-Type": "application/json" } });
  const body = typeof bodies[key] === "function" ? bodies[key]() : bodies[key];
  return new Response(JSON.stringify(body ?? {}), { status: 200, headers: { "Content-Type": "application/json" } });
};

const AEVRA = "../apps/harness/static/aevra";
const memory = await import(`${AEVRA}/memory.js`);
const { ERRORS, streamChat } = await import(`${AEVRA}/api.js`);
const { sanitize, DEFAULTS } = await import(`${AEVRA}/preferences.js`);
const { storableMessage } = await import(`${AEVRA}/agent.js`);
const store = await import(`${AEVRA}/store.js`);
const { renderMemoryPanel, closeMemoryPanel } = await import(`${AEVRA}/ui/memory_panel.js`);
const { memorySettingsView } = await import(`${AEVRA}/ui/memory_settings.js`);
const { instructionsSettingsView, CHANGED_TEXT, CLI_EDIT } = await import(`${AEVRA}/ui/instructions_view.js`);
const { createChatView } = await import(`${AEVRA}/ui/chat.js`);
const { SETTINGS_SECTIONS } = await import(`${AEVRA}/settings.js`);
const { PANELS } = await import(`${AEVRA}/ui/panels.js`);

const {
  applyMemoryEvent, createFeedFollower, createWorkspaceGate, defaultSystemPrompt, effectiveSystemPrompt, globalInstructionsText, looksExplicit,
  memoryClient, memoryItemView, needsMigration, newestFirst, normalizeEntry, normalizeFeed, normalizeMemoryEvent, normalizeMemoryRecord, normalizeMemoryState,
  normalizeProposal, runMigration, savedAgo, setItemStatus, shouldFollowFeed, storableMemory, summaryMeta, utf8Bytes, workspaceInstructionsText,
  MAX_ENTRY_CHARS, MAX_INSTRUCTIONS_BYTES, MAX_MEMORY_ITEMS, TAINT_LINE, PROPOSE_LINE, WORKSPACE_GONE, DUPLICATE_SAVED,
} = memory;

const ID = (n) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
const CONV = ID(900);
const TURN = ID(901);
const WS = ID(950);
const SHA = "a".repeat(64);
const NOW = "2026-12-08T10:00:00Z";

function entry(n, over = {}) {
  return { id: ID(n), scope_id: "global", kind: "about_user", text: `Ghi nhớ ${n}`, origin: "auto", reviewed: false, created_at: NOW, updated_at: NOW, source: { conversation_id: null, turn_id: null }, rev: 1, ...over };
}

function event(over = {}) {
  return { seq: 3, type: "saved", conversation_id: CONV, turn_id: TURN, change_id: ID(1), origin: "auto", ops: [{ op: "add", entry_id: ID(2), kind: "about_user", text: "Tên là Minh" }], undoable: true, ...over };
}

function memoryBody(over = {}) {
  return {
    enabled: true, schema_version: 2, revision: 4,
    settings: { use_memory: true, auto_save: true }, auto_save_available: true,
    entries: [entry(1), entry(2, { kind: "preference", origin: "explicit", text: "Thích trà xanh" }), entry(3, { kind: "fact", origin: "owner_edit", text: "Dùng Linux" })],
    summary: { text: "Minh, kỹ sư.\nThích trà xanh.", generated_at: NOW, revision: 4, stale: false, state: "idle" },
    proposals: [], limits: { max_entries: 200, max_entry_chars: 500, max_total_bytes: 65536 }, usage: { entries: 3, bytes: 60 },
    prompt: { chars: 60, entries_included: 3, summary_included: false }, evidence_only: true,
    ...over,
  };
}

function globalView(over = {}) {
  return { text: "Luôn trả lời ngắn gọn.", bytes: 25, max_bytes: 8192, truncated: false, sha256: SHA, updated_at: NOW, state: "ok", path: "/state/instructions/owner/AEVRA.md", ...over };
}

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

// --- normalizers ----------------------------------------------------------------------------------

test("an entry is kept only with a valid id, kind and 1..500 characters of text", () => {
  assert.deepEqual(normalizeEntry(entry(1)), { id: ID(1), kind: "about_user", text: "Ghi nhớ 1", body: "", conversation_id: null, origin: "auto", created_at: NOW, updated_at: NOW, rev: 1 });
  assert.equal(normalizeEntry(entry(1, { text: "x".repeat(MAX_ENTRY_CHARS) })).text.length, 500);
  for (const bad of [entry(1, { text: "x".repeat(MAX_ENTRY_CHARS + 1) }), entry(1, { text: "  " }), entry(1, { id: "nope" }), entry(1, { kind: "secret" }), null, [], "x"]) {
    assert.equal(normalizeEntry(bad), null, JSON.stringify(bad)?.slice(0, 60));
  }
  // Unknown origins and malformed revisions fall back instead of echoing server data.
  const odd = normalizeEntry(entry(1, { origin: "<b>", rev: 0, created_at: "yesterday", body: 7, source: { conversation_id: "../x" } }));
  assert.deepEqual([odd.origin, odd.rev, odd.created_at, odd.body, odd.conversation_id], ["owner_edit", 1, null, "", null]);
});

test("GET /memory normalizes to the panel state and a store-less server reads as disabled", () => {
  const state = normalizeMemoryState(memoryBody({ entries: [entry(1), { id: "bad" }], proposals: [{ id: ID(7), reason: "external_content", ops: [{ op: "add", kind: "fact", text: "x" }] }, { id: ID(8), ops: [] }] }));
  assert.equal(state.enabled, true);
  assert.equal(state.entries.length, 1);
  assert.equal(state.proposals.length, 1);
  assert.deepEqual(state.settings, { use_memory: true, auto_save: true });
  assert.equal(state.autoSaveAvailable, true);
  assert.deepEqual(normalizeMemoryState({ enabled: false }), { enabled: false });
  assert.deepEqual(normalizeMemoryState(null), { enabled: false });
  // Settings are on unless the server says false; auto_save_available only when exactly true.
  const partial = normalizeMemoryState({ enabled: true, settings: { use_memory: false }, auto_save_available: "yes" });
  assert.deepEqual(partial.settings, { use_memory: false, auto_save: true });
  assert.equal(partial.autoSaveAvailable, false);
  assert.equal(partial.summary.state, "idle");
});

test("a proposal keeps up to five valid operations; one with none is dropped", () => {
  const ops = Array.from({ length: 7 }, (_, n) => ({ op: "add", kind: "fact", text: `t${n}` }));
  const proposal = normalizeProposal({ id: ID(5), origin: "explicit", reason: "propose_mode", ops: [...ops, { op: "drop" }] });
  assert.equal(proposal.ops.length, 5);
  assert.deepEqual([proposal.origin, proposal.reason], ["explicit", "propose_mode"]);
  assert.equal(normalizeProposal({ id: ID(5), ops: [{ op: "add", text: "  " }] }), null);
  // A delete may carry the old text; an unknown kind becomes fact.
  assert.deepEqual(normalizeProposal({ id: ID(5), ops: [{ op: "delete", entry_id: ID(1), kind: "x", text: "" }] }).ops[0], { op: "delete", entry_id: ID(1), kind: "fact", text: "" });
});

test("memory events need the fields of their type, and extraction needs a finite state", () => {
  assert.equal(normalizeMemoryEvent(event()).type, "saved");
  assert.equal(normalizeMemoryEvent(event({ change_id: null })), null);
  assert.equal(normalizeMemoryEvent(event({ ops: [] })), null);
  assert.equal(normalizeMemoryEvent(event({ type: "proposed", proposal_id: null })), null);
  assert.equal(normalizeMemoryEvent(event({ type: "bogus" })), null);
  assert.equal(normalizeMemoryEvent({ seq: 1, type: "extraction", turn_id: TURN, state: "saved", ops: [] }).state, "saved");
  assert.equal(normalizeMemoryEvent({ seq: 1, type: "extraction", turn_id: TURN, state: "<b>", ops: [] }), null);
  const weird = normalizeMemoryEvent(event({ code: "Bad Code", turn_id: "x", reason: "spoof" }));
  assert.deepEqual([weird.code, weird.turn_id, weird.reason], [null, null, null]);
  assert.equal(normalizeFeed({ epoch: "e", cursor: -1, events: [] }), null);
  assert.equal(normalizeFeed({ epoch: 5, cursor: 1, events: [] }), null);
  assert.deepEqual(normalizeFeed({ epoch: "e", cursor: 2, reset: true, events: [event(), { type: "x" }] }).events.length, 1);
});

// --- the message record (chip and card) -----------------------------------------------------------

test("events build a bounded record: saved and proposed once each, then undone, accepted, rejected and extraction", () => {
  let record = applyMemoryEvent(null, normalizeMemoryEvent(event()));
  assert.equal(record.items.length, 1);
  // A feed copy of the same stream frame is not added twice.
  assert.equal(applyMemoryEvent(record, normalizeMemoryEvent(event({ seq: 9 }))), record);
  record = applyMemoryEvent(record, normalizeMemoryEvent(event({ type: "proposed", change_id: null, proposal_id: ID(3), reason: "external_content" })));
  assert.deepEqual(record.items.map((item) => [item.type, item.status]), [["saved", "saved"], ["proposed", "pending"]]);
  record = applyMemoryEvent(record, normalizeMemoryEvent({ seq: 4, type: "undone", change_id: ID(1), ops: [] }));
  record = applyMemoryEvent(record, normalizeMemoryEvent({ seq: 5, type: "accepted", proposal_id: ID(3), change_id: ID(4), ops: [] }));
  assert.deepEqual(record.items.map((item) => item.status), ["undone", "accepted"]);
  assert.equal(record.items[1].change_id, ID(4));
  record = applyMemoryEvent(record, normalizeMemoryEvent({ seq: 6, type: "extraction", turn_id: TURN, state: "saved", ops: [] }));
  assert.equal(record.extraction, "saved");
  // An undo for a change this message does not hold changes nothing.
  assert.equal(applyMemoryEvent(record, normalizeMemoryEvent({ seq: 7, type: "undone", change_id: ID(77), ops: [] })), record);
  // Boundary: at most MAX_MEMORY_ITEMS items, the newest kept.
  let many = null;
  for (let n = 0; n < MAX_MEMORY_ITEMS + 2; n += 1) many = applyMemoryEvent(many, normalizeMemoryEvent(event({ change_id: ID(100 + n) })));
  assert.equal(many.items.length, MAX_MEMORY_ITEMS);
  assert.equal(many.items.at(-1).change_id, ID(100 + MAX_MEMORY_ITEMS + 1));
});

test("a card the host resolved as already saved says so, survives storage, and a plain reject stays a skip", () => {
  let record = applyMemoryEvent(null, normalizeMemoryEvent(event({ type: "proposed", change_id: null, proposal_id: ID(3), reason: "propose_mode" })));
  record = applyMemoryEvent(record, normalizeMemoryEvent({ seq: 5, type: "rejected", proposal_id: ID(3), code: DUPLICATE_SAVED, ops: [] }));
  assert.deepEqual([record.items[0].status, record.items[0].code], ["rejected", "duplicate_saved"]);
  const view = memoryItemView(storableMemory(record).items[0]);
  assert.equal(view.status, "Đã có trong bộ nhớ, không cần lưu thêm.");
  assert.equal(view.tone, "ok");
  assert.equal(view.buttons, false);
  let plain = applyMemoryEvent(null, normalizeMemoryEvent(event({ type: "proposed", change_id: null, proposal_id: ID(4), reason: "external_content" })));
  plain = applyMemoryEvent(plain, normalizeMemoryEvent({ seq: 6, type: "rejected", proposal_id: ID(4), ops: [] }));
  assert.equal(plain.items[0].code, undefined);
  assert.equal(memoryItemView(plain.items[0]).status, "Đã bỏ qua, không lưu vào bộ nhớ.");
});

test("item status changes and storage never keep a busy item or malformed data", () => {
  let record = applyMemoryEvent(null, normalizeMemoryEvent(event()));
  record = setItemStatus(record, ID(1), "busy");
  assert.equal(record.items[0].status, "busy");
  assert.equal(storableMemory(record).items[0].status, "saved");
  record = setItemStatus(record, ID(1), "error", "memory_entry_changed");
  assert.equal(record.items[0].code, "memory_entry_changed");
  assert.equal(setItemStatus(record, ID(1), "saved").items[0].code, undefined);
  assert.equal(storableMemory({ items: [{ type: "saved", change_id: "x", ops: [{ op: "add", text: "a" }] }] }), null);
  assert.equal(normalizeMemoryRecord({ items: "x" }), null);
  // storableMessage bounds the record and drops an empty one.
  const message = { id: "m", memory: { items: [{ type: "saved", change_id: ID(1), ops: [{ op: "add", kind: "fact", text: "a".repeat(900) }], status: "busy" }] } };
  const stored = storableMessage(message);
  assert.equal(stored.memory.items[0].ops[0].text.length, MAX_ENTRY_CHARS);
  assert.equal(stored.memory.items[0].status, "saved");
  assert.equal("memory" in storableMessage({ id: "m", memory: { items: [] } }), false);
});

test("the chip shows the operations and Hoàn tác, then Đã hoàn tác; final undo errors drop the button", () => {
  const messageFor = (code) => ERRORS[code];
  const ops = [{ op: "add", text: "Tên là Minh" }, { op: "update", text: "Ở Đà Nẵng" }, { op: "delete", text: "Ở Huế" }];
  const saved = memoryItemView({ type: "saved", change_id: ID(1), undoable: true, ops, status: "saved" }, messageFor);
  assert.equal(saved.title, "Đã cập nhật bộ nhớ");
  assert.deepEqual(saved.lines, ["Đã lưu: Tên là Minh", "Đã sửa: Ở Đà Nẵng", "Đã quên: Ở Huế"]);
  assert.equal(saved.undo, true);
  const undone = memoryItemView({ type: "saved", change_id: ID(1), undoable: true, ops, status: "undone" }, messageFor);
  assert.deepEqual([undone.title, undone.undo], ["Đã hoàn tác", false]);
  assert.equal(memoryItemView({ type: "saved", undoable: false, ops, status: "saved" }).undo, false);
  const final = memoryItemView({ type: "saved", undoable: true, ops, status: "error", code: "memory_entry_changed" }, messageFor);
  assert.equal(final.undo, false);
  assert.equal(final.error, `${ERRORS.memory_entry_changed} (memory_entry_changed)`);
  assert.equal(memoryItemView({ type: "saved", undoable: true, ops, status: "error", code: "network_unavailable" }, messageFor).undo, true);
});

test("the proposal card names why it needs approval and keeps buttons only while it can still be decided", () => {
  const ops = [{ op: "add", text: "Thích cà phê" }];
  const tainted = memoryItemView({ type: "proposed", proposal_id: ID(3), reason: "external_content", ops, status: "pending" });
  assert.deepEqual([tainted.title, tainted.reasonLine, tainted.buttons], ["Aevra muốn ghi nhớ", TAINT_LINE, true]);
  assert.match(TAINT_LINE, /nội dung bên ngoài \(web, tệp\)/);
  assert.equal(memoryItemView({ type: "proposed", reason: "propose_mode", ops, status: "pending" }).reasonLine, PROPOSE_LINE);
  assert.deepEqual(tainted.lines, ["Ghi nhớ: Thích cà phê"]);
  assert.equal(memoryItemView({ type: "proposed", ops, status: "accepted" }).status, "Đã lưu vào bộ nhớ.");
  assert.equal(memoryItemView({ type: "proposed", ops, status: "rejected" }).buttons, false);
  assert.equal(memoryItemView({ type: "proposed", ops, status: "busy" }).busy, true);
  assert.equal(memoryItemView({ type: "proposed", ops, status: "error", code: "memory_proposal_expired" }).buttons, false);
  assert.equal(memoryItemView({ type: "proposed", ops, status: "error", code: "memory_capacity" }).buttons, true);
  assert.equal(memoryItemView(null), null);
});

// --- panel helpers --------------------------------------------------------------------------------

test("entries stand newest first, their age is in words, and the summary meta follows its state", () => {
  const list = [entry(1, { updated_at: "2026-12-01T00:00:00Z" }), entry(2, { updated_at: null, created_at: "2026-12-03T00:00:00Z" }), entry(3, { updated_at: "2026-12-02T00:00:00Z" })].map(normalizeEntry);
  assert.deepEqual(newestFirst(list).map((item) => item.id), [ID(2), ID(3), ID(1)]);
  const now = Date.parse(NOW);
  const ages = [[0, "Vừa lưu"], [-5, "Vừa lưu"], [59, "Đã lưu 59 phút trước"], [60, "Đã lưu 1 giờ trước"], [1439, "Đã lưu 23 giờ trước"], [2 * 1440, "Đã lưu 2 ngày trước"]];
  for (const [minutes, text] of ages) assert.equal(savedAgo(NOW, now + minutes * 60000), text);
  assert.match(savedAgo(NOW, now + 40 * 86400000), /^Đã lưu ngày .*2026$/);
  assert.equal(savedAgo("x"), "");
  assert.equal(summaryMeta({ text: "", state: "idle" }, 2), "Chưa có tóm tắt (cần ít nhất 3 ghi nhớ)");
  assert.match(summaryMeta({ text: "", state: "idle" }, 3), /^Chưa có tóm tắt;/);
  assert.equal(summaryMeta({ text: "x", state: "running" }, 5), "Đang tạo lại…");
  assert.match(summaryMeta({ text: "x", generated_at: NOW, stale: true, state: "idle" }, 5), /^Cập nhật lúc .+ · Cũ hơn bộ nhớ hiện tại$/);
  assert.match(summaryMeta({ text: "x", generated_at: NOW, state: "failed" }, 5), /không thành công$/);
});

test("AEVRA.md status lines cover every state, and the byte count is UTF-8", () => {
  assert.equal(utf8Bytes("ă"), 2);
  assert.equal(utf8Bytes("a".repeat(MAX_INSTRUCTIONS_BYTES)), 8192);
  assert.match(globalInstructionsText({ state: "ok", bytes: 25, max_bytes: 8192, truncated: false }), /^Đang dùng · 25 \/ 8192 byte$/);
  assert.match(globalInstructionsText({ state: "ok", bytes: 9000, max_bytes: 8192, truncated: true }), /chỉ dùng 8 KiB đầu/);
  assert.equal(globalInstructionsText({ state: "absent" }), "Chưa có AEVRA.md toàn cục.");
  assert.match(globalInstructionsText({ state: "unsafe_permissions" }), /quyền tệp không an toàn/);
  assert.match(globalInstructionsText({ state: "unreadable" }), /Không đọc được/);
  assert.match(workspaceInstructionsText({ state: "absent" }), /chưa có AEVRA.md/);
  assert.match(workspaceInstructionsText({ state: "unsafe" }), /liên kết/);
  assert.match(workspaceInstructionsText({ state: "unavailable" }), /Không đọc được/);
  assert.equal(workspaceInstructionsText(null), "");
});

// --- API wrappers ---------------------------------------------------------------------------------

test("memoryClient calls the ADR-207 routes with exact bodies and never builds a path from a bad id", async () => {
  const calls = [];
  const http = {};
  for (const method of ["get", "post", "put", "patch", "remove"]) http[method] = async (path, body) => { calls.push([method, path, body]); return {}; };
  const client = memoryClient(http);
  await client.addEntry({ text: "Tên Minh", kind: "about_user" });
  await client.updateEntry(ID(1), { text: "Tên Minh Anh", rev: 2 });
  await client.updateEntry(ID(1), { kind: "fact", rev: 3 });
  await client.deleteEntry(ID(1));
  await client.setSettings({ use_memory: true, auto_save: "yes" });
  await client.reset();
  await client.undo(ID(2));
  await client.accept(ID(3));
  await client.reject(ID(3));
  await client.regenerateSummary();
  await client.putInstructions("x", SHA);
  await client.putInstructions("", "not-a-hash");
  await client.migrate("cũ");
  await client.instructions(WS);
  assert.deepEqual(calls, [
    ["post", "/memory/entries", { text: "Tên Minh", kind: "about_user", body: "" }],
    ["patch", `/memory/entries/${ID(1)}`, { text: "Tên Minh Anh", rev: 2 }],
    ["patch", `/memory/entries/${ID(1)}`, { kind: "fact", rev: 3 }],
    ["remove", `/memory/entries/${ID(1)}`, undefined],
    ["put", "/memory/settings", { use_memory: true, auto_save: false }],
    ["post", "/memory/reset", { confirm: "reset" }],
    ["post", `/memory/changes/${ID(2)}/undo`, {}],
    ["post", `/memory/proposals/${ID(3)}/accept`, {}],
    ["post", `/memory/proposals/${ID(3)}/reject`, {}],
    ["post", "/memory/summary/regenerate", {}],
    ["put", "/instructions", { text: "x", sha256_base: SHA }],
    ["put", "/instructions", { text: "", sha256_base: null }],
    ["post", "/instructions/migrate", { text: "cũ" }],
    ["get", `/instructions?workspace_id=${WS}`, undefined],
  ]);
  calls.length = 0;
  for (const bad of ["../x", "", null, `${ID(1)}/undo`]) {
    assert.throws(() => client.undo(bad), (error) => error.code === "invalid_request");
    assert.throws(() => client.deleteEntry(bad), (error) => error.code === "invalid_request");
  }
  await assert.rejects(client.instructions("nope"), (error) => error.code === "invalid_request");
  assert.deepEqual(calls, []);
});

test("streamChat hands event: memory frames to onMemory in order, after the step's tool_result", async () => {
  const order = [];
  streamBody = [
    `event: tool_call\ndata: ${JSON.stringify({ call_id: "0", tool: "memory.remember", effect: "M", approval: "none" })}\n\n`,
    `event: tool_result\ndata: ${JSON.stringify({ call_id: "0", tool: "memory.remember", state: "completed", code: null, bytes: 10, truncated: false })}\n\n`,
    `event: memory\ndata: ${JSON.stringify(event())}\n\n`,
    `data: ${JSON.stringify({ choices: [{ delta: { content: "Đã nhớ." } }] })}\n\n`,
    "data: [DONE]\n\n",
  ].join("");
  await streamChat({ messages: [] }, {
    onAgent: (kind) => order.push(kind),
    onMemory: (payload) => order.push(`memory:${payload.type}`),
    onDelta: ({ content }) => order.push(`delta:${content}`),
  });
  assert.deepEqual(order, ["tool_call", "tool_result", "memory:saved", "delta:Đã nhớ."]);
});

// --- the change feed ------------------------------------------------------------------------------

function feedServer(script) {
  const seen = [];
  return {
    seen,
    get: async (path, options) => {
      seen.push(path);
      assert.ok(options?.signal, "every poll is abortable");
      const next = script.shift();
      if (next instanceof Error) throw next;
      if (typeof next === "function") return next(options.signal);
      return next;
    },
  };
}

test("the follower syncs the cursor first, then waits until the turn's extraction event", async () => {
  const server = feedServer([
    { epoch: "e1", cursor: 7, reset: false, events: [] },
    { epoch: "e1", cursor: 8, reset: false, events: [event({ seq: 8 })] },
    { epoch: "e1", cursor: 9, reset: false, events: [{ seq: 9, type: "extraction", turn_id: TURN, state: "saved", ops: [] }] },
  ]);
  const received = [];
  const follower = createFeedFollower({ get: server.get, onEvents: (events) => received.push(...events.map((item) => item.type)) });
  follower.follow(TURN);
  await follower.idle;
  assert.deepEqual(server.seen, ["/memory/changes?after=0&wait=0", "/memory/changes?after=7&wait=25&epoch=e1", "/memory/changes?after=8&wait=25&epoch=e1"]);
  assert.deepEqual(received, ["saved", "extraction"]);
  assert.deepEqual(follower.following, []);
});

test("the follower stops after three waiting polls, on a failure, and on stop()", async () => {
  const empty = (cursor) => ({ epoch: "e", cursor, reset: false, events: [] });
  const bounded = feedServer([empty(1), empty(1), empty(1), empty(1), empty(1)]);
  const one = createFeedFollower({ get: bounded.get });
  one.follow(TURN);
  await one.idle;
  assert.equal(bounded.seen.length, 4, "one sync poll and FEED_POLLS waiting polls");
  // Boundary: a busy feed (429) or a malformed body stops quietly.
  for (const failure of [Object.assign(new Error("busy"), { code: "memory_feed_busy" }), { epoch: "e", cursor: "x" }]) {
    const server = feedServer([empty(1), failure, empty(2)]);
    const follower = createFeedFollower({ get: server.get });
    follower.follow(TURN);
    await follower.idle;
    assert.equal(server.seen.length, 2);
    assert.deepEqual(follower.following, []);
  }
  // Cancellation: stop() aborts the waiting poll.
  let aborted = false;
  const waiting = feedServer([empty(1), (signal) => new Promise((_, reject) => signal.addEventListener("abort", () => { aborted = true; reject(new DOMException("x", "AbortError")); }))]);
  const cancelled = createFeedFollower({ get: waiting.get });
  cancelled.follow(TURN);
  await flush();
  await flush();
  cancelled.stop();
  await cancelled.idle;
  assert.equal(aborted, true);
  // An invalid turn id is never followed.
  const idle = feedServer([]);
  const ignored = createFeedFollower({ get: idle.get });
  ignored.follow("x");
  await ignored.idle;
  assert.deepEqual(idle.seen, []);
});

test("a reset or a new epoch calls onReset; two followed turns share one loop", async () => {
  const other = ID(902);
  let resets = 0;
  const server = feedServer([
    { epoch: "e1", cursor: 1, reset: false, events: [] },
    { epoch: "e2", cursor: 0, reset: true, events: [{ seq: 0, type: "extraction", turn_id: TURN, state: "none", ops: [] }] },
    { epoch: "e2", cursor: 1, reset: false, events: [{ seq: 1, type: "extraction", turn_id: other, state: "skipped", ops: [] }] },
  ]);
  const follower = createFeedFollower({ get: server.get, onReset: () => { resets += 1; } });
  follower.follow(TURN);
  follower.follow(other);
  await follower.idle;
  assert.equal(resets, 1);
  assert.equal(server.seen.length, 3);
});

test("prime() learns the cursor before the turn, so an early terminal event is still seen", async () => {
  // The server publishes "skipped" right at the end of the turn; the cursor was learned before it.
  const server = feedServer([
    { epoch: "e1", cursor: 4, reset: false, events: [event({ seq: 3 })] },
    { epoch: "e1", cursor: 5, reset: false, events: [{ seq: 5, type: "extraction", turn_id: TURN, state: "skipped", ops: [] }] },
  ]);
  const received = [];
  const follower = createFeedFollower({ get: server.get, onEvents: (events) => received.push(...events.map((item) => item.seq)) });
  await follower.prime();
  await follower.prime();
  follower.follow(TURN);
  await follower.idle;
  assert.deepEqual(server.seen, ["/memory/changes?after=0&wait=0", "/memory/changes?after=4&wait=25&epoch=e1"]);
  assert.deepEqual(received, [5], "the learning poll replays no older event");
  // Without prime(), the learning poll still delivers the followed turn's event and nothing else.
  const late = feedServer([{ epoch: "e1", cursor: 6, reset: false, events: [event({ seq: 3, turn_id: ID(990) }), { seq: 6, type: "extraction", turn_id: TURN, state: "skipped", ops: [] }] }]);
  const seen = [];
  const second = createFeedFollower({ get: late.get, onEvents: (events) => seen.push(...events.map((item) => item.seq)) });
  second.follow(TURN);
  await second.idle;
  assert.deepEqual(seen, [6]);
  assert.equal(late.seen.length, 1);
  // A failed prime is quiet and the next follow learns the cursor itself.
  const failing = feedServer([new Error("down"), { epoch: "e", cursor: 1, reset: false, events: [] }, { epoch: "e", cursor: 2, reset: false, events: [{ seq: 2, type: "extraction", turn_id: TURN, state: "none", ops: [] }] }]);
  const third = createFeedFollower({ get: failing.get });
  await third.prime();
  third.follow(TURN);
  await third.idle;
  assert.equal(failing.seen.length, 3);
});

test("the page's feed gate copies the server's cheap gate", () => {
  const on = { auto_save_available: true, auto_save: true };
  // memory_extractor: fewer than four words and no server cue is skipped, so the page does not wait.
  assert.equal(shouldFollowFeed(on, "I work remotely"), false);
  assert.equal(shouldFollowFeed(on, "I prefer tea"), true);
  assert.equal(shouldFollowFeed(on, "Gọi mình Leiz"), true);
  assert.equal(shouldFollowFeed(on, "Mình ở Huế"), true);
  assert.equal(shouldFollowFeed(on, "Thời tiết Huế?"), false);
  assert.equal(shouldFollowFeed(on, "Thời tiết Huế hôm nay"), true, "four words");
  assert.equal(shouldFollowFeed(on, "unlike x"), false, "a cue only as a whole word");
});

test("the feed is followed only when auto-save can run for the message", () => {
  const on = { auto_save_available: true, auto_save: true };
  assert.equal(shouldFollowFeed(on, "Mình tên là Minh, làm kỹ sư"), true);
  assert.equal(shouldFollowFeed(on, "Tôi là Minh"), true, "a cue passes the gate under four words");
  assert.equal(shouldFollowFeed(on, "2+2?"), false, "too short and no cue");
  assert.equal(shouldFollowFeed(on, "/web thời tiết Huế hôm nay"), false, "an explicit tool turn");
  assert.equal(shouldFollowFeed({ ...on, auto_save: false }, "Hôm nay trời đẹp quá nhỉ bạn"), false);
  assert.equal(shouldFollowFeed({ ...on, auto_save: false }, "Hãy nhớ giúp mình là mình dị ứng tôm"), true);
  assert.equal(shouldFollowFeed({ auto_save_available: false, auto_save: true }, "Mình tên là Minh, làm kỹ sư"), false);
  assert.equal(shouldFollowFeed(null, "Mình tên là Minh"), false);
  assert.equal(looksExplicit("Ghi nhớ giúp: mình thích trà"), true);
  assert.equal(looksExplicit("Please remember that I use Linux"), true);
  assert.equal(looksExplicit("Nhớ không nhỉ"), false);
});

// --- migration and the system message -------------------------------------------------------------

function migrationClient({ migrate, instructions }) {
  const calls = [];
  return {
    calls,
    migrate: async (text) => { calls.push(["migrate", text]); return migrate(); },
    instructions: async () => { calls.push(["instructions"]); return instructions(); },
  };
}

test("the old default system message moves into AEVRA.md once, with a state for every server answer", async () => {
  const prefs = { systemPrompt: "Trả lời bằng tiếng Việt.", instructionsMigration: "" };
  const moved = migrationClient({ migrate: () => ({ migrated: true }) });
  assert.deepEqual(await runMigration(moved, prefs), { state: "done", moved: true });
  assert.deepEqual(moved.calls, [["migrate", prefs.systemPrompt]]);
  const same = migrationClient({ migrate: () => ({ migrated: false, reason: "instructions_present" }), instructions: () => ({ global: { text: "  Trả lời bằng tiếng Việt.\n" } }) });
  assert.deepEqual(await runMigration(same, prefs), { state: "done", moved: false });
  const other = migrationClient({ migrate: () => ({ migrated: false, reason: "instructions_present" }), instructions: () => ({ global: { text: "Khác" } }) });
  assert.deepEqual(await runMigration(other, prefs), { state: "conflict", moved: false });
  const large = migrationClient({ migrate: () => { throw Object.assign(new Error("x"), { code: "instructions_too_large", status: 413 }); } });
  assert.deepEqual(await runMigration(large, prefs), { state: "too_large", moved: false });
  // Failures retry at the next boot: nothing is decided.
  for (const failing of [
    migrationClient({ migrate: () => { throw Object.assign(new Error("x"), { code: "network_unavailable", status: 0 }); } }),
    migrationClient({ migrate: () => { throw Object.assign(new Error("x"), { code: "instructions_unavailable", status: 503 }); } }),
    migrationClient({ migrate: () => ({ migrated: false, reason: "instructions_present" }), instructions: () => { throw new Error("down"); } }),
    migrationClient({ migrate: () => ({ unexpected: true }) }),
  ]) assert.equal(await runMigration(failing, prefs), null);
  // Nothing to move, or already decided: no request at all.
  for (const settled of [{ systemPrompt: "  ", instructionsMigration: "" }, { ...prefs, instructionsMigration: "done" }, { ...prefs, instructionsMigration: "conflict" }]) {
    const client = migrationClient({ migrate: () => ({ migrated: true }) });
    assert.equal(await runMigration(client, settled), null);
    assert.deepEqual(client.calls, []);
    assert.equal(needsMigration(settled), false);
  }
});

test("a conversation does not resend the moved default, but keeps its own system message", () => {
  const prefs = { systemPrompt: "Trả lời ngắn.", instructionsMigration: "done" };
  assert.equal(effectiveSystemPrompt(" Trả lời ngắn. ", prefs), "");
  assert.equal(effectiveSystemPrompt("Đóng vai giáo viên.", prefs), "Đóng vai giáo viên.");
  // Before the move succeeded (or after a conflict) the conversation still sends it.
  for (const state of ["", "conflict", "too_large"]) assert.equal(effectiveSystemPrompt("Trả lời ngắn.", { ...prefs, instructionsMigration: state }), "Trả lời ngắn.");
  assert.equal(effectiveSystemPrompt(undefined, prefs), "");
});

test("new conversations keep the old default until it reached AEVRA.md", () => {
  const prompt = "Trả lời ngắn.";
  for (const state of ["", "conflict", "too_large"]) assert.equal(defaultSystemPrompt({ systemPrompt: prompt, instructionsMigration: state }), prompt);
  assert.equal(defaultSystemPrompt({ systemPrompt: prompt, instructionsMigration: "done" }), "");
  assert.equal(defaultSystemPrompt({ systemPrompt: undefined, instructionsMigration: "" }), "");
  assert.equal(defaultSystemPrompt(undefined), "");
  // Once moved, a conversation that copied it earlier does not resend it either.
  assert.equal(effectiveSystemPrompt(prompt, { systemPrompt: prompt, instructionsMigration: "done" }), "");
});

test("preferences keep systemPrompt and validate instructionsMigration", () => {
  assert.equal(DEFAULTS.instructionsMigration, "");
  assert.equal(sanitize({ instructionsMigration: "done", systemPrompt: "x" }).instructionsMigration, "done");
  assert.equal(sanitize({ instructionsMigration: "hacked" }).instructionsMigration, "");
  assert.equal(sanitize({ systemPrompt: "giữ nguyên" }).systemPrompt, "giữ nguyên");
});

test("the workspace gate sends only an id GET /instructions accepted in this session", () => {
  const gate = createWorkspaceGate();
  assert.equal(gate.forRequest(WS), null);
  gate.mark(WS, true);
  assert.equal(gate.forRequest(WS), WS);
  assert.equal(gate.forRequest(ID(951)), null, "another id is unchecked");
  gate.mark(WS, false);
  assert.deepEqual([gate.forRequest(WS), gate.refused(WS), gate.known(WS)], [null, true, true]);
  gate.mark("nope", true);
  assert.equal(gate.forRequest("nope"), null);
  assert.match(WORKSPACE_GONE, /đã bỏ chọn cho phiên này/);
});

// --- store ----------------------------------------------------------------------------------------

test("a saved and an imported conversation keep a bounded memory record", async () => {
  const conversation = { id: "conv-mem", title: "t", createdAt: Date.now(), updatedAt: Date.now(), currNode: "a" };
  const record = applyMemoryEvent(null, normalizeMemoryEvent(event()));
  const message = { id: "a", convId: "conv-mem", role: "assistant", content: "ok", parent: null, children: [], createdAt: Date.now(), status: "done", memory: setItemStatus(record, ID(1), "busy") };
  await store.saveConversation(conversation);
  await store.saveMessages([message]);
  const loaded = await store.loadConversation("conv-mem");
  assert.equal(loaded.messages[0].memory.items[0].status, "saved");
  const exported = await store.exportConversations(["conv-mem"]);
  exported.conversations[0].messages[0].memory.items.push({ type: "saved", change_id: "x", ops: [] });
  assert.equal(await store.importConversations(exported), 1);
  const imported = (await store.listConversations()).find((item) => item.id !== "conv-mem");
  const copy = await store.loadConversation(imported.id);
  assert.equal(copy.messages[0].memory.items.length, 1);
  // A memory field of the wrong type makes the file invalid.
  exported.conversations[0].messages[0].memory = [1];
  await assert.rejects(store.importConversations(exported), /invalid_import/);
});

// --- the Memory page (ADR-262) --------------------------------------------------------------------

function texts(node) {
  return node.textContent;
}

const byFocus = (root, key) => find(root, (node) => node.dataset.focus === key)[0];
const items = (root) => find(root, (node) => node.className === "memory-item");
const settled = async () => { for (let index = 0; index < 6; index += 1) await flush(); };

/** Answer the open question: the dialog's button with this text. */
function answerDialog(text) {
  const buttons = find(document.body, (node) => node.tagName === "BUTTON" && node.textContent === text);
  assert.ok(buttons.length, `a question with ${text} is open`);
  const button = buttons.at(-1);
  if (button.attrs.type !== "submit") return button.click();
  let form = button;
  while (form.tagName !== "FORM") form = form.parent;
  form.dispatch("submit");
}

function type(root, id, value) {
  const box = find(root, (node) => node.id === id)[0];
  box.value = value;
  box.dispatch("input");
}

const NOTE = "Từ năm 2021, phụ trách 120 hộ.\n\n**Cách áp dụng:** Khi soạn thông báo, ghi rõ khu phố.";

async function panel(over = {}) {
  bodies = { "GET /memory": memoryBody(over) };
  failures = {};
  requests = [];
  const root = new FakeEl("section");
  closeMemoryPanel();
  await renderMemoryPanel(root, () => true);
  return root;
}

test("the Memory page lists one line per entry, newest first, and shows the chosen note beside it", async () => {
  assert.deepEqual(PANELS.memory, ["Memory", "Điều Aevra nhớ về bạn, dùng trong mọi cuộc trò chuyện"]);
  await store.saveConversation({ id: CONV, title: "Họp khu phố", createdAt: 1, updatedAt: 1, currNode: null, preset: "auto", pinned: false });
  const root = await panel({ entries: [
    entry(1, { updated_at: "2026-12-01T10:00:00Z" }),
    entry(2, { kind: "preference", origin: "explicit", text: "Thích trà xanh", updated_at: "2026-12-07T10:00:00Z" }),
    entry(3, { text: "Là tổ trưởng khu phố 5", body: NOTE, updated_at: "2026-12-08T10:00:00Z", source: { conversation_id: CONV, turn_id: TURN } }),
  ] });
  assert.deepEqual(items(root).map(texts), ["Là tổ trưởng khu phố 5", "Thích trà xanh", "Ghi nhớ 1"]);
  assert.deepEqual(items(root).map((item) => item.attrs["aria-current"]), ["true", "false", "false"]);
  assert.equal(find(root, (node) => node.tagName === "H2")[0].textContent, "Là tổ trưởng khu phố 5");
  const body = () => find(root, (node) => node.className.startsWith("memory-body"))[0].textContent;
  // The note goes through the page's own Markdown.
  assert.match(body(), /<strong>Cách áp dụng:<\/strong> Khi soạn thông báo/);
  const link = find(root, (node) => node.tagName === "A")[0];
  assert.deepEqual([link.attrs.href, link.textContent], [`#/chat/${CONV}`, "Họp khu phố"]);
  assert.match(texts(root), /Đã lưu .+ · Về bạn · Tự lưu/);
  // Another line: its note, no conversation of this browser, and a word for the missing text.
  items(root)[1].click();
  await settled();
  assert.deepEqual(items(root).map((item) => item.attrs["aria-current"]), ["false", "true", "false"]);
  assert.equal(find(root, (node) => node.tagName === "H2")[0].textContent, "Thích trà xanh");
  assert.equal(find(root, (node) => node.tagName === "A").length, 0);
  assert.match(texts(root), /Sở thích · Bạn yêu cầu/);
  assert.match(body(), /chưa có nội dung chi tiết/);
  // The foot names the state of auto-save and leads to its switch.
  const open = find(root, (node) => node.dataset.action === "open-settings");
  assert.deepEqual(open.map((node) => [node.dataset.section, node.textContent]), [["memory", "Đổi trong Cài đặt"]]);
  assert.match(texts(root), /3\/200 ghi nhớ/);
  assert.match(texts(root), /Tự lưu đang bật\./);
  closeMemoryPanel();
});

test("the page is open on the note on a phone, and Danh sách leads back", async () => {
  const root = await panel();
  const page = () => find(root, (node) => node.className.startsWith("memory-page"))[0].className;
  assert.equal(page(), "memory-page");
  items(root)[1].click();
  await settled();
  assert.equal(page(), "memory-page open");
  byFocus(root, "back").click();
  await settled();
  assert.equal(page(), "memory-page");
  closeMemoryPanel();
});

test("adding and editing send the trimmed line, kind and note, and only what changed", async () => {
  const root = await panel();
  byFocus(root, "add").click();
  await settled();
  assert.ok(items(root).every((item) => item.attrs["aria-current"] === "false"));
  for (const field of find(root, (node) => ["TEXTAREA", "SELECT"].includes(node.tagName))) {
    assert.ok(find(root, (node) => node.tagName === "LABEL" && node.attrs.for === field.id).length, field.id);
  }
  type(root, "memory-edit-text", "  Mình ở Đà Nẵng  ");
  type(root, "memory-edit-body", "Từ 2020.\n");
  const select = find(root, (node) => node.id === "memory-edit-kind")[0];
  select.value = "fact";
  select.dispatch("change");
  bodies["POST /memory/entries"] = { entry: entry(9), revision: 6 };
  bodies["GET /memory"] = memoryBody({ entries: [entry(1), entry(9, { text: "Mình ở Đà Nẵng", body: "Từ 2020." })] });
  requests = [];
  find(root, (node) => node.tagName === "FORM")[0].dispatch("submit");
  await settled();
  assert.deepEqual(requests.find((item) => item.method === "POST")?.body, { text: "Mình ở Đà Nẵng", kind: "fact", body: "Từ 2020." });
  // The new entry is the chosen one.
  assert.equal(find(root, (node) => node.tagName === "H2")[0].textContent, "Mình ở Đà Nẵng");
  byFocus(root, `edit-${ID(9)}`).click();
  type(root, "memory-edit-body", "Từ 2021.");
  bodies[`PATCH /memory/entries/${ID(9)}`] = { entry: entry(9), revision: 7 };
  requests = [];
  find(root, (node) => node.tagName === "FORM")[0].dispatch("submit");
  await settled();
  assert.deepEqual(requests.find((item) => item.method === "PATCH"), { method: "PATCH", path: `/memory/entries/${ID(9)}`, body: { body: "Từ 2021.", rev: 1 } });
  assert.match(texts(root), /Đã sửa ghi nhớ\./);
  // Saving without a change sends nothing and closes the editor.
  byFocus(root, `edit-${ID(9)}`).click();
  requests = [];
  find(root, (node) => node.tagName === "FORM")[0].dispatch("submit");
  await settled();
  assert.equal(requests.length, 0);
  assert.equal(find(root, (node) => node.tagName === "FORM").length, 0);
  closeMemoryPanel();
});

test("a stale edit closes the editor and shows the conflict; a refused add keeps what was typed", async () => {
  const root = await panel();
  byFocus(root, `edit-${ID(1)}`).click();
  type(root, "memory-edit-text", "Khác");
  failures[`PATCH /memory/entries/${ID(1)}`] = "memory_entry_changed";
  find(root, (node) => node.tagName === "FORM")[0].dispatch("submit");
  await settled();
  assert.equal(find(root, (node) => node.tagName === "FORM").length, 0);
  assert.ok(texts(root).includes(`${ERRORS.memory_entry_changed} (memory_entry_changed)`));
  failures["POST /memory/entries"] = "memory_entry_duplicate";
  byFocus(root, "add").click();
  await settled();
  type(root, "memory-edit-text", "Ghi nhớ 1");
  find(root, (node) => node.tagName === "FORM")[0].dispatch("submit");
  await settled();
  assert.equal(find(root, (node) => node.id === "memory-edit-text")[0].value, "Ghi nhớ 1");
  assert.ok(texts(root).includes("(memory_entry_duplicate)"));
  closeMemoryPanel();
});

test("leaving an editor with changes asks first; one without changes just closes", async () => {
  const root = await panel();
  byFocus(root, `edit-${ID(1)}`).click();
  items(root)[1].click();
  await settled();
  assert.equal(find(root, (node) => node.tagName === "H2")[0].textContent, "Thích trà xanh");
  byFocus(root, `edit-${ID(2)}`).click();
  type(root, "memory-edit-body", "Dở dang");
  items(root)[0].click();
  await settled();
  answerDialog("Hủy");
  await settled();
  assert.equal(find(root, (node) => node.id === "memory-edit-body")[0].value, "Dở dang");
  items(root)[0].click();
  await settled();
  answerDialog("Bỏ thay đổi");
  await settled();
  assert.equal(find(root, (node) => node.tagName === "H2")[0].textContent, "Ghi nhớ 1");
  closeMemoryPanel();
});

test("deleting asks first and the next note takes the place", async () => {
  const root = await panel();
  byFocus(root, `delete-${ID(1)}`).click();
  await settled();
  bodies[`DELETE /memory/entries/${ID(1)}`] = { deleted: true, revision: 5 };
  bodies["GET /memory"] = memoryBody({ entries: memoryBody().entries.slice(1) });
  answerDialog("Xóa");
  await settled();
  assert.ok(requests.some((item) => item.method === "DELETE" && item.path === `/memory/entries/${ID(1)}`));
  assert.equal(find(root, (node) => node.tagName === "H2")[0].textContent, "Thích trà xanh");
  closeMemoryPanel();
});

test("proposals stand first and offer Lưu and Bỏ qua with the taint line; a full store takes no more", async () => {
  const root = await panel({ proposals: [{ id: ID(40), created_at: NOW, expires_at: NOW, origin: "auto", reason: "external_content", ops: [{ op: "add", kind: "fact", text: "Thích Rust" }] }], usage: { entries: 200, bytes: 1000 } });
  assert.equal(texts(items(root)[0]), "Chờ xác nhậnGhi nhớ: Thích Rust");
  const text = texts(root);
  for (const part of ["Aevra muốn ghi nhớ", TAINT_LINE, "200/200 ghi nhớ", "Bộ nhớ đã đủ"]) assert.ok(text.includes(part), part);
  assert.equal(byFocus(root, "add").disabled, true);
  bodies[`POST /memory/proposals/${ID(40)}/accept`] = { change_id: ID(41), entries: [], revision: 9 };
  byFocus(root, `accept-${ID(40)}`).click();
  await settled();
  assert.ok(requests.some((item) => item.method === "POST" && item.path === `/memory/proposals/${ID(40)}/accept`));
  closeMemoryPanel();
});

test("a note that is still being written says so and appears by itself", async (context) => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  const ticks = async () => { for (let index = 0; index < 20; index += 1) await new Promise((resolve) => setImmediate(resolve)); };
  const root = await panel({ writing: true, entries: [entry(1)] });
  assert.match(texts(root), /Aevra đang viết nội dung/);
  bodies["GET /memory"] = memoryBody({ entries: [entry(1, { body: "Xong rồi." })] });
  context.mock.timers.tick(2000);
  await ticks();
  assert.match(texts(root), /Xong rồi\./);
  requests = [];
  context.mock.timers.tick(60000);
  await ticks();
  assert.equal(requests.length, 0);
  closeMemoryPanel();
});

test("an empty memory says how it fills, and a server without a store says so", async () => {
  const empty = await panel({ entries: [], usage: { entries: 0, bytes: 0 }, settings: { use_memory: false, auto_save: true } });
  assert.match(texts(empty), /Chưa có ghi nhớ nào/);
  assert.match(texts(empty), /Chat đang không dùng bộ nhớ\./);
  const off = await panel({ enabled: false });
  assert.match(texts(off), /chưa bật bộ nhớ của Aevra/);
  assert.equal(find(off, (node) => node.tagName === "BUTTON").length, 0);
  closeMemoryPanel();
});

// --- Settings › Bộ nhớ ----------------------------------------------------------------------------

async function memorySettings(over = {}) {
  bodies = { "GET /memory": memoryBody(over), "GET /status": { memory: { enabled: true, chat: true, reason: "harness_store", entries: 1, use_memory: true, auto_save: true } } };
  failures = {};
  requests = [];
  let changed = 0;
  const host = memorySettingsView({ onChange: () => { changed += 1; } });
  await host.ready;
  return { host, changes: () => changed };
}

test("Settings has the memory switches, the summary and the reset", async () => {
  const names = SETTINGS_SECTIONS.map(([name]) => name);
  assert.equal(names[names.indexOf("instructions") + 1], "memory");
  const { host, changes } = await memorySettings();
  for (const part of ["bật, chat dùng được · 3 ghi nhớ", "Dùng bộ nhớ", "Tự lưu", "Minh, kỹ sư.\nThích trà xanh.", "Cập nhật lúc ", "Dịch vụ memory PostgreSQL (API/CLI): "]) assert.ok(texts(host).includes(part), part);
  const boxes = find(host, (node) => node.tagName === "INPUT");
  assert.equal(boxes.length, 2);
  assert.ok(boxes.every((box) => box.attrs.type === "checkbox" && box.parent.tagName === "LABEL"));
  bodies["PUT /memory/settings"] = { settings: { use_memory: false, auto_save: true }, revision: 5 };
  boxes[0].checked = false;
  boxes[0].dispatch("change");
  await settled();
  assert.deepEqual(requests.find((item) => item.method === "PUT"), { method: "PUT", path: "/memory/settings", body: { use_memory: false, auto_save: true } });
  assert.equal(changes(), 1);
  byFocus(host, "reset").click();
  await settled();
  answerDialog("Xóa toàn bộ");
  await settled();
  assert.deepEqual(requests.find((item) => item.path === "/memory/reset")?.body, { confirm: "reset" });
});

test("the memory settings off a main model, on an empty memory and without a store", async () => {
  const { host } = await memorySettings({ auto_save_available: false, summary: { text: "", state: "idle", stale: false }, entries: [] });
  assert.equal(byFocus(host, "summary-regenerate").disabled, true);
  assert.equal(byFocus(host, "reset").disabled, true);
  assert.match(texts(host), /Chưa có tóm tắt \(cần ít nhất 3 ghi nhớ\)/);
  assert.match(texts(host), /Model đang chạy không tạo được tóm tắt/);
  const { host: off } = await memorySettings({ enabled: false });
  assert.match(texts(off), /chưa bật bộ nhớ của Aevra/);
  assert.equal(find(off, (node) => node.tagName === "INPUT").length, 0);
});

// --- Settings › Hướng dẫn tùy chỉnh --------------------------------------------------------------

test("Settings lists Hướng dẫn tùy chỉnh right after Hiển thị and no longer edits the default system message", () => {
  const names = SETTINGS_SECTIONS.map(([name]) => name);
  assert.equal(names[names.indexOf("display") + 1], "instructions");
  assert.deepEqual(SETTINGS_SECTIONS.find(([name]) => name === "instructions"), ["instructions", "Hướng dẫn tùy chỉnh"]);
  const source = fs.readFileSync(new URL(`${AEVRA}/settings.js`, import.meta.url), "utf8");
  assert.doesNotMatch(source, /field\("System message mặc định"/);
});

test("the AEVRA.md editor counts bytes, saves with sha256_base and shows the path and CLI hint", async () => {
  bodies = { "GET /instructions": { global: globalView(), workspace: null, migrated_from_browser: false }, "PUT /instructions": globalView({ text: "Mới", bytes: 4, sha256: "b".repeat(64) }) };
  failures = {};
  requests = [];
  const view = instructionsSettingsView({});
  await view.ready;
  const area = find(view, (node) => node.id === "instructions-editor")[0];
  assert.equal(area.value, "Luôn trả lời ngắn gọn.");
  const counter = find(view, (node) => node.id === "instructions-counter")[0];
  assert.equal(counter.textContent, `${utf8Bytes("Luôn trả lời ngắn gọn.")} / 8192 byte`);
  assert.match(texts(view), new RegExp(`Sửa trực tiếp: /state/instructions/owner/AEVRA.md hoặc ${CLI_EDIT}`));
  // Boundary: 8192 bytes may be saved, 8193 may not.
  const save = find(view, (node) => node.tagName === "BUTTON" && node.textContent === "Lưu")[0];
  area.value = "a".repeat(8192);
  area.dispatch("input");
  assert.equal(save.disabled, false);
  area.value = "a".repeat(8193);
  area.dispatch("input");
  assert.equal(save.disabled, true);
  assert.match(counter.textContent, /vượt giới hạn/);
  area.value = "Mới";
  area.dispatch("input");
  find(view, (node) => node.tagName === "FORM")[0].dispatch("submit");
  await flush(); await flush(); await flush();
  assert.deepEqual(requests.find((item) => item.method === "PUT"), { method: "PUT", path: "/instructions", body: { text: "Mới", sha256_base: SHA } });
  assert.match(texts(view), /Đã lưu AEVRA.md\./);
});

test("an edit made elsewhere asks to reload instead of overwriting", async () => {
  bodies = { "GET /instructions": { global: globalView(), workspace: null, migrated_from_browser: false } };
  failures = { "PUT /instructions": "instructions_changed" };
  const view = instructionsSettingsView({});
  await view.ready;
  const conflict = find(view, (node) => node.className === "instructions-conflict")[0];
  assert.equal(conflict.hidden, true);
  find(view, (node) => node.tagName === "FORM")[0].dispatch("submit");
  await flush(); await flush(); await flush();
  assert.equal(conflict.hidden, false);
  assert.ok(texts(conflict).includes(CHANGED_TEXT));
  assert.ok(find(conflict, (node) => node.tagName === "BUTTON" && node.textContent === "Tải lại").length === 1);
  failures = {};
});

test("the workspace AEVRA.md is a read-only preview, and an unknown workspace is dropped for the session", async () => {
  bodies = { [`GET /instructions?workspace_id=${WS}`]: { global: globalView(), workspace: { workspace_id: WS, name: "repo", state: "ok", text: "Dùng tab 4 dấu cách.", bytes: 22, truncated: true, sha256: SHA, editable: false }, migrated_from_browser: false } };
  failures = {};
  const view = instructionsSettingsView({ workspaceId: WS });
  await view.ready;
  const text = texts(view);
  assert.match(text, /AEVRA.md của workspace repo/);
  assert.match(text, /Dùng tab 4 dấu cách\./);
  assert.match(text, /chỉ dùng 8 KiB đầu/);
  assert.match(text, /Sửa tệp AEVRA.md ở thư mục gốc của workspace/);
  assert.equal(find(view, (node) => node.tagName === "TEXTAREA").length, 1, "only the global file is editable");
  // workspace_not_found: the global file is read alone and the session forgets the workspace.
  const gone = ID(960);
  failures = { [`GET /instructions?workspace_id=${gone}`]: "workspace_not_found" };
  bodies["GET /instructions"] = { global: globalView(), workspace: null, migrated_from_browser: false };
  const second = instructionsSettingsView({ workspaceId: gone });
  await second.ready;
  assert.ok(texts(second).includes(WORKSPACE_GONE));
  assert.equal(memory.workspaceGate.refused(gone), true);
  // workspace_unavailable (a stack without workspaces) is dropped the same way, never accepted.
  const off = ID(961);
  failures = { [`GET /instructions?workspace_id=${off}`]: "workspace_unavailable" };
  const third = instructionsSettingsView({ workspaceId: off });
  await third.ready;
  assert.ok(texts(third).includes(WORKSPACE_GONE));
  assert.equal(memory.workspaceGate.refused(off), true);
  assert.equal(memory.workspaceGate.forRequest(off), null);
  failures = {};
});

test("a migration conflict offers to append the old text; too_large pre-fills the empty editor", async () => {
  bodies = { "GET /instructions": { global: globalView({ text: "Quy tắc cũ." }), workspace: null, migrated_from_browser: false }, "PUT /instructions": globalView() };
  requests = [];
  const resolved = [];
  const view = instructionsSettingsView({ migration: "conflict", systemPrompt: "Trả lời ngắn.", onMigrationResolved: (state) => resolved.push(state) });
  await view.ready;
  assert.match(texts(view), /khác với AEVRA.md hiện có/);
  const area = find(view, (node) => node.id === "instructions-editor")[0];
  find(view, (node) => node.tagName === "BUTTON" && node.textContent === "Thêm vào cuối hướng dẫn")[0].click();
  assert.equal(area.value, "Quy tắc cũ.\n\nTrả lời ngắn.\n");
  assert.equal(requests.filter((item) => item.method === "PUT").length, 0, "appending never saves");
  requests = [];
  find(view, (node) => node.tagName === "FORM")[0].dispatch("submit");
  await flush(); await flush(); await flush();
  assert.deepEqual(resolved, ["done"]);
  bodies = { "GET /instructions": { global: globalView({ text: "", bytes: 0, state: "absent" }), workspace: null, migrated_from_browser: false } };
  const large = instructionsSettingsView({ migration: "too_large", systemPrompt: "Rất dài." });
  await large.ready;
  assert.equal(find(large, (node) => node.id === "instructions-editor")[0].value, "Rất dài.");
  assert.match(texts(large), /dài hơn 8192 byte/);
});

// --- the chat chip and card -----------------------------------------------------------------------

function renderAssistant(message, handlers = {}) {
  const view = createChatView({ onRerender() {}, ...handlers });
  const user = { id: "u", role: "user", content: "Mình tên Minh", parent: null, children: ["a"] };
  const nodes = new Map([["u", user], ["a", { parent: "u", children: [], role: "assistant", content: "Chào Minh!", reasoning: "", status: "done", ...message, id: "a" }]]);
  view.render({ conversation: { id: CONV, title: "t" }, nodes, path: [user, nodes.get("a")], streamingId: null, busy: false });
  return view.node;
}

test("an answer shows the Đã cập nhật bộ nhớ chip with its operations and Hoàn tác", () => {
  const undos = [];
  const node = renderAssistant({ memory: applyMemoryEvent(null, normalizeMemoryEvent(event())) }, { onMemoryUndo: (id, change) => undos.push([id, change]) });
  const chip = find(node, (item) => item.className.startsWith("memory-chip"))[0];
  assert.ok(chip);
  assert.match(chip.textContent, /Đã cập nhật bộ nhớ/);
  assert.match(chip.textContent, /Đã lưu: Tên là Minh/);
  const undo = find(chip, (item) => item.dataset.act === "memory-undo")[0];
  assert.match(undo.attrs["aria-label"], /^Hoàn tác cập nhật bộ nhớ/);
  undo.click();
  assert.deepEqual(undos, [["a", ID(1)]]);
  const done = renderAssistant({ memory: setItemStatus(applyMemoryEvent(null, normalizeMemoryEvent(event())), ID(1), "undone") });
  assert.match(done.textContent, /Đã hoàn tác/);
  assert.equal(find(done, (item) => item.dataset.act === "memory-undo").length, 0);
});

test("a tainted turn shows Aevra muốn ghi nhớ with Lưu and Bỏ qua, never a second card for a step proposal", () => {
  const choices = [];
  const proposed = normalizeMemoryEvent(event({ type: "proposed", change_id: null, proposal_id: ID(3), reason: "external_content", ops: [{ op: "add", kind: "fact", text: "Thích Rust" }] }));
  const node = renderAssistant({ memory: applyMemoryEvent(null, proposed) }, { onMemoryProposal: (id, proposal, choice) => choices.push([id, proposal, choice]) });
  const cardNode = find(node, (item) => item.className.includes("memory-proposal-card"))[0];
  assert.match(cardNode.textContent, /Aevra muốn ghi nhớ/);
  assert.ok(cardNode.textContent.includes(TAINT_LINE));
  find(cardNode, (item) => item.dataset.act === "memory-accept")[0].click();
  find(cardNode, (item) => item.dataset.act === "memory-reject")[0].click();
  assert.deepEqual(choices, [["a", ID(3), "accept"], ["a", ID(3), "reject"]]);
  // The same proposal already shown as a propose-mode step card is not drawn twice.
  const step = { call_id: "0", tool: "memory.remember", state: "rejected", code: "approval_required", approval: { request_id: ID(3), text: "Thích Rust", status: "pending" } };
  const both = renderAssistant({ status: "error", error: "approval_required", agentSteps: [step], memory: applyMemoryEvent(null, proposed) });
  assert.equal(find(both, (item) => item.className.includes("memory-proposal-card")).length, 0);
  assert.equal(find(both, (item) => item.dataset.approval === "memory").length, 1);
});

// --- strict CSP -----------------------------------------------------------------------------------

test("the memory modules keep strict CSP: no inline handlers, styles or HTML strings", () => {
  for (const file of ["memory.js", "ui/memory_panel.js", "ui/memory_settings.js", "ui/instructions_view.js"]) {
    // The one exception is the note itself, which renderMarkdown escapes.
    const source = fs.readFileSync(new URL(`${AEVRA}/${file}`, import.meta.url), "utf8").replace("html: renderMarkdown(entry.body)", "");
    assert.doesNotMatch(source, /innerHTML|html:|style=|onclick|\.style\b|eval\(|new Function|<script/, file);
  }
  const chat = fs.readFileSync(new URL(`${AEVRA}/ui/chat.js`, import.meta.url), "utf8");
  const chip = chat.slice(chat.indexOf("function memoryChanges"), chat.indexOf("function agentSteps"));
  assert.ok(chip.length > 0);
  assert.doesNotMatch(chip, /innerHTML|html:|style=|onclick/);
});

test("the Memory panel status line follows the fresh entry count and toggles", async () => {
  const { serviceReason } = await import(`${AEVRA}/capabilities.js`);
  const status = { enabled: true, chat: true, reason: "harness_store", entries: 3, use_memory: true, auto_save: true };
  const state = { enabled: true, settings: { use_memory: true, auto_save: true }, entries: [{}, {}, {}, {}] };
  assert.equal(serviceReason("memory", memory.liveMemoryStatus(status, state)).text, "bật, chat dùng được · 4 ghi nhớ");
  const off = memory.liveMemoryStatus(status, { ...state, settings: { use_memory: false, auto_save: true } });
  assert.equal(off.reason, "memory_off");
  assert.equal(serviceReason("memory", off).tone, "partial");
  assert.equal(memory.liveMemoryStatus({ ...off }, state).reason, "harness_store");
  // A broken or missing store keeps the server's reason; no state leaves the row as reported.
  const broken = { enabled: true, chat: false, reason: "store_error" };
  assert.equal(memory.liveMemoryStatus(broken, state), broken);
  assert.equal(memory.liveMemoryStatus(status, { enabled: false }), status);
  assert.equal(memory.liveMemoryStatus(null, state), null);
});
