/** Workspace panels: context, memory, skills, runs/jobs and connections. */
import { API, ApiError, api, describe, post, remove } from "../api.js";
import { serviceReason } from "../capabilities.js";
import { panelErrorText } from "../codes.js";
import { esc, renderMarkdown } from "../markdown.js";
import { PRESETS, isUuid, settings, updateSettings } from "../settings.js";
import { recordingName, sizeText } from "../limits.js";
import { formatTime } from "../memory.js";
import { syncOn } from "../sync.js";
import { renderGoogleConnector } from "./connectors_panel.js";
import { renderMcpConnections } from "./mcp_connections.js";
import { closeContextPanel, contextPanelChanged, renderContextPanel } from "./context_panel.js";
import { confirmDialog, dialog, h, toast } from "./dom.js";
import { closeMemoryPanel, memoryPanelChanged, renderMemoryPanel } from "./memory_panel.js";
import { closeSkillsPanel, renderSkillsPanel } from "./skills_panel.js";

const TERMINAL = new Set(["succeeded", "failed", "cancelled", "interrupted"]);
export const PANELS = {
  context: ["Context", "Context của hội thoại đang mở: token theo từng loại và tự động tóm tắt"],
  memory: ["Memory", "Bộ nhớ của Aevra, tóm tắt và hướng dẫn tùy chỉnh"],
  skills: ["Skills", "Skill SKILL.md của bạn và của workspace; gọi bằng /tên-skill"],
  runs: ["Runs / Jobs", "Task chỉ-đọc chạy nền và job tạo ảnh/video"],
  connectors: ["Kết nối", "Các dịch vụ và nguồn dữ liệu Aevra dùng được trong chat"],
};
/** Old panel names that still open their current panel (a saved #/panel/hooks link). */
export const PANEL_ALIASES = { hooks: "connectors" };

let ticket = 0;
let refreshTimer = null;
const runStates = new Map();
let active = null;

function short(value) {
  return esc(String(value ?? "").slice(0, 8));
}

function bytes(value) {
  const number = Number(value) || 0;
  return number < 1024 ? `${number} B` : `${(number / 1024).toFixed(1)} KB`;
}

function duration(seconds) {
  const value = Math.max(0, Number(seconds) || 0);
  return value < 60 ? `${value} giây` : `${Math.round(value / 60)} phút`;
}

function card(title, body) {
  return `<article class="card"><h2>${esc(title)}</h2>${body}</article>`;
}

function empty(text) {
  return `<p class="muted">${esc(text)}</p>`;
}

function badge(value) {
  return `<span class="badge" data-state="${esc(value)}">${esc(value)}</span>`;
}

function workspaceField(id) {
  return `<label class="field"><span>Workspace ID</span><input id="${id}" type="text" autocomplete="off" spellcheck="false" placeholder="UUID của workspace" value="${esc(settings.workspace)}"></label>`;
}

function readWorkspace(root, id) {
  const value = root.querySelector(`#${id}`).value.trim();
  if (!isUuid(value)) throw new ApiError("invalid_workspace_id", 0);
  updateSettings({ workspace: value });
  return value;
}

function archiveRow(archive) {
  return `<li class="row"><div class="row-main"><strong>${short(archive.id)}</strong><span class="muted">${bytes(archive.bytes)} · hết hạn sau ${duration(archive.expires_in_seconds)}</span></div><div class="actions"><button class="secondary" type="button" data-action="archive-view" data-id="${esc(archive.id)}">Xem</button><button class="danger" type="button" data-action="archive-delete" data-id="${esc(archive.id)}">Xóa</button></div><div class="detail" data-detail="${esc(archive.id)}" hidden></div></li>`;
}

function payloadHtml(payload) {
  const turns = Array.isArray(payload?.turns) ? payload.turns.flatMap((turn) => (Array.isArray(turn?.messages) ? turn.messages : [])) : null;
  const messages = turns || (Array.isArray(payload) ? payload : Array.isArray(payload?.messages) ? payload.messages : null);
  if (!messages) return `<pre class="raw">${esc(JSON.stringify(payload, null, 2))}</pre>`;
  return `<ol class="transcript">${messages.map((message) => `<li><span class="chip">${esc(message?.role ?? "?")}</span><div>${esc(typeof message?.content === "string" ? message.content : JSON.stringify(message?.content))}</div></li>`).join("")}</ol>`;
}

// The HAR-009 experiment group stays where the owner left it (open or closed) across re-renders.
let experimentOpen = false;

