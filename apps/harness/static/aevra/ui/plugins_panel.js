/**
 * The Plugins page (#/panel/connectors): the connected services, the ones that can be connected, what
 * Aevra does by itself on this machine and the owner's skills, as one searchable list. Every state comes
 * from the host (/status, /connectors/google/status, /mcp/servers, /skills); nothing is listed that has
 * no backend. Built with h() and textContent only, so it stays strict-CSP compatible.
 */
import { ERRORS, api, describe } from "../api.js";
import { serviceReason } from "../capabilities.js";
import { connectorToolGroups } from "../connector_tools.js";
import { searchKey } from "../history.js";
import { TOOL_CATALOG } from "../tool_capabilities.js";
import { HOST_ONLY_TEXT, VIDEO_ERRORS, onHost, videoCapability, videoErrorText } from "../video_job.js";
import { voiceOffNote } from "../voice/voice.js";
import { DESKTOP_CONNECT_TEXT, DISCONNECTED_TEXT, GOOGLE_SERVICES, SHARED_LOGIN_HINT, SHARED_LOGIN_HINT_DESKTOP, STATE_TONES, confirmGoogleLogin, connectGoogle, countTools, disconnectGoogle, googleView, inDesktopShell, loadGoogle, renderGoogleConnector, serviceTools } from "./connectors_panel.js";
import { confirmDialog, dialog, h, icon, menu, toast } from "./dom.js";
import { loadMcpServers, serverDetail, serverState } from "./mcp_connections.js";
import { pluginIcon, verifiedMark } from "./plugin_icons.js";
import { createSkillNext, openSkillNext, stateLabel } from "./skills_panel.js";

export const FILTERS = Object.freeze([["all", "Tất cả"], ["connections", "Kết nối"], ["skills", "Skills"], ["builtin", "Có sẵn"]]);
/** How many rows of the long sections the "Tất cả" view shows before "Xem tất cả". */
export const PREVIEW_ROWS = 8;
const GOOGLE_VERIFIED = "Đã xác minh: dùng API chính thức của Google";
const SERVER_ICONS = Object.freeze({ git: "git", filesystem: "folder" });
const SERVER_TEXTS = Object.freeze({ git: "Xem trạng thái, lịch sử commit và thay đổi của một kho git", filesystem: "Liệt kê, đọc và tìm chữ trong một thư mục trên máy này" });

// --- what Aevra does by itself ------------------------------------------------------------------

const on = (text = "") => ({ tone: "on", text });
const off = (text, tone = "off") => ({ tone, text });
const sentence = (text) => `${text.charAt(0).toUpperCase()}${text.slice(1)}${/[.!?]$/.test(text) ? "" : "."}`;

/** The state of one chat tool of /status; `missing` says what the host lacks when the tool is off. */
function toolState(status, name, missing) {
  const tools = status.chat_tools;
  if (!tools || typeof tools !== "object") return off("Máy chủ không báo trạng thái.");
  if (tools.enabled !== true) return off(status.tools_authorized === false ? "Model đang chạy không có quyền dùng công cụ." : "Máy chủ chưa bật công cụ cho chat.");
  return tools.tools?.[name] === true ? on() : off(missing);
}

const FILE_MISSING = "Máy chủ thiếu kho tệp hoặc bộ tạo tệp.";
const IMAGE_REASONS = Object.freeze({
  image_generation_disabled: "Máy chủ chưa bật tạo ảnh.",
  image_weights_missing: "Máy chủ thiếu tệp mô hình ảnh, hoặc ổ chứa mô hình chưa được gắn.",
  image_safety_weights_missing: "Máy chủ thiếu tệp của bộ lọc an toàn cho ảnh.",
  image_worker_missing: "Máy chủ thiếu chương trình chạy mô hình ảnh.",
  image_model_invalid: "Cấu hình trên máy chủ chọn một mô hình ảnh không có.",
  image_envelope_invalid: "Cấu hình tạo ảnh trên máy chủ không hợp lệ.",
  uv_missing: "Máy chủ thiếu công cụ uv để chạy mô hình ảnh.",
});
const CODE_REASONS = Object.freeze({
  disabled: "Máy chủ chưa bật chạy code.",
  probe_pending: "Đang kiểm tra sandbox; hãy mở lại trang này sau ít giây.",
  venv_missing: "Máy chủ thiếu môi trường Python của sandbox.",
  venv_stale: "Môi trường Python của sandbox đã cũ, cần dựng lại.",
});
const pick = (table, code, otherwise) => (Object.hasOwn(table, code ?? "") ? table[code] : otherwise);

function service(status, name) {
  const { tone, text } = serviceReason(name, status[name]);
  return { tone, text: sentence(text) };
}

function imageState(status) {
  const image = status.image_capability;
  if (image?.chat === true) return on();
  if (image?.enabled === true) return off("Mô hình ảnh đã sẵn sàng nhưng chat chưa dùng được.", "partial");
  return off(pick(IMAGE_REASONS, image?.reason, "Tạo ảnh chưa sẵn sàng trên máy chủ này."));
}

function musicState(status) {
  const music = status.music_capability;
  if (music?.chat === true) return on();
  return off(music ? ERRORS[music.reason] || ERRORS.music_unavailable : "Máy chủ chưa bật tạo nhạc.");
}

