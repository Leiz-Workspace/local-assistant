/** Workspace panels: artifacts, context, memory, skills and plugins. */
import { api, describe, remove } from "../api.js";
import { serviceReason } from "../capabilities.js";
import { panelErrorText } from "../codes.js";
import { esc } from "../markdown.js";
import { isUuid, settings } from "../settings.js";
import { recordingName, sizeText } from "../limits.js";
import { formatTime } from "../memory.js";
import { artifactsPanelChanged, closeArtifactsPanel, renderArtifactsPanel } from "./artifacts_panel.js";
import { closeContextPanel, contextPanelChanged, renderContextPanel } from "./context_panel.js";
import { confirmDialog, dialog, h, toast } from "./dom.js";
import { closeMemoryPanel, memoryPanelChanged, renderMemoryPanel } from "./memory_panel.js";
import { renderPluginsPanel } from "./plugins_panel.js";
import { closeSkillsPanel, renderSkillsPanel } from "./skills_panel.js";

export const PANELS = {
  artifacts: ["Artifacts", "Các tệp Aevra đã tạo trong hội thoại đang mở"],
  context: ["Context", "Context của hội thoại đang mở: token theo từng loại và tự động tóm tắt"],
  memory: ["Memory", "Bộ nhớ của Aevra, tóm tắt và hướng dẫn tùy chỉnh"],
  skills: ["Skills", "Skill SKILL.md của bạn và của workspace; gọi bằng /tên-skill"],
  // The route keeps its old name: Google's login returns to #/panel/connectors.
  connectors: ["Plugins", "Dịch vụ đã kết nối, khả năng có sẵn và skill Aevra dùng được trong chat"],
};
/** Old panel names that still open their current panel (a saved #/panel/hooks link). Runs / Jobs gave way to Artifacts. */
export const PANEL_ALIASES = { hooks: "connectors", runs: "artifacts" };

let ticket = 0;
let active = null;

function card(title, body) {
  return `<article class="card"><h2>${esc(title)}</h2>${body}</article>`;
}

/** The per-conversation Context panel (ADR-208). */
async function renderContext(root, current) {
  renderContextPanel(root, current);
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

/** Draw the open Artifacts panel again after a file was made or the open chat changed. */
export function refreshArtifactViews() {
  if (active === "artifacts") artifactsPanelChanged();
}

/** SKILL.md skills (ADR-210 §5.8); the legacy JSON review and install UI is gone (CLI only). */
async function renderSkills(root, current) {
  await renderSkillsPanel(root, current, { workspaceId: isUuid(settings.workspace) ? settings.workspace : "" });
}

const RENDERERS = { artifacts: renderArtifactsPanel, context: renderContext, memory: renderMemory, skills: renderSkills, connectors: renderPluginsPanel };

/** Update the parts of an open panel that show settings, in place so focus and other content stay put. */
export function refreshSettingsViews(name) {
  if (name !== active) return;
  if (name === "context") contextPanelChanged();
}

export function stopPanels() {
  active = null;
  closeMemoryPanel();
  closeArtifactsPanel();
  closeContextPanel();
  closeSkillsPanel();
  ticket += 1;
}

export async function renderPanel(name, root) {
  active = name;
  if (name !== "artifacts") closeArtifactsPanel();
  if (name !== "context") closeContextPanel();
  if (name !== "skills") closeSkillsPanel();
  const mine = ++ticket;
  const current = () => mine === ticket;
  root.innerHTML = `<div class="loading" role="status">Đang tải…</div>`;
  try {
    await RENDERERS[name](root, current);
  } catch (error) {
    if (error.code === "session_required" || !current()) return;
    root.innerHTML = card("Không tải được dữ liệu", `<p class="error" role="alert">${esc(describe(error))}</p><button class="secondary" type="button" data-action="reload">Thử lại</button>`);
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
  switch (button.dataset.action) {
    case "reload": return renderPanel(active, root);
    case "open-settings": return openSettings(button.dataset.section);
    default:
      return undefined;
  }
}
