import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

import { byClass, byTag, find } from "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const panel = await import(`${AEVRA}/ui/connectors_panel.js`);
const { DESKTOP_CONNECT_TEXT, GOOGLE_ORIGIN, GOOGLE_SERVICES, SCOPE_LABELS, STATE_LABELS, googleView, renderGoogleConnector, safeAuthorizationUrl, scopeLines } = panel;
const { PANELS } = await import(`${AEVRA}/ui/panels.js`);
const { ERRORS, ApiError } = await import(`${AEVRA}/api.js`);
const { CONNECTOR_ERRORS } = await import(`${AEVRA}/codes.js`);

const SCOPES = Object.keys(SCOPE_LABELS);
const CONSENT = `${GOOGLE_ORIGIN}/o/oauth2/auth?client_id=x&state=y`;

function json(body, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

function serve(routes) {
  const calls = [];
  globalThis.fetch = async (url, options = {}) => {
    const path = String(url).replace("/api/v1/harness", "");
    const method = options.method || "GET";
    calls.push({ path, method, headers: options.headers || {} });
    const reply = routes[`${method} ${path}`];
    if (!reply) return json({ detail: "Not Found" }, 404);
    const value = typeof reply === "function" ? reply() : reply;
    return value instanceof Response ? value : json(value);
  };
  return calls;
}

const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
const settle = async () => { for (let index = 0; index < 6; index += 1) await tick(); };
const buttons = (host) => byTag(host, "button");
const button = (host, kind) => find(host, (node) => node.tagName === "BUTTON" && node.dataset.google === kind)[0];
const text = (host) => host.textContent;

test("the panel is named Plugins and every connector code has Vietnamese text in ERRORS", () => {
  assert.equal(PANELS.connectors[0], "Plugins");
  for (const code of ["connector_disabled", "google_state_invalid", "google_consent_denied", "google_redirect_not_registered", "google_revoke_failed", "google_authorization_url_invalid", "vault_unavailable", "vault_cas_conflict"]) {
    assert.ok(CONNECTOR_ERRORS[code], code);
    assert.equal(ERRORS[code], CONNECTOR_ERRORS[code], code);
  }
});

test("only Google's own https consent page is accepted as the authorization URL", () => {
  assert.equal(safeAuthorizationUrl(CONSENT), CONSENT);
  for (const bad of [
    "http://accounts.google.com/o/oauth2/auth",
    "https://accounts.google.com.evil.example/o/oauth2/auth",
    "https://accounts.google.com@evil.example/",
    "https://user:pass@accounts.google.com/o/oauth2/auth",
    "https://evil.example/?https://accounts.google.com/",
    "javascript:alert(1)",
    "https://accounts.google.com",
    "",
    null,
    42,
  ]) assert.equal(safeAuthorizationUrl(bad), null, String(bad));
});

test("scopes show as fixed Vietnamese labels; unknown scopes never reach the view", () => {
  const lines = scopeLines([...SCOPES.slice(0, 2), "https://evil.example/<img>"]);
  assert.deepEqual(lines.granted, [SCOPE_LABELS[SCOPES[0]], SCOPE_LABELS[SCOPES[1]]]);
  assert.equal(lines.missing.length, SCOPES.length - 2);
  assert.ok(lines.missing.includes("Gmail"));
  assert.deepEqual(scopeLines("x"), { granted: [], missing: SCOPES.map((scope) => SCOPE_LABELS[scope].split(":")[0]) });
});

test("the view maps each status to its state, label and buttons", () => {
  assert.equal(googleView(null, new ApiError("Not Found", 404)).state, "off");
  const disabled = googleView(null, new ApiError("connector_disabled", 503));
  assert.equal(disabled.state, "disabled");
  assert.equal(disabled.canConnect, false);
  const vault = googleView({ enabled: true, connected: false, scopes: [], reason: "vault_unavailable" });
  assert.equal(vault.state, "error");
  assert.ok(vault.retry);
  // The status is read, so the text does not speak of saving.
  assert.match(vault.text, /vault_unavailable/);
  assert.doesNotMatch(vault.text, /lưu/);
  const none = googleView({ enabled: true, connected: false, scopes: [], reason: null });
  assert.deepEqual([none.state, none.label, none.canConnect, none.canDisconnect], ["disconnected", "Chưa kết nối", true, false]);
  const on = googleView({ enabled: true, connected: true, scopes: SCOPES, reason: null });
  assert.deepEqual([on.state, on.label, on.canConnect, on.canDisconnect], ["connected", "Đã kết nối", false, true]);
  assert.equal(on.granted.length, SCOPES.length);
  // A scope Google did not grant can be asked for again by the same login.
  const partly = googleView({ enabled: true, connected: true, scopes: SCOPES.slice(0, 4), reason: null });
  assert.deepEqual([partly.state, partly.canConnect, partly.canDisconnect, partly.missing], ["connected", true, true, ["Google Calendar", "Gmail"]]);
  const reauth = googleView({ enabled: true, connected: true, scopes: SCOPES, reason: "reauth_required" });
  assert.deepEqual([reauth.state, reauth.label, reauth.canConnect, reauth.canDisconnect], ["reauth", "Cần đăng nhập lại", true, true]);
  assert.equal(STATE_LABELS.reauth, "Cần đăng nhập lại");
});

test("Kết nối Google posts start, then navigates to the returned Google URL only", async () => {
  const calls = serve({
    "GET /connectors/google/status": { enabled: true, connected: false, scopes: [], reason: null },
    "POST /connectors/google/start": { authorization_url: CONSENT },
  });
  const host = document.createElement("div");
  const visited = [];
  await renderGoogleConnector(host, () => true, { navigate: (url) => visited.push(url) });
  assert.match(text(host), /Chưa kết nối/);
  assert.equal(button(host, "disconnect"), undefined);
  button(host, "connect").click();
  await settle();
  assert.deepEqual(visited, [CONSENT]);
  const start = calls.find((call) => call.path === "/connectors/google/start");
  assert.equal(start.method, "POST");
  // The CSRF marker the browser boundary requires on every mutation.
  assert.equal(start.headers["X-Harness-UI"], "1");
});

test("inside the Electron shell the card explains how to connect instead of starting a login", async () => {
  const calls = serve({ "GET /connectors/google/status": { enabled: true, connected: false, scopes: [], reason: null } });
  const host = document.createElement("div");
  await renderGoogleConnector(host, () => true, { navigate: () => assert.fail("must not navigate"), desktop: () => true });
  assert.equal(button(host, "connect"), undefined);
  assert.ok(button(host, "retry"));
  assert.match(text(host), /Chưa kết nối/);
  assert.ok(text(host).includes(DESKTOP_CONNECT_TEXT));
  // Thử lại reads the status again; no login is ever started, so no pending slot is used.
  button(host, "retry").click();
  await settle();
  assert.equal(calls.filter((call) => call.path === "/connectors/google/status").length, 2);
  assert.equal(calls.filter((call) => call.path === "/connectors/google/start").length, 0);
  assert.ok(text(host).includes(DESKTOP_CONNECT_TEXT));
  // Reauth inside the shell keeps Ngắt kết nối and explains the reconnect the same way.
  serve({ "GET /connectors/google/status": { enabled: true, connected: true, scopes: SCOPES, reason: "reauth_required" } });
  await renderGoogleConnector(host, () => true, { desktop: () => true });
  assert.equal(button(host, "connect"), undefined);
  assert.ok(button(host, "disconnect"));
  assert.ok(text(host).includes(DESKTOP_CONNECT_TEXT));
  // A connected card in the shell needs no connect hint.
  serve({ "GET /connectors/google/status": { enabled: true, connected: true, scopes: SCOPES, reason: null } });
  await renderGoogleConnector(host, () => true, { desktop: () => true });
  assert.equal(text(host).includes(DESKTOP_CONNECT_TEXT), false);
});

test("the shell is detected from its preload bridge and its navigation guard is what the card works around", async () => {
  const host = document.createElement("div");
  serve({ "GET /connectors/google/status": { enabled: true, connected: false, scopes: [], reason: null } });
  globalThis.aevraDesktop = { product: "Aevra", openArtifact: async () => ({ ok: true }) };
  try {
    await renderGoogleConnector(host, () => true, { navigate: () => assert.fail("must not navigate") });
    assert.equal(button(host, "connect"), undefined);
    assert.ok(text(host).includes(DESKTOP_CONNECT_TEXT));
  } finally {
    delete globalThis.aevraDesktop;
  }
  await renderGoogleConnector(host, () => true, { navigate: () => {} });
  assert.ok(button(host, "connect"));
  const main = fs.readFileSync(new URL("../desktop/electron/main.cjs", import.meta.url), "utf8");
  assert.match(main, /if \(new URL\(url\)\.origin !== origin\) event\.preventDefault\(\)/);
  const preload = fs.readFileSync(new URL("../desktop/electron/preload.cjs", import.meta.url), "utf8");
  assert.match(preload, /exposeInMainWorld\("aevraDesktop"/);
});

test("a start reply that is not Google's consent page is refused and nothing is opened", async () => {
  serve({
    "GET /connectors/google/status": { enabled: true, connected: false, scopes: [], reason: null },
    "POST /connectors/google/start": { authorization_url: "https://evil.example/o/oauth2/auth" },
  });
  const host = document.createElement("div");
  const visited = [];
  await renderGoogleConnector(host, () => true, { navigate: (url) => visited.push(url) });
  button(host, "connect").click();
  await settle();
  assert.deepEqual(visited, []);
  assert.match(text(host), /không phải của Google/);
  assert.equal(button(host, "connect").disabled, false);
});

test("a refused start shows the code's Vietnamese text", async () => {
  serve({
    "GET /connectors/google/status": { enabled: true, connected: false, scopes: [], reason: null },
    "POST /connectors/google/start": () => json({ detail: { code: "google_redirect_not_registered" } }, 409),
  });
  const host = document.createElement("div");
  await renderGoogleConnector(host, () => true, { navigate: () => assert.fail("must not navigate") });
  button(host, "connect").click();
  await settle();
  assert.match(text(host), /redirect URI/);
  assert.match(text(host), /google_redirect_not_registered/);
});

test("connected status lists granted scopes and disconnects only after the confirm", async () => {
  let connected = true;
  const calls = serve({
    "GET /connectors/google/status": () => ({ enabled: true, connected, scopes: connected ? SCOPES.slice(0, 5) : [], reason: null }),
    "POST /connectors/google/disconnect": () => { connected = false; return { connected: false, removed: true }; },
  });
  const host = document.createElement("div");
  const answers = [false, true];
  const asked = [];
  await renderGoogleConnector(host, () => true, { confirm: async (options) => { asked.push(options); return answers.shift(); } });
  assert.match(text(host), /Đã kết nối/);
  assert.equal(byClass(host, "facts")[0].children.length, 5);
  assert.match(text(host), /Google chưa cấp: Gmail/);
  assert.equal(button(host, "connect").textContent, "Kết nối lại Google");
  // Declined: nothing is sent.
  button(host, "disconnect").click();
  await settle();
  assert.equal(calls.filter((call) => call.path.endsWith("/disconnect")).length, 0);
  assert.equal(asked[0].danger, true);
  assert.equal(asked[0].confirmLabel, "Ngắt kết nối");
  // One login serves six services: the confirm says that all of them go.
  assert.match(asked[0].message, /Cả sáu dịch vụ .*Gmail.*ngắt cùng lúc/);
  assert.match(asked[0].message, /thu hồi quyền ở Google rồi xóa refresh token trong Vault/);
  // Confirmed: one POST, then the card re-renders from a new status.
  button(host, "disconnect").click();
  await settle();
  const posts = calls.filter((call) => call.path.endsWith("/disconnect"));
  assert.equal(posts.length, 1);
  assert.equal(posts[0].method, "POST");
  assert.equal(posts[0].headers["X-Harness-UI"], "1");
  assert.match(text(host), /Chưa kết nối/);
});

test("a failed revoke keeps the card connected and says so", async () => {
  serve({
    "GET /connectors/google/status": { enabled: true, connected: true, scopes: SCOPES, reason: null },
    "POST /connectors/google/disconnect": () => json({ detail: { code: "google_revoke_failed" } }, 502),
  });
  const host = document.createElement("div");
  await renderGoogleConnector(host, () => true, { confirm: async () => true });
  button(host, "disconnect").click();
  await settle();
  assert.match(text(host), /Đã kết nối/);
  assert.match(text(host), /chưa thu hồi được quyền/);
  assert.equal(button(host, "disconnect").disabled, false);
});

test("reauth, disabled and flag-off states render their texts and buttons", async () => {
  const host = document.createElement("div");
  serve({ "GET /connectors/google/status": { enabled: true, connected: true, scopes: SCOPES, reason: "reauth_required" } });
  await renderGoogleConnector(host);
  assert.match(text(host), /Cần đăng nhập lại/);
  assert.ok(button(host, "connect"));
  assert.ok(button(host, "disconnect"));
  serve({ "GET /connectors/google/status": () => json({ detail: { code: "connector_disabled" } }, 503) });
  await renderGoogleConnector(host);
  assert.match(text(host), /Chưa sẵn sàng/);
  assert.deepEqual(buttons(host), []);
  serve({});
  await renderGoogleConnector(host);
  assert.match(text(host), /Chưa bật/);
  assert.match(text(host), /ASSISTANT_CONNECTOR_GOOGLE_ENABLED=1/);
  assert.deepEqual(buttons(host), []);
});

test("a stale render does not touch the host", async () => {
  serve({ "GET /connectors/google/status": { enabled: true, connected: false, scopes: [], reason: null } });
  const host = document.createElement("div");
  await renderGoogleConnector(host, () => false);
  assert.equal(host.children.length, 0);
});

test("the detail of one service shows its own tools first, the rest folded, and reports newer answers", async () => {
  const tools = { read: ["google.gmail.search", "google.drive.search"], create: ["google.gmail.create_draft"], write: ["google.docs.append_text"], destructive: [] };
  serve({ "GET /connectors/google/status": { enabled: true, connected: true, scopes: SCOPES.slice(0, 5), reason: null, tools } });
  const host = document.createElement("div");
  const gmail = GOOGLE_SERVICES.find((item) => item.id === "gmail");
  const seen = [];
  await renderGoogleConnector(host, () => true, { service: gmail, desktop: () => false, onLoad: (answer) => seen.push(answer) });
  assert.equal(seen.length, 1);
  // Gmail is the scope Google did not grant: its own badge says so, whatever the account's state is.
  assert.equal(byClass(host, "connection-state")[0].textContent, "Chưa cấp quyền");
  assert.match(text(host), /2 công cụ/);
  const rest = byTag(host, "details")[0];
  assert.match(rest.textContent, /^Công cụ của các dịch vụ Google khác \(2\)/);
  assert.match(rest.textContent, /Tìm trên Google Drive/);
  assert.match(rest.textContent, /Thêm chữ vào cuối Google Docs/);
  assert.doesNotMatch(rest.textContent, /Gmail/);
  // An answer the page already has is shown without asking again.
  const calls = serve({});
  await renderGoogleConnector(host, () => true, { service: gmail, desktop: () => false, loaded: seen[0] });
  assert.deepEqual(calls, []);
  assert.match(text(host), /2 công cụ/);
});

test("the six services cover every requested scope and every labelled tool once", async () => {
  assert.deepEqual(GOOGLE_SERVICES.map((item) => item.scope).sort(), [...SCOPES].sort());
  const labels = await import(`${AEVRA}/connector_tools.js`);
  for (const name of [...Object.keys(labels.CONNECTOR_READ_LABELS), ...Object.keys(labels.CONNECTOR_APPROVAL_LABELS)]) {
    assert.equal(GOOGLE_SERVICES.filter((item) => name.startsWith(item.prefix)).length, 1, name);
  }
});

test("server text never becomes HTML: the card is built with h() and textContent only", () => {
  const source = fs.readFileSync(new URL(`${AEVRA}/ui/connectors_panel.js`, import.meta.url), "utf8");
  assert.doesNotMatch(source, /innerHTML|insertAdjacentHTML|html:|style=|onclick|eval\(|new Function/);
});
