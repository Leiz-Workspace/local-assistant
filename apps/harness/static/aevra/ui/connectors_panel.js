/**
 * The Google row of the Kết nối panel (ADR-213 §16): the host's status, "Kết nối Google" (start a
 * login, then open Google's consent page in this tab) and "Ngắt kết nối" after a confirm. Built with
 * h() and textContent only: no server text becomes HTML, and granted scopes show as fixed
 * Vietnamese labels.
 *
 * The Electron shell cancels every navigation away from the Aevra origin, and Google refuses OAuth
 * consent inside embedded browsers anyway, so there the card explains how to connect from a
 * browser instead of starting a login that could never complete.
 */
import { ApiError, api, describe, post } from "../api.js";
import { connectorToolGroups } from "../connector_tools.js";
import { desktopBridge } from "../desktop.js";
import { confirmDialog, h } from "./dom.js";

export const GOOGLE_ORIGIN = "https://accounts.google.com";
/** The scopes Aevra asks for (oauth.py SCOPES), in the same order, with plain Vietnamese labels. */
export const SCOPE_LABELS = Object.freeze({
  "https://www.googleapis.com/auth/drive": "Google Drive: xem, tạo, sửa và xóa mọi tệp",
  "https://www.googleapis.com/auth/documents": "Google Docs: xem, tạo và sửa tài liệu",
  "https://www.googleapis.com/auth/spreadsheets": "Google Sheets: xem, tạo và sửa bảng tính",
  "https://www.googleapis.com/auth/presentations": "Google Slides: xem, tạo và sửa bản trình bày",
  "https://www.googleapis.com/auth/calendar": "Google Calendar: xem, tạo, sửa và xóa sự kiện",
  "https://mail.google.com/": "Gmail: đọc, soạn, gửi và xóa thư",
});
/** The services one Google connection covers, shown on its collapsed row. */
export const GOOGLE_SCOPE = "Drive, Docs, Sheets, Slides, Gmail, Calendar";
/** Status dot tone of each card state in the connections list. */
export const STATE_TONES = Object.freeze({ connected: "on", reauth: "partial", disconnected: "partial", disabled: "off", off: "off", error: "off" });
export const DESKTOP_CONNECT_TEXT = "Cửa sổ Aevra desktop không mở được trang đăng nhập của Google (Google chặn đăng nhập trong ứng dụng nhúng). Hãy mở Aevra trong trình duyệt, bấm “Kết nối Google” ở đó, rồi bấm “Thử lại” ở đây để cập nhật trạng thái.";
export const STATE_LABELS = Object.freeze({
  off: "Chưa bật",
  disabled: "Chưa sẵn sàng",
  disconnected: "Chưa kết nối",
  connected: "Đã kết nối",
  reauth: "Cần đăng nhập lại",
  error: "Không đọc được trạng thái",
});

/** Return the URL only when it is Google's own consent page over https; anything else is null. */
export function safeAuthorizationUrl(value) {
  if (typeof value !== "string" || !value.startsWith(`${GOOGLE_ORIGIN}/`)) return null;
  let url;
  try {
    url = new URL(value);
  } catch {
    return null;
  }
  if (url.protocol !== "https:" || url.origin !== GOOGLE_ORIGIN || url.username || url.password) return null;
  return url.href;
}

/** The labels of known granted scopes and of requested scopes Google did not grant. */
export function scopeLines(scopes) {
  const granted = new Set(Array.isArray(scopes) ? scopes.filter((scope) => typeof scope === "string") : []);
  const known = Object.keys(SCOPE_LABELS);
  return {
    granted: known.filter((scope) => granted.has(scope)).map((scope) => SCOPE_LABELS[scope]),
    missing: known.filter((scope) => !granted.has(scope)).map((scope) => SCOPE_LABELS[scope].split(":")[0]),
  };
}

/** The card's view of GET /connectors/google/status, or of the error that answered instead. */
export function googleView(status, error = null) {
  const view = (state, text = "", extra = {}) => ({ state, label: STATE_LABELS[state], text, granted: [], missing: [], canConnect: false, canDisconnect: false, ...extra });
  if (error) {
    if (error.status === 404) return view("off", "Máy chủ chưa bật connector Google. Owner bật bằng ASSISTANT_CONNECTOR_GOOGLE_ENABLED=1 trong common.env rồi aevra-stack down/up (docs/ops/vault/README.md).");
    if (error.code === "connector_disabled") return view("disabled", describe(error));
    return view("error", describe(error), { retry: true });
  }
  if (!status || status.enabled !== true) return view("off", "Máy chủ chưa bật connector Google.");
  if (status.connected !== true) {
    if (typeof status.reason === "string" && status.reason) return view("error", describe({ code: status.reason }), { retry: true });
    return view("disconnected", "Aevra chưa có quyền vào tài khoản Google nào. Bấm “Kết nối Google” để mở trang đồng ý của Google; Aevra chỉ lưu refresh token trong Vault.", { canConnect: true });
  }
  const lines = scopeLines(status.scopes);
  if (status.reason === "reauth_required") {
    return view("reauth", "Google không còn chấp nhận quyền đã lưu (đã bị thu hồi hoặc hết hạn). Hãy kết nối lại.", { ...lines, canConnect: true, canDisconnect: true });
  }
  return view("connected", "Mỗi thao tác của Aevra trên Google vẫn cần lớp tool và thẻ duyệt; quyền dưới đây chỉ là giới hạn ngoài.", { ...lines, canDisconnect: true });
}

/** Ask the host for a consent URL and leave for Google; refuse any URL that is not Google's. */
export async function connectGoogle({ navigate }) {
  const reply = await post("/connectors/google/start");
  const url = safeAuthorizationUrl(reply?.authorization_url);
  if (!url) throw new ApiError("google_authorization_url_invalid", 0);
  navigate(url);
  return url;
}

