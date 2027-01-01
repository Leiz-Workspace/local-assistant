/** Chat composer: attachments, skill, system message, slash commands, tool suggestions, reasoning, model, context ring, mic, send/stop. */
import { api, describe, reportRouteHint, uploadAttachment } from "../api.js";
import { DOCUMENT_ACCEPT, MAX_ATTACHMENTS, MAX_ATTACHMENTS_TOTAL, MAX_ATTACHMENT_BYTES, MAX_DOCUMENT_UPLOAD_BYTES, MEDIA_ACCEPT, OFFICE_EXTENSIONS, PASTE_FILE_NAME, SHARED_FILES_TEXT, TEXT_EXTENSIONS, documentAllowed, documentBadges, documentFitText, documentKind, evidenceBytes, fitAttachments, imageNoticeText, keptFileId, longDocumentText, normalizePages, pastePlacement, pastedImageName, recordingName, refusedFilesText, safeUploadName, shrunkPdfText, sizeText, stillHearing, uploadLimitFor, uploadTooLargeText } from "../limits.js";
import { PRESETS, labelOf, settings } from "../settings.js";
import { routeHint, suggestTools } from "../prerouter.js";
import { moveActive, pickActive, skillSelection, slashItems, slashKey, timeText } from "../slash.js";
import { availableTools } from "../tools.js";
import { CATEGORY_LABELS, formatTokens } from "./context_panel.js";
import { formatBytes, h, icon, menu, popover, promptDialog, toast } from "./dom.js";
import { loadModels, loadSwitch } from "./status_views.js";
import { activeModel, modelNote, profileName } from "../profile.js";
import { UNKNOWN_SWITCH, canSwitch } from "../stack.js";
import { videoSlashCommand, videoWish } from "../video_job.js";
import { joinDictation, voiceOffNote } from "../voice/voice.js";
import { badgeNode, indexButton, indexErrorText, indexState, startIndex } from "./files_panel.js";

const ACCEPT = TEXT_EXTENSIONS.map((extension) => `.${extension}`).join(",") + ",text/*";
// Two-sentence upload notices need longer than the default toast to be read.
const LONG_TOAST_MS = 8000;
const PDF_ACCEPT = ".pdf,application/pdf";
const OFFICE_ACCEPT = [...OFFICE_EXTENSIONS.map((extension) => `.${extension}`), PDF_ACCEPT].join(",");
const GENERIC_PASTE_NAME = /^(image\.(png|jpe?g|webp|gif|bmp|tiff?|avif|heic|heif))?$/i;
const SLASH_MENU_ID = "composer-slash-menu";
// Suggestion chips follow the draft after a short pause in typing.
const ROUTE_DELAY_MS = 200;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
// How often a waiting message looks whether it can go.
const HOLD_CHECK_MS = 1000;
// The server gives up a page after its own wait for CORE; the file is then sent again after this pause.
const READ_AGAIN_MS = 3000;
// How long a message may wait for the server to keep a text file whose text the page already has.
const KEEP_WAIT_MS = 20000;
const HOLD_READING = "Tin nhắn đang chờ, sẽ tự gửi khi đọc xong tệp đính kèm.";
const HOLD_HEARING = "Tin nhắn đang chờ, sẽ tự gửi khi Aevra chép lời xong.";
const HOLD_EDITED = "Bạn vừa sửa tin nhắn nên nó không chờ gửi nữa; bấm Gửi để chờ lại.";
const HOLD_UNREAD = "Chưa gửi tin nhắn vì có tệp không đọc được; tin nhắn vẫn nằm trong khung soạn.";
const HOLD_DROPPED = "Đã bỏ tin nhắn đang chờ gửi cùng với hội thoại bị xóa.";
const WORKSPACE_GONE_CODES = new Set(["workspace_not_found", "workspace_unavailable"]);

/**
 * GET /skills (ADR-210 §5.7) with the default workspace when one is set, so its .aevra/skills and
 * .claude/skills join the list; a workspace the server no longer knows falls back to no workspace.
 */
export async function loadSkillRows(workspace, request = api) {
  if (typeof workspace === "string" && UUID.test(workspace)) {
    try {
      return await request(`/skills?workspace_id=${encodeURIComponent(workspace)}`);
    } catch (error) {
      if (!WORKSPACE_GONE_CODES.has(error?.code)) throw error;
    }
  }
  return request("/skills");
}

/** The usable rows of GET /skills for the + menu: state ok and not shadowed. */
function usableSkills(rows) {
  return Array.isArray(rows) ? rows.filter((row) => row && row.state === "ok" && !row.shadowed_by && typeof row.name === "string") : [];
}

/** The name a file is shown by: the recording, not the transcript that is kept of it. */
const shownName = (name) => recordingName(name) || name;

function progressText(attachment) {
  if (attachment.phase === "upload") return `Đang tải ${Math.round((attachment.fraction || 0) * 100)}%`;
  if (attachment.phase === "read") return "Đang đọc…";
  if (attachment.phase === "busy") return "Chờ máy rảnh để đọc…";
  if (attachment.phase === "reconnect") return "Đang nối lại…";
  if (attachment.phase === "server") return "Đang chờ máy chủ…";
  if (attachment.phase === "extract" && attachment.kind === "media") return "Đang chuẩn bị nghe…";
  if (attachment.phase === "extract" && attachment.kind === "pdf" && attachment.size > MAX_DOCUMENT_UPLOAD_BYTES) return "Đang thu nhỏ PDF…";
  if (attachment.phase === "extract") return attachment.kind === "image" ? "Đang đọc ảnh…" : "Đang trích…";
  return "Đang chờ…";
}

/** A function that starts the jobs it is given in their order, at most `most` at once. */
function inLine(most) {
  const waiting = [];
  let running = 0;
  const next = () => {
    if (running >= most || !waiting.length) return;
    running += 1;
    Promise.resolve().then(waiting.shift()).catch(() => {}).then(() => {
      running -= 1;
      next();
    });
  };
  return (job) => {
    waiting.push(job);
    next();
  };
}

export function estimateTokens(text) {
  return Math.ceil(String(text || "").length / 3);
}

/** Ring level: critical from 95%, warning from the auto-compact trigger ratio (else 80%). */
export function ringLevel(percent, ratio = null) {
  if (percent >= 95) return "critical";
  return percent >= (ratio > 0 ? Math.round(ratio * 100) : 80) ? "warning" : "normal";
}

/** Ring numbers from the server's usage (ADR-208 §6.5): its input, plus the last answer and the draft estimate. */
export function usageRing(usage, { completionTokens = 0, draftTokens = 0 } = {}) {
  const limit = Number(usage?.input_limit) || 0;
  const used = (Number(usage?.input_tokens) || 0) + (Number(completionTokens) || 0) + (Number(draftTokens) || 0);
  const percent = limit ? Math.round((used / limit) * 100) : 0;
  return { used, limit, percent, level: ringLevel(percent, usage?.auto_compact?.ratio) };
}

/** The largest in-request categories of a usage object, for the ring popover. */
export function largestCategories(usage, count = 5) {
  const rows = Array.isArray(usage?.categories) ? usage.categories : [];
  return rows.filter((row) => row?.in_request && Number(row.tokens) > 0)
    .map((row) => ({ id: row.id, label: CATEGORY_LABELS[row.id] || row.id, tokens: Number(row.tokens) }))
    .sort((a, b) => b.tokens - a.tokens)
    .slice(0, count);
}

function isTextFile(file) {
  const extension = file.name.includes(".") ? file.name.split(".").pop().toLowerCase() : file.name.toLowerCase();
  return file.type.startsWith("text/") || TEXT_EXTENSIONS.includes(extension) || file.type === "application/json";
}

function ring(percent, level) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("class", `ring ring-${level}`);
  svg.setAttribute("aria-hidden", "true");
  const circumference = 2 * Math.PI * 10;
  for (const [className, offset] of [["ring-track", 0], ["ring-value", circumference * (1 - Math.min(100, percent) / 100)]]) {
    const circle = document.createElementNS("http://www.w3.org/2000/svg", "circle");
    circle.setAttribute("cx", "12");
    circle.setAttribute("cy", "12");
    circle.setAttribute("r", "10");
    circle.setAttribute("class", className);
    circle.setAttribute("stroke-dasharray", String(circumference));
    circle.setAttribute("stroke-dashoffset", String(offset));
    svg.append(circle);
  }
  return svg;
}

