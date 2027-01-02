/**
 * The Memory page (ADR-262): what Aevra remembers, one line each at the left, and the chosen note at
 * the right with when and where it was saved, Sửa, Xóa and its Markdown text. Proposals that wait for
 * the owner stand first in the list. The switches, the summary and the reset are in Settings › Bộ nhớ.
 * Built with h(); only the note itself goes through renderMarkdown, which escapes all HTML.
 */
import { describe } from "../api.js";
import { memoryApprovalErrorText } from "../codes.js";
import { renderMarkdown } from "../markdown.js";
import { KINDS, MAX_ENTRY_CHARS, MAX_NOTE_CHARS, ORIGIN_LABELS, PROPOSE_LINE, TAINT_LINE, formatTime, kindLabel, newestFirst, opLines, savedAgo } from "../memory.js";
import { listConversations } from "../store.js";
import { announce, confirmDialog, h, icon } from "./dom.js";
import { client } from "./instructions_view.js";

const WRITING_POLL_MS = 2000;
const WRITING_POLLS = 30;
const PROPOSED_VERBS = { add: "Ghi nhớ", update: "Sửa thành", delete: "Quên" };
const NEW = "new";

// One open page at a time; its state survives re-renders (the chosen note, an open editor's draft).
let panel = null;

function errorText(error) {
  return memoryApprovalErrorText(error, describe);
}

/** Render the page into `root`; `current()` turns false once another panel replaced it. */
export async function renderMemoryPanel(root, current) {
  const [data, conversations] = await Promise.all([client.load(), listConversations().catch(() => [])]);
  if (!current()) return;
  const previous = panel?.root === root ? panel : null;
  panel = {
    root,
    current,
    data,
    titles: new Map(conversations.map((conversation) => [conversation.id, conversation.title])),
    selected: previous?.selected || null,
    // On a phone the list and the note take turns; `open` is the note.
    open: previous?.open || false,
    editor: previous?.editor || null,
    message: "",
    tone: "muted",
    busy: false,
    polling: false,
  };
  draw();
  pollWriting();
}

/** Reload the open page after a memory change elsewhere (a chat chip, Settings); keeps an open editor. */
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
    if (mine.editor && mine.editor.id !== NEW && !data.entries?.some((entry) => entry.id === mine.editor.id)) mine.editor = null;
  } catch (error) {
    if (error?.code === "session_required" || panel !== mine) return;
    say(errorText(error), "error");
  }
  draw(focusKey);
  pollWriting();
}

/** While Aevra is still writing a note, reload every two seconds (bounded), so it appears by itself. */
async function pollWriting() {
  const mine = panel;
  if (!mine || mine.polling || !mine.data.writing) return;
  mine.polling = true;
  try {
    for (let index = 0; index < WRITING_POLLS && mine.data.writing; index += 1) {
      await new Promise((resolve) => window.setTimeout(resolve, WRITING_POLL_MS));
      if (panel !== mine || !mine.current()) return;
      // A redraw would move the cursor of someone who is typing.
      if (!mine.editor && !mine.busy) await reload();
    }
  } finally {
    mine.polling = false;
  }
}

function say(text, tone = "muted") {
  if (!panel) return;
  panel.message = text;
  panel.tone = tone;
  if (text) announce(text);
}

/** Run one store action, then reload; errors are shown above the note and announced. */
async function act(run, { success = "", focusKey = null } = {}) {
  const mine = panel;
  if (!mine || mine.busy) return;
  mine.busy = true;
  draw(focusKey);
  try {
    await run();
    say(success);
  } catch (error) {
    if (error?.code === "session_required") {
      mine.busy = false;
      return;
    }
    say(errorText(error), "error");
  }
  mine.busy = false;
  if (panel !== mine || !mine.current()) return;
  await reload(focusKey);
}

/** The rows of the list: the proposals first, then the entries, the last changed on top. */
function rows() {
  const { entries, proposals } = panel.data;
  return [
    ...proposals.map((proposal) => ({ id: proposal.id, text: opLines(proposal.ops, PROPOSED_VERBS).join("; "), proposal })),
    ...newestFirst(entries).map((entry) => ({ id: entry.id, text: entry.text, entry })),
  ];
}

