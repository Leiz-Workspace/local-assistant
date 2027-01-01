import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

import { byClass, byTag, find } from "./aevra_ui_fake_dom.mjs";

// The page listens for the Back button and for the app leaving "inert"; both are fired by hand here.
const hashListeners = new Set();
globalThis.addEventListener = (event, handler) => { if (event === "hashchange") hashListeners.add(handler); };
globalThis.removeEventListener = (event, handler) => hashListeners.delete(handler);
const observers = [];
globalThis.MutationObserver = class {
  constructor(callback) { this.callback = callback; }
  observe(target) { this.target = target; observers.push(this); }
  disconnect() { observers.splice(observers.indexOf(this), 1); }
};
const AEVRA = "../apps/harness/static/aevra";
const { FILTERS, PREVIEW_ROWS, builtinEntries, googleEntries, matchesQuery, mcpEntries, renderPluginsPanel, skillEntries } = await import(`${AEVRA}/ui/plugins_panel.js`);
const { DESKTOP_CONNECT_TEXT, GOOGLE_ORIGIN, GOOGLE_SERVICES, SCOPE_LABELS } = await import(`${AEVRA}/ui/connectors_panel.js`);
const { PLUGIN_ICON_NAMES, pluginIcon, verifiedMark } = await import(`${AEVRA}/ui/plugin_icons.js`);
const { closeSkillsPanel, renderSkillsPanel } = await import(`${AEVRA}/ui/skills_panel.js`);
const { ApiError } = await import(`${AEVRA}/api.js`);

const SCOPES = Object.keys(SCOPE_LABELS);
const CONSENT = `${GOOGLE_ORIGIN}/o/oauth2/auth?client_id=x&state=y`;
const TOOLS = { read: ["google.gmail.search", "google.gmail.read", "google.drive.search"], create: ["google.docs.create"], write: ["google.docs.append_text"], destructive: [] };
const CONNECTED = { enabled: true, connected: true, scopes: SCOPES, reason: null, tools: TOOLS };
const DISCONNECTED = { enabled: true, connected: false, scopes: [], reason: null, tools: TOOLS };
const MCP = { enabled: true, servers: [{ id: "git", scope: ["~/repo"], keywords: ["commit"], tools: [{ name: "mcp.git.log", operation: "git_log", effect: "R" }] }] };
const SKILL = { scope: "user", name: "viet-email", description: "Viết email", tier: "owner", state: "ok", shadowed_by: null, editable: true, ignored_keys: [] };
const STATUS = {
  tools_authorized: true,
  autonomous_tool_selection: true,
  chat_tools: { enabled: true, tools: { search: true, fetch: true, read: true, kb: false, docx: true, xlsx: true, pptx: false, pdf: true, convert: true, image: false } },
  web_search: { enabled: true, chat: true, reason: "explicit_tool" },
  memory: { enabled: true, chat: true, reason: "harness_store", entries: 3 },
  mcp: { enabled: true, chat: true, reason: "explicit_tool" },
  image_capability: { enabled: false, chat: false, reason: "image_weights_missing" },
  code_run: { enabled: true, ready: true, reason: "ready", limits: { wall_seconds: 30 } },
  rag: { ready: false, reasons: ["not_wired"] },
  voice: { enabled: false, reason: "vram_low" },
  attachments: { pdf: true, office: true, image: true, text: true },
};

