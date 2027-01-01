/**
 * The Memory panel (ADR-207): the memory summary, Aevra's own memory (entries, toggles, pending
 * proposals, add/edit/delete, reset), the AEVRA.md status and the PostgreSQL service diagnostic.
 * Built with h() only, so it stays strict-CSP compatible.
 */
import { describe } from "../api.js";
import { memoryApprovalErrorText } from "../codes.js";
import { KINDS, MAX_ENTRY_CHARS, ORIGIN_LABELS, TAINT_LINE, PROPOSE_LINE, formatTime, globalInstructionsText, groupEntries, kindLabel, liveMemoryStatus, opLines, summaryMeta, workspaceInstructionsText } from "../memory.js";
import { announce, confirmDialog, h } from "./dom.js";
import { client, loadInstructions } from "./instructions_view.js";

const SUMMARY_POLL_MS = 3000;
const SUMMARY_POLLS = 20;
const PROPOSED_VERBS = { add: "Ghi nhớ", update: "Sửa thành", delete: "Quên" };

// One open panel at a time; its state survives re-renders (an open editor, the add form's draft).
let panel = null;

function errorText(error) {
  return memoryApprovalErrorText(error, describe);
}

function card(id, title, ...children) {
  return h("article", { class: "card memory-card", "aria-labelledby": id }, h("h2", { id, text: title }), ...children);
}

function toggle(label, hint, checked, disabled, focusKey, onChange) {
  const input = h("input", { type: "checkbox", checked, disabled, dataset: { focus: focusKey }, on: { change: () => onChange(input.checked) } });
  return h("label", { class: "toggle" }, input, h("span", {}, h("span", { text: label }), h("small", { text: hint })));
}

/** Render the panel into `root`; `current()` turns false once another panel replaced it. */
export async function renderMemoryPanel(root, current, { memoryRow = null, memoryStatus = null, rowFor = null, serviceRow = null, workspaceId = "" } = {}) {
  const [data, instructions] = await Promise.all([client.load(), loadInstructions(workspaceId).catch(() => null)]);
  if (!current()) return;
  const previous = panel?.root === root ? panel : null;
  panel = {
    root,
    current,
    data,
    instructions,
    memoryRow,
    memoryStatus,
    rowFor,
    serviceRow,
    workspaceId,
    editing: previous?.editing || null,
    draft: previous?.draft || { kind: "about_user", text: "" },
    message: "",
    tone: "muted",
    busy: false,
    polling: false,
  };
  draw();
  if (data.enabled && (data.summary.state === "queued" || data.summary.state === "running")) pollSummary();
}

/** Reload the open panel after a memory change elsewhere (a chat chip, the feed); keeps editors and drafts. */
export async function memoryPanelChanged() {
  if (!panel?.current()) return;
  await reload();
}

export function closeMemoryPanel() {
  panel = null;
}

async function reload(focusKey = null) {
  const mine = panel;
  if (!mine) return;
  try {
    const data = await client.load();
    if (panel !== mine || !mine.current()) return;
    mine.data = data;
    if (mine.editing && !data.entries?.some((entry) => entry.id === mine.editing.id)) mine.editing = null;
  } catch (error) {
    if (error?.code === "session_required" || panel !== mine) return;
    say(errorText(error), "error");
  }
  draw(focusKey);
}

function say(text, tone = "muted") {
  if (!panel) return;
  panel.message = text;
  panel.tone = tone;
  if (text) announce(text);
}

/** Run one store action, then reload; errors are shown in the card and announced. */
async function act(run, { success = "", focusKey = null, reloadOnError = true } = {}) {
  const mine = panel;
  if (!mine || mine.busy) return;
  mine.busy = true;
  draw(focusKey);
  let failed = false;
  try {
    await run();
    say(success);
  } catch (error) {
    failed = true;
    if (error?.code === "session_required") {
      mine.busy = false;
      return;
    }
    say(errorText(error), "error");
  }
  mine.busy = false;
  if (panel !== mine || !mine.current()) return;
  if (!failed || reloadOnError) await reload(focusKey);
  else draw(focusKey);
}

function draw(focusKey = null) {
  const mine = panel;
  if (!mine || !mine.current()) return;
  const { root } = mine;
  const focused = focusKey || root.contains?.(document.activeElement) && document.activeElement?.dataset?.focus || null;
  if (!mine.data.enabled) {
    root.replaceChildren(card("memory-store-title", "Bộ nhớ của Aevra",
      h("p", { class: "muted", text: "Máy chủ này chưa bật bộ nhớ của Aevra (thiếu thư mục trạng thái), nên Aevra chưa ghi nhớ được gì." })),
    instructionsCard(), diagnostic());
    return;
  }
  root.replaceChildren(summaryCard(), memoryCard(), instructionsCard(), diagnostic());
  if (focused) root.querySelector?.(`[data-focus="${focused}"]:not([disabled])`)?.focus?.();
}