function videoState(status) {
  const video = videoCapability(status);
  if (!video) return off(VIDEO_ERRORS.video_generation_disabled);
  return video.available ? on() : off(videoErrorText(video.reason, ERRORS));
}

function voiceState(status, local) {
  const voice = status.voice;
  // The server refuses every voice route on another address, whatever /status says.
  if (!local) return off("Giọng nói chỉ dùng được khi mở Aevra trên chính máy chủ.");
  if (voice?.enabled === true && (voice.dictation || voice.read_aloud)) return on();
  return off(voiceOffNote(voice?.reason));
}

function codeState(status) {
  const code = status.code_run;
  if (status.tools_authorized === false) return off("Model đang chạy không có quyền dùng công cụ.");
  return code?.ready === true ? on() : off(pick(CODE_REASONS, code?.reason, "Sandbox chạy code chưa sẵn sàng trên máy chủ này."));
}

function knowledgeState(status) {
  if (status.rag?.ready !== true) return off("Phần tìm trong tài liệu chưa được cài đặt xong trên máy chủ.");
  return toolState(status, "kb", "Chỉ mục tài liệu chưa sẵn sàng.");
}

function readState(status) {
  const kinds = status.attachments;
  if (!kinds || typeof kinds !== "object") return off("Máy chủ không báo trạng thái.");
  return ["pdf", "office", "image", "text", "media"].some((kind) => kinds[kind]) ? on() : off("Máy chủ chưa bật đọc tệp gửi kèm.");
}

/** Each ability: its state from /status, its slash commands (TOOL_CATALOG names) and more about it. */
const BUILTINS = [
  { id: "word", name: "Word", text: "Tạo và sửa tài liệu Word (.docx)", state: (s) => toolState(s, "docx", FILE_MISSING), tools: ["docx", "edit-docx"] },
  { id: "excel", name: "Excel", text: "Tạo bảng tính Excel có công thức (.xlsx)", state: (s) => toolState(s, "xlsx", FILE_MISSING), tools: ["xlsx", "csv"] },
  { id: "powerpoint", name: "PowerPoint", text: "Tạo bài trình chiếu (.pptx)", state: (s) => toolState(s, "pptx", FILE_MISSING), tools: ["pptx"] },
  { id: "pdf", name: "PDF", text: "Tạo tài liệu PDF", state: (s) => toolState(s, "pdf", FILE_MISSING), tools: ["pdf"] },
  { id: "web", name: "Tìm web", text: "Tìm trên web và đọc trang, kèm nguồn", state: (s) => service(s, "web_search"), tools: ["search", "fetch"], more: () => ["Bật hoặc tắt ở Cài đặt › Internet và tệp › Cho Aevra ra mạng."] },
  { id: "picture", name: "Tạo ảnh", text: "Vẽ ảnh bằng mô hình chạy trên máy chủ", state: imageState, tools: ["image"] },
  { id: "read", name: "Đọc tệp", text: "Đọc tệp và ảnh bạn gửi kèm tin nhắn", state: readState, tools: ["read"], more: (s) => [`Loại tệp đang nhận: ${[["pdf", "PDF"], ["office", "Word, Excel, PowerPoint"], ["image", "ảnh"], ["text", "văn bản và mã nguồn"], ["media", "bản ghi âm và video"]].filter(([kind]) => s.attachments?.[kind]).map(([, label]) => label).join(", ") || "—"}.`] },
  { id: "memory", name: "Bộ nhớ", text: "Ghi nhớ điều bạn muốn Aevra biết ở các chat sau", state: (s) => service(s, "memory"), tools: [], go: ["Mở Memory", "#/panel/memory"] },
  { id: "knowledge", name: "Tìm trong tài liệu", text: "Tìm theo ý trong tài liệu đã đưa vào chỉ mục", state: knowledgeState, tools: ["kb"] },
  { id: "code", name: "Chạy code", text: "Chạy Python trong sandbox để tính toán và xử lý dữ liệu", state: codeState, tools: [], more: (s) => ["Aevra tự viết và chạy chương trình khi câu hỏi cần; chương trình và kết quả hiện ngay dưới câu trả lời.", `Giới hạn mỗi lần chạy: ${s.code_run?.limits?.wall_seconds ?? "—"} giây.`] },
  { id: "music", name: "Tạo nhạc", text: "Viết bài nhạc MP3, có lời hoặc không lời", state: musicState, tools: ["music"] },
  { id: "video", name: "Tạo video", text: "Quay video ngắn từ mô tả hoặc từ một ảnh", state: videoState, usage: [["/video <mô tả>", "Mở khung tạo video"]], tools: [], more: (s, local) => ["Mỗi video cần bạn duyệt; chat tạm dừng trong lúc máy quay video.", ...(local ? [] : [HOST_ONLY_TEXT])] },
  { id: "voice", name: "Giọng nói", text: "Nói thay cho gõ, và nghe Aevra đọc câu trả lời", state: voiceState, tools: [], more: (s) => [s.voice?.dictation ? "Bấm nút micro trong khung chat để nói." : "", s.voice?.read_aloud ? "Bấm nút loa dưới câu trả lời để nghe." : ""].filter(Boolean) },
  { id: "convert", name: "Chuyển định dạng", text: "Chuyển tệp sang PDF, Word, Excel hoặc CSV", state: (s) => toolState(s, "convert", FILE_MISSING), tools: ["convert"], commandOnly: true, more: () => ["Chỉ chạy khi bạn gõ lệnh; yêu cầu bằng lời thường không dùng chức năng này."] },
];
const BUILTIN_LABELS = Object.freeze({ on: "Đang bật", partial: "Chưa dùng được", off: "Đang tắt" });

