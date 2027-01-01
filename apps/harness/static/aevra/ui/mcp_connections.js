/**
 * The MCP servers of the Plugins page: what GET /mcp/servers lists, and the detail of one server with its
 * folder or repository, the words that bring it into a chat turn, and its tools in plain Vietnamese.
 * Built with h() and textContent only: config text never becomes HTML.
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

/** The view of one server from /mcp/servers; anything malformed is dropped by the caller. */
export function serverView(server) {
  if (!server || typeof server !== "object" || typeof server.id !== "string" || !server.id) return null;
  const tools = (Array.isArray(server.tools) ? server.tools : []).filter((tool) => tool && typeof tool === "object" && typeof tool.operation === "string");
  const scope = (Array.isArray(server.scope) ? server.scope : []).filter((item) => typeof item === "string" && item);
  const keywords = (Array.isArray(server.keywords) ? server.keywords : []).filter((item) => typeof item === "string" && item);
  const readOnly = tools.length > 0 && tools.every((tool) => tool.effect === "R");
  return {
    id: server.id,
    label: Object.hasOwn(SERVER_LABELS, server.id) ? SERVER_LABELS[server.id] : server.id,
    readOnly,
    scope,
    keywords,
    tools: tools.map((tool) => ({
      label: Object.hasOwn(OPERATION_LABELS, tool.operation) ? OPERATION_LABELS[tool.operation] : tool.operation,
      effect: Object.hasOwn(EFFECT_LABELS, tool.effect) ? EFFECT_LABELS[tool.effect] : "Không rõ",
      name: text(tool.name),
    })),
  };
}

/** The short state of a server beside its name; `state` is serviceReason("mcp", ...) of /status. */
export function serverState(state) {
  return state.tone === "on" ? "Đang bật" : "Chưa dùng được trong chat";
}

/** The detail of one server: why chat cannot use it, its folder, its trigger words and its tools. */
export function serverDetail(view, state) {
  return h("section", { class: "connector-mcp", dataset: { server: view.id, tone: state.tone } },
    h("p", { class: "plugin-facts" },
      h("span", { class: "badge connection-state", dataset: { tone: state.tone }, text: serverState(state) }),
      h("span", { class: "muted connection-count", text: `${view.tools.length} công cụ` })),
    state.tone === "on" ? null : h("p", { class: "muted", text: `Trạng thái: ${state.text}.` }),
    view.scope.length ? h("p", {}, h("span", { class: "muted", text: "Phạm vi: " }), h("code", { text: view.scope.join(" ") })) : null,
    view.keywords.length ? h("p", { class: "muted", text: `Aevra dùng khi tin nhắn nhắc tới: ${view.keywords.join(", ")}.` }) : null,
    view.tools.length ? h("h3", { text: `Công cụ (${view.tools.length})` }) : null,
    view.tools.length ? h("ul", { class: "facts connection-tools" }, view.tools.map((tool) => h("li", { title: tool.name },
      h("span", { text: tool.label }),
      h("strong", { text: tool.effect })))) : h("p", { class: "muted", text: "Server này chưa khai báo công cụ nào." }));
}

const NO_SERVER = "Chưa cấu hình MCP server nào.";
/** The listing's finite reasons when servers exist but this view cannot show them. */
export const REASON_TEXT = Object.freeze({
  other_owner: "MCP server đã cấu hình thuộc về tài khoản owner khác; tài khoản này không xem được.",
  describe_failed: "Đã cấu hình MCP nhưng không đọc được danh sách server; xem log app (product_mcp_servers_unavailable).",
});

/**
 * The MCP part of the page as { state, views, note }, or null when the session is gone. `mcp` is the
 * /status entry. `note` says why there is no server to show: kind "none" (nothing is configured),
 * "hidden" (configured, but not for this view) or "failed" (the list could not be read).
 */
export async function loadMcpServers(mcp) {
  const state = serviceReason("mcp", mcp);
  const without = (kind, label, text) => ({ state, views: [], note: { kind, label, text } });
  let listing = null;
  try {
    listing = await api("/mcp/servers", { cache: "no-store" });
  } catch (error) {
    if (error?.code === "session_required") return null;
  }
  if (!listing) return without("failed", "Không đọc được", `Không đọc được danh sách MCP server (${state.text}).`);
  if (Object.hasOwn(REASON_TEXT, listing.reason)) return without("hidden", "Không xem được", REASON_TEXT[listing.reason]);
  const servers = listing.enabled === true && Array.isArray(listing.servers) ? listing.servers : [];
  const views = servers.map(serverView).filter(Boolean);
  return views.length ? { state, views, note: null } : without("none", "Chưa có server", NO_SERVER);
}