function summaryCard() {
  const { data, busy } = panel;
  const { summary } = data;
  const running = summary.state === "queued" || summary.state === "running";
  return card("memory-summary-title", "Tóm tắt bộ nhớ",
    summary.text ? h("p", { class: "memory-summary-text", text: summary.text }) : null,
    h("p", { class: "muted", role: "status", text: summaryMeta(summary, data.entries.length) }),
    h("div", { class: "button-row" },
      h("button", { type: "button", class: "secondary", dataset: { focus: "summary-regenerate" }, disabled: !data.autoSaveAvailable || running || busy, text: "Tạo lại tóm tắt", on: { click: regenerate } })),
    data.autoSaveAvailable ? null : h("p", { class: "muted", text: "Model đang chạy không tạo được tóm tắt." }));
}

async function regenerate() {
  await act(async () => {
    await client.regenerateSummary();
    panel.data.summary = { ...panel.data.summary, state: "queued" };
  }, { success: "Đang tạo lại tóm tắt bộ nhớ.", focusKey: "summary-regenerate", reloadOnError: false });
  pollSummary();
}

/** While a summary is queued or running, reload every few seconds (bounded), so the card updates. */
async function pollSummary() {
  const mine = panel;
  if (!mine || mine.polling) return;
  mine.polling = true;
  try {
    for (let index = 0; index < SUMMARY_POLLS; index += 1) {
      await new Promise((resolve) => window.setTimeout(resolve, SUMMARY_POLL_MS));
      if (panel !== mine || !mine.current()) return;
      const before = mine.data.summary?.state;
      if (before !== "queued" && before !== "running") return;
      await reload();
    }
  } finally {
    mine.polling = false;
  }
}

function memoryCard() {
  const { data, busy, memoryStatus, rowFor } = panel;
  // Recompute the /status line from the fresh entries and toggles so it never lags the list below.
  const memoryRow = memoryStatus && rowFor ? rowFor(liveMemoryStatus(memoryStatus, data)) : panel.memoryRow;
  const settings = data.settings;
  const groups = groupEntries(data.entries);
  return card("memory-store-title", "Bộ nhớ của Aevra",
    memoryRow ? h("p", { class: "status-row" }, h("span", { class: `dot ${memoryRow.tone}`, "aria-hidden": "true" }), h("span", { class: "muted", text: memoryRow.text })) : null,
    toggle("Dùng bộ nhớ", "Aevra đọc các ghi nhớ này trong mọi cuộc trò chuyện", settings.use_memory, busy, "use-memory",
      (value) => act(() => client.setSettings({ use_memory: value, auto_save: settings.auto_save }), { success: value ? "Đã bật Dùng bộ nhớ." : "Đã tắt Dùng bộ nhớ.", focusKey: "use-memory" })),
    toggle("Tự lưu", data.autoSaveAvailable ? "Aevra tự ghi nhớ điều bạn nói về bản thân; bạn có thể hoàn tác" : "Aevra tự ghi nhớ điều bạn nói về bản thân (model đang chạy không tự ghi được); bạn có thể hoàn tác",
      settings.auto_save, busy, "auto-save",
      (value) => act(() => client.setSettings({ use_memory: settings.use_memory, auto_save: value }), { success: value ? "Đã bật Tự lưu." : "Đã tắt Tự lưu.", focusKey: "auto-save" })),
    proposalsSection(),
    groups.length
      ? groups.map(([kind, label, entries]) => h("section", { class: "memory-group", "aria-label": label }, h("h3", { text: label }), h("ul", { class: "rows" }, entries.map(entryRow))))
      : h("p", { class: "muted", text: "Chưa có ghi nhớ nào. Aevra sẽ tự ghi nhớ khi bạn kể về bản thân, hoặc bạn thêm ở dưới." }),
    addForm(),
    h("p", { class: "muted memory-usage", text: `${data.usage.entries}/${data.limits.max_entries} ghi nhớ` }),
    panel.message ? h("p", { class: panel.tone === "error" ? "error" : "result", role: panel.tone === "error" ? "alert" : "status", text: panel.message }) : null,
    h("div", { class: "button-row" },
      h("button", { type: "button", class: "danger", dataset: { focus: "reset" }, disabled: busy || (!data.entries.length && !data.proposals.length && !data.summary.text), text: "Xóa toàn bộ bộ nhớ", on: { click: resetAll } })));
}