/** The built-in abilities with their true state; `status` is the /status body, `local` is false on another address than the host's own. */
export function builtinEntries(status, { local = true } = {}) {
  return BUILTINS.map((item) => {
    const state = item.state(status, local);
    const more = item.more?.(status, local) || [];
    const usage = [...(item.usage || []), ...item.tools.map((name) => TOOL_CATALOG.find((tool) => tool.name === name)).filter(Boolean).map((tool) => [tool.usage, tool.description])];
    return {
      key: `builtin:${item.id}`,
      kind: "builtin",
      icon: item.id,
      name: item.name,
      text: item.text,
      state: { tone: state.tone, label: BUILTIN_LABELS[state.tone] },
      why: state.tone === "on" ? "" : state.text,
      note: state.tone === "on" ? state.text : "",
      usage,
      more,
      // Plain words reach these tools only while the agent loop is on, and never the command-only ones.
      plain: status.autonomous_tool_selection === true && item.tools.length > 0 && !item.commandOnly,
      go: item.go || null,
      search: [usage.map((row) => row.join(" ")).join(" "), more.join(" "), "có sẵn aevra"].join(" "),
    };
  });
}

// --- connections ----------------------------------------------------------------------------------

/**
 * One entry per Google service. `mine` marks those of a connected account whose scope Google granted;
 * the rest wait for the (one) login. A reauth record the host cannot read carries no scopes: all six
 * stay listed as connected, so the owner can reconnect or disconnect them.
 */
export function googleEntries({ status, failure }, { desktop = false } = {}) {
  const view = googleView(status, failure);
  const tools = connectorToolGroups(status?.tools);
  const scopes = Array.isArray(status?.scopes) ? status.scopes : [];
  const account = view.state === "connected" || view.state === "reauth";
  const names = new Set(Object.values(tools).flat().map((tool) => tool.name));
  return GOOGLE_SERVICES.map((item) => {
    const mine = account && (scopes.includes(item.scope) || (view.state === "reauth" && !scopes.length));
    const own = serviceTools(tools, item).own;
    const state = account && !mine ? { tone: "partial", label: "Chưa cấp quyền" } : { tone: STATE_TONES[view.state], label: view.label };
    const connect = !view.canConnect || (mine && view.state === "connected") ? null : desktop ? "Cách kết nối" : account ? "Kết nối lại" : "Kết nối";
    return {
      key: `google:${item.id}`,
      kind: "google",
      service: item,
      icon: item.id,
      name: item.name,
      verified: GOOGLE_VERIFIED,
      text: item.more && names.has(item.more[0]) ? item.more[1] : item.text,
      meta: ["Connector · Google"],
      // Unknown when the host sent no tool list; the row then names no number.
      count: countTools(own) || null,
      state,
      mine,
      connect,
      canDisconnect: view.canDisconnect,
      search: ["connector google kết nối", Object.values(own).flat().map((tool) => tool.label).join(" ")].join(" "),
    };
  });
}

/** One entry per configured MCP server, or the one that says why there is none to show. */
export function mcpEntries({ state, views, note }) {
  if (note?.kind === "none") {
    return [{ key: "mcp:add", kind: "mcp-add", icon: "mcp", name: "MCP server trên máy", text: "Cho Aevra đọc một kho git hoặc một thư mục trên máy này", meta: ["MCP server"], state: { tone: "off", label: note.label }, mine: false, search: "mcp git thư mục kết nối" }];
  }
  if (note) return [{ key: "mcp:note", kind: "mcp-note", icon: "mcp", name: "MCP server", text: note.text, meta: ["MCP server trên máy"], state: { tone: "off", label: note.label }, retry: note.kind === "failed", mine: true, search: "mcp kết nối" }];
  return views.map((view) => ({
    key: `mcp:${view.id}`,
    kind: "mcp",
    view,
    reason: state,
    icon: Object.hasOwn(SERVER_ICONS, view.id) ? SERVER_ICONS[view.id] : "mcp",
    name: view.label,
    text: Object.hasOwn(SERVER_TEXTS, view.id) ? SERVER_TEXTS[view.id] : "",
    meta: [view.readOnly ? "MCP server trên máy · chỉ đọc" : "MCP server trên máy"],
    path: view.scope.join(" "),
    count: view.tools.length,
    state: { tone: state.tone, label: serverState(state) },
    mine: true,
    search: ["mcp server kết nối", view.id, view.keywords.join(" "), view.tools.map((tool) => tool.label).join(" ")].join(" "),
  }));
}

