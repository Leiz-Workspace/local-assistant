/** Workspace panels: context archives, memory, skills, runs/jobs, plugins/connectors and approvals. */
import { API, ApiError, api, describe, post, remove } from "../api.js";
import { serviceReason } from "../capabilities.js";
import { panelErrorText } from "../codes.js";
import { esc, renderMarkdown } from "../markdown.js";
import { PRESETS, isUuid, settings, updateSettings } from "../settings.js";
import { closeContextPanel, contextPanelChanged, renderContextPanel } from "./context_panel.js";
import { confirmDialog, h, toast } from "./dom.js";
import { closeMemoryPanel, memoryPanelChanged, renderMemoryPanel } from "./memory_panel.js";
import { closeFilesPanel, renderFilesPanel } from "./files_panel.js";

const TERMINAL = new Set(["succeeded", "failed", "cancelled", "interrupted"]);
export const PANELS = {
  context: ["Context", "Context của hội thoại đang mở: token theo từng loại và tự động tóm tắt"],
  memory: ["Memory", "Bộ nhớ của Aevra, tóm tắt và hướng dẫn tùy chỉnh"],
  files: ["Tệp và RAG", "Tệp đã giữ và trạng thái index để tra cứu"],
  skills: ["Skills", "Skill được owner review theo đúng hash trước khi cài"],
  runs: ["Runs / Jobs", "Task chỉ-đọc chạy nền và job tạo ảnh/video"],
  connectors: ["Plugins / Connectors", "Trạng thái thật của connector, MCP server, hooks và plugin"],
  approvals: ["Phê duyệt", "Phê duyệt hành động ghi và MCP"],
};
/** Old panel names that still open their current panel (a saved #/panel/hooks link). */
export const PANEL_ALIASES = { hooks: "connectors" };

let ticket = 0;
let refreshTimer = null;
let review = null;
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

