import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

// Minimal DOM: element trees with text, attributes, listeners and focus, enough for the h() builder.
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
    this.classList = { add() {}, remove() {}, toggle() {}, contains() { return false; } };
  }
  set textContent(value) { this.ownText = String(value); this.children = []; }
  get textContent() { return this.ownText + this.children.map((child) => child.textContent ?? child.text ?? "").join(""); }
  set innerHTML(value) { this.textContent = value; }
  setAttribute(key, value) { this.attrs[key] = String(value); }
  getAttribute(key) { return this.attrs[key] ?? null; }
  hasAttribute(key) { return Object.hasOwn(this.attrs, key); }
  removeAttribute(key) { delete this.attrs[key]; }
  append(...children) { children.forEach((child) => { child.parent = this; this.children.push(child); }); }
  appendChild(child) { this.append(child); return child; }
  replaceChildren(...children) {
    // As in a browser, removing the focused element moves focus to the body.
    if (this.children.some((child) => child.contains?.(document.activeElement))) document.activeElement = document.body;
    this.children.forEach((child) => { child.parent = null; });
    this.children = [];
    this.append(...children);
  }
  addEventListener(event, handler) { (this.listeners[event] ||= []).push(handler); }
  removeEventListener() {}
  contains(node) {
    for (let cursor = node; cursor; cursor = cursor.parent) if (cursor === this) return true;
    return false;
  }
  focus() { document.activeElement = this; }
  click() { (this.listeners.click || []).forEach((handler) => handler({ target: this })); }
  remove() {}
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

// Per-path response bodies (or HTTP failures) for the harness API.
let bodies = {};
let failures = {};
let calls = [];
globalThis.fetch = async (url) => {
  const path = String(url).replace(/^\/api\/v1\/harness/, "");
  calls.push(path);
  if (failures[path]) return new Response(JSON.stringify({ detail: { code: failures[path] } }), { status: failures[path] === "session_required" ? 401 : 503, headers: { "Content-Type": "application/json" } });
  return new Response(JSON.stringify(bodies[path] ?? {}), { status: 200, headers: { "Content-Type": "application/json" } });
};

const AEVRA = "../apps/harness/static/aevra";
const { SERVICE_FLAGS_NOTE, modelStatusView, serverStatusView } = await import(`${AEVRA}/ui/status_views.js`);
const { SETTINGS_SECTIONS } = await import(`${AEVRA}/settings.js`);

function walk(node, visit) {
  if (!node || typeof node !== "object") return;
  visit(node);
  (node.children || []).forEach((child) => walk(child, visit));
}

function find(node, predicate) {
  const found = [];
  walk(node, (item) => { if (item.tagName && predicate(item)) found.push(item); });
  return found;
}

const SWITCHER = { available: true, pending: false, state: "idle" };
const MODELS = {
  active: "core",
  models: [
    { profile: "core", id: "core-9b.gguf", status: "loaded", selectable: true, loaded: true, online: true, reason: "" },
    { profile: "unrestricted", id: "free-9b.gguf", status: "", selectable: true, loaded: false, online: null, reason: "" },
  ],
};

