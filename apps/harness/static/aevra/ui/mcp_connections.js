/**
 * The MCP rows of the Kết nối panel: one collapsible row per configured server (GET /mcp/servers),
 * with its folder or repository, the words that bring it into a chat turn, and its tools in plain
 * Vietnamese. Built with h() and textContent only: config text never becomes HTML.
 */
import { api } from "../api.js";
import { serviceReason } from "../capabilities.js";
import { h } from "./dom.js";

/** Friendly names of the bundled servers (scripts/mcp_config.py); other ids show as they are. */
export const SERVER_LABELS = Object.freeze({
  filesystem: "Thư mục trên máy",
  git: "Kho mã git",
});

/** Plain Vietnamese for the bundled read-only operations; other operations show their own name. */
export const OPERATION_LABELS = Object.freeze({
  list_dir: "Liệt kê thư mục",
  read_text: "Đọc tệp văn bản",
  find_text: "Tìm chữ trong các tệp",
  git_status: "Xem trạng thái repo",
  git_log: "Xem lịch sử commit",
  git_show: "Xem một commit",
  git_diff: "Xem thay đổi chưa commit",
});

export const EFFECT_LABELS = Object.freeze({ R: "Đọc", A: "Tạo (cần duyệt)", W: "Ghi (cần duyệt)", X: "Gửi-Xóa (cần duyệt)" });

const text = (value) => (typeof value === "string" ? value : "");

/** The row view of one server from /mcp/servers; anything malformed is dropped by the caller. */
export function serverView(server) {
  if (!server || typeof server !== "object" || typeof server.id !== "string" || !server.id) return null;
  const tools = (Array.isArray(server.tools) ? server.tools : []).filter((tool) => tool && typeof tool === "object" && typeof tool.operation === "string");
  const scope = (Array.isArray(server.scope) ? server.scope : []).filter((item) => typeof item === "string" && item);
  const keywords = (Array.isArray(server.keywords) ? server.keywords : []).filter((item) => typeof item === "string" && item);
  const readOnly = tools.length > 0 && tools.every((tool) => tool.effect === "R");
  return {
    id: server.id,
    label: Object.hasOwn(SERVER_LABELS, server.id) ? SERVER_LABELS[server.id] : server.id,
    kind: readOnly ? "MCP · chỉ đọc" : "MCP",
    scope,
    keywords,
    tools: tools.map((tool) => ({
      label: Object.hasOwn(OPERATION_LABELS, tool.operation) ? OPERATION_LABELS[tool.operation] : tool.operation,
      effect: Object.hasOwn(EFFECT_LABELS, tool.effect) ? EFFECT_LABELS[tool.effect] : "Không rõ",
      name: text(tool.name),
    })),
  };
}

function badge(tone, label) {
  return h("span", { class: "badge connection-state", dataset: { tone }, text: label });
}

/** One collapsible MCP server row; `state` is serviceReason("mcp", ...) of /status. */
export function serverRow(view, state) {
  const summary = h("summary", { class: "connection-summary" },
    h("span", { class: "connection-name", text: view.label }),
    h("span", { class: "chip connection-kind", text: view.kind }),
    badge(state.tone, state.tone === "on" ? "Đang bật" : "Chưa dùng được trong chat"),
    view.scope.length ? h("span", { class: "muted connection-scope", text: view.scope.join(" ") }) : null,
    h("span", { class: "muted connection-count", text: `${view.tools.length} công cụ` }));
  const body = h("div", { class: "connection-body" },
    state.tone === "on" ? null : h("p", { class: "muted", text: `Trạng thái: ${state.text}.` }),
    view.scope.length ? h("p", {}, h("span", { class: "muted", text: "Phạm vi: " }), h("code", { text: view.scope.join(" ") })) : null,
    view.keywords.length ? h("p", { class: "muted", text: `Aevra dùng khi tin nhắn nhắc tới: ${view.keywords.join(", ")}.` }) : null,
    view.tools.length ? h("ul", { class: "facts connection-tools" }, view.tools.map((tool) => h("li", { title: tool.name },
      h("span", { text: tool.label }),
      h("strong", { text: tool.effect })))) : h("p", { class: "muted", text: "Server này chưa khai báo công cụ nào." }));
  return h("details", { class: "card connection connector-mcp", dataset: { server: view.id, tone: state.tone } }, summary, body);
}

/** The row shown when no MCP server is configured or the listing failed. */
export function emptyRow(state, message, label = "Chưa có server") {
  return h("details", { class: "card connection connector-mcp", dataset: { server: "", tone: state.tone } },
    h("summary", { class: "connection-summary" },
      h("span", { class: "connection-name", text: "MCP" }),
      h("span", { class: "chip connection-kind", text: "MCP" }),
      badge(state.tone, label)),
    h("div", { class: "connection-body" }, h("p", { class: "muted", text: message })));
}

const NO_SERVER = "Chưa cấu hình MCP server nào. Owner sinh cấu hình bằng scripts/mcp_config.py, đặt ASSISTANT_MCP_CONFIG_FILE trong common.env rồi khởi động lại app.";
/** The listing's finite reasons when servers exist but this view cannot show them. */
export const REASON_TEXT = Object.freeze({
  other_owner: "MCP server đã cấu hình thuộc về tài khoản owner khác; tài khoản này không xem được.",
  describe_failed: "Đã cấu hình MCP nhưng không đọc được danh sách server; xem log app (product_mcp_servers_unavailable).",
});

/** Render the MCP rows into `host`; `mcp` is the /status entry; `current()` false means a newer panel. */
export async function renderMcpConnections(host, mcp, current = () => true) {
  const state = serviceReason("mcp", mcp);
  let listing = null;
  try {
    listing = await api("/mcp/servers", { cache: "no-store" });
  } catch (error) {
    if (error?.code === "session_required") return;
  }
  if (!current()) return;
  const reason = listing && Object.hasOwn(REASON_TEXT, listing.reason) ? REASON_TEXT[listing.reason] : null;
  if (reason) {
    host.replaceChildren(emptyRow(state, reason, "Không xem được"));
    return;
  }
  if (!listing || listing.enabled !== true) {
    host.replaceChildren(emptyRow(state, listing ? NO_SERVER : `Không đọc được danh sách MCP server (${state.text}).`));
    return;
  }
  const views = (Array.isArray(listing.servers) ? listing.servers : []).map(serverView).filter(Boolean);
  host.replaceChildren(...(views.length ? views.map((view) => serverRow(view, state)) : [emptyRow(state, NO_SERVER)]));
}
