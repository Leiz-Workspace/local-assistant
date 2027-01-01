/**
 * The Google connection of the Plugins page (ADR-213 §16): the host's status, "Kết nối Google" (start
 * a login, then open Google's consent page in this tab) and "Ngắt kết nối" after a confirm. The page
 * (plugins_panel.js) lists six Google services; they share this one login, so the detail of each one
 * is rendered here. Built with h() and textContent only: no server text becomes HTML, and granted
 * scopes show as fixed Vietnamese labels.
 *
 * The Electron shell cancels every navigation away from the Aevra origin, and Google refuses OAuth
 * consent inside embedded browsers anyway, so there the detail explains how to connect from a
 * browser instead of starting a login that could never complete.
 */
import { ApiError, api, describe, post } from "../api.js";
import { connectorToolGroups } from "../connector_tools.js";
import { desktopBridge } from "../desktop.js";
import { confirmDialog, h } from "./dom.js";
import { pluginIcon } from "./plugin_icons.js";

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
/**
 * The services behind the one Google login: the scope each needs, the prefix of its tools, and one line
 * about it. `more` is the line while the host also offers that send or delete tool (off by default).
 */
export const GOOGLE_SERVICES = Object.freeze([
  { id: "gmail", name: "Gmail", scope: "https://mail.google.com/", prefix: "google.gmail.", text: "Tìm, đọc thư và soạn thư nháp", more: ["google.gmail.send", "Tìm, đọc, soạn và gửi thư"] },
  { id: "calendar", name: "Google Calendar", scope: "https://www.googleapis.com/auth/calendar", prefix: "google.calendar.", text: "Xem lịch, tìm giờ rảnh, tạo và sửa sự kiện", more: ["google.calendar.delete_event", "Xem lịch, tìm giờ rảnh, tạo, sửa và xóa sự kiện"] },
  { id: "drive", name: "Google Drive", scope: "https://www.googleapis.com/auth/drive", prefix: "google.drive.", text: "Tìm và đọc tệp trên Drive", more: ["google.drive.trash", "Tìm, đọc tệp và chuyển tệp vào thùng rác"] },
  { id: "docs", name: "Google Docs", scope: "https://www.googleapis.com/auth/documents", prefix: "google.docs.", text: "Đọc, tạo và sửa tài liệu" },
  { id: "sheets", name: "Google Sheets", scope: "https://www.googleapis.com/auth/spreadsheets", prefix: "google.sheets.", text: "Đọc, tạo và sửa bảng tính" },
  { id: "slides", name: "Google Slides", scope: "https://www.googleapis.com/auth/presentations", prefix: "google.slides.", text: "Đọc, tạo bản trình bày và thêm trang chiếu" },
]);
export const SHARED_LOGIN_TEXT = "Gmail, Google Calendar, Google Drive, Google Docs, Google Sheets và Google Slides dùng chung một lần đăng nhập Google: kết nối hay ngắt kết nối đều áp dụng cho cả sáu dịch vụ.";
/** The same said in one line, above the cards. */
export const SHARED_LOGIN_HINT = "Sáu dịch vụ Google dùng chung một lần đăng nhập: bấm Kết nối ở dịch vụ nào cũng là xin quyền cho cả sáu.";
/** The same where no login can start (desktop shell): there is no "Kết nối" button to speak of. */
export const SHARED_LOGIN_HINT_DESKTOP = "Sáu dịch vụ Google dùng chung một lần đăng nhập: kết nối một lần là dùng được cả sáu.";
/** Status dot tone of each state of the Google login. */
export const STATE_TONES = Object.freeze({ connected: "on", reauth: "partial", disconnected: "off", disabled: "off", off: "off", error: "off" });
export const DESKTOP_CONNECT_TEXT = "Cửa sổ Aevra desktop không mở được trang đăng nhập của Google (Google chặn đăng nhập trong ứng dụng nhúng). Hãy mở Aevra trong trình duyệt, bấm “Kết nối Google” ở đó, rồi bấm “Thử lại” ở đây để cập nhật trạng thái.";
export const DISCONNECTED_TEXT = "Đã ngắt kết nối Google.";
// The shared text of this code speaks of saving; here the host only read the record.
const VAULT_READ_TEXT = "Vault không phản hồi hoặc đang bị khóa nên chưa biết đã kết nối hay chưa. Hãy thử lại sau. (vault_unavailable)";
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
    if (typeof status.reason === "string" && status.reason) return view("error", status.reason === "vault_unavailable" ? VAULT_READ_TEXT : describe({ code: status.reason }), { retry: true });
    return view("disconnected", "Aevra chưa có quyền vào tài khoản Google nào. Bấm “Kết nối Google” để mở trang đồng ý của Google; Aevra chỉ lưu refresh token trong Vault.", { canConnect: true });
  }
  const lines = scopeLines(status.scopes);
  if (status.reason === "reauth_required") {
    return view("reauth", "Google không còn chấp nhận quyền đã lưu (đã bị thu hồi hoặc hết hạn). Hãy kết nối lại.", { ...lines, canConnect: true, canDisconnect: true });
  }
  // A scope Google did not grant can only be asked for again, by the same login.
  return view("connected", "Mỗi thao tác của Aevra trên Google vẫn cần lớp tool và thẻ duyệt; quyền dưới đây chỉ là giới hạn ngoài.", { ...lines, canConnect: lines.missing.length > 0, canDisconnect: true });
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