function draw(focusKey = null) {
  const mine = panel;
  if (!mine || !mine.current()) return;
  const { root, data } = mine;
  const focused = focusKey || root.contains?.(document.activeElement) && document.activeElement?.dataset?.focus || null;
  if (!data.enabled) {
    root.replaceChildren(h("article", { class: "card" }, h("h2", { text: "Bộ nhớ của Aevra" }),
      h("p", { class: "muted", text: "Máy chủ này chưa bật bộ nhớ của Aevra (thiếu thư mục trạng thái), nên Aevra chưa ghi nhớ được gì." })));
    return;
  }
  const scroll = root.querySelector?.(".memory-list")?.scrollTop || 0;
  const list = rows();
  const chosen = list.find((row) => row.id === mine.selected) || list[0] || null;
  mine.selected = chosen?.id || null;
  root.replaceChildren(h("div", { class: `memory-page${mine.open ? " open" : ""}` }, sidePane(list, chosen), notePane(chosen)));
  const drawn = root.querySelector?.(".memory-list");
  if (drawn) drawn.scrollTop = scroll;
  if (!focused) return;
  const target = root.querySelector?.(`[data-focus="${focused}"]:not([disabled])`);
  target?.focus?.();
  // On a phone the list is hidden behind the note, so its button takes no focus.
  if (mine.open && document.activeElement !== target) root.querySelector?.('[data-focus="back"]')?.focus?.();
}

/** Whether the owner may leave the open editor: always, unless it holds changes they want to keep. */
async function leaveEditor() {
  const { editor } = panel;
  if (!editor) return true;
  if (Object.keys(changes(editor)).length && !await confirmDialog({ title: "Bỏ phần đang sửa", message: "Ghi nhớ đang sửa chưa được lưu. Bỏ các thay đổi này?", confirmLabel: "Bỏ thay đổi", danger: true })) return false;
  if (panel) panel.editor = null;
  return Boolean(panel);
}

async function choose(id) {
  if (!await leaveEditor()) return;
  panel.selected = id;
  panel.open = true;
  say("");
  draw(`note-${id}`);
}

function sidePane(list, chosen) {
  const { data, busy, editor } = panel;
  const full = data.usage.entries >= data.limits.max_entries;
  return h("section", { class: "memory-side", "aria-label": "Danh sách ghi nhớ" },
    h("div", { class: "memory-side-head" },
      h("span", { class: "muted", text: `${data.usage.entries}/${data.limits.max_entries} ghi nhớ` }),
      h("button", { type: "button", class: "secondary", dataset: { focus: "add" }, disabled: busy || full, title: full ? "Bộ nhớ đã đủ ghi nhớ; hãy xóa bớt trước khi thêm." : null, on: { click: async () => {
        if (!await leaveEditor()) return;
        panel.editor = { id: NEW, from: { text: "", body: "", kind: "about_user" }, text: "", body: "", kind: "about_user" };
        panel.open = true;
        say("");
        draw("edit-text");
      } } }, icon("plus"), "Thêm")),
    full ? h("p", { class: "note", text: "Bộ nhớ đã đủ; hãy xóa bớt ghi nhớ trước khi thêm." }) : null,
    list.length
      ? h("ul", { class: "memory-list" }, list.map((row) => h("li", {},
        h("button", {
          type: "button",
          class: "memory-item",
          dataset: { focus: `note-${row.id}`, ...(row.proposal ? { proposal: row.id } : { entry: row.id }) },
          title: row.text,
          "aria-current": row === chosen && editor?.id !== NEW ? "true" : "false",
          on: { click: () => choose(row.id) },
        }, row.proposal ? h("span", { class: "chip", text: "Chờ xác nhận" }) : null, h("span", { class: "memory-item-text", text: row.text })))))
      : h("p", { class: "muted memory-empty", text: "Chưa có ghi nhớ nào. Aevra sẽ tự ghi nhớ khi bạn kể về bản thân, hoặc bạn bấm Thêm." }),
    h("p", { class: "muted memory-foot" }, footText(data), " ",
      h("button", { type: "button", class: "memory-link", dataset: { action: "open-settings", section: "memory" }, text: "Đổi trong Cài đặt" })));
}