export function createComposer(handlers) {
  // held: {plain, early} while the draft was sent but has to wait (a file is being read, CORE is paused); it
  // stays in the box until it goes. early: not for the end of a recording. paused: the note of the box while CORE is paused.
  const state = { attachments: [], skill: null, held: null, paused: null, busy: false, readOnly: null, context: null, usage: null, completionTokens: 0, models: null, historyTokens: 0, documents: null, tools: null, video: null };
  // Pre-router: the suggestions for the current draft, the last non-empty ones (reported when the
  // message is sent) and the suggestion set the owner dismissed.
  const route = { current: { rules: [], suggestions: [] }, shown: null, dismissed: "", timer: 0, video: null };
  // The server takes two files of one person at once, so the next ones wait here; a recording of an hour
  // has a line of its own and holds up nothing else.
  const upload = inLine(2);
  const record = inLine(1);
  const progressNodes = new Map();
  // One unsent draft (text, files, skill, held) per conversation, so nothing follows the user into another chat.
  const drafts = new Map();
  let draftKey = null;
  // How the chip of a sent file looked, for a message that comes back.
  const chipLooks = new WeakMap();
  // Slash command menu: close is set while it is open; token tells the current menu from one it replaced.
  const slash = { close: null, token: null, items: [], active: -1, skills: [], skillRequest: 0 };
  const textarea = h("textarea", { rows: 1, placeholder: "Nhắn với Aevra…", "aria-label": "Tin nhắn", spellcheck: true });
  const chips = h("div", { class: "composer-chips" });
  const suggestionRow = h("div", { class: "composer-suggestions", role: "group", "aria-label": "Gợi ý công cụ", hidden: true });
  const fileInput = h("input", { type: "file", multiple: true, accept: ACCEPT, hidden: true });
  const plusButton = h("button", { type: "button", class: "icon-button", title: "Thêm tệp, skill hoặc system message", "aria-label": "Thêm tệp, skill hoặc system message", "aria-haspopup": "menu" }, icon("plus"));
  const reasoningButton = h("button", { type: "button", class: "pill", "aria-haspopup": "menu", title: "Mức reasoning" });
  const modelButton = h("button", { type: "button", class: "pill", "aria-haspopup": "menu", title: "Model" });
  const ringButton = h("button", { type: "button", class: "icon-button ring-button", "aria-haspopup": "dialog" });
  const voice = handlers.voice || null;
  const micButton = h("button", { type: "button", class: "icon-button mic-button", "aria-disabled": "true", "aria-pressed": "false", title: "Nhập bằng giọng nói (stack chưa bật)", "aria-label": "Nhập bằng giọng nói (stack chưa bật)" }, icon("mic"));
  // Recording, transcribing and reading indicator with the controls that apply, including "Tắt giọng nói".
  const voiceText = h("span", { class: "voice-text", role: "status" });
  const voiceTimerText = h("span", { class: "voice-timer", "aria-hidden": "true" });
  const voiceActions = h("span", { class: "voice-actions" });
  const voiceBar = h("div", { class: "voice-bar", hidden: true }, h("span", { class: "voice-dot", "aria-hidden": "true" }), voiceText, voiceTimerText, voiceActions);
  let voiceTicker = 0;
  // The draft that was open when the current dictation started; a new chat may re-key it meanwhile.
  let dictationTarget = null;
  const sendButton = h("button", { type: "submit", class: "send-button", title: "Gửi", "aria-label": "Gửi" }, icon("send"));
  // Shown while the open conversation belongs to another stack profile and is read-only (ADR-201).
  const readOnlyNote = h("p", { class: "composer-readonly", role: "note", id: "composer-readonly", hidden: true });
  const holdText = h("span", { role: "status" });
  const holdCancel = h("button", { type: "button", class: "chip-action", title: "Không tự gửi nữa; tin nhắn vẫn nằm trong khung để bạn sửa", on: { click: () => { unhold(); textarea.focus(); } } }, h("span", { text: "Hủy chờ" }));
  const holdEarly = h("button", { type: "button", class: "chip-action", title: "Gửi ngay với phần đã chép lời", hidden: true, on: { click: () => { state.held = state.held && { ...state.held, early: true }; sendHeld(); } } }, h("span", { text: "Gửi luôn" }));
  const holdNote = h("div", { class: "composer-readonly composer-hold", hidden: true }, holdText, h("span", { class: "actions" }, holdEarly, holdCancel));
  let holdTimer = 0;
  const form = h("form", { class: "composer", "aria-label": "Soạn tin nhắn" },
    readOnlyNote,
    holdNote,
    voiceBar,
    chips,
    suggestionRow,
    textarea,
    h("div", { class: "composer-actions" },
      h("div", { class: "composer-left" }, plusButton, fileInput, reasoningButton, modelButton),
      h("div", { class: "composer-right" }, ringButton, micButton, sendButton)));

  function resize() {
    textarea.style.height = "auto";
    textarea.style.height = `${Math.min(textarea.scrollHeight, window.innerHeight * 0.4)}px`;
    updateRing();
  }

  function attachmentChip(attachment, cut) {
    const name = shownName(attachment.name);
    const meta = h("small", { class: attachment.pending ? "chip-progress" : null, text: attachment.pending ? progressText(attachment) : formatBytes(attachment.size) });
    if (attachment.pending) progressNodes.set(attachment.id, meta);
    const badges = [...(attachment.badges || []), ...(cut && !attachment.truncated ? [{ label: "Chỉ kèm phần đầu", tone: "info" }] : [])].map((badge) => h("span", { class: `chip-badge chip-badge-${badge.tone}`, text: badge.label }));
    const label = attachment.pending ? `Hủy tải tệp ${name}` : `Bỏ tệp ${name}`;
    // The kept file's index state (ADR-209 §10.2), with Index or "Thử lại" when it can be (re)started.
    const indexed = !attachment.pending && attachment.fileId && attachment.indexState ? [badgeNode(attachment.indexState), indexButton(attachment.fileId, attachment.name, attachment.indexState, () => indexAttachment(attachment))] : [];
    return h("span", { class: `chip-file${attachment.pending ? " chip-pending" : ""}`, "aria-busy": attachment.pending ? "true" : null },
      icon(attachment.kind === "image" ? "image" : attachment.kind === "media" ? "mic" : "file"),
      h("span", { class: "chip-name", text: name, title: name }),
      meta,
      badges,
      attachment.pending ? null : handlers.pagesLine?.(attachment) || null,
      indexed,
      h("button", { type: "button", class: "chip-remove", "aria-label": label, title: attachment.pending ? "Hủy" : "Bỏ", on: { click: () => removeAttachment(attachment.id) } }, icon("close")));
  }

  /** Start indexing one kept attachment from its chip; the badge follows the server's state. */
  async function indexAttachment(attachment) {
    try {
      setIndexState(attachment.fileId, await startIndex(attachment.fileId));
    } catch (error) {
      if (error?.code !== "session_required") toast(`${attachment.name}: ${indexErrorText(error)}`, "error");
    }
  }

  /** Apply one file's index state to every draft chip of that file and tell the app (it polls). */
  function setIndexState(fileId, value) {
    let changed = false;
    for (const list of [state.attachments, ...[...drafts.values()].map((draft) => draft.attachments || [])]) {
      for (const item of list) {
        if (item.fileId && item.fileId === fileId && item.indexState !== value) {
          item.indexState = value;
          changed = true;
        }
      }
    }
    handlers.onIndexState?.(fileId, value);
    if (changed) renderChips();
  }

  function renderChips() {
    progressNodes.clear();
    const ready = state.attachments.filter((attachment) => !attachment.pending);
    const parts = fitted(ready);
    const cut = new Set(ready.filter((attachment, index) => parts[index] !== attachment));
    const items = state.attachments.map((attachment) => attachmentChip(attachment, cut.has(attachment)));
    if (state.skill) items.push(h("span", { class: "chip-file chip-skill" }, icon("skills"), h("span", { class: "chip-name", text: `Skill ${state.skill.label}` }), h("button", { type: "button", class: "chip-remove", "aria-label": "Bỏ skill", title: "Bỏ", on: { click: () => { unhold(HOLD_EDITED); state.skill = null; renderChips(); } } }, icon("close"))));
    if (handlers.getSystemPrompt()) items.push(h("span", { class: "chip-file chip-system" }, icon("system"), h("button", { type: "button", class: "chip-link", text: "System message", title: "Sửa system message", on: { click: () => editSystemPrompt() } })));
    chips.replaceChildren(...items);
    chips.hidden = items.length === 0;
    updateRing();
    scheduleRoute(0);
  }

  function routeKey(result) {
    return [...result.suggestions.map((item) => item.command), ...(route.video ? ["video"] : [])].join("\u0000");
  }

  /** Recompute the suggestion chips for the draft; they never change the draft until one is picked. */
  function updateRoute() {
    window.clearTimeout(route.timer);
    route.timer = 0;
    const available = state.readOnly ? null : availableTools(state.tools);
    route.current = suggestTools(textarea.value, { attachments: state.attachments, available });
    if (route.current.suggestions.length) route.shown = route.current;
    route.video = !state.readOnly && !state.paused && state.video?.available ? videoWish(textarea.value) : null;
    renderRoute();
  }

  function scheduleRoute(delay = ROUTE_DELAY_MS) {
    window.clearTimeout(route.timer);
    route.timer = window.setTimeout(updateRoute, delay);
  }

  function renderRoute() {
    const { suggestions } = route.current;
    const visible = (suggestions.length > 0 || route.video !== null) && routeKey(route.current) !== route.dismissed;
    suggestionRow.hidden = !visible;
    if (!visible) {
      suggestionRow.replaceChildren();
      return;
    }
    suggestionRow.replaceChildren(
      h("span", { class: "suggestion-label", text: "Gợi ý:" }),
      ...suggestions.map((item) => h("button", { type: "button", class: "suggestion-chip", title: `Dùng ${item.label} (chưa gửi; bạn xem lại rồi bấm Gửi)`, dataset: { tool: item.tool }, on: { click: () => acceptSuggestion(item) } }, icon("tool"), h("span", { class: "chip-name", text: item.label }))),
      ...(route.video ? [h("button", { type: "button", class: "suggestion-chip", title: "Mở khung tạo video (chưa gửi gì)", dataset: { tool: "video" }, on: { click: () => openVideo(route.video) } }, icon("runs"), h("span", { class: "chip-name", text: "Tạo video" }))] : []),
      h("button", { type: "button", class: "chip-remove", title: "Ẩn gợi ý", "aria-label": "Ẩn gợi ý công cụ", on: { click: () => dismissRoute() } }, icon("close")));
  }

  function acceptSuggestion(item) {
    if (state.readOnly) return;
    reportRouteHint(routeHint("accepted", route.current, { text: item.command, attachments: state.attachments.length }));
    closeSlash();
    unhold(HOLD_EDITED);
    textarea.value = item.command;
    resize();
    textarea.focus();
    textarea.setSelectionRange(textarea.value.length, textarea.value.length);
    updateRoute();
  }

  /** Open the video form over this draft; the draft stays until the job is accepted. */
  function openVideo(wish) {
    if (state.readOnly || pendingUpload()) return;
    handlers.onVideo?.({ ...wish, text: textarea.value.trim(), attachments: sentAttachments() });
  }

  function dismissRoute() {
    if (route.current.suggestions.length) reportRouteHint(routeHint("dismissed", route.current, { attachments: state.attachments.length }));
    route.dismissed = routeKey(route.current);
    renderRoute();
    textarea.focus();
  }

  function resetRoute() {
    window.clearTimeout(route.timer);
    route.timer = 0;
    route.current = { rules: [], suggestions: [] };
    route.shown = null;
    route.video = null;
    route.dismissed = "";
    renderRoute();
  }

  function removeAttachment(id) {
    unhold(HOLD_EDITED);
    state.attachments.find((attachment) => attachment.id === id)?.controller?.abort();
    state.attachments = state.attachments.filter((attachment) => attachment.id !== id);
    renderChips();
  }

  /** The list holding an attachment, whether it is in the open draft or a parked one. */
  function holder(id) {
    if (state.attachments.some((attachment) => attachment.id === id)) return state.attachments;
    for (const stored of drafts.values()) if (stored.attachments?.some((attachment) => attachment.id === id)) return stored.attachments;
    return null;
  }

  /** Drop a file that could not be read; a message waiting for it goes back to being a draft. */
  function discard(id) {
    if (state.attachments.some((attachment) => attachment.id === id)) {
      unhold(HOLD_UNREAD);
      state.attachments = state.attachments.filter((attachment) => attachment.id !== id);
      renderChips();
      return;
    }
    for (const [key, stored] of drafts) {
      if (!stored.attachments?.some((attachment) => attachment.id === id)) continue;
      drafts.set(key, { ...stored, held: null, attachments: stored.attachments.filter((attachment) => attachment.id !== id) });
      if (stored.held) toast(HOLD_UNREAD, "error", LONG_TOAST_MS);
    }
  }

  function abortPending(attachments) {
    for (const attachment of attachments || []) attachment.controller?.abort();
  }

  function showProgress(attachment) {
    const node = progressNodes.get(attachment.id);
    if (node && state.attachments.includes(attachment)) node.textContent = progressText(attachment);
  }

  function documentRefusal(name, kind) {
    if (!state.documents) return `${name}: chưa đọc được khả năng trích tệp của máy chủ, hãy thử lại sau.`;
    if (kind === "media") return `${name}: máy chủ chưa bật phần nghe tệp ghi âm và video.`;
    if (kind === "office" || kind === "text") return `${name}: máy chủ chưa bật trích tệp Word, Excel, PowerPoint và tệp văn bản dài.`;
    if (!state.documents.pdf) return `${name}: máy chủ chưa bật trích PDF và ảnh.`;
    return `${name}: profile đang chạy chưa bật đọc ảnh; chỉ trích được chữ có sẵn trong PDF.`;
  }

  /** Why a file was not attached: a short reason for a list, and the full text when it is the only one. */
  function refusal(file, reason, text = `${file.name}: ${reason}.`) {
    return { name: file.name, reason, text };
  }

  function tooLarge(file, kind) {
    const limit = uploadLimitFor(kind, state.documents);
    return refusal(file, `quá ${sizeText(limit)}`, uploadTooLargeText(file.name, file.size, limit, kind));
  }

  /** Queue one file for server-side extraction behind a pending chip, `chip` when it has one, or return why it is refused. */
  function addDocument(file, kind, chip = null) {
    if (!documentAllowed(kind, state.documents)) return refusal(file, "máy chủ chưa đọc được loại này", documentRefusal(file.name, kind));
    if (file.size === 0) return refusal(file, "tệp rỗng");
    if (file.size > uploadLimitFor(kind, state.documents)) return tooLarge(file, kind);
    const attachment = Object.assign(chip || { id: crypto.randomUUID() }, { name: safeUploadName(file.name, file.type), size: file.size, content: "", kind, pending: true, phase: "queued", fraction: 0, file, controller: new AbortController() });
    if (!chip) state.attachments.push(attachment);
    (kind === "media" ? record : upload)(() => runUpload(attachment));
    return null;
  }

  /** The file read by the server. A server busy with other files or turns, or paused, is no reason to lose it: ask again. */
  async function readByServer(attachment) {
    const { signal } = attachment.controller;
    for (;;) {
      attachment.phase = "upload";
      showProgress(attachment);
      try {
        return await uploadAttachment(attachment.file, attachment.name, {
          signal,
          partBytes: state.documents?.part_bytes,
          paused: () => Boolean(state.paused),
          onProgress: ({ phase, fraction }) => {
            attachment.phase = phase;
            attachment.fraction = fraction;
            showProgress(attachment);
          },
        });
      } catch (error) {
        // 524: a tunnel gave up on the silent wait before the server did.
        if (!["attachment_busy", "inference_busy", "core_paused"].includes(error?.code) && error?.status !== 524) throw error;
      }
      attachment.phase = "busy";
      showProgress(attachment);
      do await new Promise((resolve) => window.setTimeout(resolve, READ_AGAIN_MS)); while (state.paused && !signal.aborted);
      if (signal.aborted) throw new DOMException("Upload aborted", "AbortError");
    }
  }

  async function runUpload(attachment) {
    if (attachment.controller.signal.aborted) return;
    try {
      const result = await readByServer(attachment);
      if (!holder(attachment.id)) return;
      const name = typeof result.name === "string" && result.name && result.name.length <= 256 ? result.name : attachment.name;
      const misfit = documentFitText(name, result.content);
      if (misfit) {
        discard(attachment.id);
        toast(misfit, "error", LONG_TOAST_MS);
        return;
      }
      const fileId = keptFileId(result.file_id);
      // The kept size: a large photo is made smaller, and a clip can only start from a small one. Of a
      // recording only the transcript is kept, so its own size says more.
      Object.assign(attachment, { name, content: result.content, size: attachment.kind === "media" ? attachment.size : result.kept_size ?? attachment.size, pages: normalizePages(result.pages), fileId, pending: false, phase: "done", badges: documentBadges(result), truncated: Boolean(result.truncated), indexState: fileId && result.index_state ? indexState(result.index_state) : null, file: null, controller: null });
      if (fileId && attachment.indexState) handlers.onIndexState?.(fileId, attachment.indexState);
      if (fileId) handlers.onPages?.(attachment, result.pages);
      const done = typeof result.note === "string" && result.note ? `${name}: ${result.note}` : "";
      // What is written of a recording so far is short because it is not all heard yet.
      const long = attachment.kind === "media" ? "" : longDocumentText(name, result);
      for (const notice of [long, imageNoticeText(name, result), done, shrunkPdfText(name, result)]) if (notice) toast(notice, "info", LONG_TOAST_MS);
      if (state.attachments.includes(attachment)) renderChips();
      sendHeld();
    } catch (error) {
      if (error?.name === "AbortError") return;
      discard(attachment.id);
      if (error?.code !== "session_required") toast(`${attachment.name}: ${describe(error)}`, "error", LONG_TOAST_MS);
    }
  }

  /**
   * Have the server keep a small text file, so later turns can open it by id. Its text is already on the
   * chip; a message sent meanwhile waits, so it never goes without the id only for being quick. When the
   * file cannot be kept, or not in time, the message goes with the text alone.
   */
  function keepText(file, attachment) {
    const controller = new AbortController();
    let timer = 0;
    const settle = (result) => {
      if (!attachment.keeping) return;
      window.clearTimeout(timer);
      const fileId = keptFileId(result?.file_id);
      Object.assign(attachment, { keeping: false, controller: null, ...(fileId ? { fileId, indexState: result.index_state ? indexState(result.index_state) : null } : {}) });
      if (fileId && attachment.indexState) handlers.onIndexState?.(fileId, attachment.indexState);
      if (state.attachments.includes(attachment)) renderChips();
      sendHeld();
    };
    // A pause of CORE, or a file of this draft that is still being read, holds the message anyway. Both can
    // hold the line of uploads too, so this file gets a whole wait of its own after them.
    let held = false;
    const giveUp = () => {
      const holding = Boolean(state.paused || holder(attachment.id)?.some((item) => item.pending));
      if (holding || held) {
        held = holding;
        timer = window.setTimeout(giveUp, KEEP_WAIT_MS);
      } else {
        settle(null);
        controller.abort();
      }
    };
    Object.assign(attachment, { keeping: true, controller });
    timer = window.setTimeout(giveUp, KEEP_WAIT_MS);
    upload(() => uploadAttachment(file, safeUploadName(file.name, file.type), { signal: controller.signal }).then(settle, () => settle(null)));
  }

  /** Attach files to the draft that was open when they were chosen, even if the user switches chats while they load. */
  async function addFiles(files) {
    if (state.readOnly) {
      toast(state.readOnly, "error");
      return;
    }
    unhold(HOLD_EDITED);
    const refused = new Map();
    const reading = [];
    for (const file of files) {
      // A file nobody knows by its name goes to the server too, which looks at what it holds.
      const kind = documentKind(file) || (isTextFile(file) ? null : "text");
      if (kind === "text" && !documentAllowed(kind, state.documents)) {
        refused.set(file, refusal(file, "loại tệp không hỗ trợ", `${file.name}: máy chủ chưa đọc được loại tệp này.`));
      } else if (state.attachments.length >= MAX_ATTACHMENTS) {
        refused.set(file, refusal(file, `tối đa ${MAX_ATTACHMENTS} tệp mỗi lượt`));
      } else if (kind) {
        refused.set(file, addDocument(file, kind));
      } else if (file.size > uploadLimitFor("text", state.documents)) {
        // Checked before reading: a huge file is never loaded into the page.
        refused.set(file, tooLarge(file, "text"));
      } else {
        // Every chip is there before the first file is read, so a message sent now waits for all of them.
        const attachment = { id: crypto.randomUUID(), name: file.name.slice(0, 256), size: file.size, content: "", pending: true, phase: "read" };
        state.attachments.push(attachment);
        reading.push([file, attachment]);
      }
    }
    renderChips();
    for (const [file, attachment] of reading) refused.set(file, await readText(file, attachment));
    // One message that names every file left out, in the order chosen and long enough to read.
    const reasons = [...files].map((file) => refused.get(file)).filter(Boolean);
    if (reasons.length) toast(refusedFilesText(reasons, files.length - reasons.length), "error", LONG_TOAST_MS);
  }

  /** Fill the chip of a chosen text file with its text, or drop the chip and return why. */
  async function readText(file, attachment) {
    const refuse = (reason) => {
      discard(attachment.id);
      return reason;
    };
    const text = await file.text().catch(() => null);
    // Removed meanwhile, or its chat was deleted.
    if (!holder(attachment.id)) return null;
    if (text === null) return refuse(refusal(file, "không đọc được dưới dạng văn bản"));
    const kept = documentAllowed("text", state.documents);
    // Not UTF-8: the server knows the older encodings, and what is no text at all.
    const strange = text.includes("\u0000") || text.includes("\uFFFD");
    if (!text.trim()) return refuse(refusal(file, "tệp rỗng"));
    const bytes = evidenceBytes(attachment.name, text);
    if (kept && (strange || bytes > MAX_ATTACHMENT_BYTES)) {
      // The server keeps the whole file and sends back the first lines that fit.
      const reason = addDocument(file, "text", attachment);
      if (reason) return refuse(reason);
      if (state.attachments.includes(attachment)) renderChips();
      return null;
    }
    if (text.includes("\u0000")) return refuse(refusal(file, "không đọc được dưới dạng văn bản"));
    if (bytes > MAX_ATTACHMENT_BYTES) return refuse(refusal(file, `vượt ${MAX_ATTACHMENT_BYTES / 1024} KB văn bản cho một tệp`));
    Object.assign(attachment, { content: text, pending: false, phase: "done" });
    if (kept) keepText(file, attachment);
    if (state.attachments.includes(attachment)) renderChips();
    sendHeld();
    return null;
  }

  async function chooseSkill() {
    let skills = [];
    try {
      skills = usableSkills(await loadSkillRows(settings.workspace));
    } catch (error) {
      if (error.code !== "session_required") toast("Không tải được danh sách skill.", "error");
      return;
    }
    if (!skills.length) {
      menu(plusButton, [{ label: "Chưa có skill nào", disabled: true }, { label: "Mở Skills để tạo skill", icon: "skills", onSelect: () => handlers.openPanel("skills") }], { toggle: false });
      return;
    }
    menu(plusButton, skills.map((skill) => ({
      label: `/${skill.name}`,
      description: [skill.scope === "user" ? "của bạn" : `workspace ${skill.workspace_label || ""}`.trim(), skill.description || ""].filter(Boolean).join(" · "),
      icon: "skills",
      checked: state.skill?.scope === skill.scope && state.skill?.name === skill.name,
      onSelect: () => {
        unhold(HOLD_EDITED);
        state.skill = skillSelection(skill);
        renderChips();
        textarea.focus();
      },
    })), { toggle: false });
  }

  async function editSystemPrompt() {
    const value = await promptDialog({ title: "System message", label: "Chỉ dẫn hệ thống cho hội thoại này", value: handlers.getSystemPrompt(), multiline: true, maxLength: 8000 });
    if (value === null) return;
    await handlers.setSystemPrompt(value.trim());
    renderChips();
  }

  function preset() {
    return handlers.getPreset();
  }

  function renderReasoning() {
    reasoningButton.replaceChildren(icon("brain"), h("span", { text: labelOf(PRESETS, preset()) }), icon("chevronDown"));
    reasoningButton.setAttribute("aria-label", `Mức reasoning: ${labelOf(PRESETS, preset())}`);
  }

  function renderModel() {
    const active = activeModel(state.models);
    const online = active ? active.online !== false && active.loaded !== false : null;
    modelButton.replaceChildren(h("span", { class: `dot ${online === null ? "unknown" : online ? "on" : "off"}`, "aria-hidden": "true" }), h("span", { class: "model-name", text: active?.id || "Model" }), icon("chevronDown"));
    modelButton.setAttribute("aria-label", `Model: ${active?.id || "chưa rõ"}${online === false ? " (không phản hồi)" : ""}`);
  }

  async function refreshModels() {
    try {
      state.models = await loadModels();
    } catch {
      state.models = null;
    }
    renderModel();
    handlers.onModels?.(state.models);
  }

  function limit() {
    return state.context?.input_limit || state.context?.context_size || 32000;
  }

  function draftTokens() {
    return estimateTokens(textarea.value) + Math.min(estimateTokens(state.attachments.map((attachment) => attachment.content).join("")), Math.ceil(MAX_ATTACHMENTS_TOTAL / 3));
  }

  function ringState() {
    if (state.usage) return usageRing(state.usage, { completionTokens: state.completionTokens, draftTokens: draftTokens() });
    // The next request also carries the last answer, so its tokens count as used context.
    const base = state.context ? Number(state.context.input_tokens || 0) + Number(state.context.usage?.completion_tokens || 0) : state.historyTokens;
    const used = base + draftTokens();
    const percent = Math.round((used / limit()) * 100);
    return { used, limit: limit(), percent, level: ringLevel(percent) };
  }

  function updateRing() {
    const { used, limit: total, percent, level } = ringState();
    ringButton.replaceChildren(ring(percent, level));
    ringButton.setAttribute("aria-label", `Context đã dùng khoảng ${percent}%`);
    ringButton.title = `Context: khoảng ${percent}% (${used.toLocaleString("vi-VN")} / ${total.toLocaleString("vi-VN")} token)`;
  }

  let closeContextDetails = null;
  function openContextButton() {
    if (!handlers.onOpenContext) return null;
    return h("button", { type: "button", class: "secondary context-open", text: "Mở Context", on: { click: () => {
      closeContextDetails?.();
      handlers.onOpenContext();
    } } });
  }

  /** Popover with server usage: the total, the five largest categories and the draft estimate. */
  function usageDetails() {
    const usage = state.usage;
    const { used, limit: total, percent } = ringState();
    const rows = largestCategories(usage).map((row) => [row.label, `${row.tokens.toLocaleString("vi-VN")} token`]);
    rows.push(["Bản nháp và tệp (ước tính)", `~${draftTokens().toLocaleString("vi-VN")} token`]);
    return h("div", { class: "context-popover" },
      h("h3", { text: "Context" }),
      h("p", { class: "context-popover-total", text: `Đã dùng khoảng ${percent}% · ${formatTokens(used)} / ${formatTokens(total)} token` }),
      h("dl", {}, rows.map(([label, value]) => [h("dt", { text: label }), h("dd", { text: value })])),
      h("p", { class: "muted", text: usage.exact === false ? "Lần này máy chủ chỉ đo được tổng số; phần bản nháp là ước tính." : "Số liệu theo loại lấy từ máy chủ ở lần đo gần nhất; phần bản nháp là ước tính." }),
      openContextButton());
  }

  function contextDetails() {
    if (state.usage) return usageDetails();
    const context = state.context;
    const draft = draftTokens();
    const rows = [
      ["Preset", labelOf(PRESETS, context?.preset_selected || preset())],
      ["Input lần gửi gần nhất", context ? `${Number(context.input_tokens).toLocaleString("vi-VN")} token` : `~${state.historyTokens.toLocaleString("vi-VN")} token (ước tính)`],
      ["Giới hạn input", `${limit().toLocaleString("vi-VN")} token`],
      ["Context của model", context?.context_size ? `${Number(context.context_size).toLocaleString("vi-VN")} token` : "32.768 token"],
      ["Output tối đa", context?.max_tokens ? `${Number(context.max_tokens).toLocaleString("vi-VN")} token` : "theo preset"],
      ["Bản nháp và tệp", `~${draft.toLocaleString("vi-VN")} token (ước tính)`],
    ];
    if (context?.usage) rows.push(["Token lần trả lời gần nhất", `${context.usage.prompt_tokens ?? "?"} vào · ${context.usage.completion_tokens ?? "?"} ra`]);
    return h("div", { class: "context-popover" }, h("h3", { text: "Context" }), h("dl", {}, rows.map(([label, value]) => [h("dt", { text: label }), h("dd", { text: value })])), h("p", { class: "muted", text: "Số liệu chính xác lấy từ máy chủ sau mỗi lần gửi; phần bản nháp là ước tính." }), openContextButton());
  }

  function voiceButton(label, onClick, className = "secondary") {
    return h("button", { type: "button", class: `${className} voice-action`, text: label, on: { click: onClick } });
  }

  function renderVoice() {
    if (!voice) return;
    const mic = voice.micView();
    micButton.replaceChildren(icon(mic.icon));
    micButton.title = mic.label;
    micButton.setAttribute("aria-label", mic.label);
    micButton.setAttribute("aria-disabled", String(mic.disabled || Boolean(state.readOnly || state.paused)));
    micButton.setAttribute("aria-pressed", String(mic.pressed));
    micButton.dataset.tone = mic.tone;
    const view = voice.view();
    window.clearInterval(voiceTicker);
    voiceTicker = 0;
    voiceBar.hidden = !view;
    if (!view) {
      voiceText.textContent = "";
      voiceActions.replaceChildren();
      return;
    }
    voiceBar.dataset.kind = view.kind;
    voiceBar.dataset.tone = view.tone || "";
    if (voiceText.textContent !== view.text) voiceText.textContent = view.text;
    voiceTimerText.textContent = view.timer || "";
    voiceActions.replaceChildren(...[
      view.stop ? voiceButton("Dừng và nhận dạng", () => voice.toggleDictation(), "primary") : null,
      view.cancel ? voiceButton("Hủy", () => voice.cancelDictation("user_cancelled")) : null,
      view.stopReading ? voiceButton("Dừng đọc", () => voice.stopReading("user_stopped")) : null,
      view.release ? voiceButton("Tắt giọng nói", () => voice.release("owner")) : null,
      view.dismiss ? h("button", { type: "button", class: "icon-button small", title: "Đóng thông báo", "aria-label": "Đóng thông báo", on: { click: () => voice.dismiss() } }, icon("close")) : null,
    ].filter(Boolean));
    if (view.timer) {
      voiceTicker = window.setInterval(() => {
        voiceTimerText.textContent = voice.view()?.timer || "";
      }, 250);
    }
  }

  function voiceUnavailableNote() {
    if (!voice?.capabilities) return voiceOffNote(voice?.offReason);
    if (!voice.enabled) return "Giọng nói đang tắt trong Cài đặt › Giọng nói.";
    return "Stack này không bật đọc chính tả.";
  }

  function insertDictation(target, text) {
    const key = target ? target.key : draftKey;
    if (dictationTarget === target) dictationTarget = null;
    if (key === draftKey) {
      closeSlash();
      unhold(HOLD_EDITED);
      const { value, caret } = joinDictation(textarea.value, text, textarea.selectionStart ?? textarea.value.length, textarea.selectionEnd ?? textarea.value.length);
      textarea.value = value;
      resize();
      textarea.focus();
      textarea.setSelectionRange(caret, caret);
      return;
    }
    const stored = drafts.get(key) || { text: "", attachments: [], skill: null };
    drafts.set(key, { ...stored, held: null, text: joinDictation(stored.text, text).value });
    toast(`Đã chèn văn bản đọc chính tả vào bản nháp của hội thoại lúc bắt đầu ghi.${stored.held ? " Tin nhắn ở đó không chờ gửi nữa; bấm Gửi để chờ lại." : ""}`, "info", LONG_TOAST_MS);
  }

  /** A dictation whose draft is being dropped has nowhere to go, so it is cancelled. */
  function dropDictation(key) {
    if (dictationTarget && (key === undefined || dictationTarget.key === key)) {
      dictationTarget = null;
      voice?.cancelDictation("draft_dropped");
    }
  }

  function setBusy(busy) {
    state.busy = busy;
    sendButton.replaceChildren(icon(busy ? "stop" : "send"));
    sendButton.title = busy ? "Dừng" : "Gửi";
    sendButton.setAttribute("aria-label", busy ? "Dừng tạo câu trả lời" : "Gửi");
    sendButton.classList.toggle("stop", busy);
    sendButton.disabled = sendLocked();
  }

  /** A read-only conversation or a waiting message cannot be sent, but a running answer can still be stopped. */
  function sendLocked() {
    return Boolean(state.readOnly || state.held) && !state.busy;
  }

  /** Lock the composer for a conversation of another profile (note text), or unlock it (null). */
  function setReadOnly(note) {
    const locked = typeof note === "string" && note ? note : null;
    state.readOnly = locked;
    readOnlyNote.hidden = !locked;
    readOnlyNote.textContent = locked || "";
    form.classList.toggle("read-only", Boolean(locked));
    if (locked) closeSlash();
    textarea.disabled = Boolean(locked);
    scheduleRoute(0);
    if (locked) textarea.setAttribute("aria-describedby", readOnlyNote.id);
    else textarea.removeAttribute("aria-describedby");
    plusButton.disabled = Boolean(locked);
    reasoningButton.disabled = Boolean(locked);
    renderHold();
    renderVoice();
  }

  /** While CORE is paused (note text) a message still can be written and sent: it waits. Null when it runs. */
  function setPause(note) {
    const changed = Boolean(note) !== Boolean(state.paused);
    state.paused = note || null;
    renderHold();
    if (!changed) return;
    scheduleRoute(0);
    renderVoice();
  }

  /** Why the message of a draft cannot go now, as the box says it, or null when it can. */
  function waitNote(key, attachments, held = null) {
    const note = handlers.waitNote?.(key);
    if (note) return note;
    if (attachments.some((attachment) => attachment.pending || attachment.keeping)) return HOLD_READING;
    return !held?.early && attachments.some((attachment) => stillHearing(attachment.pages)) ? HOLD_HEARING : null;
  }

  function renderHold() {
    const text = state.readOnly ? "" : (state.held ? waitNote(draftKey, state.attachments, state.held) : state.paused) || "";
    holdNote.hidden = !text;
    // The same text is not written again, so it is not read out again.
    if (holdText.textContent !== text) holdText.textContent = text;
    holdCancel.hidden = !state.held;
    holdEarly.hidden = text !== HOLD_HEARING;
    sendButton.disabled = sendLocked();
  }

  /** The message in the box is only a draft again; `note` says why when the user did not ask for it. */
  function unhold(note = null) {
    if (!state.held) return;
    state.held = null;
    renderHold();
    if (note) toast(note, note === HOLD_UNREAD ? "error" : "info", LONG_TOAST_MS);
  }

  /** Send every waiting message that can go now, each once; the ones of chats that are not open go too. */
  function sendHeld() {
    if (state.held && !state.busy && !waitNote(draftKey, state.attachments, state.held)) {
      const { held } = state;
      // Cleared first: whatever becomes of this try, it is not repeated.
      state.held = null;
      submit(held);
    }
    for (const [key, draft] of [...drafts]) {
      if (!draft.held || waitNote(key, draft.attachments, draft.held)) continue;
      drafts.set(key, { ...draft, held: null });
      const accepted = handlers.onSendParked?.(key, { text: draft.text.trim(), attachments: sentAttachments(draft.attachments), skill: draft.skill, plain: draft.held.plain });
      if (accepted) drafts.delete(key);
    }
    renderHold();
    if (!heldKeys().length) {
      window.clearInterval(holdTimer);
      holdTimer = 0;
    }
  }

  /** The draft keys with a waiting message. */
  function heldKeys() {
    return [...(state.held ? [draftKey] : []), ...[...drafts].filter(([, draft]) => draft.held).map(([key]) => key)];
  }

  /** Whether a file of this draft is still being read; says so, because it cannot be used yet. */
  function pendingUpload() {
    if (!state.attachments.some((attachment) => attachment.pending || attachment.keeping)) return false;
    toast("Tệp đính kèm đang được xử lý. Chờ xong hoặc bỏ tệp đó trước khi gửi.", "error");
    return true;
  }

  // The last share of the files, kept until another list is asked for: every look at a draft needs it.
  let shared = { of: [], result: [] };
  /** The files as one question carries them; the user is told once when they no longer go whole. */
  function fitted(attachments) {
    if (attachments.length !== shared.of.length || attachments.some((item, index) => item !== shared.of[index].item || item.content !== shared.of[index].content)) {
      shared = { of: attachments.map((item) => ({ item, content: item.content })), result: fitAttachments(attachments) };
      const cut = attachments.filter((item, index) => item !== shared.result[index]);
      if (cut.length && !cut.some((item) => item.toldCut)) toast(SHARED_FILES_TEXT, "info", LONG_TOAST_MS);
      for (const item of cut) item.toldCut = true;
    }
    return shared.result;
  }

  function sentAttachments(attachments = state.attachments) {
    const parts = fitted(attachments);
    return attachments.map((attachment, index) => {
      const { name, content, size, fileId, truncated, kind, badges, pages, indexState: shown } = attachment;
      const part = parts[index];
      const file = { name, content: part.content, size, ...(keptFileId(fileId) ? { fileId: keptFileId(fileId) } : {}), ...(part.truncated ? { truncated: true } : {}) };
      // A message that comes back has the whole text of its files again.
      chipLooks.set(file, { kind, badges, pages, indexState: shown, content, truncated });
      return file;
    });
  }

  function holds({ text, attachments }) {
    return textarea.value.trim() === text && JSON.stringify(sentAttachments()) === JSON.stringify(attachments);
  }

  /** Put a message that could not be sent back into its box, before what was typed there since. */
  function putBack(key, { text, attachments = [], skill = null }) {
    joinDraft(key, { text, attachments: attachments.map((file) => ({ ...file, ...chipLooks.get(file), id: crypto.randomUUID() })), skill });
  }

  /** Put a draft before the one of a box; a file still being read keeps its object, which its reader fills in. */
  function joinDraft(key, { text, attachments, skill, held }) {
    const now = key === draftKey ? { text: textarea.value, attachments: state.attachments, skill: state.skill, held: state.held } : drafts.get(key);
    const draft = { text: [text, now?.text].filter(Boolean).join("\n\n"), attachments: [...attachments, ...(now?.attachments || [])], skill: skill || now?.skill || null };
    if (held || now?.held) toast(HOLD_EDITED, "info", LONG_TOAST_MS);
    if (key === draftKey) restoreDraft(draft);
    else drafts.set(key, { ...draft, held: null });
  }

  /** Let the unchanged message in the box of a chat, open or not, wait until it can go; false when it is not there. */
  function hold(key, { text, attachments }, plain) {
    if (key === draftKey) {
      if (!holds({ text, attachments })) return false;
      state.held = { plain };
      renderHold();
    } else {
      const draft = drafts.get(key);
      if (!draft || draft.text.trim() !== text || JSON.stringify(sentAttachments(draft.attachments)) !== JSON.stringify(attachments)) return false;
      drafts.set(key, { ...draft, held: { plain } });
    }
    holdTimer ||= window.setInterval(sendHeld, HOLD_CHECK_MS);
    return true;
  }

  function holdDraft(plain) {
    state.held = { plain };
    holdTimer ||= window.setInterval(sendHeld, HOLD_CHECK_MS);
    closeSlash();
    renderHold();
  }

  function submit({ plain = false, early = false } = {}) {
    if (state.busy) {
      handlers.onStop();
      return;
    }
    if (state.readOnly || state.held) return;
    const text = textarea.value.trim();
    if (!text) {
      textarea.focus();
      return;
    }
    // A command of the page itself (/video, /plan) opens or runs now; only a message can wait.
    if (!handlers.isCommand?.(text) && waitNote(draftKey, state.attachments, { early })) {
      holdDraft(plain);
      return;
    }
    if (pendingUpload()) return;
    const attachments = sentAttachments();
    const accepted = handlers.onSend({ text, attachments, skill: state.skill ? { ...state.skill } : null, plain });
    if (accepted === false) return;
    if (availableTools(state.tools)) reportRouteHint(routeHint("sent", route.shown || route.current, { text, attachments: attachments.length }));
    resetRoute();
    closeSlash();
    // Files and the skill belong to the message just sent; only the system message stays.
    textarea.value = "";
    state.attachments = [];
    state.skill = null;
    renderChips();
    resize();
  }

  function hasDraft() {
    return Boolean(textarea.value || state.attachments.length || state.skill);
  }

  function restoreDraft(draft) {
    closeSlash();
    resetRoute();
    textarea.value = draft?.text || "";
    state.attachments = draft?.attachments || [];
    state.skill = draft?.skill || null;
    state.held = draft?.held || null;
    resize();
    renderChips();
    renderHold();
  }

  /** Switch the composer to another conversation's draft, keeping the current one for later. */
  function useDraft(key) {
    if (key === draftKey) return;
    if (draftKey !== null) {
      if (hasDraft()) drafts.set(draftKey, { text: textarea.value, attachments: state.attachments, skill: state.skill, held: state.held });
      else drafts.delete(draftKey);
    }
    draftKey = key;
    restoreDraft(drafts.get(key));
    drafts.delete(key);
  }

  /**
   * SKILL.md skills for the slash menu, fetched each time the menu opens so new and removed skills
   * show up; the previous list stays until the answer arrives, and a failed fetch drops it.
   */
  function loadSlashSkills() {
    const request = ++slash.skillRequest;
    loadSkillRows(settings.workspace).then((skills) => {
      if (request !== slash.skillRequest) return;
      slash.skills = Array.isArray(skills) ? skills : [];
      if (slash.close) updateSlash();
    }).catch((error) => {
      if (request !== slash.skillRequest) return;
      slash.skills = [];
      if (!slash.close) return;
      if (error?.code !== "session_required") toast("Không tải được danh sách skill.", "error");
      updateSlash();
    });
  }

  function resetSlash() {
    slash.close = null;
    slash.token = null;
    slash.items = [];
    slash.active = -1;
    textarea.removeAttribute("aria-activedescendant");
    textarea.removeAttribute("aria-controls");
  }

  function closeSlash() {
    const close = slash.close;
    resetSlash();
    close?.();
  }

  function renderSlash() {
    const token = {};
    slash.token = token;
    slash.close = menu(textarea, slash.items.map((item, index) => ({
      id: `${SLASH_MENU_ID}-${index}`,
      label: item.label,
      description: item.description,
      icon: item.icon,
      active: index === slash.active,
      disabled: item.disabled || false,
      onSelect: () => runSlash(item),
    })), {
      toggle: false,
      focus: false,
      expanded: false,
      id: SLASH_MENU_ID,
      label: "Lệnh",
      // Escape, Tab, an outside click or another menu closes it from dom.js.
      onClose: () => { if (slash.token === token) resetSlash(); },
    });
    textarea.setAttribute("aria-controls", SLASH_MENU_ID);
    const active = `${SLASH_MENU_ID}-${slash.active}`;
    textarea.setAttribute("aria-activedescendant", active);
    document.getElementById(active)?.scrollIntoView?.({ block: "nearest" });
  }

  /** Open, filter or close the menu for the current draft; it opens only while the whole draft is one "/name" line. */
  function updateSlash() {
    const items = state.readOnly ? [] : slashItems(textarea.value, { skills: slash.skills, preset: preset(), tools: state.tools, video: videoSlashCommand(state.video) });
    if (!items.length) {
      closeSlash();
      return;
    }
    if (!slash.close) loadSlashSkills();
    slash.active = pickActive(items, slash.items[slash.active]?.key);
    slash.items = items;
    renderSlash();
  }

  function fileAccept() {
    const capability = state.documents;
    // The server looks into any file, whatever its name.
    if (capability?.text) return "";
    if (!capability?.pdf) return ACCEPT;
    return `${ACCEPT},${capability.image ? DOCUMENT_ACCEPT : PDF_ACCEPT}${capability.office ? `,${OFFICE_ACCEPT}` : ""}`;
  }

  /** Run a slash command; the "/name" text is removed because it was a command, not a message. */
  async function runSlash(item) {
    closeSlash();
    if (!item || state.readOnly) return;
    if (item.disabled) {
      toast(item.reason || `${item.label.split(" ")[0]}: máy chủ chưa bật công cụ này.`, "error");
      return;
    }
    const action = item.action;
    if (action.type === "tool") {
      // A tool command stays in the draft so the owner adds its argument and sends it.
      textarea.value = action.template;
      resize();
      textarea.focus();
      textarea.setSelectionRange(textarea.value.length, textarea.value.length);
      updateRoute();
      return;
    }
    textarea.value = "";
    resize();
    if (action.type === "skill") {
      state.skill = { ...action.skill };
      renderChips();
      textarea.focus();
    } else if (action.type === "file") {
      chooseFiles(fileAccept());
    } else if (action.type === "system") {
      await editSystemPrompt();
    } else if (action.type === "video") {
      openVideo({ prompt: "" });
    } else if (action.type === "preset") {
      await handlers.setPreset(action.value);
      renderReasoning();
      updateRing();
      toast(`Mức reasoning: ${labelOf(PRESETS, preset())}`);
      textarea.focus();
    } else if (action.type === "time") {
      toast(timeText(new Date()));
      textarea.focus();
    } else if (action.type === "plan") {
      // The command stays as "/plan <run-id> [pause]" so the owner finishes the argument and sends.
      textarea.value = "/plan ";
      resize();
      textarea.focus();
      textarea.setSelectionRange(textarea.value.length, textarea.value.length);
    }
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    submit();
  });
  textarea.addEventListener("input", () => {
    unhold(HOLD_EDITED);
    resize();
    updateSlash();
    scheduleRoute();
  });
  textarea.addEventListener("keydown", (event) => {
    if (slash.close) {
      // While the menu is open, Enter picks the highlighted command instead of sending.
      const key = slashKey(event);
      if (key === "select") {
        event.preventDefault();
        runSlash(slash.items[slash.active]);
        return;
      }
      if (key) {
        event.preventDefault();
        slash.active = moveActive(slash.active, key === "next" ? 1 : -1, slash.items.length);
        renderSlash();
        return;
      }
    }
    if (event.key !== "Enter" || event.isComposing || event.keyCode === 229) return;
    const modifier = event.ctrlKey || event.metaKey;
    if (modifier || (settings.sendOnEnter && !event.shiftKey)) {
      event.preventDefault();
      const text = textarea.value.trim();
      if (!state.busy) submit();
      // The button stops the running answer; during a pause Enter lets the message wait, as the note says.
      else if (state.paused && text && !state.readOnly && !state.held && !handlers.isCommand?.(text)) holdDraft(false);
    }
  });
  textarea.addEventListener("paste", (event) => {
    // Pasted screenshots all arrive as image.png; give each a distinct name before extraction.
    const files = [...(event.clipboardData?.files || [])].map((file) => (documentKind(file) === "image" && GENERIC_PASTE_NAME.test(file.name) ? new File([file], pastedImageName(file.type), { type: file.type }) : file));
    if (files.length) {
      event.preventDefault();
      addFiles(files);
      return;
    }
    const text = event.clipboardData?.getData("text/plain") || "";
    if (settings.pasteToFile > 0 && text.length > settings.pasteToFile) {
      event.preventDefault();
      const placement = pastePlacement({ attachments: sentAttachments(), text, draft: textarea.value });
      if (placement === "attach") {
        // The text is already in memory and every limit was checked, so attach it at once.
        unhold(HOLD_EDITED);
        state.attachments.push({ id: crypto.randomUUID(), name: PASTE_FILE_NAME, size: new TextEncoder().encode(text).length, content: text });
        renderChips();
      } else if (placement === "inline") {
        // It cannot be attached (count, size or total limit): paste it inline while the message stays small enough.
        document.execCommand("insertText", false, text);
        if (handlers.exceedsTurn?.(textarea.value, sentAttachments())) toast("Đã dán trực tiếp, nhưng tin nhắn và tệp đính kèm đang vượt giới hạn một lượt. Bỏ bớt tệp hoặc rút ngắn trước khi gửi.", "error");
        else toast("Không đính kèm được nên đã dán trực tiếp vào tin nhắn.");
      } else {
        toast("Văn bản dán quá lớn cho một tin nhắn. Hãy rút ngắn hoặc chia nhỏ.", "error");
      }
    }
  });
  fileInput.addEventListener("change", () => {
    addFiles([...fileInput.files]);
    fileInput.value = "";
  });
  function chooseFiles(accept) {
    fileInput.accept = accept;
    fileInput.click();
  }

  function documentItem() {
    const capability = state.documents;
    const megabytes = Math.round((capability?.max_upload_bytes || MAX_DOCUMENT_UPLOAD_BYTES) / (1024 * 1024));
    if (!capability) return { label: "Ảnh / PDF", description: "Đang kiểm tra máy chủ…", icon: "image", disabled: true };
    if (!capability.pdf) return { label: "Ảnh / PDF", description: "Máy chủ chưa bật trích PDF và ảnh", icon: "image", disabled: true };
    const office = capability.office ? `,${OFFICE_ACCEPT}` : "";
    if (!capability.image) return { label: capability.office ? "PDF / Office" : "PDF", description: `Trích chữ có sẵn trong PDF${capability.office ? ", Word, Excel, PowerPoint" : ""}, tối đa ${megabytes} MB; profile này chưa đọc ảnh và trang quét`, icon: "file", onSelect: () => chooseFiles(PDF_ACCEPT + office) };
    return { label: capability.office ? "Ảnh / PDF / Office" : "Ảnh / PDF", description: `Tối đa ${megabytes} MB${capability.max_pdf_bytes > capability.max_upload_bytes ? `, PDF tối đa ${sizeText(capability.max_pdf_bytes)}` : ""}; Word, Excel, PowerPoint (cả bản cũ) trích chữ; ảnh (ảnh lớn được thu nhỏ) và trang quét (tối đa ${capability.background_pages || capability.max_vlm_pages} trang) đọc bằng vision local, cần kiểm tra`, icon: "image", onSelect: () => chooseFiles(DOCUMENT_ACCEPT) };
  }

  /** What a message takes, and how much of it one question really carries. */
  function fileLimits() {
    const shown = `${MAX_ATTACHMENT_BYTES / 1024} KB`;
    if (!documentAllowed("text", state.documents)) return `Tối đa ${MAX_ATTACHMENTS} tệp, mỗi tệp ${shown}`;
    return `Mọi loại tệp, tối đa ${MAX_ATTACHMENTS} tệp một tin nhắn, mỗi tệp ${sizeText(uploadLimitFor("text", state.documents))}. Mỗi câu trả lời chỉ đọc thẳng được khoảng 20–25 trang chữ của mọi tệp cộng lại; phần còn lại vẫn được lưu, hãy hỏi rõ cần tìm gì.`;
  }

  /** Recordings and videos, when the server can hear them. */
  function recordingItem() {
    const media = state.documents?.media;
    if (!media) return [];
    const [sound, video] = [media.audio_seconds, media.video_seconds].map((seconds) => (seconds % 3600 ? `${Math.round(seconds / 60)} phút` : `${seconds / 3600} giờ`));
    return [{ label: "Ghi âm / Video", description: `Ghi âm tối đa ${sound}, video tối đa ${video}, mỗi tệp ${sizeText(media.max_bytes)}. Aevra nghe và chép lại lời nói; với video, Aevra xem thêm một số hình.`, icon: "mic", onSelect: () => chooseFiles(MEDIA_ACCEPT) }];
  }

  plusButton.addEventListener("click", () => menu(plusButton, [
    { label: state.documents?.text ? "Thêm tệp" : "Thêm tệp văn bản/code", description: fileLimits(), icon: "file", onSelect: () => chooseFiles(state.documents?.text ? "" : ACCEPT) },
    documentItem(),
    ...recordingItem(),
    { label: "Tệp đã gửi", description: "Xem chỗ lưu còn trống và xóa tệp không cần nữa", icon: "folder", onSelect: () => handlers.onKeptFiles() },
    { label: "Dùng skill", description: "Skill SKILL.md của bạn hoặc của workspace", icon: "skills", onSelect: () => chooseSkill() },
    { label: "System message", description: "Chỉ dẫn hệ thống cho hội thoại này", icon: "system", onSelect: () => editSystemPrompt() },
  ]));
  reasoningButton.addEventListener("click", () => menu(reasoningButton, PRESETS.map(([value, label, description]) => ({
    label,
    description,
    checked: value === preset(),
    onSelect: async () => {
      await handlers.setPreset(value);
      renderReasoning();
      updateRing();
    },
  }))));
  let modelClicks = 0;
  modelButton.addEventListener("click", async () => {
    // Decide open or close now; the model probe below is asynchronous.
    if (modelButton.getAttribute("aria-expanded") === "true") {
      modelClicks += 1;
      menu(modelButton, []);
      return;
    }
    const click = ++modelClicks;
    // The host switcher (ADR-205) makes the other profile selectable; without it the row stays disabled.
    const [, switcher] = await Promise.all([refreshModels(), loadSwitch().catch(() => UNKNOWN_SWITCH)]);
    if (click !== modelClicks) return;
    const models = state.models?.models || [];
    menu(modelButton, models.length ? models.map((model) => {
      const switchable = !model.selectable && canSwitch(switcher, state.models.active, model.profile);
      return {
        label: model.id,
        description: [model.profile, model.status, model.loaded === true ? "đang chạy" : model.online === false ? `${profileName(model.profile)} không phản hồi` : "", modelNote(model, state.models.active, switcher)].filter(Boolean).join(" · "),
        icon: "cpu",
        checked: model.profile === state.models.active,
        disabled: !model.selectable && !switchable,
        onSelect: switchable ? () => handlers.onSwitchStack?.(model.profile) : undefined,
      };
    }) : [{ label: "Không đọc được danh sách model", disabled: true }], { toggle: false });
  });
  ringButton.addEventListener("click", () => {
    closeContextDetails = popover(ringButton, contextDetails(), { label: "Chi tiết context" });
  });
  micButton.addEventListener("click", () => {
    // Dictation into a read-only conversation is refused, but a running one can still be stopped.
    if ((state.readOnly || state.paused) && voice?.mode === "idle") return;
    if (!voice || voice.micView().disabled) {
      popover(micButton, h("div", { class: "context-popover", "aria-label": "Nhập bằng giọng nói" }, h("h3", { text: "Nhập bằng giọng nói" }), h("p", { text: voiceUnavailableNote() })), { label: "Nhập bằng giọng nói" });
      return;
    }
    if (voice.mode === "idle") dictationTarget = { key: draftKey };
    voice.toggleDictation(dictationTarget);
  });

  renderReasoning();
  renderModel();
  renderChips();
  renderVoice();
  setBusy(false);
  refreshModels();

  return {
    node: form,
    focus: () => textarea.focus(),
    setBusy,
    setReadOnly,
    setPause,
    sendHeld,
    heldKeys,
    hold,
    putBack,
    /** Nothing waits any more (the page closes, or the user signs out); the messages stay as drafts. */
    cancelHeld() {
      unhold();
      for (const [key, draft] of drafts) drafts.set(key, { ...draft, held: null });
    },
    addFiles,
    /** The files on the open draft that are already read. */
    attached: () => state.attachments.filter((attachment) => !attachment.pending),
    setContext(context, historyTokens = state.historyTokens) {
      // An answer the host wrote by itself has no count of tokens.
      state.context = Number.isFinite(context?.input_tokens) ? context : null;
      state.historyTokens = historyTokens;
      updateRing();
    },
    /** Server usage for the ring (ADR-208 §6.5); null returns to the setContext estimate. */
    setUsage(usage, { completionTokens = 0 } = {}) {
      state.usage = usage && typeof usage === "object" && Number(usage.input_limit) > 0 ? usage : null;
      state.completionTokens = Math.max(0, Number(completionTokens) || 0);
      updateRing();
    },
    refresh() {
      renderReasoning();
      renderChips();
      updateRing();
    },
    refreshModels,
    useDraft,
    /** How far the pages or the recording of a kept file are read; a message that waits for it may go now. */
    setPages(fileId, pages) {
      for (const list of [state.attachments, ...[...drafts.values()].map((draft) => draft.attachments || [])]) {
        for (const item of list) if (item.fileId && item.fileId === fileId) item.pages = pages;
      }
      sendHeld();
    },
    /** The recordings that messages wait for, in every chat. */
    awaited: () => [state, ...drafts.values()].filter((draft) => draft.held).flatMap((draft) => draft.attachments).filter((item) => stillHearing(item.pages)),
    /** The kept files on every draft but the one of `key`. */
    keptElsewhere: (key) => [...(draftKey === key ? [] : [state]), ...[...drafts].filter(([other]) => other !== key).map(([, draft]) => draft)].flatMap((draft) => draft.attachments || []).map((item) => item.fileId).filter(Boolean),
    /** A kept file's index state from the server (poll or panel); updates its chips. */
    setIndexState,
    renderVoice,
    /** Put a transcript into the draft that was open when recording started; it is never sent from here. */
    insertDictation,
    /** Apply the server's /status attachment capabilities (pdf, image and limits), or null when unknown. */
    setAttachmentCapabilities(capabilities) {
      state.documents = capabilities && typeof capabilities === "object" ? { ...capabilities } : null;
    },
    /** Apply the server's /status chat_tools (which tools a turn can run now), or null when unknown or off. */
    setToolCapabilities(capabilities) {
      state.tools = capabilities && typeof capabilities === "object" ? { ...capabilities, tools: { ...(capabilities.tools || {}) } } : null;
      if (slash.close) updateSlash();
      scheduleRoute(0);
    },
    /** Apply the /status video capability (video_job.js), or null when the server has none. */
    setVideoCapability(capability) {
      state.video = capability;
      if (slash.close) updateSlash();
      scheduleRoute(0);
    },
    /** Send the draft to the chat although it reads like a request for a clip. */
    sendPlain(asked = null) {
      // A draft edited meanwhile is not sent; while an answer runs, submitting would stop it, so it waits.
      if (asked && !holds(asked)) return;
      if (state.busy) return void hold(draftKey, asked || { text: textarea.value.trim(), attachments: sentAttachments() }, true);
      unhold();
      submit({ plain: true });
    },
    /** Whether the box still holds the message a question was asked about. */
    holds,
    /** Drop the text of a draft that became a video job, and the picture it used; other files stay. */
    finishVideo(fileId = null) {
      closeSlash();
      resetRoute();
      unhold();
      textarea.value = "";
      state.attachments = state.attachments.filter((attachment) => !fileId || attachment.fileId !== fileId);
      renderChips();
      resize();
    },
    /** Hand the draft of one key to another without swapping: a new chat that got its id, or lost it again. */
    rekeyDraft(from, to) {
      if (dictationTarget?.key === from) dictationTarget.key = to;
      const moved = drafts.get(from);
      const there = drafts.get(to);
      drafts.delete(from);
      if (draftKey === from) {
        draftKey = to;
        drafts.delete(to);
        if (there) joinDraft(to, there);
      } else if (moved && (there || draftKey === to)) joinDraft(to, moved);
      else if (moved) drafts.set(to, moved);
    },
    /** Prefill another conversation's draft, used when a fork opens with the forked question and its files. */
    seedDraft(key, draft) {
      const seeded = { text: draft.text || "", attachments: draft.attachments || [], skill: draft.skill || null };
      if (key === draftKey) restoreDraft(seeded);
      else drafts.set(key, seeded);
    },
    dropDraft(key) {
      dropDictation(key);
      if (heldKeys().includes(key)) toast(HOLD_DROPPED, "info", LONG_TOAST_MS);
      abortPending(drafts.get(key)?.attachments);
      drafts.delete(key);
      if (draftKey === key) {
        unhold();
        abortPending(state.attachments);
        state.attachments = state.attachments.filter((attachment) => !attachment.pending);
        draftKey = null;
        renderChips();
      }
    },
    clearDrafts() {
      dropDictation();
      if (heldKeys().length) toast(HOLD_DROPPED, "info", LONG_TOAST_MS);
      unhold();
      for (const stored of drafts.values()) abortPending(stored.attachments);
      abortPending(state.attachments);
      state.attachments = state.attachments.filter((attachment) => !attachment.pending);
      drafts.clear();
      draftKey = null;
      renderChips();
    },
  };
}