/**
 * The ADR-187/189 archive, session memory and summary cache cards, moved unchanged into a collapsed
 * group at the bottom of the Context panel (ADR-208 §6.1 item 9). Its buttons keep their
 * data-action names, so handlePanelAction still serves them.
 */
function experimentGroup(current) {
  const host = h("div", { class: "ctx-experiment-body", "aria-busy": "true" }, h("p", { class: "muted", role: "status", text: "Đang tải…" }));
  const group = h("details", { class: "card ctx-experiment", open: experimentOpen },
    h("summary", {}, h("span", { text: "Thí nghiệm HAR-009: archive và summary cache" })),
    h("p", { class: "muted", text: "Chỉ dùng với chính sách lịch sử trong Cài đặt › Nâng cao. " }, h("button", { class: "chip-action", type: "button", dataset: { action: "open-settings", section: "advanced" }, text: "Mở Cài đặt › Nâng cao" })),
    host);
  group.addEventListener("toggle", () => { experimentOpen = group.open; });
  Promise.all([api("/context/archives"), api("/status").catch(() => ({}))]).then(([archives, status]) => {
    if (!current()) return;
    host.removeAttribute("aria-busy");
    const hint = settings.history === "extractive-compact"
      ? "Chưa có archive. Archive được tạo khi hội thoại gần chạm giới hạn context và phần cũ bị rút gọn."
      : "Chưa có archive. Chỉ chính sách lịch sử Extractive compact (trong Cài đặt › Nâng cao) lưu phần hội thoại bị rút gọn tại đây.";
    host.innerHTML = card("Context archives", archives.length ? `<ul class="rows">${archives.map(archiveRow).join("")}</ul>` : empty(hint))
      + card("Bộ nhớ phiên", `<p class="muted">Archive và summary nằm trong RAM của tiến trình web và tự hết hạn.</p><ul class="facts"><li><span>Context archives</span><strong>${archives.length}</strong></li><li><span>Lưu lịch sử run</span><strong>${esc(status.persistence ?? "?")}</strong></li><li><span>Lưu kết quả thô</span><strong>${status.raw_results_persisted ? "có" : "không"}</strong></li><li><span>Archive</span><strong>${esc(status.context_archive ?? "?")}</strong></li><li><span>Summary phần bị cắt</span><strong>${esc(status.context_evicted_summary ?? "?")}</strong></li></ul>`)
      + card("Summary cache", `<p class="muted">Tóm tắt các lượt bị rút gọn được cache trong RAM của tiến trình web.</p><p><button class="danger" type="button" data-action="purge-summaries">Xóa summary cache</button></p><p class="result" data-result="purge" role="status"></p>`)
      + card("Lịch sử hội thoại", empty(`Hội thoại nằm trong IndexedDB của trình duyệt trên thiết bị này${syncOn() ? " và trên máy chủ Aevra của bạn" : ""}; xuất, nhập hoặc xóa trong Cài đặt › Dữ liệu.`));
  }).catch((error) => {
    if (error?.code === "session_required" || !current()) return;
    host.removeAttribute("aria-busy");
    host.innerHTML = `<p class="error" role="alert">${esc(describe(error))}</p>`;
  });
  return group;
}

/** The per-conversation Context panel (ADR-208); the archive experiment sits collapsed below it. */
async function renderContext(root, current) {
  renderContextPanel(root, current, undefined, { experiment: experimentGroup(current) });
}

/** Memory (ADR-207): the harness store's row from /status, with the PostgreSQL service as a diagnostic. */
async function renderMemory(root, current) {
  const status = await api("/status").catch((error) => {
    if (error?.code === "session_required") throw error;
    return {};
  });
  if (!current()) return;
  await renderMemoryPanel(root, current, {
    memoryRow: serviceReason("memory", status.memory),
    memoryStatus: status.memory,
    rowFor: (memory) => serviceReason("memory", memory),
    serviceRow: serviceReason("memory_service", status.memory_service),
    workspaceId: settings.workspace,
  });
}

/** Reload the Memory panel in place after a memory change from chat or the feed. */
export function refreshMemoryViews() {
  if (active === "memory") memoryPanelChanged();
}

/** SKILL.md skills (ADR-210 §5.8); the legacy JSON review and install UI is gone (CLI only). */
async function renderSkills(root, current) {
  await renderSkillsPanel(root, current, { workspaceId: isUuid(settings.workspace) ? settings.workspace : "" });
}