function openGoogle(url) {
  window.location.assign(url);
}

function inDesktopShell() {
  return desktopBridge() !== null;
}

/** Render the Google card into `host`; `current()` turns false once another panel replaced it. */
export async function renderGoogleConnector(host, current = () => true, { confirm = confirmDialog, navigate = openGoogle, desktop = inDesktopShell } = {}) {
  let status = null;
  let failure = null;
  try {
    status = await api("/connectors/google/status", { cache: "no-store" });
  } catch (error) {
    if (error?.code === "session_required") return;
    failure = error;
  }
  if (!current()) return;
  const view = googleView(status, failure);
  const tools = connectorToolGroups(status?.tools);
  const result = h("p", { class: "result", role: "status" });
  const again = () => renderGoogleConnector(host, current, { confirm, navigate, desktop });
  const buttons = [];
  const desktopShell = view.canConnect && desktop();
  if (view.canConnect && !desktopShell) {
    const button = h("button", { class: "primary", type: "button", dataset: { google: "connect" }, text: "Kết nối Google" });
    button.addEventListener("click", async () => {
      button.disabled = true;
      result.textContent = "Đang mở trang đăng nhập của Google…";
      try {
        await connectGoogle({ navigate });
      } catch (error) {
        button.disabled = false;
        result.textContent = error?.code === "session_required" ? "" : describe(error);
      }
    });
    buttons.push(button);
  }
  if (view.canDisconnect) {
    const button = h("button", { class: "danger", type: "button", dataset: { google: "disconnect" }, text: "Ngắt kết nối" });
    button.addEventListener("click", async () => {
      const ok = await confirm({
        title: "Ngắt kết nối Google",
        message: "Aevra sẽ thu hồi quyền ở Google rồi xóa refresh token trong Vault. Muốn dùng lại phải bấm “Kết nối Google” từ đầu.",
        confirmLabel: "Ngắt kết nối",
        danger: true,
      });
      if (!ok) return;
      button.disabled = true;
      result.textContent = "Đang ngắt kết nối…";
      try {
        await post("/connectors/google/disconnect");
      } catch (error) {
        button.disabled = false;
        result.textContent = error?.code === "session_required" ? "" : describe(error);
        return;
      }
      if (current()) await again();
    });
    buttons.push(button);
  }
  if (view.retry || desktopShell) {
    const button = h("button", { class: "secondary", type: "button", dataset: { google: "retry" }, text: "Thử lại" });
    button.addEventListener("click", () => again());
    buttons.push(button);
  }
  const count = tools.read.length + tools.create.length + (tools.write || []).length + (tools.destructive || []).length;
  // One collapsible row of the connections list; it opens by itself when it needs the owner.
  host.replaceChildren(h("details", { class: "card connection connector-google", dataset: { state: view.state, tone: STATE_TONES[view.state] || "off" }, open: Boolean(view.canConnect || view.retry || desktopShell) },
    h("summary", { class: "connection-summary" },
      h("span", { class: "connection-name", text: "Google" }),
      h("span", { class: "chip connection-kind", text: "Connector" }),
      h("span", { class: "badge connection-state", dataset: { state: view.state, tone: STATE_TONES[view.state] || "off" }, text: view.label }),
      h("span", { class: "muted connection-scope", text: GOOGLE_SCOPE }),
      count ? h("span", { class: "muted connection-count", text: `${count} công cụ` }) : null),
    h("div", { class: "connection-body" },
      view.text ? h("p", { class: "muted", text: view.text }) : null,
      desktopShell ? h("p", { class: "muted", dataset: { google: "desktop" }, text: DESKTOP_CONNECT_TEXT }) : null,
      view.granted.length ? h("p", { text: "Quyền đã cấp:" }) : null,
      view.granted.length ? h("ul", { class: "facts" }, view.granted.map((label) => h("li", { text: label }))) : null,
      view.granted.length && view.missing.length ? h("p", { class: "muted", text: `Google chưa cấp: ${view.missing.join(", ")}.` }) : null,
      toolList(tools),
      buttons.length ? h("div", { class: "button-row" }, buttons) : null,
      result)));
}

/**
 * The read-only list of the tools the chat can use (ADR-213 §18, §19), grouped Đọc / Tạo / Ghi / Gửi-Xóa
 * with their counts; no toggles yet. Every Tạo, Ghi and Gửi-Xóa call waits for an approval card in the
 * chat. Null when the host sent none.
 */
export function toolList(tools) {
  const write = tools.write || [];
  const destructive = tools.destructive || [];
  if (!tools.read.length && !tools.create.length && !write.length && !destructive.length) return null;
  const group = (kind, title, items, note) => items.length ? h("section", { class: "connector-tools", dataset: { tools: kind } },
    h("h3", { text: `${title} (${items.length})` }),
    note ? h("p", { class: "muted", text: note }) : null,
    h("ul", { class: "facts" }, items.map((item) => h("li", { text: item.label })))) : null;
  return h("div", { class: "connector-tool-groups" },
    group("read", "Đọc", tools.read, ""),
    group("create", "Tạo", tools.create, "Mỗi lần tạo đều cần bạn bấm Duyệt trên thẻ trong cuộc trò chuyện."),
    group("write", "Ghi", write, "Sửa dữ liệu đang có: thẻ duyệt hiện phần khác biệt, và Aevra đọc lại trước khi ghi."),
    group("destructive", "Gửi-Xóa", destructive, "Không hoàn tác được (gửi thư, xóa sự kiện) hoặc chuyển vào thùng rác: mỗi lần đều cần bạn bấm Duyệt."));
}
