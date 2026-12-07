/** Workspace panels: context archives, memory, skills, runs/jobs and capabilities. */
import { saveMemoryApproval } from "../agent.js";
import { API, ApiError, api, describe, post, remove, request } from "../api.js";
import { serviceReason, serviceRows } from "../capabilities.js";
import { panelErrorText } from "../codes.js";
import { esc, renderMarkdown } from "../markdown.js";
import { NO_TOOLS_TEXT, modelNote, profileBadge, profileName } from "../profile.js";
import { UNKNOWN_SWITCH, canSwitch, recentFailure, switchBusy, switchBusyText, switchFailureText, switchFooter } from "../stack.js";
import { HISTORY, PRESETS, STRATEGIES, isUuid, labelOf, settings, updateSettings } from "../settings.js";
import { confirmDialog, toast } from "./dom.js";

const TERMINAL = new Set(["succeeded", "failed", "cancelled", "interrupted"]);
export const PANELS = {
  context: ["Context", "Archive lịch sử bị rút gọn trong phiên local · lưu trong RAM và tự hết hạn"],
  memory: ["Memory", "Bộ nhớ ngắn hạn của phiên và chế độ lưu trữ"],
  skills: ["Skills", "Skill được owner review theo đúng hash trước khi cài"],
  runs: ["Runs / Jobs", "Task chỉ-đọc chạy nền và job tạo ảnh/video"],
  hooks: ["Hooks / Plugins", "Model, MCP, reasoning và các capability của máy chủ"],
  approvals: ["Phê duyệt", "Phê duyệt hành động ghi, memory và MCP"],
};

let ticket = 0;
let refreshTimer = null;
let review = null;
const runStates = new Map();
let active = null;
// Request id -> the memory content the owner was shown in this panel; saving re-checks it against a fresh review.
const memoryReviews = new Map();
const MAX_MEMORY_REVIEWS = 64;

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

function strategyHtml() {
  const policy = settings.history ? labelOf(HISTORY, settings.history) : "";
  return `Context: <strong>${esc(labelOf(STRATEGIES, settings.strategy))}</strong> · Lịch sử: <strong>${esc(policy || "giữ toàn bộ")}</strong>`;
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
  // A memory request is approved and saved in one step (ADR-203 §16), so no approved grant is left unused.
  const memory = review.kind === "memory_remember";
  if (memory) {
    memoryReviews.delete(id);
    memoryReviews.set(id, review.artifact);
    while (memoryReviews.size > MAX_MEMORY_REVIEWS) memoryReviews.delete(memoryReviews.keys().next().value);
  }
  const approveButton = memory
    ? `<button class="primary" type="button" data-action="approval-save-memory" data-id="${esc(id)}">${review.state === "approved" ? "Lưu vào memory" : "Duyệt và lưu vào memory"}</button>`
    : `<button class="primary" type="button" data-action="approval-decide" data-id="${esc(id)}" data-decision="approve">Duyệt</button>`;
  const rejectButton = !memory || review.state === "pending" ? `<button class="danger" type="button" data-action="approval-decide" data-id="${esc(id)}" data-decision="reject">Từ chối</button>` : "";
  // POST /memory/remember replaces the owner's whole memory with exactly this content.
  const memoryNote = memory ? `<p class="muted">Lưu sẽ thay toàn bộ memory hiện tại bằng đúng nội dung trên. Đề xuất từ chat đã gồm memory hiện tại và dòng mới; nếu memory thay đổi sau khi đề xuất, yêu cầu này sẽ bị từ chối.</p>` : "";
  target.innerHTML = `<pre class="raw">${esc(review.artifact)}</pre>${memoryNote}<p class="muted">${duration(review.remaining_seconds)} còn lại</p><div class="button-row">${approveButton}${rejectButton}</div>`;
  target.querySelectorAll("[data-action='approval-decide']").forEach((button) => button.dataset.digest = review.scope_digest);
  target.querySelectorAll("[data-action='approval-decide']").forEach((button) => button.dataset.nonce = review.review_nonce || "");
  target.hidden = false;
}

async function renderApprovalPanel(root, current) {
  const list = await renderApprovals();
  if (!current()) return;
  root.innerHTML = card("Phê duyệt", `<div data-host="approvals">${list}</div><p class="muted">Ghi đè, memory, MCP và mạng sau nhiễm chỉ chạy sau một phê duyệt một lần của owner.</p>`);
}