function runRow(run) {
  const running = !TERMINAL.has(run.state);
  const actions = `<button class="secondary" type="button" data-action="run-view" data-id="${esc(run.id)}">Chi tiết</button>${running ? `<button class="secondary" type="button" data-action="run-cancel" data-id="${esc(run.id)}">Hủy</button>` : `<button class="danger" type="button" data-action="run-remove" data-id="${esc(run.id)}">Xóa</button>`}`;
  return `<li class="row"><div class="row-main"><strong>Run ${short(run.id)}</strong>${badge(run.state)}<span class="muted">workspace ${short(run.workspace_id)} · ${(run.events || []).length} sự kiện</span></div><div class="actions">${actions}</div><div class="detail" data-detail="${esc(run.id)}" hidden></div></li>`;
}

function generationRow(job) {
  const id = esc(job.id);
  const running = !TERMINAL.has(job.state);
  const download = job.state !== "succeeded" ? "" : `<a class="button secondary" href="${API}/generations/${encodeURIComponent(job.id)}/artifact" download>Tải artifact</a>`;
  const actions = running ? `<button class="secondary" type="button" data-action="generation-cancel" data-id="${id}">Hủy</button>` : `<button class="danger" type="button" data-action="generation-remove" data-id="${id}">Xóa</button>`;
  return `<li class="row"><div class="row-main"><strong>${esc(job.kind || "generation")} ${short(job.id)}</strong>${badge(job.state)}</div><div class="actions">${download}${actions}</div></li>`;
}

function runDetail(run) {
  const answer = run.result?.choices?.[0]?.message?.content;
  const events = `<ol class="events">${(run.events || []).map((event) => `<li>${badge(event.state)}</li>`).join("")}</ol>`;
  const result = typeof answer === "string" ? `<div class="md">${renderMarkdown(answer)}</div>` : run.result_available === false ? empty("Chưa có kết quả.") : `<pre class="raw">${esc(JSON.stringify(run.result ?? null, null, 2))}</pre>`;
  return `${events}${result}`;
}

let runStatus = null;
async function renderRuns(root, current) {
  runStatus = await api("/status").catch(() => runStatus);
  if (!current()) return;
  root.innerHTML = card("Tạo run", `<form data-form="run" class="stack">${workspaceField("run-workspace")}<label class="field"><span>Yêu cầu</span><textarea id="run-task" rows="3" placeholder="Ví dụ: Giải thích cấu trúc module apps/harness"></textarea></label><label class="field"><span>Preset</span><select id="run-preset">${PRESETS.map(([value, label]) => `<option value="${esc(value)}"${value === settings.preset ? " selected" : ""}>${esc(label)}</option>`).join("")}</select></label><div><button class="primary" type="submit">Chạy</button></div><p class="result" data-result="run" role="status"></p></form>`) + `<div data-host="runs"></div>`;
  root.querySelector("[data-form='run']").addEventListener("submit", async (event) => {
    event.preventDefault();
    const result = root.querySelector("[data-result='run']");
    try {
      const workspace = readWorkspace(root, "run-workspace");
      const task = root.querySelector("#run-task").value;
      if (!task.trim()) throw new ApiError("invalid_request", 0);
      await post("/runs", { workspace_id: workspace, task, preset: root.querySelector("#run-preset").value, context_strategy: settings.strategy });
      root.querySelector("#run-task").value = "";
      result.textContent = "Đã tạo run.";
      await refreshRuns(root);
    } catch (error) {
      if (error.code !== "session_required") result.textContent = describe(error);
    }
  });
  await refreshRuns(root);
}

function scheduleRuns(root, delay) {
  clearTimeout(refreshTimer);
  refreshTimer = setTimeout(() => {
    if (active !== "runs") return;
    refreshRuns(root).catch((error) => {
      const host = root.querySelector("[data-host='runs']");
      if (error.code === "session_required" || !host || active !== "runs") return;
      host.querySelector(".stale")?.remove();
      host.insertAdjacentHTML("afterbegin", `<p class="error stale" role="alert">Không làm mới được danh sách: ${esc(describe(error))}. Đang thử lại…</p>`);
      scheduleRuns(root, 5000);
    });
  }, delay);
}