test("Settings lists Model và context and Năng lực máy chủ, in that order (roadmap 1.5)", () => {
  const names = SETTINGS_SECTIONS.map(([name]) => name);
  assert.deepEqual(SETTINGS_SECTIONS.find(([name]) => name === "model"), ["model", "Model và context"]);
  assert.deepEqual(SETTINGS_SECTIONS.find(([name]) => name === "server"), ["server", "Năng lực máy chủ"]);
  assert.equal(names.indexOf("server"), names.indexOf("model") + 1);
  assert.equal(new Set(names).size, names.length);
  // The Reasoning default stays a single Settings field; no second Reasoning card exists anywhere.
  const settingsSource = fs.readFileSync(new URL(`${AEVRA}/settings.js`, import.meta.url), "utf8");
  assert.equal(settingsSource.match(/Mức reasoning mặc định/g).length, 1);
  assert.match(settingsSource, /modelStatusView\(\{ switchStack \}\)/);
  assert.match(settingsSource, /server: \(\) => \[serverStatusView\(\)\]/);
  const panels = fs.readFileSync(new URL(`${AEVRA}/ui/panels.js`, import.meta.url), "utf8");
  assert.doesNotMatch(panels, /card\("Reasoning"|card\("Model"|card\("Capabilities"/);
});

test("the model status lists every model and a labelled switch button that calls switchStack, then reloads", async () => {
  bodies = { "/status": { profile: "core", tools_authorized: true }, "/models": MODELS, "/stack/switch": SWITCHER };
  calls = [];
  const switched = [];
  let finish;
  const view = modelStatusView({ switchStack: (profile) => { switched.push(profile); return new Promise((resolve) => { finish = resolve; }); } });
  assert.equal(view.getAttribute("aria-busy"), "true");
  assert.match(view.textContent, /Đang tải…/);
  await view.ready;
  assert.equal(view.hasAttribute("aria-busy"), false);
  const text = view.textContent;
  assert.match(text, /Model đang chạy/);
  assert.match(text, /Profile đang chạy: CORE/);
  assert.match(text, /core-9b\.gguf/);
  assert.match(text, /free-9b\.gguf/);
  const list = find(view, (node) => node.tagName === "UL")[0];
  assert.equal(list.attrs["aria-label"], "Model của máy chủ");
  const buttons = find(view, (node) => node.tagName === "BUTTON");
  // Only the profile that does not run gets a button, and its text names the target.
  assert.equal(buttons.length, 1);
  assert.equal(buttons[0].attrs.type, "button");
  assert.equal(buttons[0].dataset.profile, "unrestricted");
  assert.equal(buttons[0].textContent, "Chuyển sang UNRESTRICTED");
  buttons[0].focus();
  buttons[0].click();
  assert.deepEqual(switched, ["unrestricted"]);
  const before = calls.length;
  finish();
  await new Promise((resolve) => setTimeout(resolve, 0));
  await view.ready;
  // The view read the server again and focus went back to the view, not the page body.
  assert.ok(calls.length > before);
  assert.equal(document.activeElement, view);
  assert.equal(view.attrs.tabindex, "-1");
});

test("a cancelled or refused switch keeps the model status and focus on the button", async () => {
  bodies = { "/status": { profile: "core" }, "/models": MODELS, "/stack/switch": SWITCHER };
  const view = modelStatusView({ switchStack: async () => false });
  await view.ready;
  const [button] = find(view, (node) => node.tagName === "BUTTON");
  calls = [];
  button.focus();
  button.click();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.deepEqual(calls, []);
  assert.equal(document.activeElement, button);
  assert.ok(view.contains(button));
});

test("the model status has no switch button without the callback or while a switch runs", async () => {
  bodies = { "/status": { profile: "core" }, "/models": MODELS, "/stack/switch": SWITCHER };
  const plain = modelStatusView();
  await plain.ready;
  assert.equal(find(plain, (node) => node.tagName === "BUTTON").length, 0);
  bodies = { ...bodies, "/stack/switch": { available: true, pending: true, state: "running", profile: "unrestricted" } };
  const busy = modelStatusView({ switchStack: () => {} });
  await busy.ready;
  assert.equal(find(busy, (node) => node.tagName === "BUTTON").length, 0);
  const progress = find(busy, (node) => node.attrs.role === "status");
  assert.ok(progress.some((node) => /Đang chuyển sang UNRESTRICTED/.test(node.textContent)));
});

test("an empty model list says so instead of showing an empty list", async () => {
  bodies = { "/status": { profile: "core" }, "/models": { active: null, models: [] }, "/stack/switch": SWITCHER };
  const view = modelStatusView({ switchStack: () => {} });
  await view.ready;
  assert.match(view.textContent, /Không đọc được danh sách model\./);
  assert.equal(find(view, (node) => node.tagName === "UL").length, 0);
});

test("the server status shows capabilities and chat services with their reasons and where the flags live", async () => {
  bodies = { "/status": {
    workspace_tools: true,
    tools_authorized: true,
    image_generation: false,
    rag: { ready: true, indexing: true, search: false },
    planning: { enabled: false, reason: "not_wired" },
    web_search: { enabled: true, chat: true, reason: "explicit_tool" },
    memory: { enabled: true, chat: true, reason: "harness_store", store: "harness", entries: 3 },
    memory_service: { enabled: false, chat: false, reason: "not_configured" },
    mcp: { enabled: false, chat: false, reason: "adr_pending" },
  } };
  const view = serverStatusView();
  await view.ready;
  const text = view.textContent;
  assert.match(text, /Tính năng của stack/);
  assert.match(text, /Workspace tools \(chỉ đọc\)bật/);
  assert.match(text, /RAG tài liệu \(index \+ knowledge\.search\)bật · index bật · tìm tắt/);
  assert.match(text, /Lập kế hoạch boundedtắt · tắt · not_wired/);
  assert.match(text, /Dịch vụ cho chat/);
  assert.match(text, /Tìm kiếm webbật, chat dùng được/);
  // ADR-207: chat memory is the harness store; the PostgreSQL service is a diagnostic row with its setting.
  assert.match(text, /Bộ nhớ của Aevrabật, chat dùng được · 3 ghi nhớ/);
  assert.match(text, /Dịch vụ memory PostgreSQL \(API\/CLI\)tắt · chưa cấu hình \(cần DATABASE_URL\)/);
  // MCP belongs to the Plugins / Connectors panel, not this list.
  assert.doesNotMatch(text, /MCP/);
  assert.ok(text.includes(SERVICE_FLAGS_NOTE));
  assert.match(SERVICE_FLAGS_NOTE, /common\.env/);
  const labels = find(view, (node) => node.tagName === "SECTION").map((node) => node.attrs["aria-label"]);
  assert.deepEqual(labels, ["Tính năng của stack", "Dịch vụ cho chat"]);
  // Status dots are decoration only.
  assert.ok(find(view, (node) => /\bdot\b/.test(node.className)).every((node) => node.attrs["aria-hidden"] === "true"));
});

test("the server status shows music only when the server reports it, with the reason in words", async () => {
  const text = async (status) => {
    bodies = { "/status": status };
    const view = serverStatusView();
    await view.ready;
    return view.textContent;
  };
  assert.doesNotMatch(await text({ image_generation: false }), /Tạo nhạc/);
  assert.match(await text({ music_generation: true, music_capability: { enabled: true, chat: true, reason: "configured" } }), /Tạo nhạcbật · Tạo nhạc trên máy · \/music trong chat/);
  assert.match(await text({ music_generation: false, music_capability: { enabled: false, chat: false, reason: "music_weights_missing" } }), /Tạo nhạctắt · Máy chủ thiếu tệp mô hình nhạc/);
  assert.match(await text({ music_generation: false }), /Tạo nhạctắt/);
  // The picture row names no model: the server may run any of them.
  const images = await text({ image_generation: true, image_capability: { chat: true } });
  assert.match(images, /Tạo ảnhbật · Tạo ảnh trên máy · \/image trong chat/);
  assert.doesNotMatch(images, /SD 1\.5/);
});

test("the video row says how a video starts, or why it cannot", async () => {
  const text = async (video) => {
    bodies = { "/status": { video_generation: Boolean(video?.available), ...(video ? { video } : {}) } };
    const view = serverStatusView();
    await view.ready;
    return view.textContent;
  };
  const video = { available: true, reason: "configured", sizes: [[832, 480]], seconds: 5, fps: 16, minutes: 13 };
  assert.match(await text(video), /Tạo videobật · Tạo video trên máy, mỗi video cần bạn duyệt · \/video trong chat/);
  assert.match(await text({ ...video, available: false, reason: "video_weights_missing" }), /Tạo videotắt · Máy chủ thiếu tệp mô hình video/);
  assert.match(await text(null), /Tạo videotắt(?! ·)/);
});

test("a failed status read shows the error and a retry that loads again", async () => {
  failures = { "/status": "upstream_unavailable" };
  const view = serverStatusView();
  await view.ready;
  const alert = find(view, (node) => node.attrs.role === "alert");
  assert.equal(alert.length, 1);
  assert.match(alert[0].textContent, /^Không tải được trạng thái máy chủ: /);
  const retry = find(view, (node) => node.tagName === "BUTTON");
  assert.equal(retry.length, 1);
  assert.equal(retry[0].textContent, "Thử lại");
  failures = {};
  bodies = { "/status": { web_search: { enabled: true, chat: true, reason: "explicit_tool" } } };
  retry[0].focus();
  retry[0].click();
  await view.ready;
  assert.match(view.textContent, /Dịch vụ cho chat/);
  assert.equal(find(view, (node) => node.attrs.role === "alert").length, 0);
  assert.equal(document.activeElement, view);
});

test("a lost session leaves the view empty for the session overlay", async () => {
  failures = { "/status": "session_required" };
  const view = serverStatusView();
  await view.ready;
  assert.equal(view.children.length, 0);
  assert.equal(view.hasAttribute("aria-busy"), false);
  failures = {};
});

test("the new UI modules keep strict CSP: no inline handlers, styles or HTML strings", () => {
  for (const file of ["ui/status_views.js", "ui/plugins_panel.js", "ui/plugin_icons.js"]) {
    const source = fs.readFileSync(new URL(`${AEVRA}/${file}`, import.meta.url), "utf8");
    assert.doesNotMatch(source, /innerHTML|html:|style=|onclick|\.style\b|eval\(|new Function/, file);
  }
  // These two place a layer through the CSSOM, which the policy allows.
  for (const file of ["ui/context_popover.js", "ui/command_name.js"]) {
    const source = fs.readFileSync(new URL(`${AEVRA}/${file}`, import.meta.url), "utf8");
    assert.doesNotMatch(source, /innerHTML|html:|style=|onclick|setAttribute\("style"|eval\(|new Function/, file);
  }
});