function chips(values) {
  return (values || []).map((value) => `<span class="chip">${esc(value)}</span>`).join("");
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

async function renderApprovals() {
  const result = await api("/approvals");
  const rows = result?.approvals || [];
  if (!rows.length) return empty("Không có yêu cầu đang chờ phê duyệt.");
  return `<ul class="rows">${rows.map((row) => `<li class="row approval-card" data-approval="${esc(row.request_id)}"><div class="row-main"><strong>${esc(row.kind)}</strong>${badge(row.state)}<span class="muted">hết hạn sau ${duration(row.remaining_seconds)} · ${short(row.request_id)}</span></div><div class="actions"><button class="primary" type="button" data-action="approval-review" data-id="${esc(row.request_id)}">Xem</button></div><div class="detail" data-detail="${esc(row.request_id)}" hidden></div></li>`).join("")}</ul>`;
}

async function approvalDetail(root, id) {
  const review = await api(`/approvals/${encodeURIComponent(id)}`);
  const target = root.querySelector(`[data-detail="${CSS.escape(id)}"]`);
  if (!target) return;
  // Memory proposals are decided in the chat card or the Memory panel (ADR-207), not here.
  const approveButton = `<button class="primary" type="button" data-action="approval-decide" data-id="${esc(id)}" data-decision="approve">Duyệt</button>`;
  const rejectButton = `<button class="danger" type="button" data-action="approval-decide" data-id="${esc(id)}" data-decision="reject">Từ chối</button>`;
  target.innerHTML = `<pre class="raw">${esc(review.artifact)}</pre><p class="muted">${duration(review.remaining_seconds)} còn lại</p><div class="button-row">${approveButton}${rejectButton}</div>`;
  target.querySelectorAll("[data-action='approval-decide']").forEach((button) => button.dataset.digest = review.scope_digest);
  target.querySelectorAll("[data-action='approval-decide']").forEach((button) => button.dataset.nonce = review.review_nonce || "");
  target.hidden = false;
}

async function renderApprovalPanel(root, current) {
  const list = await renderApprovals();
  if (!current()) return;
  root.innerHTML = card("Phê duyệt", `<div data-host="approvals">${list}</div><p class="muted">Ghi đè, MCP và mạng sau nhiễm chỉ chạy sau một phê duyệt một lần của owner. Đề xuất ghi nhớ nằm trong mục Memory.</p>`);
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
      + card("Lịch sử hội thoại", empty("Hội thoại nằm trong IndexedDB của trình duyệt trên thiết bị này; xuất, nhập hoặc xóa trong Cài đặt › Dữ liệu."));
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

function skillRow(skill) {
  const key = `${skill.installation_id}|${skill.workspace_id}`;
  return `<li class="row"><div class="row-main"><strong>${esc(skill.id)}@${esc(skill.version)}</strong><span class="muted">workspace ${short(skill.workspace_id)} · sha256 ${short(skill.sha256)}</span><span>${chips(skill.permissions)}</span></div><div class="actions"><button class="secondary" type="button" data-action="skill-view" data-id="${esc(key)}">Chi tiết</button><button class="danger" type="button" data-action="skill-remove" data-id="${esc(key)}">Gỡ</button></div><div class="detail" data-detail="${esc(key)}" hidden></div></li>`;
}

function reviewHtml() {
  if (!review) return "";
  return `<div class="review"><h3>Kết quả review</h3><ul class="facts"><li><span>Quyền</span><span>${chips(review.permissions)}</span></li><li><span>SHA-256</span><code class="hash">${esc(review.sha256)}</code></li><li><span>Hết hạn</span><strong>${duration(review.expires_in_seconds)}</strong></li></ul><pre class="raw">${esc(review.manifest)}</pre><button class="primary" type="button" data-action="skill-install">Cài đặt đúng hash ${short(review.sha256)}</button></div>`;
}

async function renderSkills(root) {
  root.innerHTML = `<div data-host="skills"></div>`
    + card("Review và cài skill", `<form data-form="skill-review" class="stack">${workspaceField("skill-workspace")}<label class="field"><span>Manifest JSON</span><textarea id="skill-manifest" rows="8" spellcheck="false" placeholder='{"schema_version": 1, "id": "...", ...}'></textarea></label><div><button class="secondary" type="submit">Review manifest</button></div></form><div data-host="review">${reviewHtml()}</div><p class="muted">Cài đặt chỉ chấp nhận đúng hash vừa review; skill chỉ được quyền ghi trong manifest. Skill đã cài dùng được ngay ở nút + trong khung chat.</p>`);
  root.querySelector("[data-form='skill-review']").addEventListener("submit", async (event) => {
    event.preventDefault();
    const target = root.querySelector("[data-host='review']");
    try {
      const workspace = readWorkspace(root, "skill-workspace");
      const manifest = root.querySelector("#skill-manifest").value;
      if (!manifest.trim()) throw new ApiError("invalid_request", 0);
      review = { ...(await post("/skills/reviews", { workspace_id: workspace, manifest })), workspace_id: workspace };
      target.innerHTML = reviewHtml();
    } catch (error) {
      if (error.code !== "session_required") target.innerHTML = `<p class="error" role="alert">${esc(describe(error))}</p>`;
    }
  });
  await refreshSkills(root);
}

async function refreshSkills(root) {
  const skills = await api("/skills");
  const host = root.querySelector("[data-host='skills']");
  if (!host || active !== "skills") return;
  host.innerHTML = card("Skill đã cài", skills.length ? `<ul class="rows">${skills.map(skillRow).join("")}</ul>` : empty("Chưa có skill nào được cài trong phiên này."));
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

/** One /status service row whose text says why chat can or cannot use it (QW4). */
function serviceRow({ label, tone, text }) {
  return `<li class="status-row"><span class="dot ${tone}" aria-hidden="true"></span><span>${esc(label)}</span><span class="muted">${esc(text)}</span></li>`;
}

/** Only what exists today: no connector, the MCP registry state, and hooks/plugins not wired to chat. */
async function renderConnectors(root, current) {
  const status = await api("/status");
  if (!current()) return;
  const mcp = status.mcp;
  const counts = mcp?.enabled ? `<li class="muted">${esc(mcp.servers ?? 0)} server · ${esc(mcp.tools ?? 0)} tool</li>` : "";
  root.innerHTML = card("Connectors", empty("Chưa có connector nào. Connector Google đang trong kế hoạch và chờ owner quyết định; chưa có lịch."))
    + card("MCP server", `<ul class="statuses">${serviceRow({ label: "MCP", ...serviceReason("mcp", mcp) })}${counts}</ul><p class="muted">MCP chỉ dùng server Python đã ghim SHA-256, chạy offline và do host đăng ký; mô tả từ server không được đưa vào policy.</p>`)
    + card("Hooks và plugin", `<ul class="statuses">${serviceRow({ label: "Hooks", tone: "off", text: "chưa nối vào chat" })}${serviceRow({ label: "Plugin", tone: "off", text: "chưa có cơ chế cài plugin" })}</ul>`)
    + card("Model và năng lực máy chủ", `<p>Model đang chạy, chuyển stack, mức reasoning và các dịch vụ cho chat nằm trong Cài đặt.</p><p><button class="secondary" type="button" data-action="open-settings" data-section="model">Mở Model và context</button> <button class="secondary" type="button" data-action="open-settings" data-section="server">Mở Năng lực máy chủ</button></p>`);
}

/** Kept files and their index state (ADR-209 §10.2); index states also reach the composer chips. */
let filesStateListener = null;

export function onFileIndexState(listener) {
  filesStateListener = typeof listener === "function" ? listener : null;
}

async function renderFiles(root, current) {
  await renderFilesPanel(root, current, { onState: (fileId, state) => filesStateListener?.(fileId, state) });
}

const RENDERERS = { context: renderContext, memory: renderMemory, files: renderFiles, skills: renderSkills, runs: renderRuns, connectors: renderConnectors, approvals: renderApprovalPanel };

/** Update the parts of an open panel that show settings, in place so focus and other content stay put. */
export function refreshSettingsViews(name) {
  if (name !== active) return;
  if (name === "context") contextPanelChanged();
}

export function stopPanels() {
  active = null;
  closeMemoryPanel();
  closeContextPanel();
  closeFilesPanel();
  ticket += 1;
  clearTimeout(refreshTimer);
}

export async function renderPanel(name, root) {
  active = name;
  if (name !== "context") closeContextPanel();
  if (name !== "files") closeFilesPanel();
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

/** Handle a click on a [data-action] button inside a panel. */
export async function handlePanelAction(button, root, { openSettings }) {
  const id = button.dataset.id;
  const [installation, workspace] = (id || "").split("|");
  switch (button.dataset.action) {
    case "approval-review":
      return approvalDetail(root, id);
    case "approval-decide": {
      return act(post(`/approvals/${encodeURIComponent(id)}/decision`, {
        decision: button.dataset.decision,
        scope_digest: button.dataset.digest,
        review_nonce: button.dataset.nonce,
      }), () => renderPanel("approvals", root), { refreshOnError: true });
    }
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
    case "skill-view":
      return toggleDetail(root, id, async () => {
        const skill = await api(`/skills/installations/${encodeURIComponent(installation)}?workspace_id=${encodeURIComponent(workspace)}`);
        return `<p>${esc(skill.description)}</p><ul class="facts"><li><span>Quyền</span><span>${chips(skill.permissions)}</span></li><li><span>SHA-256</span><code class="hash">${esc(skill.sha256)}</code></li></ul><pre class="raw">${esc(skill.instructions)}</pre>`;
      });
    case "skill-remove":
      return confirmThen("Gỡ skill", "Gỡ skill này khỏi workspace? Các run và chat sau sẽ không dùng được skill.", "Gỡ", () => act(remove(`/skills/installations/${encodeURIComponent(installation)}?workspace_id=${encodeURIComponent(workspace)}`), () => refreshSkills(root)));
    case "skill-install": {
      if (!review) return undefined;
      const target = root.querySelector("[data-host='review']");
      try {
        await post("/skills/installations", { workspace_id: review.workspace_id, review_id: review.review_id, sha256: review.sha256 });
        review = null;
        target.innerHTML = `<p class="result" role="status">Đã cài skill.</p>`;
        await refreshSkills(root);
      } catch (error) {
        if (error.code !== "session_required") target.insertAdjacentHTML("beforeend", `<p class="error" role="alert">${esc(describe(error))}</p>`);
      }
      return undefined;
    }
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