async function refreshRuns(root) {
  clearTimeout(refreshTimer);
  const [runs, generations] = await Promise.all([api("/runs"), api("/generations")]);
  const host = root.querySelector("[data-host='runs']");
  if (!host || active !== "runs") return;
  const open = new Map([...host.querySelectorAll(".detail:not([hidden])")].map((node) => [node.dataset.detail, node.innerHTML]));
  const generationNote = runStatus && !runStatus.image_generation && !runStatus.video_generation ? empty("Máy chủ chưa bật backend tạo ảnh/video.") : "";
  host.innerHTML = card("Runs", runs.length ? `<ul class="rows">${runs.map(runRow).join("")}</ul>` : empty("Chưa có run nào."))
    + card("Generations", (generations.length ? `<ul class="rows">${generations.map(generationRow).join("")}</ul>` : empty("Chưa có generation nào.")) + generationNote);
  const states = new Map(runs.map((run) => [run.id, run.state]));
  open.forEach((html, id) => {
    const node = host.querySelector(`[data-detail="${CSS.escape(id)}"]`);
    if (!node) return;
    node.hidden = false;
    node.innerHTML = html;
    if (states.has(id) && runStates.get(id) !== states.get(id)) {
      api(`/runs/${encodeURIComponent(id)}`).then((run) => { if (node.isConnected) node.innerHTML = runDetail(run); }).catch(() => {});
    }
  });
  runStates.clear();
  states.forEach((value, key) => runStates.set(key, value));
  if ([...runs, ...generations].some((item) => !TERMINAL.has(item.state))) scheduleRuns(root, 2000);
}

/**
 * One list of connections: each Google connector and MCP server is a collapsible row with its status,
 * scope and tools (built with h() in connectors_panel.js and mcp_connections.js). Plugins and hooks
 * get rows once they exist; the model and server capabilities live in Settings.
 */
async function renderConnectors(root, current) {
  const status = await api("/status");
  if (!current()) return;
  root.innerHTML = `<p class="muted connections-intro">Dịch vụ và nguồn dữ liệu Aevra dùng được trong chat. Mở từng mục để xem phạm vi và công cụ.</p>`
    + `<div class="connections"><div data-host="connector-google"><p class="muted" role="status">Đang tải…</p></div><div data-host="connector-mcp"><p class="muted" role="status">Đang tải…</p></div></div>`
    + `<p class="muted connections-footer">Model, chuyển stack và các dịch vụ khác nằm trong Cài đặt. <button class="chip-action" type="button" data-action="open-settings" data-section="model">Model và context</button> <button class="chip-action" type="button" data-action="open-settings" data-section="server">Năng lực máy chủ</button></p>`;
  const google = root.querySelector("[data-host='connector-google']");
  const mcp = root.querySelector("[data-host='connector-mcp']");
  await Promise.all([
    google ? renderGoogleConnector(google, current) : null,
    mcp ? renderMcpConnections(mcp, status.mcp, current) : null,
  ]);
}

const RENDERERS = { context: renderContext, memory: renderMemory, skills: renderSkills, runs: renderRuns, connectors: renderConnectors };

/** Update the parts of an open panel that show settings, in place so focus and other content stay put. */
export function refreshSettingsViews(name) {
  if (name !== active) return;
  if (name === "context") contextPanelChanged();
}

export function stopPanels() {
  active = null;
  closeMemoryPanel();
  closeContextPanel();
  closeSkillsPanel();
  ticket += 1;
  clearTimeout(refreshTimer);
}

export async function renderPanel(name, root) {
  active = name;
  if (name !== "context") closeContextPanel();
  if (name !== "skills") closeSkillsPanel();
  const mine = ++ticket;
  const current = () => mine === ticket;
  clearTimeout(refreshTimer);
  root.innerHTML = `<div class="loading" role="status">Đang tải…</div>`;
  try {
    await RENDERERS[name](root, current);
  } catch (error) {
    if (error.code === "session_required" || !current()) return;
    root.innerHTML = card("Không tải được dữ liệu", `<p class="error" role="alert">${esc(describe(error))}</p><button class="secondary" type="button" data-action="reload">Thử lại</button>`);
  }
}

async function toggleDetail(root, id, loader) {
  const target = root.querySelector(`[data-detail="${CSS.escape(id)}"]`);
  if (!target) return;
  if (!target.hidden) {
    target.hidden = true;
    return;
  }
  target.hidden = false;
  target.innerHTML = `<p class="muted">Đang tải…</p>`;
  try {
    target.innerHTML = await loader();
  } catch (error) {
    if (error.code !== "session_required") target.innerHTML = `<p class="error" role="alert">${esc(describe(error))}</p>`;
  }
}

/** Run one panel action, then refresh; `refreshOnError` also refreshes after a refusal (a stale list). */
async function act(promise, refresh, { refreshOnError = false } = {}) {
  try {
    await promise;
  } catch (error) {
    if (error.code === "session_required") return;
    toast(panelErrorText(error, describe), "error");
    if (!refreshOnError) return;
  }
  try {
    await refresh();
  } catch (error) {
    if (error.code !== "session_required") toast(describe(error), "error");
  }
}

async function confirmThen(title, message, label, run) {
  if (await confirmDialog({ title, message, confirmLabel: label, danger: true })) return run();
  return undefined;
}