export function inDesktopShell() {
  return desktopBridge() !== null;
}

/** GET the Google status as { status, failure }, or null when the session is gone (its own screen shows). */
export async function loadGoogle() {
  try {
    return { status: await api("/connectors/google/status", { cache: "no-store" }), failure: null };
  } catch (error) {
    return error?.code === "session_required" ? null : { status: null, failure: error };
  }
}

/** Ask before leaving for Google: one click on one service asks for the rights of all six. */
export function confirmGoogleLogin(confirm = confirmDialog) {
  return confirm({
    title: "Kết nối Google",
    message: `${SHARED_LOGIN_TEXT}\n\nAevra sẽ mở trang đồng ý của Google và xin quyền cho cả sáu dịch vụ, xong sẽ quay lại đây. Aevra chỉ lưu refresh token trong Vault.`,
    confirmLabel: "Mở trang của Google",
  });
}

/** Disconnect all six services after the confirm; true once the host answered, false when declined. */
export async function disconnectGoogle(confirm = confirmDialog, onStart = () => {}) {
  const ok = await confirm({
    title: "Ngắt kết nối Google",
    message: "Cả sáu dịch vụ (Gmail, Calendar, Drive, Docs, Sheets, Slides) dùng chung một kết nối nên sẽ ngắt cùng lúc. Aevra sẽ thu hồi quyền ở Google rồi xóa refresh token trong Vault. Muốn dùng lại phải bấm “Kết nối Google” từ đầu.",
    confirmLabel: "Ngắt kết nối",
    danger: true,
  });
  if (!ok) return false;
  onStart();
  await post("/connectors/google/disconnect");
  return true;
}

/** The tool groups split into those of one service and the rest; without a service all are its own. */
export function serviceTools(tools, service) {
  const keep = (own) => Object.fromEntries(Object.entries(tools).map(([kind, items]) => [kind, items.filter((item) => (!service || item.name.startsWith(service.prefix)) === own)]));
  return { own: keep(true), rest: keep(false) };
}

export function countTools(tools) {
  return Object.values(tools).reduce((sum, items) => sum + items.length, 0);
}

/**
 * Render the detail of the Google login into `host`, for one service of GOOGLE_SERVICES or for all of
 * them. `current()` turns false once the page or its dialog is gone. `loaded` is a loadGoogle() answer
 * to show first; `onLoad` gets every newer one and `onProgress(text, tone, working)` each step of a
 * disconnect, both also after the dialog was closed, so the page behind stays true.
 */