async function renderContext(root, current) {
  const archives = await api("/context/archives");
  if (!current()) return;
  const hint = settings.history === "extractive-compact"
    ? "Chưa có archive. Archive được tạo khi hội thoại gần chạm giới hạn context và phần cũ bị rút gọn."
    : "Chưa có archive. Chỉ chính sách lịch sử Extractive compact (trong Cài đặt) lưu phần hội thoại bị rút gọn tại đây.";
  root.innerHTML = card("Context archives", archives.length ? `<ul class="rows">${archives.map(archiveRow).join("")}</ul>` : empty(hint))
    + card("Chiến lược hiện tại", `<p data-strategy>${strategyHtml()}</p><p><button class="secondary" type="button" data-action="open-settings">Đổi trong Cài đặt</button></p>`);
}

async function renderMemory(root, current) {
  const [status, archives] = await Promise.all([api("/status"), api("/context/archives")]);
  if (!current()) return;
  root.innerHTML = card("Bộ nhớ phiên", `<ul class="facts"><li><span>Context archives</span><strong>${archives.length}</strong></li><li><span>Lưu lịch sử run</span><strong>${esc(status.persistence)}</strong></li><li><span>Lưu kết quả thô</span><strong>${status.raw_results_persisted ? "có" : "không"}</strong></li><li><span>Archive</span><strong>${esc(status.context_archive)}</strong></li><li><span>Summary phần bị cắt</span><strong>${esc(status.context_evicted_summary)}</strong></li></ul>`)
    + card("Summary cache", `<p class="muted">Tóm tắt các lượt bị rút gọn được cache trong RAM của tiến trình web.</p><p><button class="danger" type="button" data-action="purge-summaries">Xóa summary cache</button></p><p class="result" data-result="purge" role="status"></p>`)
    + card("Lịch sử hội thoại", empty("Hội thoại nằm trong IndexedDB của trình duyệt trên thiết bị này; xuất, nhập hoặc xóa trong Cài đặt › Dữ liệu."))
    + card("Memory dài hạn", `<ul class="statuses">${serviceRow({ label: "Bộ nhớ dài hạn", ...serviceReason("memory", status.memory) })}</ul>${empty("Memory bền vững (PostgreSQL) chưa có endpoint an toàn cho web; quản lý qua CLI/API. Giao diện không hiển thị nút giả.")}`);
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

function capability(label, enabled, detail = "") {
  return `<li class="status-row"><span class="dot ${enabled ? "on" : "off"}" aria-hidden="true"></span><span>${esc(label)}</span><span class="muted">${esc(enabled ? "bật" : "tắt")}${detail ? ` · ${esc(detail)}` : ""}</span></li>`;
}

/** One /status service row whose text says why chat can or cannot use it (QW4). */
function serviceRow({ label, tone, text }) {
  return `<li class="status-row"><span class="dot ${tone}" aria-hidden="true"></span><span>${esc(label)}</span><span class="muted">${esc(text)}</span></li>`;
}

export async function loadModels() {
  try {
    return await api("/models");
  } catch (error) {
    if (error.code === "session_required") throw error;
    const fallback = await request("/v1/models").catch(() => null);
    const id = fallback?.data?.[0]?.id;
    // The web process names the model but not its profile, so the fallback claims neither.
    return id ? { active: null, fallback: true, models: [{ profile: null, id, status: "", selectable: true, loaded: null, online: null, reason: "" }] } : { active: null, fallback: true, models: [] };
  }
}

/** GET /stack/switch: whether the host switcher is installed and the last switch's state (ADR-205). */
export async function loadSwitch() {
  try {
    return await api("/stack/switch");
  } catch (error) {
    if (error.code === "session_required") throw error;
    return UNKNOWN_SWITCH;
  }
}

/** The switch line of the Model card: progress, a recent failure that still matters, or nothing. */
function switchLine(info, active) {
  if (switchBusy(info)) return `<p role="status">${esc(switchBusyText(info))}</p>`;
  if (recentFailure(info, active)) return `<p class="error">${esc(switchFailureText(info.code))}</p>`;
  return "";
}

async function renderHooks(root, current) {
  const [status, models, switcher] = await Promise.all([api("/status"), loadModels(), loadSwitch()]);
  if (!current()) return;
  const rows = (models.models || []).map((model) => {
    const note = modelNote(model, models.active, switcher);
    const parts = [model.profile, model.status, model.loaded === true ? "đang chạy" : model.online === false ? `${profileName(model.profile)} không phản hồi` : "", note].filter(Boolean);
    const action = canSwitch(switcher, models.active, model.profile) ? `<button class="secondary" type="button" data-action="stack-switch" data-id="${esc(model.profile)}">Chuyển sang ${esc(profileName(model.profile))}</button>` : "";
    return `<li class="status-row"><span class="dot ${model.online && model.loaded ? "on" : "off"}" aria-hidden="true"></span><code>${esc(model.id)}</code><span class="muted">${esc(parts.join(" · "))}</span>${action}</li>`;
  }).join("");
  const badge = profileBadge(status);
  const profileLine = `<p>Profile đang chạy: <strong>${esc(profileName(status.profile))}</strong>${badge ? ` <span class="badge">${esc(badge.label)}</span>` : ""}${status.tools_authorized === false ? ` · ${esc(NO_TOOLS_TEXT)}` : ""}</p>`;
  const planning = status.planning || {};
  const planningDetail = planning.enabled === true
    ? `tối đa ${planning.max_steps ?? 6} bước · ${planning.max_subagents ?? 3} sub-agent`
    : `tắt · ${planning.reason || "not_wired"}`;
  const rag = status.rag || {};
  const ragDetail = rag.ready === true
    ? `index ${rag.indexing ? "bật" : "tắt"} · tìm ${rag.search ? "bật" : "tắt"}`
    : (Array.isArray(rag.reasons) && rag.reasons.length ? rag.reasons.slice(0, 3).join(", ") : "not_wired");
  const imageDetail = status.image_capability?.chat === true ? "SD 1.5 cục bộ · /image trong chat" : (status.image_capability?.reason || (status.image_generation ? "configured" : "not_configured"));
  root.innerHTML = card("Model", `${profileLine}<ul class="statuses">${rows || empty("Không đọc được danh sách model.")}</ul>${switchLine(switcher, models.active ?? status.profile)}<p class="muted">${esc(switchFooter(switcher))}</p>`)
    + card("Reasoning", `<p>Mặc định: <strong>${esc(labelOf(PRESETS, settings.preset))}</strong>. Mỗi hội thoại đổi được ngay ở khung chat.</p>`)
    + card("Capabilities", `<ul class="statuses">${capability("Workspace tools (chỉ đọc)", status.workspace_tools, status.tools_authorized === false ? NO_TOOLS_TEXT : "")}${capability("Tạo ảnh", status.image_generation, imageDetail)}${capability("Tạo video", status.video_generation)}${capability("Tự chọn tool", status.autonomous_tool_selection)}${capability("RAG tài liệu (index + knowledge.search)", rag.ready === true, ragDetail)}${capability("Lập kế hoạch bounded", planning.enabled === true, planningDetail)}${capability("Resume bền vững", status.durable_resume)}</ul>`)
    + card("Dịch vụ cho chat", `<ul class="statuses">${serviceRows(status).filter((row) => row.name !== "mcp").map(serviceRow).join("")}</ul><p class="muted">Cờ bật các dịch vụ nằm trong ~/.config/aevra/stacks/common.env và áp dụng khi khởi động lại stack.</p>`)
    + card("Hooks", `<ul class="statuses">${capability("Hooks", false, "cần approval flow")}</ul>`)
    + card("Plugins / MCP", `<ul class="statuses">${serviceRow({ label: "MCP", ...serviceReason("mcp", status.mcp) })}${status.mcp?.enabled ? `<li class="muted">${esc(status.mcp.servers ?? 0)} server · ${esc(status.mcp.tools ?? 0)} tool</li>` : ""}${capability("Plugins", false, "chưa có endpoint an toàn")}</ul><p class="muted">MCP chỉ dùng server Python đã ghim SHA-256, offline và được host đăng ký; mô tả từ peer không được đưa vào policy.</p>`);
}

const RENDERERS = { context: renderContext, memory: renderMemory, skills: renderSkills, runs: renderRuns, hooks: renderHooks, approvals: renderApprovalPanel };

/** Update the parts of an open panel that show settings, in place so focus and other content stay put. */
export function refreshSettingsViews(name, root) {
  if (name !== active) return;
  const strategy = root.querySelector("[data-strategy]");
  if (strategy) strategy.innerHTML = strategyHtml();
}

export function stopPanels() {
  active = null;
  ticket += 1;
  clearTimeout(refreshTimer);
}

export async function renderPanel(name, root) {
  active = name;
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
export async function handlePanelAction(button, root, { openSettings, switchStack }) {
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
    case "approval-save-memory": {
      const content = memoryReviews.get(id);
      if (typeof content !== "string") return approvalDetail(root, id);
      return act(saveMemoryApproval({ get: (path) => api(path), post }, { request_id: id, content }).then(() => {
        memoryReviews.delete(id);
        toast("Đã lưu vào memory.");
      }), () => renderPanel("approvals", root), { refreshOnError: true });
    }
    case "reload": return renderPanel(active, root);
    case "stack-switch": return switchStack?.(id);
    case "open-settings": return openSettings();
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