/** One entry per row of GET /skills. */
export function skillEntries(rows) {
  return (Array.isArray(rows) ? rows : []).filter((row) => row && typeof row.name === "string" && typeof row.scope === "string").map((row) => ({
    key: `skill:${row.scope}:${row.name}`,
    kind: "skill",
    row,
    icon: "skill",
    name: `/${row.name}`,
    text: typeof row.description === "string" ? row.description : "",
    meta: [row.tier === "owner" ? "Skill · của bạn" : "Skill · bên thứ ba"],
    state: { tone: row.state === "ok" ? "on" : "partial", label: stateLabel(row) },
    search: "skill",
  }));
}

/** True when every word of the query is in the entry, without accents or case. */
export function matchesQuery(entry, query) {
  const text = searchKey([entry.name, entry.text, (entry.meta || []).join(" "), entry.path, entry.state.label, entry.search].filter(Boolean).join(" "));
  return searchKey(query).split(" ").every((word) => text.includes(word));
}

// --- the page ---------------------------------------------------------------------------------------

const mcpSteps = (profile) => [
  ["Trong thư mục mã nguồn của Aevra, sinh tệp cấu hình; bỏ tùy chọn bạn không cần:", "uv run --no-sync python scripts/mcp_config.py \\\n  --git-repo ~/kho-git --fs-root ~/thu-muc \\\n  --out ~/.config/aevra/mcp.json --check"],
  ["Thêm đường dẫn đầy đủ của tệp đó vào ~/.config/aevra/stacks/common.env:", "ASSISTANT_MCP_CONFIG_FILE=/home/ten-ban/.config/aevra/mcp.json"],
  ["Kiểm tra rồi khởi động lại Aevra; chat tạm dừng trong lúc này:", `stacks/bin/aevra-stack preflight ${profile} --features\nstacks/bin/aevra-stack down ${profile}\nstacks/bin/aevra-stack up ${profile}`],
];

/** How the owner adds an MCP server today: there is no button for it, so the dialog says the real steps. */
function mcpGuide(note, profile) {
  return h("div", { class: "plugin-detail" },
    h("p", { text: `${note ? `${note} ` : ""}Trang này chưa thêm MCP server được. Chủ máy thêm trên chính máy chạy Aevra, bằng ba bước:` }),
    h("ol", { class: "plugin-steps" }, mcpSteps(profile).map(([text, command]) => h("li", {}, h("p", { text }), h("pre", { class: "raw", text: command })))),
    h("p", { class: "muted", text: "Có sẵn hai server chỉ đọc: kho mã git và thư mục trên máy. Muốn gỡ, xóa dòng ASSISTANT_MCP_CONFIG_FILE rồi khởi động lại." }));
}