function proposalsSection() {
  const { data, busy } = panel;
  if (!data.proposals.length) return null;
  return h("section", { class: "memory-group memory-proposals", "aria-label": "Chờ bạn xác nhận" },
    h("h3", { text: "Chờ bạn xác nhận" }),
    h("ul", { class: "rows" }, data.proposals.map((proposal) => h("li", { class: "row memory-proposal" },
      h("div", { class: "row-main" },
        h("ul", { class: "memory-ops" }, opLines(proposal.ops, PROPOSED_VERBS).map((line) => h("li", { text: line }))),
        h("p", { class: "muted", text: proposal.reason === "propose_mode" ? PROPOSE_LINE : TAINT_LINE }),
        proposal.expires_at ? h("small", { class: "muted", text: `Hết hạn lúc ${formatTime(proposal.expires_at)}` }) : null),
      h("div", { class: "actions" },
        h("button", { type: "button", class: "primary", dataset: { focus: `accept-${proposal.id}` }, disabled: busy, text: "Lưu", "aria-label": `Lưu đề xuất: ${proposal.ops[0].text}`, on: { click: () => act(() => client.accept(proposal.id), { success: "Đã lưu vào bộ nhớ.", focusKey: "add-text" }) } }),
        h("button", { type: "button", class: "secondary", disabled: busy, text: "Bỏ qua", "aria-label": `Bỏ qua đề xuất: ${proposal.ops[0].text}`, on: { click: () => act(() => client.reject(proposal.id), { success: "Đã bỏ qua đề xuất.", focusKey: "add-text" }) } }))))));
}

function kindSelect(value, id, label, onChange) {
  const select = h("select", { id, dataset: { focus: id }, on: { change: () => onChange(select.value) } }, KINDS.map(([kind, text]) => h("option", { value: kind, text, selected: kind === value })));
  return h("label", { class: "field memory-kind" }, h("span", { text: label }), select);
}

function entryRow(entry) {
  const { busy, editing } = panel;
  if (editing?.id === entry.id) return editorRow(entry);
  const date = formatTime(entry.updated_at || entry.created_at);
  return h("li", { class: "row memory-entry", dataset: { entry: entry.id } },
    h("div", { class: "row-main" },
      h("span", { class: "memory-entry-text", text: entry.text }),
      h("span", { class: "chip", dataset: { origin: entry.origin }, text: ORIGIN_LABELS[entry.origin] || ORIGIN_LABELS.owner_edit }),
      date ? h("small", { class: "muted", text: date }) : null),
    h("div", { class: "actions" },
      h("button", { type: "button", class: "secondary", dataset: { focus: `edit-${entry.id}` }, disabled: busy, text: "Sửa", "aria-label": `Sửa ghi nhớ: ${entry.text}`, on: { click: () => {
        panel.editing = { id: entry.id, text: entry.text, kind: entry.kind, rev: entry.rev };
        draw("edit-text");
      } } }),
      h("button", { type: "button", class: "danger", disabled: busy, text: "Xóa", "aria-label": `Xóa ghi nhớ: ${entry.text}`, on: { click: () => removeEntry(entry) } })));
}

function counterFor(area, counter) {
  const update = () => {
    counter.textContent = `${area.value.length}/${MAX_ENTRY_CHARS} ký tự`;
  };
  area.addEventListener("input", update);
  update();
}

function editorRow(entry) {
  const { busy, editing } = panel;
  const area = h("textarea", { id: "memory-edit-text", rows: 3, maxlength: MAX_ENTRY_CHARS, dataset: { focus: "edit-text" }, "aria-describedby": "memory-edit-counter", value: editing.text, on: { input: () => { editing.text = area.value; } } });
  const counter = h("small", { id: "memory-edit-counter", class: "muted" });
  counterFor(area, counter);
  const kind = kindSelect(editing.kind, "memory-edit-kind", "Loại", (value) => { editing.kind = value; });
  const cancel = () => {
    panel.editing = null;
    draw(`edit-${entry.id}`);
  };
  return h("li", { class: "row memory-entry editing", dataset: { entry: entry.id } },
    h("form", { class: "memory-editor", on: { submit: (event) => {
      event.preventDefault();
      const text = editing.text.trim();
      if (!text) return;
      const patchBody = { rev: editing.rev };
      if (text !== entry.text) patchBody.text = text;
      if (editing.kind !== entry.kind) patchBody.kind = editing.kind;
      if (!("text" in patchBody) && !("kind" in patchBody)) return cancel();
      act(async () => {
        try {
          await client.updateEntry(entry.id, patchBody);
        } catch (error) {
          // Changed elsewhere: the editor closes so the refreshed entry is visible before editing again.
          if (error?.code === "memory_entry_changed" || error?.code === "memory_entry_not_found") panel.editing = null;
          throw error;
        }
        panel.editing = null;
      }, { success: "Đã sửa ghi nhớ.", focusKey: `edit-${entry.id}` });
    }, keydown: (event) => {
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        cancel();
      }
    } } },
    h("label", { class: "field", for: "memory-edit-text" }, h("span", { text: "Sửa ghi nhớ" })),
    area,
    counter,
    kind,
    h("div", { class: "button-row" },
      h("button", { type: "submit", class: "primary", disabled: busy, text: "Lưu" }),
      h("button", { type: "button", class: "secondary", text: "Hủy", on: { click: cancel } }))));
}

