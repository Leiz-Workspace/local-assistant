/** Conversation view: messages, tool cards, live agent steps, artifact chips, thumbnails and media players, reasoning, statistics, actions and version navigation. */
import { agentStepView, stepsSummaryView, artifactContentUrl, connectorApprovalNotice, connectorApprovalView, memoryApprovalNotice, memoryApprovalView, planCardView, playerArtifacts, playerKind, thumbnailArtifacts } from "../agent.js";
import { ERRORS, describe } from "../api.js";
import { HISTORY_LEFT_OUT_TEXT } from "../codes.js";
import { droppedPairs, fallbackText } from "../context.js";
import { cutAnswer } from "../history.js";
import { uploadPicture } from "../image_edit.js";
import { omittedFilesText, recordingName, shortenedFilesText, unreadEarlierText } from "../limits.js";
import { memoryItemView, normalizeMemoryRecord } from "../memory.js";
import { renderMarkdown } from "../markdown.js";
import { automaticOpen, createReasoningState, reasoningHint } from "../reasoning.js";
import { settings } from "../settings.js";
import { downloadFormats, MEDIA_WAITING, MUSIC_TOOL, previewKind, toolSpec, toolSummary } from "../tools.js";
import { siblings } from "../tree.js";
import { codeRunView } from "./code_run_view.js";
import { bubbleContent, commandName } from "./command_name.js";
import { MOD_KEY, confirmDialog, formatBytes, formatDuration, h, icon, menu } from "./dom.js";
import { summaryView } from "./summary_view.js";
import { videoCard } from "./video_view.js";

// Focus that was on a control which disappears after the action moves to the matching message action.
const SEND_EDIT = "Gửi bản sửa";
const FOCUS_ALIAS = { "edit-save": "edit", "edit-cancel": "edit", editor: "edit", retry: "refresh", continue: "refresh" };

function actionButton(name, label, onClick, extra = {}) {
  return h("button", { type: "button", class: "icon-button small", title: label, "aria-label": label, dataset: { act: name }, on: { click: onClick }, ...extra }, icon(name));
}

/** Icon, label and pressed state of the read-aloud button for one reading state. */
function speakerLook(reading) {
  if (!reading) return { icon: "speaker", label: "Đọc to bằng giọng Trúc Ly", pressed: false };
  const label = reading.phase === "playing" ? `Dừng đọc (đang đọc đoạn ${reading.index + 1}/${reading.total})` : "Dừng đọc (đang tạo giọng đọc)";
  return { icon: "stop", label, pressed: true };
}

function applySpeaker(button, reading) {
  const look = speakerLook(reading);
  button.replaceChildren(icon(look.icon));
  button.title = look.label;
  button.setAttribute("aria-label", look.label);
  button.setAttribute("aria-pressed", String(look.pressed));
  button.classList.toggle("active", look.pressed);
}

function addCodeCopy(container, onCopy) {
  container.querySelectorAll("pre").forEach((pre) => {
    if (pre.querySelector(".code-copy")) return;
    const code = pre.querySelector("code");
    pre.append(h("button", { type: "button", class: "code-copy", title: "Sao chép code", "aria-label": "Sao chép code", on: { click: () => onCopy(code?.textContent || "") } }, icon("copy")));
  });
}

function hostOf(url) {
  try { return new URL(url).host; } catch { return ""; }
}

const ARTIFACT_ICONS = { table: "table", image: "image", svg: "image" };
// Thumbnail elements kept across re-renders so an image is fetched once per page, not on every render.
const MAX_THUMBNAILS = 48;
// Players that hold their file in memory; the oldest one that is not playing gives it back.
const MAX_PLAYERS = 8;

function stats(message) {
  const parts = [];
  const tokens = message.usage?.completion_tokens;
  if (tokens) parts.push(`${tokens.toLocaleString("vi-VN")} token`);
  if (tokens && message.timing?.generationMs > 0) parts.push(`${(tokens / (message.timing.generationMs / 1000)).toFixed(1)} token/s`);
  if (message.timing?.totalMs) parts.push(formatDuration(message.timing.totalMs));
  if (message.timing?.firstTokenMs) parts.push(`token đầu ${formatDuration(message.timing.firstTokenMs)}`);
  if (message.context?.input_tokens) parts.push(`input ${Number(message.context.input_tokens).toLocaleString("vi-VN")}`);
  return parts.join(" · ");
}

