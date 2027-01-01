import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

import { byClass, byTag } from "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const { OPERATION_LABELS, REASON_TEXT, SERVER_LABELS, loadMcpServers, serverDetail, serverState, serverView } = await import(`${AEVRA}/ui/mcp_connections.js`);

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

test("each configured MCP server has a view and a detail with its folder, trigger words and tools", async () => {
  const calls = serve({ "GET /mcp/servers": LIVE });
  const { state, views, note } = await loadMcpServers(ON);
  assert.deepEqual(calls, ["/mcp/servers"]);
  assert.equal(note, null);
  assert.deepEqual(views.map((view) => [view.id, view.label, view.readOnly]), [["git", "Kho mã git", true], ["filesystem", "Thư mục trên máy", true]]);
  const [git, files] = views.map((view) => serverDetail(view, state));
  assert.equal(git.dataset.server, "git");
  assert.match(git.textContent, /Đang bật/);
  assert.match(git.textContent, /Phạm vi: ~\/Workspace\/Server\/ai/);
  assert.match(git.textContent, /2 công cụ/);
  assert.match(git.textContent, /nhắc tới: git, commit/);
  assert.match(files.textContent, /~\/AevraWorkspace/);
  const tools = byClass(files, "connection-tools")[0].children.map((item) => item.textContent);
  assert.deepEqual(tools, ["Liệt kê thư mụcĐọc", "Đọc tệp văn bảnĐọc", "Tìm chữ trong các tệpĐọc"]);
});

test("a server the chat cannot use yet says why; unknown ids and operations show as they are", async () => {
  serve({ "GET /mcp/servers": { enabled: true, servers: [{ id: "excel", scope: [], keywords: [], tools: [{ name: "mcp.excel.write", operation: "write_cell", effect: "A" }] }] } });
  const { state, views } = await loadMcpServers({ enabled: true, chat: false, reason: "not_wired", servers: 1, tools: 1 });
  assert.equal(views[0].label, "excel");
  assert.equal(views[0].readOnly, false);
  assert.equal(serverState(state), "Chưa dùng được trong chat");
  const detail = serverDetail(views[0], state);
  assert.match(detail.textContent, /Chưa dùng được trong chat/);
  assert.match(detail.textContent, /chat chưa được nối tới/);
  assert.match(detail.textContent, /write_cellTạo \(cần duyệt\)/);
  const bare = serverDetail(serverView({ id: "x" }), state);
  assert.match(bare.textContent, /chưa khai báo công cụ nào/);
  assert.equal(byTag(bare, "ul").length, 0);
});

test("no configured server, a refused listing and a malformed reply each give one calm note", async () => {
  serve({ "GET /mcp/servers": { enabled: false, servers: [] } });
  const none = await loadMcpServers({ enabled: false, chat: false, reason: "adr_pending" });
  assert.deepEqual([none.views, none.note.kind, none.note.label], [[], "none", "Chưa có server"]);
  serve({});
  const failed = await loadMcpServers(undefined);
  assert.equal(failed.note.kind, "failed");
  assert.match(failed.note.text, /Không đọc được danh sách MCP server/);
  serve({ "GET /mcp/servers": { enabled: true, servers: [null, { id: "" }, { id: 3 }, "x"] } });
  assert.equal((await loadMcpServers(ON)).note.kind, "none");
  assert.equal(serverView({ id: "fs", tools: "no", scope: [1, "", "~/a"], keywords: [null] }).scope.join(), "~/a");
});

test("the labels cover the bundled servers and operations", () => {
  assert.deepEqual(Object.keys(SERVER_LABELS).sort(), ["filesystem", "git"]);
  assert.deepEqual(Object.keys(OPERATION_LABELS).sort(), ["find_text", "git_diff", "git_log", "git_show", "git_status", "list_dir", "read_text"]);
});

test("config text never becomes HTML: the details are built with h() and textContent only", () => {
  const source = fs.readFileSync(new URL(`${AEVRA}/ui/mcp_connections.js`, import.meta.url), "utf8");
  assert.doesNotMatch(source, /innerHTML|insertAdjacentHTML|html:|style=|onclick|eval\(|new Function/);
});

test("configured servers the view cannot show say why instead of asking for a config", async () => {
  serve({ "GET /mcp/servers": { enabled: false, servers: [], reason: "other_owner" } });
  const other = (await loadMcpServers(ON)).note;
  assert.deepEqual([other.kind, other.label], ["hidden", "Không xem được"]);
  assert.match(other.text, /thuộc về tài khoản owner khác/);
  serve({ "GET /mcp/servers": { enabled: true, servers: [], reason: "describe_failed" } });
  assert.match((await loadMcpServers(ON)).note.text, /không đọc được danh sách server/);
  // An unknown reason is not echoed: the plain no-server note stays.
  serve({ "GET /mcp/servers": { enabled: true, servers: [], reason: "<b>x</b>" } });
  const unknown = (await loadMcpServers(ON)).note;
  assert.equal(unknown.kind, "none");
  assert.doesNotMatch(unknown.text, /<b>/);
  assert.deepEqual(Object.keys(REASON_TEXT).sort(), ["describe_failed", "other_owner"]);
});