function footText({ settings, autoSaveAvailable }) {
  if (!settings.use_memory) return "Chat đang không dùng bộ nhớ.";
  if (!settings.auto_save) return "Tự lưu đang tắt.";
  return autoSaveAvailable ? "Tự lưu đang bật." : "Tự lưu đang bật, nhưng model đang chạy không tự ghi được.";
}

function back() {
  return h("button", { type: "button", class: "secondary memory-back", dataset: { focus: "back" }, on: { click: async () => {
    if (!await leaveEditor()) return;
    panel.open = false;
    draw(`note-${panel.selected}`);
  } } }, icon("chevronLeft"), "Danh sách");
}

function notePane(chosen) {
  const { editor, message, tone } = panel;
  const content = editor ? editorView() : chosen?.proposal ? proposalView(chosen.proposal) : chosen?.entry ? entryView(chosen.entry) : [];
  return h("section", { class: "memory-note", "aria-label": "Nội dung ghi nhớ" },
    back(),
    message ? h("p", { class: tone === "error" ? "error" : "result", role: tone === "error" ? "alert" : "status", text: message }) : null,
    ...content);
}

function sourceLine(entry) {
  const title = panel.titles.get(entry.conversation_id);
  return title ? h("p", { class: "memory-source" }, "Từ hội thoại ", h("a", { href: `#/chat/${entry.conversation_id}`, text: title })) : null;
}

function entryView(entry) {
  const { busy, data } = panel;
  const at = entry.updated_at || entry.created_at;
  const meta = [savedAgo(at), kindLabel(entry.kind), ORIGIN_LABELS[entry.origin] || ORIGIN_LABELS.owner_edit].filter(Boolean).join(" · ");
  const edit = () => {
    const { text, body, kind, rev } = entry;
    panel.editor = { id: entry.id, rev, from: { text, body, kind }, text, body, kind };
    say("");
    draw("edit-text");
  };
  return [
    h("h2", { text: entry.text }),
    sourceLine(entry),
    h("p", { class: "muted memory-meta", title: formatTime(at), text: meta }),
    h("div", { class: "button-row" },
      h("button", { type: "button", class: "secondary", dataset: { focus: `edit-${entry.id}` }, disabled: busy, text: "Sửa", "aria-label": `Sửa ghi nhớ: ${entry.text}`, on: { click: edit } }),
      h("button", { type: "button", class: "secondary", dataset: { focus: `delete-${entry.id}` }, disabled: busy, text: "Xóa", "aria-label": `Xóa ghi nhớ: ${entry.text}`, on: { click: () => removeEntry(entry) } })),
    entry.body
      ? h("div", { class: "memory-body md", html: renderMarkdown(entry.body) })
      : h("div", { class: "memory-body" }, h("p", { class: "muted", role: "status", text: data.writing && entry.origin !== "owner_edit" ? "Aevra đang viết nội dung cho ghi nhớ này…" : "Ghi nhớ này chưa có nội dung chi tiết. Bấm Sửa để thêm." })),
  ];
}

function proposalView(proposal) {
  const { busy } = panel;
  const lines = opLines(proposal.ops, PROPOSED_VERBS);
  return [
    h("h2", { text: "Aevra muốn ghi nhớ" }),
    proposal.expires_at ? h("p", { class: "muted memory-meta", text: `Chờ bạn xác nhận · hết hạn lúc ${formatTime(proposal.expires_at)}` }) : null,
    h("div", { class: "button-row" },
      h("button", { type: "button", class: "primary", dataset: { focus: `accept-${proposal.id}` }, disabled: busy, text: "Lưu", "aria-label": `Lưu đề xuất: ${lines.join("; ")}`, on: { click: () => act(() => client.accept(proposal.id), { success: "Đã lưu vào bộ nhớ.", focusKey: "add" }) } }),
      h("button", { type: "button", class: "secondary", disabled: busy, text: "Bỏ qua", "aria-label": `Bỏ qua đề xuất: ${lines.join("; ")}`, on: { click: () => act(() => client.reject(proposal.id), { success: "Đã bỏ qua đề xuất.", focusKey: "add" }) } })),
    h("div", { class: "memory-body" },
      h("ul", { class: "memory-ops" }, lines.map((line) => h("li", { text: line }))),
      h("p", { class: "muted", text: proposal.reason === "propose_mode" ? PROPOSE_LINE : TAINT_LINE })),
  ];
}