export function createChatView(handlers) {
  const list = h("div", { class: "messages", role: "log", "aria-label": "Hội thoại", "aria-live": "off" });
  const toBottom = h("button", { type: "button", class: "to-bottom", title: "Xuống cuối", "aria-label": "Xuống cuối hội thoại", hidden: true, on: { click: () => scrollToBottom(true) } }, icon("arrowDown"));
  const scroller = h("div", { class: "chat-scroll" }, list);
  const node = h("div", { class: "chat-view" }, scroller, toBottom);
  let follow = true;
  const rawViews = new Set();
  // Manual open/close choices on reasoning blocks, kept across re-renders for this page only.
  const reasoningOpen = createReasoningState();
  // Manual open/close choices on the collapsed agent-steps block; closed unless the owner opens it.
  const stepsOpen = createReasoningState();
  // Manual open/close choices on tool cards, by tool call id, kept across re-renders for this page only.
  const toolOpen = new Map();
  // Message id + artifact id -> thumbnail button; oldest entries are dropped first.
  const thumbnails = new Map();
  // Message id + artifact id -> started player. Reusing the element keeps playback across re-renders.
  const players = new Map();
  // Answers this page saw streaming; the newest one loads its audio by itself once it finishes.
  const live = new Set();
  let streamingNodes = null;
  let pendingFocus = null;
  let pendingFrame = 0;
  // The open inline editor; its text lives here, so any re-render restores it instead of dropping it.
  let editing = null;
  // Compact boundaries whose summary the reader opened, kept across re-renders for this page only.
  const summaryOpen = new Set();

  scroller.addEventListener("scroll", () => {
    const distance = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight;
    follow = distance < 80;
    toBottom.hidden = follow;
  });

  function scrollToBottom(force = false) {
    if (force || (follow && settings.autoScroll)) {
      scroller.scrollTop = scroller.scrollHeight;
      follow = true;
      toBottom.hidden = true;
    }
  }

  function navigator(nodes, message) {
    const ids = siblings(nodes, message.id);
    if (ids.length < 2) return null;
    const index = ids.indexOf(message.id);
    return h("span", { class: "versions", role: "group", "aria-label": "Phiên bản" },
      actionButton("chevronLeft", "Phiên bản trước", () => handlers.onSwitch(message.id, -1), { disabled: index === 0 }),
      h("span", { class: "version-count", text: `${index + 1}/${ids.length}` }),
      actionButton("chevronRight", "Phiên bản sau", () => handlers.onSwitch(message.id, 1), { disabled: index === ids.length - 1 }));
  }

  function speaker(name) {
    return h("h3", { class: "visually-hidden", text: name });
  }

  function userMessage(nodes, message, busy, compacted = false) {
    const files = (message.attachments || []).map((file) => {
      const picture = uploadPicture(file);
      return h("span", { class: "chip-file" }, icon("file"), h("span", { class: "chip-name", text: recordingName(file.name) || file.name }), handlers.pagesLine?.(file) || null, picture ? editButton(picture, message.id) : null);
    });
    return h("article", { class: `message user${compacted ? " compacted" : ""}`, dataset: { id: message.id } },
      speaker("Bạn"),
      files.length ? h("div", { class: "message-files" }, files) : null,
      editing?.id === message.id ? editorFor(message, busy) : h("div", { class: "bubble" }, bubbleContent(message)),
      h("div", { class: "message-meta" },
        navigator(nodes, message),
        h("span", { class: "message-actions" },
          actionButton("copy", "Sao chép", () => handlers.onCopy(message.content)),
          actionButton("edit", "Sửa và gửi lại", () => openEditor(message, (text) => handlers.onEdit(message.id, text), SEND_EDIT), { disabled: busy }),
          actionButton("branch", "Tách nhánh thành hội thoại mới", () => handlers.onFork(message.id)),
          actionButton("trash", "Xóa", () => handlers.onDelete(message.id), { disabled: busy }))));
  }

  async function openEditor(message, onSave, saveLabel) {
    if (editing?.id === message.id) {
      list.querySelector('[data-act="editor"]')?.focus();
      return;
    }
    if (editing && editing.value !== editing.original && !await confirmDialog({ title: "Bỏ thay đổi", message: "Bỏ nội dung đang sửa ở tin nhắn khác?", confirmLabel: "Bỏ thay đổi", danger: true })) return;
    rawViews.delete(message.id);
    edit(message, message.content, onSave, saveLabel);
    handlers.onRerender();
  }

  function edit(message, value, onSave, saveLabel) {
    editing = { id: message.id, convId: message.convId, value, original: message.content, onSave, saveLabel, start: value.length, end: value.length, focus: true };
  }

  function editorFor(message, busy) {
    const current = editing;
    const remember = () => {
      current.value = area.value;
      current.start = area.selectionStart;
      current.end = area.selectionEnd;
    };
    const area = h("textarea", { rows: Math.min(12, Math.max(3, current.value.split("\n").length)), "aria-label": "Sửa tin nhắn", dataset: { act: "editor" }, value: current.value, on: { input: remember, select: remember, keyup: remember, mouseup: remember } });
    // Focus is on the editor or its Hủy button here; the re-render moves it to the message's edit action
    // (or parks it on the title while that action is disabled).
    const cancel = async () => {
      if (current.value !== current.original && !await confirmDialog({ title: "Bỏ thay đổi", message: "Bỏ nội dung vừa sửa?", confirmLabel: "Bỏ thay đổi", danger: true })) return;
      if (editing === current) editing = null;
      handlers.onRerender();
    };
    const kept = message.role === "user" ? [...(message.attachments || []).map((file) => file.name), ...(message.skill ? [`Skill ${message.skill.label || ""}`] : [])] : [];
    const editor = h("form", { class: "message-editor", on: { submit: (event) => {
      event.preventDefault();
      const text = area.value.trim();
      if (!text || busy) return;
      // The editor closes only when the app accepts the edit; a refused edit keeps the text.
      if (current.onSave(text) === false) return;
      if (editing === current) editing = null;
    } } },
    area,
    kept.length ? h("p", { class: "muted", text: `Giữ nguyên: ${kept.join(", ")}` }) : null,
    h("div", { class: "button-row" },
      h("button", { type: "button", class: "secondary", text: "Hủy", dataset: { act: "edit-cancel" }, on: { click: cancel } }),
      h("button", { type: "submit", class: "primary", text: current.saveLabel, dataset: { act: "edit-save" }, disabled: busy, title: busy ? "Đợi câu trả lời hiện tại xong" : null })));
    area.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
        event.preventDefault();
        editor.requestSubmit();
      } else if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        cancel();
      }
    });
    return editor;
  }

  function retryButton(message, busy) {
    return h("button", { type: "button", class: "secondary", text: "Thử lại", dataset: { act: "retry" }, disabled: busy, on: { click: () => handlers.onRegenerate(message.id) } });
  }

  /** "Viết tiếp" under a cut answer; only the last one, because the new question goes to the end of the chat. */
  function continueButton(message, busy) {
    return h("button", { type: "button", class: "secondary", text: "Viết tiếp", dataset: { act: "continue" }, disabled: busy, on: { click: () => handlers.onContinue(message.id) } });
  }

  function reasoningBlock(message, streaming) {
    if (!settings.showReasoning || !message.reasoning) {
      const hint = reasoningHint(message, { showReasoning: settings.showReasoning, streaming });
      return hint ? h("p", { class: "note muted reasoning-hint", text: hint }) : null;
    }
    const automatic = automaticOpen({ streaming, expand: settings.expandReasoning });
    const details = h("details", { class: "reasoning", open: reasoningOpen.isOpen(message.id, automatic) }, h("summary", { text: streaming && !message.content ? "Đang suy nghĩ…" : "Suy nghĩ" }), h("div", { class: "md", html: renderMarkdown(message.reasoning) }));
    // Toggles the page causes match the automatic state and are dropped; only the user's choices stay.
    details.addEventListener("toggle", () => reasoningOpen.record(message.id, details.open, automatic));
    return details;
  }

  /** One collapsible card per tool call: name, argument, state and summary; details stay plain text. */
  function toolCard(record) {
    const view = toolSummary(record);
    const spec = toolSpec(record.name);
    const details = h("details", { class: `tool-card tool-${view.tone}`, open: toolOpen.get(record.id) === true, dataset: { tool: record.id } },
      h("summary", {},
        icon(spec?.icon || "tool"),
        commandName(view.title),
        view.arguments ? h("span", { class: "tool-args", text: view.arguments, title: view.arguments }) : null,
        h("span", { class: "tool-state", role: record.state === "running" ? "status" : null, text: view.state }),
        view.summary ? h("span", { class: "tool-summary", text: view.summary }) : null),
      h("div", { class: "tool-body" },
        h("p", { class: "muted", text: [view.label, record.effect === "A" ? "lớp A (tạo tệp mới)" : "lớp R (chỉ đọc)", view.meta].filter(Boolean).join(" · ") }),
        view.code ? h("p", { class: "tool-error-text", text: describe({ code: view.code }) }) : null,
        view.rows.length ? h("dl", { class: "tool-rows" }, view.rows.map(([label, value]) => h("div", {}, h("dt", { text: label }), h("dd", { text: value })))) : null,
        view.sources.length ? h("ol", { class: "tool-sources" }, view.sources.map((source) => h("li", {},
          source.id ? h("span", { class: "source-id", text: `[${source.id}]` }) : null,
          h("a", { href: source.url, target: "_blank", rel: "noopener noreferrer", text: source.title }),
          h("small", { text: hostOf(source.url) })))) : null,
        view.notes.map((note) => h("p", { class: "note muted", text: note }))));
    details.addEventListener("toggle", () => toolOpen.set(record.id, details.open));
    return details;
  }

  /** One chip per stored artifact with Tải về, Xem trước when the server can build one, and in the
   * desktop app Mở bằng ứng dụng. */
  function artifactChip(artifact, messageId) {
    const kind = previewKind(artifact);
    const formats = downloadFormats(artifact);
    return h("div", { class: "artifact-chip", dataset: { artifact: artifact.id } },
      icon(ARTIFACT_ICONS[kind] || (playerKind(artifact) === "audio" ? "music" : "file")),
      h("span", { class: "artifact-info" }, h("span", { class: "chip-name", text: artifact.name, title: artifact.name }), h("small", { text: formatBytes(artifact.size) })),
      h("span", { class: "artifact-actions" },
        h("button", { type: "button", class: "chip-action", dataset: { act: "download" }, "aria-label": `Tải về ${artifact.name}`, on: { click: () => handlers.onDownload?.(artifact) } }, icon("download"), h("span", { text: "Tải về" })),
        formats.length ? h("button", { type: "button", class: "chip-action", dataset: { act: "download-as" }, "aria-haspopup": "menu", "aria-label": `Tải ${artifact.name} về dạng khác`, on: { click: (event) => menu(event.currentTarget, formats.map(([format, label, description]) => ({ label, description, onSelect: () => handlers.onDownload?.(artifact, format) }))) } }, h("span", { text: "Dạng khác" })) : null,
        kind ? h("button", { type: "button", class: "chip-action", dataset: { act: "preview" }, "aria-label": `Xem trước ${artifact.name}`, "aria-controls": "preview-panel", on: { click: (event) => handlers.onPreview?.(artifact, event.currentTarget) } }, icon("eye"), h("span", { text: "Xem trước" })) : null,
        handlers.canOpen?.(artifact) ? h("button", { type: "button", class: "chip-action", dataset: { act: "open" }, "aria-label": `Mở ${artifact.name} bằng ứng dụng`, on: { click: (event) => handlers.onOpen?.(artifact, event.currentTarget) } }, icon("external"), h("span", { text: "Mở bằng ứng dụng" })) : null,
        editButton(artifact, messageId)));
  }

  /** "Sửa ảnh" on a picture (ADR-227 WP14), only while /status reports an edit backend; it says so while an edit runs. */
  function editButton(picture, messageId) {
    if (!handlers.canEdit?.(picture)) return null;
    const running = Boolean(handlers.isEditingImage?.(picture));
    return h("button", { type: "button", class: "chip-action", dataset: { act: "edit-image" }, disabled: running, "aria-label": `${running ? "Đang sửa ảnh" : "Sửa ảnh"} ${picture.name}`, on: { click: (event) => handlers.onEditImage?.(picture, event.currentTarget, messageId) } }, icon("edit"), h("span", { text: running ? "Đang sửa…" : "Sửa ảnh" }));
  }

  /**
   * A memory.remember step stopped in propose mode (ADR-207 §8): the exact text of the memory proposal the
   * server created, with Lưu / Bỏ qua while it can still be decided, else the final outcome.
   */
  function memoryCard(message, step, view) {
    const choose = (choice) => () => handlers.onMemoryApproval?.(message.id, step.call_id, choice);
    return h("li", { class: `tool-card agent-step memory-approval tool-${view.tone}`, dataset: { step: step.call_id, approval: "memory" } },
      h("div", { class: "memory-approval-body" },
        h("strong", { text: view.title }),
        view.text ? h("pre", { class: "raw memory-approval-text", text: view.text }) : null,
        h("p", { class: view.tone === "error" ? "tool-error-text" : "muted", role: "status", text: view.line }),
        view.buttons ? h("div", { class: "button-row" },
          h("button", { type: "button", class: "primary", dataset: { act: "memory-save" }, disabled: view.busy, on: { click: choose("save") }, text: "Lưu" }),
          h("button", { type: "button", class: "secondary", dataset: { act: "memory-skip" }, disabled: view.busy, on: { click: choose("skip") }, text: "Bỏ qua" })) : null));
  }

  /**
   * A connector call stopped for approval (ADR-213 §18, §19): the tool's Vietnamese label and class badge
   * (Tạo / Ghi / Không hoàn tác được), the red warning of a send/delete/trash card, the host's plain-text
   * preview or diff (textContent only), the outside-content warning, Duyệt / Từ chối while the call can
   * still be decided, then the outcome and the result of an approved call.
   */
  function connectorCard(message, step, view) {
    const choose = (choice) => () => handlers.onConnectorApproval?.(message.id, step.call_id, choice);
    return h("li", { class: `tool-card agent-step connector-approval connector-${view.kind} tool-${view.tone}`, dataset: { step: step.call_id, approval: "connector", actionClass: view.kind } },
      h("div", { class: "connector-approval-body" },
        h("div", { class: "connector-approval-head" },
          h("strong", { text: view.title }),
          view.badge ? h("span", { class: "badge connector-approval-class", dataset: { actionClass: view.kind }, text: view.badge }) : null),
        view.danger ? h("p", { class: "connector-approval-danger", role: "alert", text: view.danger }) : null,
        view.warning ? h("p", { class: "connector-approval-warning", role: "note", text: view.warning }) : null,
        view.preview ? h("pre", { class: "raw connector-approval-preview", text: view.preview }) : null,
        h("p", { class: view.tone === "error" ? "tool-error-text" : "muted", role: "status", text: view.line }),
        view.result ? h("pre", { class: "raw connector-approval-result", text: view.result }) : null,
        view.buttons ? h("div", { class: "button-row" },
          h("button", { type: "button", class: view.kind === "destructive" ? "danger" : "primary", dataset: { act: "connector-approve" }, disabled: view.busy, on: { click: choose("approve") }, text: "Duyệt" }),
          h("button", { type: "button", class: "secondary", dataset: { act: "connector-reject" }, disabled: view.busy, on: { click: choose("reject") }, text: "Từ chối" })) : null));
  }

  /**
   * What Aevra changed in memory for this answer (ADR-207): the chip "Đã cập nhật bộ nhớ" with the
   * operations and Hoàn tác, or the card "Aevra muốn ghi nhớ" with Lưu / Bỏ qua for a turn that read
   * outside content. A proposal already shown as a propose-mode step card is not shown twice.
   */
  function memoryChanges(message) {
    const record = normalizeMemoryRecord(message.memory);
    if (!record?.items.length) return null;
    const stepProposals = new Set((Array.isArray(message.agentSteps) ? message.agentSteps : []).map((step) => step?.approval?.request_id).filter(Boolean));
    const items = record.items.filter((item) => !(item.type === "proposed" && stepProposals.has(item.proposal_id)));
    if (!items.length) return null;
    return h("div", { class: "memory-changes", role: "group", "aria-label": "Thay đổi bộ nhớ" }, items.map((item) => {
      const view = memoryItemView(item, (code) => ERRORS[code]);
      const key = item.change_id || item.proposal_id;
      if (view.kind === "chip") {
        return h("div", { class: `memory-chip tool-${view.tone}`, dataset: { memory: key } },
          h("details", { class: "memory-chip-details" },
            h("summary", {}, icon("memory"), h("span", { text: view.title })),
            h("ul", { class: "memory-ops" }, view.lines.map((line) => h("li", { text: line })))),
          view.undo ? h("button", { type: "button", class: "chip-action", dataset: { act: "memory-undo" }, disabled: view.busy, "aria-label": `Hoàn tác cập nhật bộ nhớ: ${view.lines.join("; ")}`.slice(0, 300), on: { click: () => handlers.onMemoryUndo?.(message.id, item.change_id) } }, icon("refresh"), h("span", { text: view.busy ? "Đang hoàn tác…" : "Hoàn tác" })) : null,
          view.error ? h("p", { class: "tool-error-text", role: "status", text: view.error }) : null);
      }
      const choose = (choice) => () => handlers.onMemoryProposal?.(message.id, item.proposal_id, choice);
      return h("div", { class: `tool-card memory-approval memory-proposal-card tool-${view.tone}`, dataset: { memory: key } },
        h("div", { class: "memory-approval-body" },
          h("strong", {}, icon("memory"), " ", view.title),
          h("ul", { class: "memory-ops" }, view.lines.map((line) => h("li", { text: line }))),
          view.reasonLine ? h("p", { class: "muted", text: view.reasonLine }) : null,
          view.status ? h("p", { class: "muted", role: "status", text: view.status }) : null,
          view.error ? h("p", { class: "tool-error-text", role: "status", text: view.error }) : null,
          view.buttons ? h("div", { class: "button-row" },
            h("button", { type: "button", class: "primary", dataset: { act: "memory-accept" }, disabled: view.busy, on: { click: choose("accept") }, text: "Lưu" }),
            h("button", { type: "button", class: "secondary", dataset: { act: "memory-reject" }, disabled: view.busy, on: { click: choose("reject") }, text: "Bỏ qua" })) : null));
    }));
  }

  /**
   * The agent's working steps (tool calls, code runs with their programs and output) sit in one block that
   * stays collapsed until the owner opens it, like the reasoning; its summary names the running step. Cards
   * that wait for the owner (memory and connector approvals) stay outside the block, always visible.
   */
  function agentSteps(message) {
    const steps = Array.isArray(message.agentSteps) ? message.agentSteps.filter(Boolean) : [];
    if (!steps.length) return null;
    const cards = [];
    const work = [];
    for (const step of steps) {
      const card = memoryApprovalView(step);
      if (card) { cards.push(memoryCard(message, step, card)); continue; }
      const action = connectorApprovalView(step, (code) => ERRORS[code]);
      if (action) { cards.push(connectorCard(message, step, action)); continue; }
      work.push(step);
    }
    const blocks = [];
    if (work.length) {
      const summary = stepsSummaryView(work, (code) => ERRORS[code]);
      const details = h("details", { class: `agent-process${summary.running ? " running" : ""}`, open: stepsOpen.isOpen(message.id, false) || null },
        h("summary", { role: summary.running ? "status" : null }, icon(summary.running ? "refresh" : summary.failed ? "close" : "check"), h("span", { class: "agent-process-text", text: summary.text })),
        h("ol", { class: "agent-steps", "aria-label": "Các bước Aevra đã làm" }, work.map(stepRow)));
      details.addEventListener("toggle", () => stepsOpen.record(message.id, details.open, false));
      blocks.push(details);
    }
    if (cards.length) blocks.push(h("ol", { class: "agent-steps agent-cards", "aria-label": "Việc cần bạn duyệt" }, cards));
    return blocks.length === 1 ? blocks[0] : h("div", { class: "agent-step-blocks" }, blocks);
  }

  /** One compact row per agent step: what Aevra is doing now, then Đã xong or the Vietnamese failure text. */
  function stepRow(step) {
    {
      const view = agentStepView(step, (code) => ERRORS[code]);
      // A code.run step also shows its program, output and files (ADR-209 §8.5).
      const run = step.tool === "code.run" && step.code_run
        ? codeRunView(step.code_run, { messageFor: (code) => ERRORS[code], onCopy: handlers.onCopy, onPreview: handlers.onPreview, canPreview: (artifact) => Boolean(previewKind(artifact)) })
        : null;
      return h("li", { class: `tool-card agent-step tool-${view.tone}${view.running ? " running" : ""}${run ? " has-code-run" : ""}`, dataset: { step: step.call_id }, role: view.running ? "status" : null },
        icon(view.icon),
        h("span", { class: "agent-step-text", text: view.text }),
        run);
    }
  }

  /** One plan progress row: the step counter of the turn's plan (ADR-212 §6.1), Vietnamese copy only. */
  function planCard(message) {
    const view = planCardView(message.plan);
    if (!view) return null;
    return h("div", { class: `plan-card tool-card tool-${view.running ? "running" : "ok"}${view.running ? " running" : ""}`, role: view.running ? "status" : null },
      icon(view.running ? "refresh" : "check"),
      h("span", { class: "agent-step-text", text: view.text }));
  }

  /**
   * An inline thumbnail of a stored raster image, loaded from the same-origin artifact content route with
   * the session cookie. The element is reused across re-renders; a click opens the preview pane.
   */
  function thumbnail(message, artifact) {
    const key = `${message.id}:${artifact.id}`;
    const kept = thumbnails.get(key);
    // A thumbnail that failed to load is dropped so the next render tries again.
    if (kept && kept.classList.contains("failed")) thumbnails.delete(key);
    else if (kept) {
      thumbnails.delete(key);
      thumbnails.set(key, kept);
      return kept;
    }
    const url = artifactContentUrl(artifact.id);
    if (!url) return null;
    // loading/decoding before src: Firefox decides lazy loading when src is set.
    const image = h("img", { loading: "lazy", decoding: "async", referrerpolicy: "no-referrer", draggable: "false", alt: artifact.name, src: url });
    const button = h("button", { type: "button", class: "artifact-thumb", title: `Xem trước ${artifact.name}`, "aria-label": `Xem trước ảnh ${artifact.name}`, "aria-controls": "preview-panel", dataset: { act: "thumbnail", thumb: artifact.id }, on: { click: (event) => handlers.onPreview?.(artifact, event.currentTarget) } }, image);
    image.addEventListener("error", () => {
      button.classList.add("failed");
      image.replaceWith(h("span", { class: "thumb-error", text: "Không tải được ảnh xem trước." }));
    }, { once: true });
    thumbnails.set(key, button);
    while (thumbnails.size > MAX_THUMBNAILS) thumbnails.delete(thumbnails.keys().next().value);
    return button;
  }

  /**
   * One media player: a button until its file is loaded, then the audio or video element over a blob URL.
   * onStart registers it before each load; drop() frees the file and shows the button again.
   */
  function createPlayer(artifact, onStart) {
    const kind = playerKind(artifact);
    const act = `player-${artifact.id}`;
    const slot = h("div", { class: "player-slot" });
    // The model licence asks for this visible credit.
    const credit = kind === "audio" && artifact.tool === MUSIC_TOOL
      ? h("small", { class: "player-credit" }, "Tạo bằng ", h("a", { href: "https://acemusic.ai", target: "_blank", rel: "noopener noreferrer", text: "ACE Music" }))
      : null;
    let request = null;
    let media = null;
    let url = null;

    function show(...content) {
      const hadFocus = slot.contains(document.activeElement);
      slot.replaceChildren(...content);
      if (hadFocus) slot.querySelector("[data-act]")?.focus({ preventScroll: true });
    }

    function button(iconName, text, extra) {
      return h("button", { type: "button", class: "chip-action", dataset: { act }, "aria-label": `${text} ${artifact.name}`, ...extra }, icon(iconName), h("span", { text }));
    }

    function release() {
      request?.abort();
      if (url) URL.revokeObjectURL(url);
      request = media = url = null;
    }

    function idle() {
      show(button("runs", kind === "audio" ? "Nghe" : "Xem video", { on: { click: () => start(true) } }));
    }

    function fail(text) {
      release();
      show(h("span", { class: "tool-error-text", role: "alert", text }), button("refresh", "Thử lại", { on: { click: () => start(true) } }));
    }

    async function start(play) {
      onStart();
      release();
      const current = request = new AbortController();
      show(button("refresh", "Đang tải…", { "aria-disabled": "true" }));
      let blob;
      try {
        blob = await handlers.loadMedia(artifact, current.signal);
      } catch (error) {
        if (request !== current) return;
        // The session overlay already explains a lost session.
        if (error?.code === "session_required") idle();
        else fail(error?.status === 404 ? "Tệp này không còn trên máy chủ nên không phát được." : describe(error));
        return;
      }
      if (request !== current) return;
      request = null;
      // The type comes from PLAYER_MEDIA, never from the response.
      url = URL.createObjectURL(blob.slice(0, blob.size, artifact.media_type));
      const element = media = h(kind, { controls: true, preload: "metadata", playsinline: kind === "video", "aria-label": artifact.name, dataset: { act }, src: url });
      element.addEventListener("error", () => {
        if (media === element) fail("Trình duyệt không phát được tệp này; hãy bấm Tải về để mở bằng ứng dụng khác.");
      });
      show(element);
      // The browser may refuse to start by itself; the controls still work. Off the page nobody could stop it.
      if (play && element.isConnected) element.play?.()?.catch(() => {});
    }

    idle();
    return {
      node: h("div", { class: `media-player ${kind}`, title: artifact.name }, slot, credit),
      start,
      playing: () => media?.paused === false,
      drop() { release(); idle(); },
    };
  }

  /** The player of one artifact; autoLoad fetches an audio file without a click and does not play it. */
  function mediaPlayer(message, artifact, autoLoad) {
    const key = `${message.id}:${artifact.id}`;
    const kept = players.get(key);
    if (kept) {
      players.delete(key);
      players.set(key, kept);
      return kept.node;
    }
    const player = createPlayer(artifact, () => {
      players.delete(key);
      while (players.size >= MAX_PLAYERS) {
        const [oldest, entry] = [...players].find(([, item]) => !item.playing()) || players.entries().next().value;
        players.delete(oldest);
        entry.drop();
      }
      players.set(key, player);
    });
    if (autoLoad && playerKind(artifact) === "audio") player.start(false);
    return player.node;
  }

  /** One made file outside the chat (the Artifacts panel): its chip and its own picture or player. */
  function fileParts(messageId, artifact) {
    // The parts in the chat keep their own elements, or they would move out of it.
    const shelf = { id: `panel:${messageId}` };
    return [
      artifactChip(artifact, messageId),
      thumbnailArtifacts([artifact]).length ? thumbnail(shelf, artifact) : null,
      handlers.loadMedia && playerKind(artifact) ? mediaPlayer(shelf, artifact, false) : null,
    ].filter(Boolean);
  }

  /** Under an answer whose context lost old pairs: the count, and on the latest answer "Tóm tắt thay vì bỏ". */
  function fallbackNotice(message, busy, latest) {
    const count = droppedPairs(message.context);
    if (!count) return null;
    const action = latest && handlers.onCompact
      ? h("button", { type: "button", class: "chip-action", dataset: { act: "compact-instead" }, disabled: busy, title: busy ? "Đợi câu trả lời hiện tại xong" : null, on: { click: () => handlers.onCompact() } }, icon("refresh"), h("span", { text: "Tóm tắt thay vì bỏ" }))
      : null;
    return h("div", { class: "message-note fallback-note", dataset: { fallback: String(count) } }, h("p", { class: "note muted", text: fallbackText(count) }), action);
  }

  /** The compact boundary: what was summarized, with a disclosure of the summary (text only). */
  function compactDivider(compact) {
    const key = compact.boundaryId;
    const open = summaryOpen.has(key);
    const count = Number(compact.coveredMessages) || 0;
    const label = `Đã tóm tắt ${count} tin nhắn trước`;
    const regionId = `compact-summary-${String(key).replace(/[^\w-]/g, "")}`;
    const region = h("div", { class: "compact-summary", id: regionId, hidden: !open }, open ? summaryView(compact.summary) : null);
    const toggle = h("button", { type: "button", class: "chip-action", "aria-expanded": String(open), "aria-controls": regionId, dataset: { act: "compact-summary" } }, icon(open ? "chevronDown" : "chevronRight"), h("span", { text: open ? "Ẩn bản tóm tắt" : "Xem bản tóm tắt" }));
    toggle.addEventListener("click", () => {
      const next = !summaryOpen.has(key);
      if (next) summaryOpen.add(key);
      else summaryOpen.delete(key);
      // Toggle in place so a long transcript does not re-render.
      toggle.setAttribute("aria-expanded", String(next));
      toggle.replaceChildren(icon(next ? "chevronDown" : "chevronRight"), h("span", { text: next ? "Ẩn bản tóm tắt" : "Xem bản tóm tắt" }));
      region.replaceChildren(...(next ? [summaryView(compact.summary)] : []));
      region.hidden = !next;
    });
    return h("div", { class: "compact-divider", dataset: { boundary: key } },
      h("div", { class: "compact-divider-row" },
        // The visible text follows, so the separator only names the boundary (no duplicate reading).
        h("div", { class: "compact-divider-line", role: "separator", "aria-label": "Ranh giới tóm tắt" }),
        h("span", { class: "compact-divider-text", text: label }),
        compact.mode === "auto" ? h("small", { class: "muted", text: "tự động" }) : null,
        toggle,
        h("div", { class: "compact-divider-line", "aria-hidden": "true" })),
      region);
  }

  function assistantMessage(nodes, message, busy, streaming, compacted = false, latest = false) {
    const raw = rawViews.has(message.id) && !streaming;
    const editingThis = editing?.id === message.id && !streaming;
    const body = editingThis ? editorFor(message, busy)
      : raw ? h("pre", { class: "raw answer", text: message.content })
        : h("div", { class: "md answer", html: message.content ? renderMarkdown(message.content) : "" });
    if (!raw && !editingThis) addCodeCopy(body, handlers.onCopy);
    const tools = Array.isArray(message.tools) ? message.tools.filter(Boolean) : [];
    const artifacts = Array.isArray(message.artifacts) ? message.artifacts.filter(Boolean) : [];
    const toolRunning = tools.some((record) => record.state === "running")
      || (Array.isArray(message.agentSteps) && message.agentSteps.some((step) => step?.state === "running"));
    const images = thumbnailArtifacts(artifacts);
    const playable = handlers.loadMedia ? playerArtifacts(artifacts) : [];
    if (streaming) live.add(message.id);
    const fresh = latest && !streaming && live.delete(message.id);
    const notices = [];
    if (streaming && !message.content && !message.reasoning && (!toolRunning || message.waiting === MEDIA_WAITING)) notices.push(h("p", { class: "pending", text: message.reconnecting || message.waiting || "Aevra đang xử lý…" }));
    else if (streaming && message.reconnecting) notices.push(h("p", { class: "note", role: "status", dataset: { reconnecting: "true" }, text: message.reconnecting }));
    if (message.status === "streaming" && !streaming && handlers.unfinishedText) notices.push(h("p", { class: "note muted", dataset: { unfinished: "true" }, text: handlers.unfinishedText(message) }));
    if (message.status === "stopped") notices.push(h("div", { class: "message-note" }, h("p", { class: "note", text: "Đã dừng theo yêu cầu." }), retryButton(message, busy)));
    if (message.edited) notices.push(h("p", { class: "note muted", text: "Đã sửa tay." }));
    if (message.omitted) notices.push(h("p", { class: "note", text: omittedFilesText(message.omitted, message.omittedNames) }));
    if (message.shortened?.length) notices.push(h("p", { class: "note muted", dataset: { shortened: "true" }, text: shortenedFilesText(message.shortened) }));
    if (message.earlierUnread?.length) notices.push(h("p", { class: "note muted", dataset: { earlierUnread: "true" }, text: unreadEarlierText(message.earlierUnread) }));
    if (message.earlierChats?.length) notices.push(h("p", { class: "note muted", dataset: { earlierChats: "true" } }, "Đã xem lại: ", message.earlierChats.map(({ id, title, at }, index) => [index ? ", " : "", h("a", { href: `#/chat/${id}`, text: title }), ` (${new Date(at).toLocaleDateString("vi-VN", { day: "2-digit", month: "2-digit", year: "numeric" })})`])));
    if (message.hostNotice && ERRORS[message.hostNotice]) notices.push(h("p", { class: "note", dataset: { hostNotice: message.hostNotice }, text: ERRORS[message.hostNotice] }));
    if (message.undecided) notices.push(h("p", { class: "note", text: "Bước soạn trước câu trả lời này bị cắt giữa chừng, nên Aevra đã viết câu trả lời lại từ những gì đang có." }));
    if (message.unthought && !streaming) notices.push(h("p", { class: "note muted", dataset: { unthought: "true" }, text: "Lượt này trả lời không qua bước suy nghĩ." }));
    if (message.thoughtCut && !streaming) notices.push(h("p", { class: "note muted", dataset: { thoughtCut: "true" }, text: "Bước suy nghĩ chưa xong, câu này có thể cần kiểm tra lại." }));
    if (message.duplicates) notices.push(h("p", { class: "note muted", text: `${message.duplicates} tệp đính kèm trùng nội dung với tệp khác nên chỉ gửi cho model một lần.` }));
    // The fallback notice already says that old pairs were left out.
    if (!streaming) notices.push(fallbackNotice(message, busy, latest) || (message.historyLeftOut ? h("p", { class: "note muted", dataset: { historyLeftOut: "true" }, text: HISTORY_LEFT_OUT_TEXT }) : null));
    const memoryNote = memoryApprovalNotice(message);
    const actionNote = memoryNote ? null : connectorApprovalNotice(message, (code) => ERRORS[code]);
    if (memoryNote) {
      // The turn stopped at a memory proposal: the card above shows its state, so no generic approval error.
      notices.push(h("div", { class: "message-note", dataset: { memoryNote: memoryNote.kind } }, h("p", { class: "note", text: memoryNote.text }), memoryNote.retry ? retryButton(message, busy) : null));
    } else if (actionNote) {
      // The turn stopped at a connector approval card (ADR-213 §18): same rule as the memory card.
      notices.push(h("div", { class: "message-note", dataset: { connectorNote: actionNote.kind } }, h("p", { class: "note", text: actionNote.text }), actionNote.retry ? retryButton(message, busy) : null));
    } else if (message.status === "error") notices.push(h("div", { class: "message-error" }, h("p", { text: describe({ code: message.error }) }), latest && handlers.onContinue && cutAnswer(message) ? h("div", { class: "button-row" }, retryButton(message, busy), continueButton(message, busy)) : retryButton(message, busy)));
    const info = settings.showStats && !streaming && message.status === "done" ? stats(message) : "";
    const article = h("article", { class: `message assistant${streaming ? " streaming" : ""}${compacted ? " compacted" : ""}`, dataset: { id: message.id }, "aria-busy": streaming ? "true" : null },
      speaker("Aevra"),
      tools.length ? h("div", { class: "tool-cards" }, tools.map(toolCard)) : null,
      handlers.video ? videoCard(message, { ...handlers.video, blocked: busy }) : null,
      agentSteps(message),
      planCard(message),
      memoryChanges(message),
      artifacts.length ? h("div", { class: "artifact-chips", role: "group", "aria-label": "Tệp Aevra đã tạo" }, artifacts.map((artifact) => artifactChip(artifact, message.id))) : null,
      images.length ? h("div", { class: "artifact-thumbs", role: "group", "aria-label": "Ảnh Aevra đã tạo" }, images.map((artifact) => thumbnail(message, artifact))) : null,
      playable.length ? h("div", { class: "artifact-players", role: "group", "aria-label": "Nhạc và video Aevra đã tạo" }, playable.map((artifact) => mediaPlayer(message, artifact, fresh))) : null,
      reasoningBlock(message, streaming),
      body,
      notices,
      h("div", { class: "message-meta" },
        navigator(nodes, message),
        streaming ? null : h("span", { class: "message-actions" },
          actionButton("copy", "Sao chép", () => handlers.onCopy(message.content), { disabled: !message.content }),
          speakerButton(message),
          actionButton("refresh", "Tạo lại câu trả lời", () => handlers.onRegenerate(message.id), { disabled: busy }),
          actionButton("edit", "Sửa câu trả lời (không gửi lại)", () => openEditor(message, (text) => handlers.onEditAssistant(message.id, text), "Lưu"), { disabled: busy || !message.content }),
          actionButton("code", raw ? "Xem dạng Markdown" : "Xem dạng thô", () => { if (raw) rawViews.delete(message.id); else rawViews.add(message.id); handlers.onRerender(); }, { "aria-pressed": String(raw), disabled: !message.content }),
          actionButton("branch", "Tách nhánh thành hội thoại mới", () => handlers.onFork(message.id)),
          actionButton("trash", "Xóa", () => handlers.onDelete(message.id), { disabled: busy })),
        info ? h("span", { class: "message-stats", text: info }) : null));
    if (streaming) streamingNodes = { article, body, message };
    return article;
  }

  function speakerButton(message) {
    const voice = handlers.readAloud;
    if (!voice?.available() || !message.content) return null;
    const button = h("button", { type: "button", class: "icon-button small speaker-button", dataset: { act: "speaker", message: message.id }, on: { click: () => voice.toggle(message) } });
    applySpeaker(button, voice.state(message.id));
    return button;
  }

  /** Refresh read-aloud buttons in place so a reading update does not re-render the conversation. */
  function updateSpeakers() {
    const voice = handlers.readAloud;
    if (!voice) return;
    list.querySelectorAll('[data-act="speaker"]').forEach((button) => applySpeaker(button, voice.state(button.dataset.message)));
  }

  function emptyState(conversation) {
    return h("div", { class: "empty-chat" },
      h("img", { src: "/aevra/brand/icon-192.png", alt: "" }),
      h("h2", { text: conversation ? conversation.title : "Aevra" }),
      h("p", { text: "Local assistant · dữ liệu giữ trên máy của bạn." }),
      h("p", { class: "muted", text: `${settings.sendOnEnter ? "Enter để gửi · Shift+Enter xuống dòng" : `${MOD_KEY}+Enter để gửi · Enter xuống dòng`} · nút + để thêm tệp, skill hoặc system message.` }));
  }

  /**
   * locked: the conversation belongs to another stack profile, so actions that change it are disabled like while busy.
   * compact: the active summary boundary ({boundaryId, coveredMessages, createdAt, mode, summary}) or null.
   */
  function render({ conversation, nodes, path, streamingId, busy, locked = false, reveal = false, compact = null }) {
    const blocked = busy || locked;
    streamingNodes = null;
    // An editor whose message was deleted from this conversation has nothing left to restore.
    if (editing && conversation && editing.convId === conversation.id && !nodes.has(editing.id)) editing = null;
    if (reveal) follow = true;
    // Re-rendering replaces every message; remember which action had focus to restore it.
    const focused = list.contains(document.activeElement) ? document.activeElement : null;
    const title = document.getElementById("title");
    // While an answer streams its actions are disabled, so focus parks on the title and
    // returns to the same action once the re-render after the stream enables it again.
    const parked = !focused && pendingFocus && (document.activeElement === title || document.activeElement === document.body);
    const dividerFocused = focused?.dataset.act === "compact-summary";
    const focusKey = dividerFocused ? null : focused?.dataset.act
      ? { act: focused.dataset.act, role: focused.closest(".message")?.classList.contains("user") ? "user" : "assistant", index: [...list.querySelectorAll(".message")].indexOf(focused.closest(".message")) }
      : parked ? pendingFocus : null;
    pendingFocus = null;
    if (!path.length) {
      list.replaceChildren(emptyState(conversation));
      return;
    }
    const shown = path.filter((message) => message.role !== "system");
    const boundary = compact?.boundaryId && shown.some((message) => message.id === compact.boundaryId) ? compact.boundaryId : null;
    const latestId = shown.findLast((message) => message.role === "assistant")?.id;
    // Messages up to and including the boundary are summarized: muted, still readable.
    let compacted = Boolean(boundary);
    const items = [];
    for (const message of shown) {
      items.push(message.role === "user"
        ? userMessage(nodes, message, blocked, compacted)
        : assistantMessage(nodes, message, blocked, message.id === streamingId, compacted, message.id === latestId));
      if (message.id === boundary) {
        items.push(compactDivider(compact));
        compacted = false;
      }
    }
    list.replaceChildren(...items);
    scrollToBottom(reveal);
    if (dividerFocused) list.querySelector('[data-act="compact-summary"]')?.focus({ preventScroll: true });
    if (focusKey) {
      const messages = [...list.querySelectorAll(".message")];
      const article = messages[focusKey.index] || messages.filter((item) => item.classList.contains(focusKey.role)).at(-1);
      const alias = FOCUS_ALIAS[focusKey.act];
      const exact = article?.querySelector(`[data-act="${focusKey.act}"]:not([disabled])`) || (alias ? article?.querySelector(`[data-act="${alias}"]:not([disabled])`) : null);
      const target = exact || (blocked ? null : article?.querySelector(".message-actions button:not([disabled])"));
      if (target) target.focus({ preventScroll: true });
      else {
        pendingFocus = focusKey;
        title?.focus({ preventScroll: true });
      }
    }
    // Restore the open editor's caret, and focus it when it was just opened.
    const area = editing ? list.querySelector('[data-act="editor"]') : null;
    if (area && (editing.focus || document.activeElement === area)) {
      if (editing.focus) area.focus({ preventScroll: true });
      area.setSelectionRange(editing.start, editing.end);
      editing.focus = false;
    }
  }

  function updateStreaming() {
    if (pendingFrame) return;
    pendingFrame = window.requestAnimationFrame(() => {
      pendingFrame = 0;
      if (!streamingNodes?.article.isConnected) return;
      const { article, body, message } = streamingNodes;
      body.innerHTML = renderMarkdown(message.content);
      addCodeCopy(body, handlers.onCopy);
      const existing = article.querySelector(".reasoning");
      const fresh = reasoningBlock(message, true);
      if (existing && fresh) {
        existing.querySelector("summary").textContent = message.content ? "Suy nghĩ" : "Đang suy nghĩ…";
        existing.querySelector(".md").innerHTML = renderMarkdown(message.reasoning);
      } else if (fresh) {
        // Keep the reading order of a full render: heading, reasoning, then the answer.
        body.before(fresh);
      }
      if (message.content || message.reasoning) article.querySelector(".pending")?.remove();
      scrollToBottom();
    });
  }

  function resetFollow() {
    follow = true;
    toBottom.hidden = true;
  }

  /** Drop the open editor for a deleted conversation, or any editor when no conversation is given. */
  function discardEdit(convId) {
    if (!convId || editing?.convId === convId) editing = null;
  }

  /** Open the editor of a question again with a text that could not be sent; false when another edit is open. */
  function reopenEdit(message, text) {
    if (editing && editing.value !== editing.original) return false;
    edit(message, text, (value) => handlers.onEdit(message.id, value), SEND_EDIT);
    return true;
  }

  /** Whether the open editor still holds the text a question was asked about. */
  function holdsEdit(messageId, text) {
    return editing?.id === messageId && editing.value.trim() === text;
  }

  return { node, render, fileParts, updateStreaming, scrollToBottom, resetFollow, discardEdit, reopenEdit, holdsEdit, updateSpeakers };
}
