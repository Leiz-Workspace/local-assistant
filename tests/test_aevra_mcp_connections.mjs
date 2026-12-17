import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

import { byClass, byTag, find } from "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const { OPERATION_LABELS, SERVER_LABELS, renderMcpConnections, serverView } = await import(`${AEVRA}/ui/mcp_connections.js`);
const { renderGoogleConnector } = await import(`${AEVRA}/ui/connectors_panel.js`);

function json(body, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

function serve(routes) {
  const calls = [];
  globalThis.fetch = async (url, options = {}) => {
    const path = String(url).replace("/api/v1/harness", "");
    calls.push(path);
    const reply = routes[`${options.method || "GET"} ${path}`];
    if (!reply) return json({ detail: "Not Found" }, 404);
    const value = typeof reply === "function" ? reply() : reply;
    return value instanceof Response ? value : json(value);
  };
  return calls;
}

const ON = { enabled: true, chat: true, reason: "explicit_tool", servers: 2, tools: 7 };
const LIVE = {
  enabled: true,
  servers: [
    {
      id: "git",
      scope: ["~/Workspace/Server/ai"],
      keywords: ["git", "commit"],
      tools: [
        { name: "mcp.git.status", operation: "git_status", effect: "R", description: "Show the branch." },
        { name: "mcp.git.log", operation: "git_log", effect: "R", description: "List commits." },
      ],
    },
    {
      id: "filesystem",
      scope: ["~/AevraWorkspace"],
      keywords: ["thư mục", "trên máy"],
      tools: [
        { name: "mcp.filesystem.list_dir", operation: "list_dir", effect: "R", description: "List." },
        { name: "mcp.filesystem.read_text", operation: "read_text", effect: "R", description: "Read." },
        { name: "mcp.filesystem.find_text", operation: "find_text", effect: "R", description: "Find." },
      ],
    },
  ],
};

test("each configured MCP server is one row with its name, folder, trigger words and tools", async () => {
  const calls = serve({ "GET /mcp/servers": LIVE });
  const host = document.createElement("div");
  await renderMcpConnections(host, ON);
  assert.deepEqual(calls, ["/mcp/servers"]);
  const rows = byTag(host, "details");
  assert.deepEqual(rows.map((row) => row.dataset.server), ["git", "filesystem"]);
  const [git, files] = rows;
  assert.match(git.textContent, /Kho mã git/);
  assert.match(git.textContent, /MCP · chỉ đọc/);
  assert.match(git.textContent, /Đang bật/);
  assert.match(git.textContent, /~\/Workspace\/Server\/ai/);
  assert.match(git.textContent, /2 công cụ/);
  assert.match(git.textContent, /nhắc tới: git, commit/);
  assert.match(files.textContent, /Thư mục trên máy/);
  assert.match(files.textContent, /~\/AevraWorkspace/);
  const tools = byClass(files, "connection-tools")[0].children.map((item) => item.textContent);
  assert.deepEqual(tools, ["Liệt kê thư mụcĐọc", "Đọc tệp văn bảnĐọc", "Tìm chữ trong các tệpĐọc"]);
  // Rows start closed: the list stays short until the owner opens one.
  assert.deepEqual(rows.map((row) => row.open), [false, false]);
});

test("a server the chat cannot use yet says why; unknown ids and operations show as they are", async () => {
  serve({ "GET /mcp/servers": { enabled: true, servers: [{ id: "excel", scope: [], keywords: [], tools: [{ name: "mcp.excel.write", operation: "write_cell", effect: "A" }] }] } });
  const host = document.createElement("div");
  await renderMcpConnections(host, { enabled: true, chat: false, reason: "not_wired", servers: 1, tools: 1 });
  const row = byTag(host, "details")[0];
  assert.match(row.textContent, /^excel/);
  assert.match(row.textContent, /Chưa dùng được trong chat/);
  assert.match(row.textContent, /chat chưa được nối tới/);
  assert.doesNotMatch(row.textContent, /chỉ đọc/);
  assert.match(row.textContent, /write_cellTạo \(cần duyệt\)/);
});

test("no configured server, a refused listing and a malformed reply each show one calm row", async () => {
  const host = document.createElement("div");
  serve({ "GET /mcp/servers": { enabled: false, servers: [] } });
  await renderMcpConnections(host, { enabled: false, chat: false, reason: "adr_pending" });
  assert.equal(byTag(host, "details").length, 1);
  assert.match(host.textContent, /Chưa có server/);
  assert.match(host.textContent, /ASSISTANT_MCP_CONFIG_FILE/);
  serve({});
  await renderMcpConnections(host, undefined);
  assert.match(host.textContent, /Không đọc được danh sách MCP server/);
  serve({ "GET /mcp/servers": { enabled: true, servers: [null, { id: "" }, { id: 3 }, "x"] } });
  await renderMcpConnections(host, ON);
  assert.equal(byTag(host, "details").length, 1);
  assert.match(host.textContent, /Chưa có server/);
  assert.equal(serverView({ id: "fs", tools: "no", scope: [1, "", "~/a"], keywords: [null] }).scope.join(), "~/a");
});

test("a stale render does not touch the host", async () => {
  serve({ "GET /mcp/servers": LIVE });
  const host = document.createElement("div");
  await renderMcpConnections(host, ON, () => false);
  assert.equal(host.children.length, 0);
});

test("the labels cover the bundled servers and operations", () => {
  assert.deepEqual(Object.keys(SERVER_LABELS).sort(), ["filesystem", "git"]);
  assert.deepEqual(Object.keys(OPERATION_LABELS).sort(), ["find_text", "git_diff", "git_log", "git_show", "git_status", "list_dir", "read_text"]);
});

test("the Google row is collapsible: closed when connected, open when the owner must act", async () => {
  const host = document.createElement("div");
  serve({ "GET /connectors/google/status": { enabled: true, connected: true, scopes: [], reason: null, tools: { read: ["google.drive.search"], create: [], write: [], destructive: [] } } });
  await renderGoogleConnector(host);
  const row = byTag(host, "details")[0];
  assert.equal(row.open, false);
  assert.equal(row.dataset.tone, "on");
  const summary = byTag(row, "summary")[0];
  assert.match(summary.textContent, /^GoogleConnectorĐã kết nối/);
  assert.match(summary.textContent, /1 công cụ/);
  serve({ "GET /connectors/google/status": { enabled: true, connected: false, scopes: [], reason: null } });
  await renderGoogleConnector(host);
  const waiting = byTag(host, "details")[0];
  assert.equal(waiting.open, true);
  assert.ok(find(waiting, (node) => node.dataset?.google === "connect")[0]);
});

test("config text never becomes HTML: the rows are built with h() and textContent only", () => {
  const source = fs.readFileSync(new URL(`${AEVRA}/ui/mcp_connections.js`, import.meta.url), "utf8");
  assert.doesNotMatch(source, /innerHTML|insertAdjacentHTML|html:|style=|onclick|eval\(|new Function/);
});

test("configured servers the view cannot show say why instead of asking for a config", async () => {
  const { REASON_TEXT } = await import(`${AEVRA}/ui/mcp_connections.js`);
  const host = document.createElement("div");
  serve({ "GET /mcp/servers": { enabled: false, servers: [], reason: "other_owner" } });
  await renderMcpConnections(host, ON);
  assert.match(host.textContent, /thuộc về tài khoản owner khác/);
  assert.match(host.textContent, /Không xem được/);
  assert.doesNotMatch(host.textContent, /ASSISTANT_MCP_CONFIG_FILE/);
  serve({ "GET /mcp/servers": { enabled: true, servers: [], reason: "describe_failed" } });
  await renderMcpConnections(host, ON);
  assert.match(host.textContent, /không đọc được danh sách server/);
  assert.doesNotMatch(host.textContent, /ASSISTANT_MCP_CONFIG_FILE/);
  // An unknown reason is not echoed: the plain no-server text stays.
  serve({ "GET /mcp/servers": { enabled: true, servers: [], reason: "<b>x</b>" } });
  await renderMcpConnections(host, ON);
  assert.doesNotMatch(host.textContent, /<b>/);
  assert.deepEqual(Object.keys(REASON_TEXT).sort(), ["describe_failed", "other_owner"]);
});