export async function renderGoogleConnector(host, current = () => true, { confirm = confirmDialog, navigate = openGoogle, desktop = inDesktopShell, service = null, loaded = null, onLoad = () => {}, onProgress = () => {} } = {}) {
  let answer = loaded;
  if (!answer) {
    answer = await loadGoogle();
    if (!answer) return;
    onLoad(answer);
  }
  if (!current()) return;
  const { status, failure } = answer;
  const view = googleView(status, failure);
  const tools = serviceTools(connectorToolGroups(status?.tools), service);
  const result = h("p", { class: "result", role: "status" });
  // A pressed button is disabled or drawn again, which drops its focus; inside a dialog it must not stay on the page body.
  const refocus = (target) => {
    if (current() && (!document.activeElement || document.activeElement === document.body)) target?.focus();
  };
  const again = async () => {
    await renderGoogleConnector(host, current, { confirm, navigate, desktop, service, onLoad, onProgress });
    refocus(host.querySelector("button") || host.closest("form")?.querySelector(".dialog-actions button"));
  };
  const buttons = [];
  const desktopShell = view.canConnect && desktop();
  if (view.canConnect && !desktopShell) {
    const button = h("button", { class: "primary", type: "button", dataset: { google: "connect" }, text: view.canDisconnect ? "Kết nối lại Google" : "Kết nối Google" });
    button.addEventListener("click", async () => {
      button.disabled = true;
      result.textContent = "Đang mở trang đăng nhập của Google…";
      try {
        await connectGoogle({ navigate });
      } catch (error) {
        button.disabled = false;
        result.textContent = error?.code === "session_required" ? "" : describe(error);
        refocus(button);
      }
    });
    buttons.push(button);
  }
  if (view.canDisconnect) {
    const button = h("button", { class: "danger", type: "button", dataset: { google: "disconnect" }, text: "Ngắt kết nối" });
    button.addEventListener("click", async () => {
      try {
        const done = await disconnectGoogle(confirm, () => {
          button.disabled = true;
          result.textContent = "Đang ngắt kết nối…";
          onProgress(result.textContent, "muted", true);
        });
        if (!done) return;
      } catch (error) {
        button.disabled = false;
        result.textContent = error?.code === "session_required" ? "" : describe(error);
        onProgress(result.textContent, "error", false);
        refocus(button);
        return;
      }
      onProgress(DISCONNECTED_TEXT, "muted", false);
      await again();
    });
    buttons.push(button);
  }
  if (view.retry || desktopShell) {
    const button = h("button", { class: "secondary", type: "button", dataset: { google: "retry" }, text: "Thử lại" });
    button.addEventListener("click", () => again());
    buttons.push(button);
  }
  const tone = STATE_TONES[view.state] || "off";
  const granted = !service || view.state !== "connected" || status.scopes?.includes(service.scope);
  const rest = service ? toolList(tools.rest) : null;
  const scopes = GOOGLE_SERVICES.filter((item) => view.granted.includes(SCOPE_LABELS[item.scope]));
  host.replaceChildren(h("section", { class: "connector-google", dataset: { state: view.state, tone } },
    h("div", { class: "plugin-facts" },
      h("span", { class: "badge connection-state", dataset: { state: view.state, tone: granted ? tone : "partial" }, text: granted ? view.label : "Chưa cấp quyền" }),
      countTools(tools.own) ? h("span", { class: "muted connection-count", text: `${countTools(tools.own)} công cụ` }) : null,
      buttons.length ? h("div", { class: "button-row" }, buttons) : null),
    result,
    desktopShell ? h("p", { class: "note-box", dataset: { google: "desktop" }, text: DESKTOP_CONNECT_TEXT }) : null,
    view.text ? h("p", { class: "muted", text: view.text }) : null,
    view.canConnect || view.canDisconnect ? h("p", { class: "muted", text: SHARED_LOGIN_TEXT }) : null,
    toolList(tools.own),
    scopes.length ? h("section", { class: "connector-scopes" },
      h("h3", { text: "Quyền đã cấp cho tài khoản này" }),
      h("ul", { class: "facts" }, scopes.map((item) => h("li", {}, pluginIcon(item.id), SCOPE_LABELS[item.scope]))),
      view.missing.length ? h("p", { class: "muted", text: `Google chưa cấp: ${view.missing.join(", ")}.` }) : null) : null,
    rest ? h("details", { class: "other-tools" }, h("summary", { text: `Công cụ của các dịch vụ Google khác (${countTools(tools.rest)})` }), rest) : null));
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