/**
 * The files the owner sent and Aevra keeps, with the room they and the files Aevra made take. A dialog of the
 * + menu, not a panel: the owner took the Files tab out of the sidebar (2026-12-17).
 */
export function showKeptFiles() {
  const host = h("div", { tabindex: "-1" }, h("p", { class: "muted", role: "status", text: "Đang tải…" }));
  async function load() {
    const { items, used_bytes: used, quota_bytes: quota } = await api("/files", { cache: "no-store" });
    // A file sent once more keeps the day it was first sent.
    items.sort((a, b) => Date.parse(b.last_used_at) - Date.parse(a.last_used_at));
    const rows = items.map((file) => {
      const name = recordingName(file.name) || file.name;
      const lastUsed = formatTime(file.last_used_at);
      const erase = () => confirmThen("Xóa tệp", `Xóa "${name}" khỏi máy chủ? Các hội thoại và dự án đang dùng tệp này sẽ không đọc được nó nữa. Không thể hoàn tác.`, "Xóa", async () => {
        await act(remove(`/files/${encodeURIComponent(file.id)}`), load, { refreshOnError: true });
        host.focus();
      });
      return h("li", { class: "row" },
        h("div", { class: "row-main" }, h("strong", { text: name }), h("span", { class: "muted", text: [sizeText(file.size), lastUsed ? `dùng lần cuối ${lastUsed}` : ""].filter(Boolean).join(" · ") })),
        h("div", { class: "actions" }, h("button", { class: "danger", type: "button", "aria-label": `Xóa tệp ${name}`, text: "Xóa", on: { click: erase } })));
    });
    host.replaceChildren(
      h("p", { text: `Đã dùng ${sizeText(used)}, còn trống ${sizeText(Math.max(0, quota - used))} trong ${sizeText(quota)}.` }),
      h("p", { class: "muted", text: "Tính cả tệp bạn gửi và tệp Aevra tạo ra. Khi hết chỗ, Aevra tự xóa tệp lâu không dùng nhất để nhận tệp mới." }),
      rows.length ? h("ul", { class: "rows" }, rows) : h("p", { class: "muted", text: "Chưa có tệp nào được giữ." }));
  }
  load().catch((error) => host.replaceChildren(h("p", { class: "error", role: "alert", text: describe(error) })));
  return dialog({ title: "Tệp đã gửi", body: host, wide: true, actions: [{ label: "Đóng", value: null }] });
}

/** Handle a click on a [data-action] button inside a panel. */
export async function handlePanelAction(button, root, { openSettings }) {
  const id = button.dataset.id;
  switch (button.dataset.action) {
    case "reload": return renderPanel(active, root);
    case "open-settings": return openSettings(button.dataset.section);
    case "archive-view":
      return toggleDetail(root, id, async () => payloadHtml((await api(`/context/archives/${encodeURIComponent(id)}`)).payload));
    case "archive-delete":
      return confirmThen("Xóa archive", "Xóa archive này khỏi bộ nhớ phiên? Không thể hoàn tác.", "Xóa", () => act(remove(`/context/archives/${encodeURIComponent(id)}`), () => renderPanel("context", root)));
    case "purge-summaries":
      return confirmThen("Xóa summary cache", "Xóa toàn bộ summary cache của phiên? Không thể hoàn tác.", "Xóa", async () => {
        const target = root.querySelector("[data-result='purge']");
        try {
          const result = await remove("/context/summaries");
          target.textContent = `Đã xóa ${result?.purged ?? 0} mục.`;
        } catch (error) {
          if (error.code !== "session_required") target.textContent = describe(error);
        }
      });
    case "run-view":
      return toggleDetail(root, id, async () => runDetail(await api(`/runs/${encodeURIComponent(id)}`)));
    case "run-cancel":
      return act(post(`/runs/${encodeURIComponent(id)}/cancel`), () => refreshRuns(root));
    case "run-remove":
      return confirmThen("Xóa run", "Xóa run và kết quả của nó? Không thể hoàn tác.", "Xóa", () => act(remove(`/runs/${encodeURIComponent(id)}`), () => refreshRuns(root)));
    case "generation-cancel":
      return act(post(`/generations/${encodeURIComponent(id)}/cancel`), () => refreshRuns(root), { refreshOnError: true });
    case "generation-remove":
      return confirmThen("Xóa generation", "Xóa generation và artifact? Không thể hoàn tác.", "Xóa", () => act(remove(`/generations/${encodeURIComponent(id)}`), () => refreshRuns(root), { refreshOnError: true }));
    default:
      return undefined;
  }
}