/** Render the page into `root`; `current()` turns false once another panel replaced it. */
export async function renderPluginsPanel(root, current = () => true, { confirm = confirmDialog, navigate, desktop = inDesktopShell, openDialog = dialog, openMenu = menu, notify = toast, go = (hash) => { location.hash = hash; }, local = onHost(globalThis.location?.hostname) } = {}) {
  let status = await api("/status");
  if (!current()) return;
  let google = null;
  let mcp = null;
  let skills = null;
  let filter = "all";
  let query = "";
  let notice = null;
  let busy = false;
  // How many dialogs of this page are open.
  let dialogs = 0;

  const list = h("div", { class: "plugin-sections" });
  // What a screen reader is told. The list is drawn again at every keystroke, so its own nodes carry no live role.
  const count = h("p", { class: "visually-hidden", role: "status" });
  const alarm = h("p", { class: "visually-hidden", role: "alert" });
  const search = h("input", { type: "search", class: "plugin-search", placeholder: "Tìm plugin", "aria-label": "Tìm plugin", autocomplete: "off", spellcheck: "false", on: { input: () => { query = search.value.trim(); draw(); } } });
  const tabs = FILTERS.map(([id, label]) => h("button", { type: "button", class: "plugin-tab", "aria-pressed": String(id === filter), dataset: { filter: id }, text: label, on: { click: () => show(id) } }));
  const add = h("button", { type: "button", class: "primary plugin-add", "aria-haspopup": "menu", "aria-expanded": "false", on: { click: () => openMenu(add, addItems(), { placement: "bottom", label: "Thêm plugin" }) } }, "Thêm", icon("chevronDown"));

  function show(id) {
    filter = id;
    tabs.forEach((tab) => tab.setAttribute("aria-pressed", String(tab.dataset.filter === id)));
    draw();
  }

  function addItems() {
    const view = google ? googleView(google.status, google.failure) : null;
    return [
      view?.canConnect ? { label: view.canDisconnect ? "Kết nối lại Google" : "Kết nối Google", description: "Một lần đăng nhập cho cả sáu dịch vụ", icon: "plug", disabled: busy, onSelect: () => (desktop() ? openGoogle(null) : connect()) } : null,
      { label: "Tạo skill", description: "Hướng dẫn riêng, gọi bằng /tên-skill", icon: "skills", onSelect: () => newSkill() },
      { label: "Thêm MCP server", description: "Cho Aevra đọc kho git hoặc thư mục", icon: "folder", onSelect: () => openGuide() },
    ];
  }

  // --- actions ---

  /** The Back button leaves the page under its dialogs, so they go too, the top one first. */
  const leave = () => [...document.querySelectorAll(".overlay .dialog-head button")].reverse().forEach((button) => button.click());

  async function withDialog(show) {
    if (!dialogs) window.addEventListener("hashchange", leave);
    dialogs += 1;
    try {
      return await show();
    } finally {
      dialogs -= 1;
      if (!dialogs) window.removeEventListener("hashchange", leave);
    }
  }

  const ask = (question) => withDialog(() => confirm(question));

  function say(text, tone = "muted") {
    notice = text ? { text, tone } : null;
    draw();
  }

  /** The data-focus key of the control that has the focus inside the list, or null. */
  const focusedKey = () => (list.contains(document.activeElement) ? document.activeElement.dataset.focus : null);

  async function connect() {
    const key = focusedKey();
    if (busy || !await confirmGoogleLogin(ask) || !current()) return;
    busy = true;
    say("Đang mở trang đăng nhập của Google…");
    try {
      await connectGoogle(navigate ? { navigate } : { navigate: (url) => window.location.assign(url) });
    } catch (error) {
      say(error?.code === "session_required" ? "" : describe(error), "error");
    } finally {
      busy = false;
      if (current()) {
        draw();
        // The button was disabled meanwhile, which drops its focus.
        focusKey(key);
      }
    }
  }

  /** Show one step of a disconnect; its end is told by a toast once this page is gone. */
  function progress(text, tone, working) {
    busy = working;
    if (current()) say(text, tone);
    else if (text && !working) notify(text, tone === "error" ? "error" : "info");
  }

  async function disconnect() {
    if (busy) return;
    try {
      if (!await disconnectGoogle(ask, () => progress("Đang ngắt kết nối…", "muted", true))) return;
    } catch (error) {
      progress(error?.code === "session_required" ? "" : describe(error), "error", false);
      return;
    }
    progress(DISCONNECTED_TEXT, "muted", false);
    if (current()) await readGoogle();
  }

  /** Open one detail as a dialog; the focus then returns to its row, which may have been drawn again. */
  async function openDetail(key, title, body, actions = []) {
    const choice = await withDialog(() => openDialog({ title, body, wide: true, actions: [...actions, { label: "Đóng", value: null }] }));
    if (choice) return go(choice);
    if (current()) focusKey(key);
    return undefined;
  }

  function head(entry) {
    return h("div", { class: "plugin-detail-head" }, pluginIcon(entry.icon), h("div", {},
      entry.text ? h("p", { text: entry.text }) : null,
      h("p", { class: "plugin-meta" }, entry.meta ? entry.meta.join(" · ") : "Có sẵn trong Aevra", entry.verified ? h("span", { class: "plugin-official" }, verifiedMark(entry.verified), "API chính thức của Google") : null)));
  }

  function openGoogle(entry) {
    const host = h("div", { class: "plugin-google" });
    const body = h("div", { class: "plugin-detail" }, entry ? head(entry) : null, host);
    let open = true;
    renderGoogleConnector(host, () => open && current(), {
      confirm: ask,
      ...(navigate ? { navigate } : {}),
      desktop,
      service: entry?.service || null,
      loaded: google,
      onLoad: (answer) => { google = answer; draw(); },
      onProgress: progress,
    });
    return openDetail(entry?.key, entry?.name || "Google", body).finally(() => { open = false; });
  }

  function openBuiltin(entry) {
    return openDetail(entry.key, entry.name, h("div", { class: "plugin-detail" },
      head(entry),
      h("p", { class: "plugin-facts" }, h("span", { class: "badge connection-state", dataset: { tone: entry.state.tone }, text: entry.state.label })),
      entry.why ? h("p", { text: entry.why }) : null,
      entry.note ? h("p", { class: "muted", text: entry.note }) : null,
      entry.more.map((text) => h("p", { class: "muted", text })),
      entry.usage.length ? [h("h3", { text: "Cách dùng" }), h("ul", { class: "facts plugin-usage" }, entry.usage.map(([command, text]) => h("li", {}, h("code", { text: command }), h("span", { class: "muted", text }))))] : null,
      entry.plain ? h("p", { class: "muted", text: "Bạn cũng có thể yêu cầu bằng lời bình thường, không cần gõ lệnh." }) : null),
    entry.go ? [{ label: entry.go[0], value: entry.go[1] }] : []);
  }

  const newSkill = () => {
    createSkillNext();
    go("#/panel/skills");
  };

  const openGuide = (key) => openDetail(key, "Thêm MCP server", mcpGuide(mcp?.note?.kind === "none" ? mcp.note.text : "", status.profile || "core"));

  function open(entry) {
    if (entry.kind === "google") return openGoogle(entry);
    if (entry.kind === "builtin") return openBuiltin(entry);
    if (entry.kind === "mcp-add") return openGuide(entry.key);
    if (entry.kind === "mcp") return openDetail(entry.key, entry.name, h("div", { class: "plugin-detail" }, head(entry), serverDetail(entry.view, entry.reason)));
    if (entry.kind === "mcp-note") return openDetail(entry.key, entry.name, h("div", { class: "plugin-detail" }, head(entry)));
    openSkillNext(entry.row.scope, entry.row.name);
    return go("#/panel/skills");
  }

  async function copyPath(path) {
    try {
      await navigator.clipboard.writeText(path);
      notify("Đã sao chép.");
    } catch {
      notify("Không sao chép được.", "error");
    }
  }

  function menuItems(entry) {
    const items = [{ label: "Xem chi tiết", icon: "eye", onSelect: () => open(entry) }];
    if (entry.kind === "google") {
      if (entry.connect) items.push({ label: entry.connect, icon: "refresh", disabled: busy, onSelect: () => (desktop() ? open(entry) : connect()) });
      if (entry.canDisconnect) items.push({ separator: true }, { label: "Ngắt kết nối", description: "Ngắt cả sáu dịch vụ Google", icon: "logout", danger: true, disabled: busy, onSelect: () => disconnect() });
    } else {
      if (entry.path) items.push({ label: "Sao chép đường dẫn", icon: "copy", onSelect: () => copyPath(entry.path) });
      items.push({ label: "Cách thêm hoặc gỡ", icon: "folder", onSelect: () => openGuide(entry.key) });
    }
    return items;
  }

  // --- drawing ---

  function stateNode(entry) {
    return h("span", { class: "plugin-state", dataset: { tone: entry.state.tone } }, h("span", { class: "plugin-dot", "aria-hidden": "true" }), entry.state.label);
  }

  function item(entry, { row = false } = {}) {
    const about = `plugin-about-${entry.key.replace(/[^\w-]/g, "-")}`;
    const opener = h("button", { type: "button", class: "plugin-open", "aria-describedby": about, "aria-haspopup": entry.kind === "skill" ? null : "dialog", dataset: { focus: entry.key }, text: entry.name, on: { click: () => open(entry) } });
    const meta = [...(entry.meta || []), ...(row && Number.isInteger(entry.count) ? [`${entry.count} công cụ`] : [])];
    const button = (suffix, text, run, extra = {}) => h("button", { type: "button", class: "secondary plugin-action", dataset: { focus: `${entry.key}:${suffix}` }, text, on: { click: run }, ...extra });
    let action = null;
    if (entry.connect && !row) action = button("connect", entry.connect, () => (desktop() ? open(entry) : connect()), { disabled: busy, "aria-label": `${entry.connect} ${entry.name}` });
    else if (entry.kind === "mcp-add") action = button("add", "Cách thêm", () => openGuide(entry.key), { "aria-label": "Cách thêm MCP server" });
    else if (entry.retry) action = button("retry", "Thử lại", () => readMcp());
    const more = row && entry.kind !== "mcp-note" ? h("button", { type: "button", class: "icon-button plugin-more", title: "Thao tác", "aria-label": `Thao tác với ${entry.name}`, "aria-haspopup": "menu", dataset: { focus: `${entry.key}:more` }, on: { click: () => openMenu(more, menuItems(entry), { placement: "bottom" }) } }, icon("more")) : null;
    return h("li", { class: `plugin-item${row ? " plugin-row" : " plugin-card"}`, dataset: { key: entry.key, kind: entry.kind, tone: entry.state.tone } },
      pluginIcon(entry.icon),
      h("div", { class: "plugin-main" },
        h("div", { class: "plugin-name" }, opener, entry.verified ? verifiedMark(entry.verified) : null),
        h("div", { id: about, class: "plugin-about" },
          entry.text && (!row || entry.kind === "mcp-note") ? h("p", { class: "plugin-text", text: entry.text }) : null,
          h("p", { class: "plugin-meta" }, meta.length ? h("span", { text: meta.join(" · ") }) : null, row && entry.path ? h("code", { text: entry.path }) : null, stateNode(entry), entry.why ? h("span", { class: "plugin-why", text: entry.why }) : null))),
      row || action ? h("div", { class: "plugin-side" }, row ? stateNode(entry) : null, action, more) : null);
  }

  function skeleton(rows) {
    return h("ul", { class: "plugin-list plugin-loading", "aria-hidden": "true" }, Array.from({ length: rows }, () => h("li", { class: "plugin-item plugin-row" }, h("span", { class: "plugin-blank" }), h("div", { class: "plugin-main" }, h("span", { class: "plugin-blank-line" }), h("span", { class: "plugin-blank-line short" })))));
  }

  function section(id, title, { hint = "", block = null, rows = null, row = false, all = null, aside = null, empty = null } = {}) {
    const limit = filter === "all" && !query && all ? PREVIEW_ROWS : Infinity;
    const shown = rows?.slice(0, limit) || [];
    const link = rows && rows.length > shown.length ? h("button", { type: "button", class: "plugin-all", dataset: { focus: `all:${id}` }, on: { click: () => { show(all); tabs.find((tab) => tab.dataset.filter === all).focus(); } } }, `Xem tất cả ${rows.length}`, icon("chevronRight")) : aside;
    return h("section", { class: "plugin-section", dataset: { section: id }, "aria-labelledby": `plugin-section-${id}` },
      h("header", { class: "plugin-section-head" }, h("h2", { id: `plugin-section-${id}`, text: title }), link),
      hint ? h("p", { class: "muted plugin-hint", text: hint }) : null,
      block,
      rows === null ? [h("p", { class: "visually-hidden", text: "Đang tải…" }), skeleton(row ? 3 : 2)] : null,
      shown.length ? h("ul", { class: `plugin-list${row ? "" : " plugin-grid"}` }, shown.map((entry) => item(entry, { row }))) : rows ? empty : null);
  }

  /** A reauth hits all six rows at once, so one line above them carries the one button. */
  function reauthNotice() {
    const view = google && googleView(google.status, google.failure);
    if (view?.state !== "reauth") return null;
    return h("div", { class: "plugin-notice", dataset: { tone: "warn" } },
      h("p", { text: desktop() ? DESKTOP_CONNECT_TEXT : view.text }),
      desktop()
        ? h("button", { type: "button", class: "secondary plugin-action", dataset: { focus: "google:retry" }, text: "Thử lại", on: { click: () => retryGoogle() } })
        : h("button", { type: "button", class: "primary plugin-action", disabled: busy, dataset: { focus: "google:connect" }, text: "Kết nối lại", on: { click: () => connect() } }));
  }

  function googleError() {
    const view = google && googleView(google.status, google.failure);
    return view?.state === "error" ? `Không đọc được trạng thái kết nối Google. ${view.text}` : "";
  }

  /** What stands for the owner's plugins when there is none: only what is known, and a step that exists here. */
  function noConnections() {
    const view = googleView(google.status, google.failure);
    if (view.state === "error") return "Chưa biết tài khoản Google đã kết nối hay chưa; xem lý do bên dưới. Ngoài ra chưa có kết nối nào.";
    if (!view.canConnect) return "Chưa có kết nối nào. Bấm Thêm để xem cách thêm một MCP server.";
    if (desktop()) return "Chưa có kết nối nào. Xem cách kết nối ở từng dịch vụ bên dưới hoặc bấm Thêm.";
    return "Chưa có kết nối nào. Hãy kết nối một dịch vụ bên dưới hoặc bấm Thêm.";
  }

  /** Why the Google cards cannot be used or connected here, above the cards; null when nothing stands in the way. */
  function googleNotice() {
    if (!google) return null;
    const view = googleView(google.status, google.failure);
    if (view.canConnect && view.state !== "reauth" && desktop()) {
      return h("div", { class: "plugin-notice" }, h("p", { text: DESKTOP_CONNECT_TEXT }),
        h("button", { type: "button", class: "secondary plugin-action", dataset: { focus: "google:retry" }, text: "Thử lại", on: { click: () => retryGoogle() } }));
    }
    if (!["off", "disabled", "error"].includes(view.state)) return null;
    return h("div", { class: "plugin-notice", dataset: { tone: view.state === "error" ? "error" : "off" } },
      h("p", { text: googleError() || view.text }),
      view.retry ? h("button", { type: "button", class: "secondary plugin-action", dataset: { focus: "google:retry" }, text: "Thử lại", on: { click: () => retryGoogle() } }) : null);
  }

  function sections() {
    const wants = (name) => filter === "all" || filter === name;
    const fits = (rows) => (query ? rows.filter((entry) => matchesQuery(entry, query)) : rows);
    const out = [];
    let found = 0;
    const put = (id, title, rows, options) => {
      const matched = rows && fits(rows);
      found += matched?.length || 0;
      // While searching only sections with a match stay; one still loading may yet have some.
      if (!query || !rows || matched.length) out.push(section(id, title, { ...options, rows: matched }));
    };
    if (wants("connections")) {
      const services = google && googleEntries(google, { desktop: desktop() });
      const servers = mcp && mcpEntries(mcp);
      const ready = Boolean(services && servers);
      put("mine", "Plugin của bạn", ready ? [...services, ...servers].filter((entry) => entry.mine) : null, { row: true, block: reauthNotice(), empty: ready ? h("p", { class: "muted plugin-empty", text: noConnections() }) : null });
      const others = ready ? [...services, ...servers].filter((entry) => !entry.mine) : null;
      if (!others || others.length) {
        // The words about Google stand only above Google cards, also while a search narrows them.
        const cards = others ? fits(others).filter((entry) => entry.kind === "google") : [];
        const waiting = cards.some((entry) => entry.connect);
        const block = cards.length ? googleNotice() : null;
        put("available", "Có thể kết nối", others, { hint: !waiting ? "" : desktop() ? SHARED_LOGIN_HINT_DESKTOP : SHARED_LOGIN_HINT, block });
      }
    }
    if (wants("builtin")) put("builtin", "Có sẵn trong Aevra", builtinEntries(status, { local }), { all: "builtin" });
    if (wants("skills")) {
      const open = h("button", { type: "button", class: "plugin-all", dataset: { focus: "all:skills-panel" }, on: { click: () => go("#/panel/skills") } }, "Mở Skills", icon("chevronRight"));
      const rows = skills && skillEntries(skills.rows);
      put("skills", "Skills", rows, { all: "skills", aside: open, empty: skills?.error
        ? h("div", { class: "plugin-notice", dataset: { tone: "error" } }, h("p", { text: skills.error }), h("button", { type: "button", class: "secondary plugin-action", dataset: { focus: "skills:retry" }, text: "Thử lại", on: { click: () => { alarm.textContent = ""; readSkills(); } } }))
        : h("div", { class: "plugin-empty" }, h("p", { class: "muted", text: "Bạn chưa có skill nào. Skill là hướng dẫn riêng bạn viết cho một kiểu việc, gọi trong chat bằng /tên-skill." }), h("button", { type: "button", class: "secondary plugin-action", dataset: { focus: "skills:new" }, text: "Tạo skill", on: { click: () => newSkill() } })) });
    }
    return { out, found };
  }

  /** Focus the control with this key. When it is gone, its own entry takes the focus, or else the first control of its kind. */
  function focusKey(key) {
    if (!key) return;
    const controls = [...list.querySelectorAll("[data-focus]")];
    const entry = key.replace(/:[^:]+$/, "");
    const kind = key.split(":")[0].replace(/s$/, "");
    const target = controls.find((node) => node.dataset.focus === key) || controls.find((node) => node.dataset.focus === entry) || controls.find((node) => node.dataset.focus.startsWith(kind));
    target?.focus();
  }

  function tell(node, text) {
    if (node.textContent !== text) node.textContent = text;
  }

  function draw() {
    if (!current()) return;
    const key = focusedKey();
    const { out, found } = sections();
    const waiting = !google || !mcp || !skills;
    const nothing = query && !found && !waiting;
    // With a filter on, only that tab was searched, and the words say so.
    const where = filter === "all" ? "" : ` trong mục ${FILTERS.find(([id]) => id === filter)[1]}`;
    const failed = notice?.tone === "error";
    tell(count, query && !waiting ? (found ? `Tìm thấy ${found} plugin${where}` : `Không tìm thấy plugin nào${where}`) : notice && !failed ? notice.text : waiting ? "Đang tải…" : "");
    tell(alarm, [failed ? notice.text : "", googleError(), skills?.error || ""].filter(Boolean).join(" "));
    list.replaceChildren(...[
      notice ? h("p", { class: "plugin-notice", dataset: { tone: notice.tone }, text: notice.text }) : null,
      ...(nothing ? [h("div", { class: "plugin-none" }, icon("search"), h("p", { text: `Không có plugin nào khớp “${query}”${where}.` }), h("div", { class: "button-row" },
        where ? h("button", { type: "button", class: "secondary", dataset: { search: "everywhere" }, text: "Tìm trong tất cả", on: { click: () => { show("all"); search.focus(); } } }) : null,
        h("button", { type: "button", class: "secondary", dataset: { search: "clear" }, text: "Xóa tìm kiếm", on: { click: () => { search.value = ""; query = ""; draw(); search.focus(); } } })))] : out),
    ].filter(Boolean));
    focusKey(key);
  }

  // --- loading ---

  async function readGoogle() {
    const answer = await loadGoogle();
    if (!answer) return;
    google = answer;
    draw();
  }

  /** Read the Google state again; the page stays as it is meanwhile, so the button keeps its focus. */
  async function retryGoogle() {
    if (busy) return;
    busy = true;
    say("Đang đọc lại trạng thái kết nối Google…");
    // Emptied, so the same failure is told again.
    alarm.textContent = "";
    const answer = await loadGoogle();
    busy = false;
    if (answer) google = answer;
    say("");
  }

  /** /status again after Settings closed: what it switches (internet, memory) shows on this page. */
  async function readStatus() {
    try {
      status = await api("/status");
    } catch {
      return;
    }
    draw();
  }

  /** Settings is a dialog of the app, which makes the app inert; dialogs of this page change nothing in /status. */
  function watchSettings() {
    const app = document.getElementById("app");
    if (!app) return;
    const observer = new MutationObserver(() => {
      if (!current()) observer.disconnect();
      else if (!app.inert && !dialogs) readStatus();
    });
    observer.observe(app, { attributes: true, attributeFilter: ["inert"] });
  }

  async function readMcp() {
    const answer = await loadMcpServers(status.mcp);
    if (!answer) return;
    mcp = answer;
    draw();
  }

  async function readSkills() {
    try {
      const rows = await api("/skills", { cache: "no-store" });
      skills = { rows, error: "" };
    } catch (error) {
      if (error?.code === "session_required") return;
      skills = { rows: [], error: describe(error) };
    }
    draw();
  }

  root.replaceChildren(h("div", { class: "plugins" },
    h("div", { class: "plugin-toolbar" },
      h("label", { class: "plugin-search-box" }, icon("search"), search),
      h("div", { class: "plugin-tabs", role: "group", "aria-label": "Lọc plugin" }, tabs),
      add),
    count,
    alarm,
    list,
    h("p", { class: "muted plugin-footer" }, "Model, chuyển stack và trạng thái chi tiết của máy chủ nằm trong Cài đặt. ",
      h("button", { class: "chip-action", type: "button", dataset: { action: "open-settings", section: "model" }, text: "Model và context" }), " ",
      h("button", { class: "chip-action", type: "button", dataset: { action: "open-settings", section: "server" }, text: "Năng lực máy chủ" }))));
  draw();
  watchSettings();
  await Promise.all([readGoogle(), readMcp(), readSkills()]);
}