function json(body, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

function serve(routes) {
  const calls = [];
  const all = { "GET /status": STATUS, "GET /mcp/servers": { enabled: false, servers: [] }, "GET /skills": [], ...routes };
  globalThis.fetch = async (url, options = {}) => {
    const path = String(url).replace("/api/v1/harness", "");
    const method = options.method || "GET";
    calls.push(`${method} ${path}`);
    const reply = all[`${method} ${path}`];
    if (!reply) return json({ detail: { code: "connector_not_enabled" } }, 404);
    const value = typeof reply === "function" ? reply() : reply;
    return value instanceof Response ? value : json(value);
  };
  return calls;
}

const settle = async () => { for (let index = 0; index < 8; index += 1) await new Promise((resolve) => setTimeout(resolve, 0)); };

/** Render the page with recorded dialogs, menus and navigation. */
async function open(routes, options = {}) {
  const page = { calls: serve(routes), root: document.createElement("section"), dialogs: [], menus: [], visited: [], hashes: [], asked: [], notes: [] };
  await renderPluginsPanel(page.root, options.current, {
    confirm: async (question) => { page.asked.push(question); return options.answer ?? true; },
    navigate: (url) => page.visited.push(url),
    desktop: () => options.desktop === true,
    openDialog: async (config) => { page.dialogs.push(config); await settle(); return options.choose?.(config) ?? null; },
    openMenu: (anchor, items) => page.menus.push(items.filter(Boolean)),
    notify: (text) => page.notes.push(text),
    go: (hash) => page.hashes.push(hash),
    local: options.local ?? true,
  });
  page.section = (id) => find(page.root, (node) => node.dataset.section === id && node.tagName === "SECTION")[0];
  page.keys = (id) => (page.section(id) ? byClass(page.section(id), "plugin-item").map((node) => node.dataset.key) : null);
  page.item = (key) => find(page.root, (node) => node.dataset.key === key)[0];
  page.press = async (focus) => { find(page.root, (node) => node.tagName === "BUTTON" && node.dataset.focus === focus)[0].click(); await settle(); };
  page.has = (focus) => find(page.root, (node) => node.tagName === "BUTTON" && node.dataset.focus === focus).length > 0;
  page.show = (filter) => find(page.root, (node) => node.dataset.filter === filter)[0].click();
  page.search = (text) => { const input = byClass(page.root, "plugin-search")[0]; input.value = text; input.dispatch("input"); };
  return page;
}

test("a connected account lists six Google services and the MCP servers as the owner's plugins", async () => {
  const page = await open({ "GET /connectors/google/status": CONNECTED, "GET /mcp/servers": MCP, "GET /skills": [SKILL] });
  assert.deepEqual(page.keys("mine"), [...GOOGLE_SERVICES.map((item) => `google:${item.id}`), "mcp:git"]);
  assert.equal(page.section("available"), undefined);
  const gmail = page.item("google:gmail").textContent;
  assert.match(gmail, /^Gmail/);
  assert.match(gmail, /Connector · Google · 2 công cụ/);
  assert.match(gmail, /Đã kết nối/);
  // A service without a listed tool has no invented number, and no dash in its place.
  assert.doesNotMatch(page.item("google:slides").textContent, /công cụ/);
  const git = page.item("mcp:git");
  assert.match(git.textContent, /MCP server trên máy · chỉ đọc · 1 công cụ/);
  assert.match(git.textContent, /~\/repo/);
  // The seal stands only where the claim is checked here: Google's own API.
  assert.equal(byClass(page.item("google:gmail"), "plugin-verified").length, 1);
  assert.equal(byClass(git, "plugin-verified").length, 0);
  assert.deepEqual(page.keys("skills"), ["skill:user:viet-email"]);
});

test("a description promises sending only while the host offers that tool", () => {
  const text = (destructive) => googleEntries({ status: { ...CONNECTED, tools: { ...TOOLS, destructive } }, failure: null }).find((entry) => entry.service.id === "gmail").text;
  assert.doesNotMatch(text([]), /gửi/);
  assert.match(text(["google.gmail.send"]), /gửi thư/);
});

test("Kết nối on any service explains the shared login, then starts the one Google flow", async () => {
  const page = await open({ "GET /connectors/google/status": DISCONNECTED, "POST /connectors/google/start": { authorization_url: CONSENT } });
  assert.deepEqual(page.keys("mine"), []);
  assert.match(page.section("mine").textContent, /Chưa có kết nối nào/);
  assert.deepEqual(page.keys("available"), [...GOOGLE_SERVICES.map((item) => `google:${item.id}`), "mcp:add"]);
  assert.match(page.section("available").textContent, /dùng chung một lần đăng nhập/);
  await page.press("google:drive:connect");
  assert.match(page.asked[0].message, /xin quyền cho cả sáu dịch vụ/);
  assert.deepEqual(page.visited, [CONSENT]);
  assert.equal(page.calls.filter((call) => call === "POST /connectors/google/start").length, 1);
});

test("a declined login starts nothing; a refused one or a foreign address says so and can be tried again", async () => {
  const declined = await open({ "GET /connectors/google/status": DISCONNECTED }, { answer: false });
  await declined.press("google:gmail:connect");
  assert.equal(declined.calls.some((call) => call.startsWith("POST")), false);
  const refused = await open({ "GET /connectors/google/status": DISCONNECTED, "POST /connectors/google/start": () => json({ detail: { code: "google_redirect_not_registered" } }, 409) });
  await refused.press("google:gmail:connect");
  assert.match(refused.root.textContent, /google_redirect_not_registered/);
  assert.equal(find(refused.root, (node) => node.dataset.focus === "google:gmail:connect")[0].disabled, false);
  const foreign = await open({ "GET /connectors/google/status": DISCONNECTED, "POST /connectors/google/start": { authorization_url: "https://evil.example/o/oauth2/auth" } });
  await foreign.press("google:gmail:connect");
  assert.deepEqual(foreign.visited, []);
  assert.match(foreign.root.textContent, /không phải của Google/);
});

test("a scope Google did not grant waits as Chưa cấp quyền with Kết nối lại", async () => {
  const page = await open({ "GET /connectors/google/status": { ...CONNECTED, scopes: SCOPES.slice(0, 4) } });
  assert.deepEqual(page.keys("mine"), ["google:drive", "google:docs", "google:sheets", "google:slides"]);
  assert.deepEqual(page.keys("available").slice(0, 2), ["google:gmail", "google:calendar"]);
  assert.match(page.item("google:gmail").textContent, /Chưa cấp quyền.*Kết nối lại/);
  assert.equal(page.has("google:drive:connect"), false);
});

test("a lost grant keeps every service listed under one Kết nối lại, also when the record is unreadable", async () => {
  for (const scopes of [SCOPES, []]) {
    const page = await open({ "GET /connectors/google/status": { ...CONNECTED, scopes, reason: "reauth_required" }, "POST /connectors/google/start": { authorization_url: CONSENT } });
    assert.equal(page.keys("mine").length, 6);
    assert.match(page.item("google:gmail").textContent, /Cần đăng nhập lại/);
    assert.match(page.section("mine").textContent, /không còn chấp nhận quyền đã lưu/);
    await page.press("google:connect");
    assert.deepEqual(page.visited, [CONSENT]);
  }
});

test("Ngắt kết nối in a row's menu asks first, then reads the state again", async () => {
  let connected = true;
  const routes = { "GET /connectors/google/status": () => (connected ? CONNECTED : DISCONNECTED), "POST /connectors/google/disconnect": () => { connected = false; return { connected: false, removed: true }; } };
  const kept = await open(routes, { answer: false });
  await kept.press("google:sheets:more");
  const item = (page) => page.menus[0].find((entry) => entry.label === "Ngắt kết nối");
  assert.match(item(kept).description, /cả sáu dịch vụ/);
  item(kept).onSelect();
  await settle();
  assert.equal(kept.asked[0].danger, true);
  assert.equal(kept.calls.some((call) => call.startsWith("POST")), false);
  const page = await open(routes);
  await page.press("google:sheets:more");
  item(page).onSelect();
  await settle();
  assert.deepEqual(page.keys("mine"), []);
  assert.match(page.root.textContent, /Đã ngắt kết nối Google/);
  // A failed revoke keeps the rows and says so.
  connected = true;
  const failed = await open({ ...routes, "POST /connectors/google/disconnect": () => json({ detail: { code: "google_revoke_failed" } }, 502) });
  await failed.press("google:gmail:more");
  item(failed).onSelect();
  await settle();
  assert.equal(failed.keys("mine").length, 6);
  assert.match(failed.root.textContent, /google_revoke_failed/);
});

test("a host without the connector, a refused setup and an unread state offer no login", async () => {
  const off = await open({});
  assert.match(off.section("available").textContent, /ASSISTANT_CONNECTOR_GOOGLE_ENABLED=1/);
  assert.match(off.item("google:gmail").textContent, /Chưa bật/);
  const disabled = await open({ "GET /connectors/google/status": () => json({ detail: { code: "connector_disabled" } }, 503) });
  assert.match(disabled.item("google:gmail").textContent, /Chưa sẵn sàng/);
  let healthy = false;
  const error = await open({ "GET /connectors/google/status": () => (healthy ? CONNECTED : { enabled: true, connected: false, scopes: [], reason: "vault_unavailable" }) });
  assert.match(error.section("available").textContent, /vault_unavailable/);
  for (const page of [off, disabled, error]) {
    assert.equal(page.has("google:gmail:connect"), false);
    byClass(page.root, "plugin-add")[0].click();
    assert.deepEqual(page.menus[0].map((entry) => entry.label), ["Tạo skill", "Thêm MCP server"]);
  }
  healthy = true;
  await error.press("google:retry");
  assert.equal(error.keys("mine").length, 6);
});

test("inside the desktop shell no login starts: the button opens the explanation", async () => {
  const page = await open({ "GET /connectors/google/status": DISCONNECTED }, { desktop: true });
  assert.ok(page.section("available").textContent.includes(DESKTOP_CONNECT_TEXT));
  assert.match(page.item("google:gmail").textContent, /Cách kết nối/);
  await page.press("google:gmail:connect");
  assert.ok(page.dialogs[0].body.textContent.includes(DESKTOP_CONNECT_TEXT));
  assert.equal(page.asked.length, 0);
  assert.equal(page.calls.some((call) => call.startsWith("POST")), false);
  // A lost grant inside the shell gets the same explanation instead of a reconnect button.
  const lost = await open({ "GET /connectors/google/status": { ...CONNECTED, reason: "reauth_required" } }, { desktop: true });
  assert.ok(lost.section("mine").textContent.includes(DESKTOP_CONNECT_TEXT));
  assert.equal(lost.has("google:connect"), false);
});

test("the detail of a row holds the permissions, tools, scope and trigger words of the old page", async () => {
  const page = await open({ "GET /connectors/google/status": CONNECTED, "GET /mcp/servers": MCP });
  await page.press("google:gmail");
  assert.equal(page.dialogs[0].title, "Gmail");
  const gmail = page.dialogs[0].body.textContent;
  for (const piece of ["Đọc (2)", "Tìm thư Gmail", "Gmail: đọc, soạn, gửi và xóa thư", "chỉ là giới hạn ngoài", "Công cụ của các dịch vụ Google khác (3)", "Mỗi lần tạo đều cần bạn bấm Duyệt", "Ngắt kết nối"]) assert.ok(gmail.includes(piece), piece);
  await page.press("mcp:git");
  const git = page.dialogs[1].body.textContent;
  for (const piece of ["Phạm vi: ~/repo", "nhắc tới: commit", "Xem lịch sử commit"]) assert.ok(git.includes(piece), piece);
});

test("built-in abilities show the state /status reports, and why one is off", () => {
  const entries = Object.fromEntries(builtinEntries(STATUS).map((entry) => [entry.icon, entry]));
  for (const id of ["word", "excel", "pdf", "web", "memory", "code", "read", "convert"]) assert.equal(entries[id].state.label, "Đang bật", id);
  for (const id of ["powerpoint", "picture", "knowledge", "music", "video", "voice"]) {
    assert.equal(entries[id].state.label, "Đang tắt", id);
    assert.ok(entries[id].why, id);
  }
  assert.match(entries.picture.why, /thiếu tệp mô hình ảnh/);
  assert.match(entries.voice.why, /không còn đủ VRAM/);
  assert.match(entries.memory.note, /3 ghi nhớ/);
  assert.deepEqual(entries.word.usage.map(([command]) => command.split(" ")[0]), ["/docx", "/edit-docx"]);
  // Internet access turned off by the owner is not reported as on.
  const offline = builtinEntries({ ...STATUS, web_search: { enabled: true, chat: false, reason: "internet_off" } }).find((entry) => entry.icon === "web");
  assert.notEqual(offline.state.tone, "on");
  assert.match(offline.why, /Cho Aevra ra mạng/);
  // A model without tool rights, and a server that says nothing, switch nothing on.
  const bare = builtinEntries({ ...STATUS, tools_authorized: false, chat_tools: { enabled: false, tools: {} } });
  assert.match(bare[0].why, /không có quyền dùng công cụ/);
  assert.deepEqual(builtinEntries({}).filter((entry) => entry.state.tone === "on"), []);
});

test("the filters, Xem tất cả and the search narrow the page", async () => {
  const page = await open({ "GET /connectors/google/status": CONNECTED, "GET /mcp/servers": MCP, "GET /skills": [SKILL] });
  assert.equal(page.keys("builtin").length, PREVIEW_ROWS);
  await page.press("all:builtin");
  assert.equal(page.section("mine"), undefined);
  assert.equal(page.keys("builtin").length, builtinEntries(STATUS).length);
  assert.equal(find(page.root, (node) => node.dataset.filter === "builtin")[0].getAttribute("aria-pressed"), "true");
  page.show("connections");
  assert.ok(page.section("mine"));
  assert.equal(page.section("builtin"), undefined);
  page.show("skills");
  assert.deepEqual(page.keys("skills"), ["skill:user:viet-email"]);
  page.show("all");
  // Accents and case do not matter, and a folded row is found too.
  page.search("giong NOI");
  assert.deepEqual(page.keys("builtin"), ["builtin:voice"]);
  assert.equal(page.section("mine"), undefined);
  page.search("commit");
  assert.deepEqual(page.keys("mine"), ["mcp:git"]);
  page.search("slack <b>");
  assert.match(page.root.textContent, /Không có plugin nào khớp “slack <b>”/);
  byTag(byClass(page.root, "plugin-none")[0], "button")[0].click();
  assert.equal(page.keys("mine").length, 7);
  assert.deepEqual(FILTERS.map(([, label]) => label), ["Tất cả", "Kết nối", "Skills", "Có sẵn"]);
  assert.equal(matchesQuery(skillEntries([SKILL])[0], "email viet"), true);
});

test("skills: an honest empty state, a failure with a retry, and a row that opens its own skill", async () => {
  const empty = await open({});
  assert.match(empty.section("skills").textContent, /Bạn chưa có skill nào/);
  await empty.press("skills:new");
  assert.deepEqual(empty.hashes, ["#/panel/skills"]);
  let broken = true;
  const failed = await open({ "GET /skills": () => (broken ? json({ detail: { code: "harness_unavailable" } }, 503) : [SKILL]) });
  assert.match(failed.section("skills").textContent, /harness_unavailable/);
  broken = false;
  await failed.press("skills:retry");
  assert.deepEqual(failed.keys("skills"), ["skill:user:viet-email"]);
  await failed.press("skill:user:viet-email");
  assert.deepEqual(failed.hashes, ["#/panel/skills"]);
  const calls = serve({ "GET /skills": [SKILL], "GET /skills/workspaces": [], "GET /skills/user/viet-email": { ...SKILL, text: "# Cách viết", sha256: "a".repeat(64) } });
  const root = document.createElement("div");
  const FakeEl = Object.getPrototypeOf(root);
  const rect = FakeEl.getBoundingClientRect;
  FakeEl.getBoundingClientRect = function place() { return { top: this.classes().includes("skill-detail") ? 1603 : 64 }; };
  await renderSkillsPanel(root, () => true);
  FakeEl.getBoundingClientRect = rect;
  assert.match(byClass(root, "skill-detail")[0].textContent, /Cách viết/);
  // The detail stands below the whole list, so it is scrolled to and its title takes the focus.
  assert.equal(root.scrollTop, 1603 - 64 - 12);
  assert.equal(document.activeElement, byClass(root, "skill-title")[0]);
  // Only once: the next visit of the panel opens nothing by itself.
  closeSkillsPanel();
  await renderSkillsPanel(document.createElement("div"), () => true);
  assert.equal(calls.filter((call) => call === "GET /skills/user/viet-email").length, 1);
  closeSkillsPanel();
});

test("Thêm explains how an MCP server is added today, with the real script and setting", async () => {
  const page = await open({ "GET /connectors/google/status": DISCONNECTED });
  byClass(page.root, "plugin-add")[0].click();
  assert.deepEqual(page.menus[0].map((entry) => entry.label), ["Kết nối Google", "Tạo skill", "Thêm MCP server"]);
  page.menus[0][1].onSelect();
  assert.equal(page.hashes.at(-1), "#/panel/skills");
  page.menus[0][2].onSelect();
  await settle();
  const text = page.dialogs[0].body.textContent;
  for (const piece of ["Trang này chưa thêm MCP server được", "scripts/mcp_config.py", "ASSISTANT_MCP_CONFIG_FILE", "aevra-stack down core"]) assert.ok(text.includes(piece), piece);
  const script = fs.readFileSync(new URL("../scripts/mcp_config.py", import.meta.url), "utf8");
  for (const option of ["--git-repo", "--fs-root", "--out", "--check"]) assert.ok(text.includes(option) && script.includes(`"${option}"`), option);
});

test("the MCP steps restart the main model that runs, not always core", async () => {
  const page = await open({ "GET /status": { ...STATUS, profile: "unrestricted" }, "GET /connectors/google/status": DISCONNECTED });
  byClass(page.root, "plugin-add")[0].click();
  page.menus[0][2].onSelect();
  await settle();
  const text = page.dialogs[0].body.textContent;
  for (const step of ["preflight", "down", "up"]) assert.ok(text.includes(`aevra-stack ${step} unrestricted`), step);
  assert.ok(!text.includes("aevra-stack up core"));
});

test("MCP servers that cannot be shown are a row of the owner's plugins that says why", () => {
  const [hidden] = mcpEntries({ state: { tone: "off", text: "x" }, views: [], note: { kind: "hidden", label: "Không xem được", text: "thuộc về tài khoản owner khác" } });
  assert.deepEqual([hidden.mine, hidden.retry, hidden.text], [true, false, "thuộc về tài khoản owner khác"]);
  const [failed] = mcpEntries({ state: { tone: "off", text: "x" }, views: [], note: { kind: "failed", label: "Không đọc được", text: "y" } });
  assert.equal(failed.retry, true);
});

test("a page that was left is not drawn into, and a lost session stops quietly", async () => {
  let here = true;
  const root = document.createElement("section");
  serve({ "GET /connectors/google/status": CONNECTED });
  await renderPluginsPanel(root, () => false);
  assert.equal(root.children.length, 0);
  const calls = serve({ "GET /connectors/google/status": () => { here = false; return CONNECTED; } });
  await renderPluginsPanel(root, () => here);
  assert.ok(calls.includes("GET /connectors/google/status"));
  assert.equal(find(root, (node) => node.dataset.key === "google:gmail").length, 0);
  // /status itself failing goes to the panel's own error card.
  serve({ "GET /status": () => json({ detail: { code: "harness_unavailable" } }, 503) });
  await assert.rejects(renderPluginsPanel(root, () => true), ApiError);
});

test("every plugin has its own drawing, and nothing on the page is built from HTML text", () => {
  const used = [...GOOGLE_SERVICES.map((item) => item.id), ...builtinEntries(STATUS).map((entry) => entry.icon), "git", "folder", "mcp", "skill"];
  assert.deepEqual([...new Set(used)].sort(), [...PLUGIN_ICON_NAMES].sort());
  assert.equal(pluginIcon("gmail").getAttribute("aria-hidden"), "true");
  assert.equal(pluginIcon("constructor").children.length, pluginIcon("mcp").children.length);
  assert.equal(verifiedMark("Đã xác minh").getAttribute("aria-label"), "Đã xác minh");
  for (const file of ["plugins_panel.js", "plugin_icons.js"]) {
    const source = fs.readFileSync(new URL(`${AEVRA}/ui/${file}`, import.meta.url), "utf8");
    assert.doesNotMatch(source, /innerHTML|insertAdjacentHTML|html:|style[=:]|onclick|eval\(|new Function|https?:\/\/(?!www\.w3\.org\/2000\/svg)/, file);
  }
});

// --- regressions of the review of 2027-01-01 ---

const button = (root, kind) => find(root, (node) => node.tagName === "BUTTON" && node.dataset.google === kind)[0];
const live = (page, role) => find(page.root, (node) => node.attrs.role === role && node.classes().includes("visually-hidden"))[0].textContent;
const focused = () => document.activeElement?.dataset?.focus ?? null;

/** Open the detail of Gmail, press its disconnect, and close the dialog before the host answers. */
async function closeWhileDisconnecting(reply, { leave = false } = {}) {
  let connected = true;
  let here = true;
  let answer;
  const gate = new Promise((resolve) => { answer = resolve; });
  const page = await open({ "GET /connectors/google/status": () => (connected ? CONNECTED : DISCONNECTED) }, { current: () => here, choose: (config) => { button(config.body, "disconnect").click(); return settle().then(() => null); } });
  const inner = globalThis.fetch;
  globalThis.fetch = async (url, options = {}) => {
    if (!String(url).endsWith("/disconnect")) return inner(url, options);
    await gate;
    if (reply.status === 200) connected = false;
    return json(reply.body, reply.status);
  };
  await page.press("google:gmail");
  await settle();
  page.during = page.root.textContent;
  if (leave) here = false;
  answer();
  await settle();
  return page;
}

test("a disconnect that ends after its dialog was closed still reaches the page", async () => {
  const done = await closeWhileDisconnecting({ status: 200, body: { connected: false, removed: true } });
  assert.match(done.during, /Đang ngắt kết nối…/);
  assert.deepEqual(done.keys("mine"), []);
  assert.match(done.item("google:gmail").textContent, /Chưa kết nối/);
  assert.match(done.root.textContent, /Đã ngắt kết nối Google/);
  const failed = await closeWhileDisconnecting({ status: 502, body: { detail: { code: "google_revoke_failed" } } });
  assert.equal(failed.keys("mine").length, 6);
  assert.match(failed.root.textContent, /google_revoke_failed/);
  // Once the page itself is gone a toast tells it.
  const left = await closeWhileDisconnecting({ status: 502, body: { detail: { code: "google_revoke_failed" } } }, { leave: true });
  assert.match(left.notes.join(" "), /google_revoke_failed/);
});

test("/status is read again once Settings closes, and not for a dialog of this page", async () => {
  let online = true;
  const app = document.createElement("div");
  const byId = document.getElementById;
  document.getElementById = (id) => (id === "app" ? app : byId(id));
  let here = true;
  observers.length = 0;
  const page = await open({ "GET /status": () => (online ? STATUS : { ...STATUS, web_search: { enabled: true, chat: false, reason: "internet_off" } }) }, { current: () => here });
  document.getElementById = byId;
  const change = async (inert) => { app.inert = inert; observers.forEach((item) => item.callback()); await settle(); };
  const reads = () => page.calls.filter((call) => call === "GET /status").length;
  assert.match(page.item("builtin:web").textContent, /Đang bật/);
  online = false;
  await change(true);
  assert.equal(reads(), 1);
  await change(false);
  assert.equal(reads(), 2);
  assert.match(page.item("builtin:web").textContent, /Chưa dùng được/);
  const opened = page.press("builtin:word");
  await change(false);
  await opened;
  assert.equal(reads(), 2);
  here = false;
  await change(false);
  assert.equal(observers.length, 0);
  assert.equal(reads(), 2);
});

test("without a connection the page says only what it knows and what can be done", async () => {
  const words = async (routes, options) => (await open(routes, options)).section("mine").textContent;
  const unknown = await words({ "GET /connectors/google/status": { enabled: true, connected: false, scopes: [], reason: "vault_unavailable" } });
  assert.match(unknown, /Chưa biết tài khoản Google đã kết nối hay chưa/);
  const off = await words({});
  assert.match(off, /Chưa có kết nối nào/);
  for (const text of [unknown, off]) assert.doesNotMatch(text, /Hãy kết nối một dịch vụ/);
  assert.match(await words({ "GET /connectors/google/status": DISCONNECTED }), /Hãy kết nối một dịch vụ bên dưới/);
  // The desktop shell has no "Kết nối" button, so nothing there speaks of pressing one.
  const shell = await open({ "GET /connectors/google/status": DISCONNECTED }, { desktop: true });
  assert.doesNotMatch(shell.section("mine").textContent, /Hãy kết nối/);
  assert.match(shell.section("available").textContent, /dùng chung một lần đăng nhập/);
  assert.doesNotMatch(shell.section("available").textContent, /bấm Kết nối ở dịch vụ nào/);
});

test("abilities promise nothing the host refuses: converting by plain words, voice on another address", () => {
  const entry = (id, status = STATUS, options = {}) => builtinEntries(status, options).find((item) => item.icon === id);
  assert.equal(entry("word").plain, true);
  assert.equal(entry("convert").plain, false);
  const speaking = { ...STATUS, voice: { enabled: true, dictation: true, read_aloud: true } };
  assert.equal(entry("voice", speaking).state.tone, "on");
  assert.equal(entry("voice", speaking, { local: false }).state.tone, "off");
  assert.match(entry("voice", speaking, { local: false }).why, /trên chính máy chủ/);
  assert.match(entry("video", STATUS, { local: false }).more.join(" "), /Thẻ duyệt chỉ mở được trên chính máy/);
  assert.doesNotMatch(entry("video").more.join(" "), /Thẻ duyệt/);
});

test("recordings are named, and found, only while the host takes them", () => {
  const read = (attachments) => builtinEntries({ ...STATUS, attachments }).find((item) => item.icon === "read");
  assert.doesNotMatch(read(STATUS.attachments).more[0], /ghi âm/);
  const media = read({ ...STATUS.attachments, media: { extensions: ["mp3", "mp4"] } });
  assert.match(media.more[0], /bản ghi âm và video/);
  assert.equal(matchesQuery(media, "ghi am"), true);
});

test("the focus stays on the entry after a disconnect and after Thử lại", async () => {
  let connected = true;
  const page = await open({ "GET /connectors/google/status": () => (connected ? CONNECTED : DISCONNECTED), "POST /connectors/google/disconnect": () => { connected = false; return { connected: false, removed: true }; } });
  find(page.root, (node) => node.dataset.focus === "google:sheets:more")[0].focus();
  await page.press("google:sheets:more");
  page.menus[0].find((entry) => entry.label === "Ngắt kết nối").onSelect();
  await settle();
  assert.deepEqual(page.keys("mine"), []);
  assert.equal(focused(), "google:sheets");
  let healthy = false;
  const error = await open({ "GET /connectors/google/status": () => (healthy ? CONNECTED : { enabled: true, connected: false, scopes: [], reason: "vault_unavailable" }) });
  const retry = () => find(error.root, (node) => node.dataset.focus === "google:retry")[0];
  retry().focus();
  await error.press("google:retry");
  assert.equal(focused(), "google:retry");
  healthy = true;
  await error.press("google:retry");
  assert.equal(focused(), "google:gmail");
  assert.doesNotMatch(error.root.textContent, /Đang đọc lại/);
  document.activeElement = document.body;
});

test("typing in the search draws no live region again; the error is told once", async () => {
  const page = await open({ "GET /connectors/google/status": { enabled: true, connected: false, scopes: [], reason: "vault_unavailable" } });
  const list = byClass(page.root, "plugin-sections")[0];
  const alarm = find(page.root, (node) => node.attrs.role === "alert");
  assert.equal(alarm.length, 1);
  assert.match(live(page, "alert"), /vault_unavailable/);
  let told = 0;
  Object.defineProperty(alarm[0], "textContent", { get: () => alarm[0].ownText, set: (value) => { told += 1; alarm[0].ownText = value; }, configurable: true });
  for (const text of ["g", "gm", "gma", "gmai", "gmail"]) {
    page.search(text);
    assert.equal(find(list, (node) => ["alert", "status"].includes(node.attrs.role)).length, 0);
  }
  assert.equal(told, 0);
  assert.match(live(page, "status"), /Tìm thấy 1 plugin/);
  // A search that leaves no Google card leaves no Google notice either.
  page.search("mcp");
  assert.deepEqual(page.keys("available"), ["mcp:add"]);
  assert.doesNotMatch(page.section("available").textContent, /vault_unavailable/);
  // The same failure after Thử lại is told again.
  page.search("");
  await page.press("google:retry");
  assert.ok(told >= 2);
  assert.match(live(page, "alert"), /vault_unavailable/);
});

test("a search inside one tab says so and offers the whole page", async () => {
  const page = await open({ "GET /connectors/google/status": CONNECTED, "GET /skills": [SKILL] });
  page.search("gmail");
  page.show("skills");
  assert.match(page.root.textContent, /Không có plugin nào khớp “gmail” trong mục Skills/);
  assert.match(live(page, "status"), /trong mục Skills/);
  const press = (kind) => find(page.root, (node) => node.dataset.search === kind)[0].click();
  press("everywhere");
  assert.deepEqual(page.keys("mine"), ["google:gmail"]);
  page.show("skills");
  press("clear");
  // Clearing keeps the chosen tab.
  assert.deepEqual(page.keys("skills"), ["skill:user:viet-email"]);
  assert.equal(page.section("mine"), undefined);
});

test("Back closes every dialog of the page, the top one first, and listens only while one is open", async () => {
  const page = await open({ "GET /connectors/google/status": CONNECTED }, { choose: async () => {
    assert.equal(hashListeners.size, 1);
    const closed = [];
    document.querySelectorAll = () => ["detail", "confirm"].map((name) => ({ click: () => closed.push(name) }));
    hashListeners.forEach((listener) => listener());
    delete document.querySelectorAll;
    assert.deepEqual(closed, ["confirm", "detail"]);
    return null;
  } });
  assert.equal(hashListeners.size, 0);
  await page.press("google:gmail");
  await settle();
  assert.equal(hashListeners.size, 0);
});

test("an MCP server without tools says 0, the same as its detail", async () => {
  const page = await open({ "GET /mcp/servers": { enabled: true, servers: [{ id: "git", scope: [], keywords: [], tools: [] }] } });
  assert.match(page.item("mcp:git").textContent, /0 công cụ/);
  await page.press("mcp:git");
  assert.match(page.dialogs[0].body.textContent, /0 công cụ/);
});

test("the page is laid out by its own width, so an open sidebar cannot push its buttons out", () => {
  const css = fs.readFileSync(new URL(`${AEVRA}/app.css`, import.meta.url), "utf8");
  assert.match(css, /\.plugins \{[^}]*grid-template-columns: minmax\(0, 1fr\)[^}]*container: plugins \/ inline-size/);
  assert.match(css, /@container plugins \(max-width: 660px\) \{\s*\.plugin-toolbar \{ flex-wrap: wrap; \}/);
  for (const name of ["plugin-detail", "plugin-steps"]) assert.match(css, new RegExp(`\\.${name} \\{[^}]*minmax\\(0, 1fr\\)`), name);
});