async function removeEntry(entry) {
  if (!await confirmDialog({ title: "Xóa ghi nhớ", message: `Xóa ghi nhớ "${entry.text.slice(0, 120)}"? Aevra sẽ không còn nhớ điều này.`, confirmLabel: "Xóa", danger: true })) return;
  await act(() => client.deleteEntry(entry.id), { success: "Đã xóa ghi nhớ.", focusKey: "add-text" });
}

function addForm() {
  const { busy, draft, data } = panel;
  const full = data.usage.entries >= data.limits.max_entries;
  const area = h("textarea", { id: "memory-add-text", rows: 3, maxlength: MAX_ENTRY_CHARS, dataset: { focus: "add-text" }, "aria-describedby": "memory-add-counter", placeholder: "Ví dụ: Mình tên Minh, làm kỹ sư phần mềm ở Đà Nẵng.", value: draft.text, on: { input: () => { draft.text = area.value; } } });
  const counter = h("small", { id: "memory-add-counter", class: "muted" });
  counterFor(area, counter);
  const kind = kindSelect(draft.kind, "memory-add-kind", "Loại", (value) => { draft.kind = value; });
  return h("form", { class: "memory-add", on: { submit: (event) => {
    event.preventDefault();
    const text = draft.text.trim();
    if (!text || full) return;
    act(async () => {
      await client.addEntry({ text, kind: draft.kind });
      draft.text = "";
    }, { success: `Đã thêm vào ${kindLabel(draft.kind)}.`, focusKey: "add-text", reloadOnError: false });
  } } },
  h("h3", { text: "Thêm ghi nhớ" }),
  kind,
  h("label", { class: "field", for: "memory-add-text" }, h("span", { text: "Nội dung" })),
  area,
  counter,
  full ? h("p", { class: "note", text: "Bộ nhớ đã đủ 200 ghi nhớ; hãy xóa bớt trước khi thêm." }) : null,
  h("div", { class: "button-row" }, h("button", { type: "submit", class: "primary", disabled: busy || full, text: "Thêm ghi nhớ" })));
}

async function resetAll() {
  if (!await confirmDialog({ title: "Xóa toàn bộ bộ nhớ", message: "Xóa mọi ghi nhớ, tóm tắt, lịch sử hoàn tác và đề xuất đang chờ? Không thể hoàn tác. Cài đặt Dùng bộ nhớ và Tự lưu được giữ nguyên.", confirmLabel: "Xóa toàn bộ", danger: true })) return;
  await act(() => client.reset(), { success: "Đã xóa toàn bộ bộ nhớ.", focusKey: "add-text" });
}

function instructionsCard() {
  const view = panel.instructions;
  const lines = [];
  if (!view) lines.push(h("p", { class: "muted", text: "Không đọc được trạng thái AEVRA.md." }));
  else {
    lines.push(h("p", {}, h("strong", { text: "AEVRA.md toàn cục: " }), h("span", { class: "muted", text: globalInstructionsText(view.global) })));
    if (view.workspace) lines.push(h("p", {}, h("strong", { text: `AEVRA.md của workspace ${view.workspace.name || view.workspace.workspace_id.slice(0, 8)}: ` }), h("span", { class: "muted", text: workspaceInstructionsText(view.workspace) })));
  }
  return card("memory-instructions-title", "Hướng dẫn tùy chỉnh",
    h("p", { class: "muted", text: "Quy tắc bạn viết cho Aevra trong tệp AEVRA.md, áp dụng cho mọi cuộc trò chuyện. Khác với bộ nhớ ở trên." }),
    ...lines,
    h("div", { class: "button-row" }, h("button", { type: "button", class: "secondary", dataset: { action: "open-settings", section: "instructions" }, text: "Mở trong Cài đặt" })));
}

function diagnostic() {
  const row = panel.serviceRow;
  return h("p", { class: "muted memory-diagnostic", text: `Dịch vụ memory PostgreSQL (API/CLI): ${row?.text || "máy chủ không báo trạng thái"}` });
}