/** What the editor changed, as the fields of a request. */
function changes(editor) {
  const now = { text: editor.text.trim(), body: editor.body.trim(), kind: editor.kind };
  return Object.fromEntries(Object.entries(now).filter(([key, value]) => value !== editor.from[key]));
}

function area(name, label, rowCount, max, placeholder) {
  const { editor } = panel;
  const id = `memory-edit-${name}`;
  const counter = h("small", { id: `${id}-counter`, class: "muted" });
  const box = h("textarea", { id, rows: rowCount, maxlength: max, placeholder, dataset: { focus: `edit-${name}` }, "aria-describedby": counter.id, value: editor[name] });
  const count = () => { counter.textContent = `${box.value.length}/${max} ký tự`; };
  box.addEventListener("input", () => {
    editor[name] = box.value;
    count();
  });
  count();
  return h("div", { class: "memory-field" }, h("label", { for: id, text: label }), box, counter);
}

function editorView() {
  const { busy, editor } = panel;
  const added = editor.id === NEW;
  const cancel = () => {
    panel.editor = null;
    if (added && !rows().length) panel.open = false;
    draw(added ? "add" : `edit-${editor.id}`);
  };
  const submit = (event) => {
    event.preventDefault();
    const change = changes(editor);
    if (!editor.text.trim()) return;
    if (!Object.keys(change).length) {
      cancel();
      return;
    }
    act(async () => {
      try {
        const saved = added
          ? await client.addEntry({ text: editor.text.trim(), kind: editor.kind, body: editor.body.trim() })
          : await client.updateEntry(editor.id, { ...change, rev: editor.rev });
        if (added && saved?.entry?.id) panel.selected = saved.entry.id;
      } catch (error) {
        // Changed elsewhere: the editor closes so the refreshed note is visible before editing again.
        if (error?.code === "memory_entry_changed" || error?.code === "memory_entry_not_found") panel.editor = null;
        throw error;
      }
      panel.editor = null;
    }, { success: added ? "Đã thêm ghi nhớ." : "Đã sửa ghi nhớ.", focusKey: added ? "add" : `edit-${editor.id}` });
  };
  const select = h("select", { id: "memory-edit-kind", on: { change: () => { editor.kind = select.value; } } }, KINDS.map(([kind, text]) => h("option", { value: kind, text, selected: kind === editor.kind })));
  return [
    h("h2", { text: added ? "Thêm ghi nhớ" : "Sửa ghi nhớ" }),
    h("form", { class: "memory-editor", on: { submit, keydown: (event) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      event.stopPropagation();
      leaveEditor().then((left) => { if (left) cancel(); });
    } } },
    area("text", "Tóm tắt một câu", 2, MAX_ENTRY_CHARS, "Ví dụ: Là tổ trưởng khu phố 5."),
    area("body", "Nội dung (Markdown, không bắt buộc)", 10, MAX_NOTE_CHARS, "Chi tiết, lý do và khi nào Aevra nên dùng ghi nhớ này."),
    h("div", { class: "memory-field" }, h("label", { for: "memory-edit-kind", text: "Loại" }), select),
    h("div", { class: "button-row" },
      h("button", { type: "submit", class: "primary", disabled: busy, text: "Lưu" }),
      h("button", { type: "button", class: "secondary", text: "Hủy", on: { click: cancel } }))),
  ];
}

async function removeEntry(entry) {
  if (!await confirmDialog({ title: "Xóa ghi nhớ", message: `Xóa ghi nhớ "${entry.text.slice(0, 120)}"? Aevra sẽ không còn nhớ điều này.`, confirmLabel: "Xóa", danger: true })) return;
  if (!panel) return;
  const order = rows();
  const index = order.findIndex((row) => row.id === entry.id);
  await act(async () => {
    await client.deleteEntry(entry.id);
    // The next note takes its place.
    panel.selected = (order[index + 1] || order[index - 1])?.id || null;
    panel.open = false;
  }, { success: "Đã xóa ghi nhớ.", focusKey: "add" });
}
