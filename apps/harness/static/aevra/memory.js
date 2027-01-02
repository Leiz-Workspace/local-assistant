/**
 * Aevra memory v2 and AEVRA.md custom instructions in the web UI (ADR-207): API wrappers,
 * normalizers for entries, proposals and memory events, the chat chip state, the change-feed
 * follower and the one-time migration of the old default system message. No DOM, so Node tests
 * can import it.
 */
export { MIGRATION_STATES } from "./preferences.js";

export const KINDS = Object.freeze([
  ["about_user", "Về bạn"],
  ["preference", "Sở thích"],
  ["project", "Dự án"],
  ["fact", "Ghi chú"],
]);
export const ORIGIN_LABELS = Object.freeze({ auto: "Tự lưu", explicit: "Bạn yêu cầu", owner_edit: "Bạn thêm/sửa" });
export const MAX_ENTRY_CHARS = 500;
export const MAX_NOTE_CHARS = 2000;
export const MAX_ENTRIES = 200;
export const MAX_INSTRUCTIONS_BYTES = 8192;
// The change feed (GET /memory/changes): the longest server wait and the polls after one turn.
export const FEED_WAIT_SECONDS = 25;
export const FEED_POLLS = 3;
// What one assistant message keeps of its memory changes (store.js persists this bound).
export const MAX_MEMORY_ITEMS = 4;
export const MAX_ITEM_OPS = 5;
export const TAINT_LINE = "Lượt này Aevra đã đọc nội dung bên ngoài (web, tệp), nên cần bạn xác nhận trước khi lưu.";
export const PROPOSE_LINE = "Chế độ đề xuất đang bật nên Aevra chỉ lưu sau khi bạn đồng ý.";
export const WORKSPACE_GONE = "Máy chủ này không dùng được workspace mặc định (không còn trong cấu hình hoặc chưa bật workspace); đã bỏ chọn cho phiên này.";
/** Server codes after which the page stops sending the default workspace for this session. */
export const WORKSPACE_REFUSALS = new Set(["workspace_not_found", "workspace_unavailable"]);
export const MIGRATED_TOAST = "Đã chuyển System message mặc định sang Hướng dẫn tùy chỉnh";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const CODE = /^[a-z][a-z0-9_]{0,63}$/;
const SHA256 = /^[0-9a-f]{64}$/;
const KIND_SET = new Set(KINDS.map(([kind]) => kind));
const ORIGINS = new Set(["auto", "explicit", "owner_edit"]);
const EVENT_TYPES = new Set(["saved", "proposed", "undone", "accepted", "rejected", "extraction"]);
const OPS = new Set(["add", "update", "delete"]);
const REASONS = new Set(["external_content", "propose_mode"]);
const EXTRACTION_STATES = new Set(["none", "saved", "proposed", "skipped", "failed", "cancelled", "disabled"]);
const SUMMARY_STATES = new Set(["idle", "queued", "running", "failed"]);
const SAVED_STATUS = new Set(["saved", "undone", "busy", "error"]);
const PROPOSED_STATUS = new Set(["pending", "accepted", "rejected", "busy", "error"]);
// Codes after which a proposal card can never be decided again: no buttons are offered.
const FINAL_PROPOSAL_CODES = new Set(["memory_proposal_not_found", "memory_proposal_expired", "memory_proposal_empty"]);
// Codes after which an undo can never work: the chip drops its button.
const FINAL_UNDO_CODES = new Set(["memory_change_not_found", "memory_change_not_undoable", "memory_entry_changed"]);

function plainObject(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

export function isUuid(value) {
  return typeof value === "string" && UUID.test(value);
}

function uuidOrNull(value) {
  return isUuid(value) ? value.toLowerCase() : null;
}

function count(value, max = 1e9) {
  return Number.isInteger(value) && value >= 0 && value <= max ? value : 0;
}

function shortText(value, max = MAX_ENTRY_CHARS) {
  return typeof value === "string" ? value.slice(0, max) : "";
}

function isoOrNull(value) {
  return typeof value === "string" && value.length <= 40 && !Number.isNaN(Date.parse(value)) ? value : null;
}

/** UTF-8 size of a text, as the server counts the AEVRA.md bound. */
export function utf8Bytes(text) {
  return new TextEncoder().encode(String(text ?? "")).length;
}

export function kindLabel(kind) {
  return (KINDS.find(([key]) => key === kind) || [kind, "Ghi chú"])[1];
}

/** One stored entry from GET /memory, or null when malformed. */
export function normalizeEntry(raw) {
  if (!plainObject(raw) || !isUuid(raw.id) || !KIND_SET.has(raw.kind)) return null;
  if (typeof raw.text !== "string" || !raw.text.trim() || raw.text.length > MAX_ENTRY_CHARS) return null;
  return {
    id: raw.id.toLowerCase(),
    kind: raw.kind,
    text: raw.text,
    // The Markdown note behind the line (ADR-262), and the conversation it came from.
    body: shortText(raw.body, MAX_NOTE_CHARS),
    conversation_id: uuidOrNull(raw.source?.conversation_id),
    origin: ORIGINS.has(raw.origin) ? raw.origin : "owner_edit",
    created_at: isoOrNull(raw.created_at),
    updated_at: isoOrNull(raw.updated_at),
    rev: Number.isInteger(raw.rev) && raw.rev >= 1 ? raw.rev : 1,
  };
}

/** One operation of a proposal or event, or null; text is the text after the change (old text for delete). */
export function normalizeOp(raw) {
  if (!plainObject(raw) || !OPS.has(raw.op)) return null;
  const text = shortText(raw.text);
  if (raw.op !== "delete" && !text.trim()) return null;
  return { op: raw.op, entry_id: uuidOrNull(raw.entry_id), kind: KIND_SET.has(raw.kind) ? raw.kind : "fact", text };
}

function normalizeOps(list) {
  return (Array.isArray(list) ? list : []).map(normalizeOp).filter(Boolean).slice(0, MAX_ITEM_OPS);
}

/** One pending proposal from GET /memory, or null. */
export function normalizeProposal(raw) {
  if (!plainObject(raw) || !isUuid(raw.id)) return null;
  const ops = normalizeOps(raw.ops);
  if (!ops.length) return null;
  return {
    id: raw.id.toLowerCase(),
    created_at: isoOrNull(raw.created_at),
    expires_at: isoOrNull(raw.expires_at),
    origin: raw.origin === "explicit" ? "explicit" : "auto",
    reason: REASONS.has(raw.reason) ? raw.reason : "external_content",
    conversation_id: uuidOrNull(raw.conversation_id),
    turn_id: uuidOrNull(raw.turn_id),
    ops,
  };
}

/** GET /memory as the panel uses it; { enabled: false } when the server has no memory store. */
export function normalizeMemoryState(body) {
  if (!plainObject(body) || body.enabled !== true) return { enabled: false };
  const settings = plainObject(body.settings) ? body.settings : {};
  const summary = plainObject(body.summary) ? body.summary : {};
  const limits = plainObject(body.limits) ? body.limits : {};
  const usage = plainObject(body.usage) ? body.usage : {};
  const prompt = plainObject(body.prompt) ? body.prompt : {};
  const entries = (Array.isArray(body.entries) ? body.entries : []).map(normalizeEntry).filter(Boolean);
  return {
    enabled: true,
    revision: count(body.revision),
    settings: { use_memory: settings.use_memory !== false, auto_save: settings.auto_save !== false },
    autoSaveAvailable: body.auto_save_available === true,
    entries,
    writing: body.writing === true,
    summary: {
      text: shortText(summary.text, 2000),
      generated_at: isoOrNull(summary.generated_at),
      stale: summary.stale === true,
      state: SUMMARY_STATES.has(summary.state) ? summary.state : "idle",
    },
    proposals: (Array.isArray(body.proposals) ? body.proposals : []).map(normalizeProposal).filter(Boolean),
    limits: {
      max_entries: count(limits.max_entries) || MAX_ENTRIES,
      max_entry_chars: count(limits.max_entry_chars) || MAX_ENTRY_CHARS,
      max_total_bytes: count(limits.max_total_bytes) || 65536,
    },
    usage: { entries: count(usage.entries) || entries.length, bytes: count(usage.bytes) },
    prompt: { chars: count(prompt.chars), entries_included: count(prompt.entries_included), summary_included: prompt.summary_included === true },
  };
}

/** One memory event (stream frame `event: memory` or a feed item), or null. */
export function normalizeMemoryEvent(raw) {
  if (!plainObject(raw) || !EVENT_TYPES.has(raw.type)) return null;
  const event = {
    seq: count(raw.seq),
    type: raw.type,
    conversation_id: uuidOrNull(raw.conversation_id),
    turn_id: uuidOrNull(raw.turn_id),
    change_id: uuidOrNull(raw.change_id),
    proposal_id: uuidOrNull(raw.proposal_id),
    origin: raw.origin === "explicit" ? "explicit" : "auto",
    reason: REASONS.has(raw.reason) ? raw.reason : null,
    ops: normalizeOps(raw.ops),
    undoable: raw.undoable === true,
    state: EXTRACTION_STATES.has(raw.state) ? raw.state : null,
    code: typeof raw.code === "string" && CODE.test(raw.code) ? raw.code : null,
  };
  if ((event.type === "saved" || event.type === "undone") && !event.change_id) return null;
  if ((event.type === "proposed" || event.type === "rejected") && !event.proposal_id) return null;
  if (event.type === "accepted" && !event.proposal_id) return null;
  if ((event.type === "saved" || event.type === "proposed") && !event.ops.length) return null;
  if (event.type === "extraction" && !event.state) return null;
  return event;
}

/** GET /memory/changes, or null when malformed. */
export function normalizeFeed(body) {
  if (!plainObject(body) || typeof body.epoch !== "string" || body.epoch.length > 64) return null;
  if (!Number.isInteger(body.cursor) || body.cursor < 0) return null;
  return {
    epoch: body.epoch,
    cursor: body.cursor,
    reset: body.reset === true,
    events: (Array.isArray(body.events) ? body.events : []).map(normalizeMemoryEvent).filter(Boolean),
  };
}

function normalizeItem(raw) {
  if (!plainObject(raw)) return null;
  const ops = normalizeOps(raw.ops);
  if (!ops.length) return null;
  const code = typeof raw.code === "string" && CODE.test(raw.code) ? raw.code : null;
  if (raw.type === "saved" && isUuid(raw.change_id)) {
    return { type: "saved", change_id: raw.change_id.toLowerCase(), origin: raw.origin === "explicit" ? "explicit" : "auto", undoable: raw.undoable === true, ops, status: SAVED_STATUS.has(raw.status) ? raw.status : "saved", ...(code ? { code } : {}) };
  }
  if (raw.type === "proposed" && isUuid(raw.proposal_id)) {
    return {
      type: "proposed",
      proposal_id: raw.proposal_id.toLowerCase(),
      reason: REASONS.has(raw.reason) ? raw.reason : "external_content",
      ops,
      status: PROPOSED_STATUS.has(raw.status) ? raw.status : "pending",
      ...(isUuid(raw.change_id) ? { change_id: raw.change_id.toLowerCase() } : {}),
      ...(code ? { code } : {}),
    };
  }
  return null;
}

/**
 * The bounded memory record of one assistant message: at most MAX_MEMORY_ITEMS saved or proposed
 * changes and the extraction's terminal state; null when there is nothing to keep. A busy item is
 * stored as its last settled state so a reload never shows it spinning.
 */
export function normalizeMemoryRecord(raw) {
  if (!plainObject(raw)) return null;
  const items = (Array.isArray(raw.items) ? raw.items : []).map(normalizeItem).filter(Boolean).slice(-MAX_MEMORY_ITEMS);
  const extraction = EXTRACTION_STATES.has(raw.extraction) ? raw.extraction : null;
  if (!items.length && !extraction) return null;
  return { items, ...(extraction ? { extraction } : {}) };
}

export function storableMemory(record) {
  const clean = normalizeMemoryRecord(record);
  if (!clean) return null;
  clean.items = clean.items.map((item) => {
    if (item.status !== "busy") return item;
    return { ...item, status: item.type === "saved" ? "saved" : "pending" };
  });
  return clean;
}

/** Put one memory event into a message's record; returns a new record (or the same one when nothing changed). */
export function applyMemoryEvent(record, event) {
  const current = normalizeMemoryRecord(record) || { items: [] };
  if (!event) return record ?? null;
  const items = current.items.map((item) => ({ ...item }));
  switch (event.type) {
    case "saved":
      if (items.some((item) => item.change_id === event.change_id)) return record;
      items.push({ type: "saved", change_id: event.change_id, origin: event.origin, undoable: event.undoable, ops: event.ops, status: "saved" });
      break;
    case "proposed":
      if (items.some((item) => item.proposal_id === event.proposal_id)) return record;
      items.push({ type: "proposed", proposal_id: event.proposal_id, reason: event.reason || "external_content", ops: event.ops, status: "pending" });
      break;
    case "undone": {
      const item = items.find((entry) => entry.change_id === event.change_id);
      if (!item) return record;
      item.status = "undone";
      delete item.code;
      break;
    }
    case "accepted":
    case "rejected": {
      const item = items.find((entry) => entry.type === "proposed" && entry.proposal_id === event.proposal_id);
      if (!item) return record;
      item.status = event.type;
      delete item.code;
      // The host resolved a card whose fact this turn already saved (ADR-207 §16).
      if (event.type === "rejected" && event.code === DUPLICATE_SAVED) item.code = DUPLICATE_SAVED;
      if (event.type === "accepted" && event.change_id) item.change_id = event.change_id;
      break;
    }
    case "extraction":
      return { ...current, items, extraction: event.state };
    default:
      return record;
  }
  return { ...current, items: items.slice(-MAX_MEMORY_ITEMS) };
}

/** A record with one item's status changed (busy, error, outcome); `key` is a change or proposal id. */
export function setItemStatus(record, key, status, code = null) {
  const current = normalizeMemoryRecord(record);
  if (!current) return record;
  return {
    ...current,
    items: current.items.map((item) => {
      if (item.change_id !== key && item.proposal_id !== key) return item;
      const next = { ...item, status };
      if (code) next.code = code;
      else delete next.code;
      return next;
    }),
  };
}

// The code of a "rejected" event the host sends for a card whose fact the turn already saved.
export const DUPLICATE_SAVED = "duplicate_saved";

const SAVED_VERBS = { add: "Đã lưu", update: "Đã sửa", delete: "Đã quên" };
const PROPOSED_VERBS = { add: "Ghi nhớ", update: "Sửa thành", delete: "Quên" };

export function opLines(ops, verbs = SAVED_VERBS) {
  return (Array.isArray(ops) ? ops : []).map((op) => `${verbs[op.op] || verbs.add}: ${op.text}`);
}

/**
 * What one memory item under an answer shows. Saved: the chip "Đã cập nhật bộ nhớ" with its
 * operations and Hoàn tác, or "Đã hoàn tác". Proposed: the card "Aevra muốn ghi nhớ" with Lưu and
 * Bỏ qua. `messageFor(code)` gives the Vietnamese error text of a failed action.
 */
export function memoryItemView(item, messageFor = () => "") {
  const reason = (code) => (code ? `${messageFor(code) || "Không thực hiện được."} (${code})` : "");
  if (item?.type === "saved") {
    const undone = item.status === "undone";
    const final = item.status === "error" && FINAL_UNDO_CODES.has(item.code);
    return {
      kind: "chip",
      title: undone ? "Đã hoàn tác" : "Đã cập nhật bộ nhớ",
      tone: undone ? "muted" : item.status === "error" ? "error" : "ok",
      lines: opLines(item.ops),
      undo: !undone && item.undoable && !final,
      busy: item.status === "busy",
      error: item.status === "error" ? reason(item.code) : "",
    };
  }
  if (item?.type === "proposed") {
    const line = item.reason === "propose_mode" ? PROPOSE_LINE : TAINT_LINE;
    const base = { kind: "card", title: "Aevra muốn ghi nhớ", lines: opLines(item.ops, PROPOSED_VERBS), reasonLine: line, busy: false, buttons: false, error: "", tone: "running" };
    switch (item.status) {
      case "accepted":
        return { ...base, tone: "ok", status: "Đã lưu vào bộ nhớ.", reasonLine: "" };
      case "rejected":
        if (item.code === DUPLICATE_SAVED) return { ...base, tone: "ok", status: "Đã có trong bộ nhớ, không cần lưu thêm.", reasonLine: "" };
        return { ...base, tone: "muted", status: "Đã bỏ qua, không lưu vào bộ nhớ.", reasonLine: "" };
      case "busy":
        return { ...base, buttons: true, busy: true, status: "Đang xử lý…" };
      case "error":
        return { ...base, tone: "error", buttons: !FINAL_PROPOSAL_CODES.has(item.code), status: "", error: reason(item.code) };
      default:
        return { ...base, buttons: true, status: "" };
    }
  }
  return null;
}

/** The entries with the last changed one first. */
export function newestFirst(entries) {
  const time = (entry) => Date.parse(entry.updated_at || entry.created_at) || 0;
  return [...entries].sort((left, right) => time(right) - time(left));
}

/** "Đã lưu 2 ngày trước"; the date itself after a month, and "" without a readable time. */
export function savedAgo(iso, now = Date.now()) {
  const time = Date.parse(iso);
  if (Number.isNaN(time)) return "";
  const minutes = Math.floor(Math.max(0, now - time) / 60000);
  if (minutes < 1) return "Vừa lưu";
  if (minutes < 60) return `Đã lưu ${minutes} phút trước`;
  if (minutes < 1440) return `Đã lưu ${Math.floor(minutes / 60)} giờ trước`;
  if (minutes < 43200) return `Đã lưu ${Math.floor(minutes / 1440)} ngày trước`;
  return `Đã lưu ngày ${new Date(time).toLocaleDateString("vi-VN")}`;
}

export function formatTime(iso) {
  const time = Date.parse(iso);
  if (Number.isNaN(time)) return "";
  return new Date(time).toLocaleString("vi-VN", { dateStyle: "short", timeStyle: "short" });
}

/** The meta line of the "Tóm tắt bộ nhớ" card. */
export function summaryMeta(summary, entryCount) {
  if (!summary) return "";
  if (summary.state === "queued" || summary.state === "running") return "Đang tạo lại…";
  const parts = [];
  if (!summary.text) {
    parts.push(entryCount < 3 ? "Chưa có tóm tắt (cần ít nhất 3 ghi nhớ)" : "Chưa có tóm tắt; Aevra sẽ tạo sau khi bộ nhớ thay đổi");
  } else {
    if (summary.generated_at) parts.push(`Cập nhật lúc ${formatTime(summary.generated_at)}`);
    if (summary.stale) parts.push("Cũ hơn bộ nhớ hiện tại");
  }
  if (summary.state === "failed") parts.push("Lần tạo lại gần nhất không thành công");
  return parts.join(" · ");
}

/** The global AEVRA.md object of GET /instructions, or null. */
export function normalizeGlobalInstructions(raw) {
  if (!plainObject(raw)) return null;
  const states = new Set(["ok", "absent", "unsafe_permissions", "unreadable"]);
  return {
    text: typeof raw.text === "string" ? raw.text : "",
    bytes: count(raw.bytes),
    max_bytes: count(raw.max_bytes) || MAX_INSTRUCTIONS_BYTES,
    truncated: raw.truncated === true,
    sha256: typeof raw.sha256 === "string" && SHA256.test(raw.sha256) ? raw.sha256 : null,
    updated_at: isoOrNull(raw.updated_at),
    state: states.has(raw.state) ? raw.state : "unreadable",
    path: typeof raw.path === "string" && raw.path.length <= 4096 ? raw.path : "",
  };
}

/** The workspace AEVRA.md object of GET /instructions, or null. */
export function normalizeWorkspaceInstructions(raw) {
  if (!plainObject(raw) || !isUuid(raw.workspace_id)) return null;
  const states = new Set(["ok", "absent", "unsafe", "unavailable"]);
  return {
    workspace_id: raw.workspace_id.toLowerCase(),
    name: typeof raw.name === "string" ? raw.name.slice(0, 200) : "",
    state: states.has(raw.state) ? raw.state : "unavailable",
    text: typeof raw.text === "string" ? raw.text : "",
    bytes: count(raw.bytes),
    truncated: raw.truncated === true,
    // The server may add the file's path; it is shown only when present.
    path: typeof raw.path === "string" && raw.path.length <= 4096 ? raw.path : "",
  };
}

const CUT = " · chỉ dùng 8 KiB đầu, phần sau bị cắt";

/** One status line for the global AEVRA.md. */
export function globalInstructionsText(view) {
  if (!view) return "Không đọc được trạng thái AEVRA.md.";
  switch (view.state) {
    case "ok":
      return view.bytes ? `Đang dùng · ${view.bytes} / ${view.max_bytes} byte${view.truncated ? CUT : ""}` : "Tệp AEVRA.md đang trống.";
    case "absent":
      return "Chưa có AEVRA.md toàn cục.";
    case "unsafe_permissions":
      return "Không dùng: quyền tệp không an toàn (tệp phải thuộc bạn và không cho nhóm hoặc người khác ghi).";
    default:
      return "Không đọc được tệp AEVRA.md.";
  }
}

/** One status line for the active workspace's AEVRA.md. */
export function workspaceInstructionsText(view) {
  if (!view) return "";
  switch (view.state) {
    case "ok":
      return view.bytes ? `Đang dùng · ${view.bytes} byte${view.truncated ? CUT : ""}` : "AEVRA.md của workspace đang trống.";
    case "absent":
      return "Workspace này chưa có AEVRA.md ở thư mục gốc.";
    case "unsafe":
      return "Không dùng: AEVRA.md của workspace là liên kết, thư mục hoặc có nhiều liên kết cứng.";
    default:
      return "Không đọc được thư mục workspace lúc này.";
  }
}

/**
 * The memory and instructions routes over a session client `{ get(path, options), post(path, body),
 * put(path, body), patch(path, body), remove(path) }`. Ids are checked before they reach a path.
 */
export function memoryClient(http) {
  const id = (value) => {
    if (!isUuid(value)) throw Object.assign(new Error("invalid_request"), { code: "invalid_request", status: 0 });
    return encodeURIComponent(value.toLowerCase());
  };
  return {
    load: async () => normalizeMemoryState(await http.get("/memory")),
    addEntry: ({ text, kind, body = "" }) => http.post("/memory/entries", { text, kind, body }),
    updateEntry: (entryId, { text, kind, body, rev }) => http.patch(`/memory/entries/${id(entryId)}`, { ...(text !== undefined ? { text } : {}), ...(kind !== undefined ? { kind } : {}), ...(body !== undefined ? { body } : {}), rev }),
    deleteEntry: (entryId) => http.remove(`/memory/entries/${id(entryId)}`),
    setSettings: ({ use_memory, auto_save }) => http.put("/memory/settings", { use_memory: use_memory === true, auto_save: auto_save === true }),
    reset: () => http.post("/memory/reset", { confirm: "reset" }),
    undo: (changeId) => http.post(`/memory/changes/${id(changeId)}/undo`, {}),
    accept: (proposalId) => http.post(`/memory/proposals/${id(proposalId)}/accept`, {}),
    reject: (proposalId) => http.post(`/memory/proposals/${id(proposalId)}/reject`, {}),
    regenerateSummary: () => http.post("/memory/summary/regenerate", {}),
    instructions: async (workspaceId = null) => {
      const query = workspaceId ? `?workspace_id=${id(workspaceId)}` : "";
      const body = await http.get(`/instructions${query}`);
      return {
        global: normalizeGlobalInstructions(body?.global),
        workspace: normalizeWorkspaceInstructions(body?.workspace),
        migrated_from_browser: body?.migrated_from_browser === true,
      };
    },
    putInstructions: async (text, base) => normalizeGlobalInstructions(await http.put("/instructions", { text, sha256_base: typeof base === "string" && SHA256.test(base) ? base : null })),
    migrate: (text) => http.post("/instructions/migrate", { text }),
  };
}

/**
 * Follow the change feed after turns complete: `follow(turnId)` waits for that turn's terminal
 * `extraction` event, polling GET /memory/changes with wait=25 at most FEED_POLLS times. One loop
 * serves every followed turn, so a page holds at most one waiter. The first poll of a page only
 * learns the cursor (wait=0) and does not count; `prime()` runs it before a turn is sent, so a
 * terminal event the server publishes right at the end of the turn is not already behind the
 * cursor. That learning poll passes on only events of followed turns (no replay of the ring);
 * every later event goes to `onEvents`. A reset (stale cursor or a restarted server) also calls
 * `onReset`. Any failure stops following quietly.
 */
export function createFeedFollower({ get, onEvents = () => {}, onReset = () => {}, maxPolls = FEED_POLLS, wait = FEED_WAIT_SECONDS }) {
  const pending = new Map();
  let cursor = null;
  let epoch = null;
  let running = null;
  let priming = null;
  let controller = null;

  async function poll(seconds, learning = false) {
    controller = new AbortController();
    const params = [`after=${cursor ?? 0}`, `wait=${seconds}`];
    if (epoch) params.push(`epoch=${encodeURIComponent(epoch)}`);
    const feed = normalizeFeed(await get(`/memory/changes?${params.join("&")}`, { signal: controller.signal }));
    if (!feed) throw Object.assign(new Error("invalid_feed"), { code: "invalid_feed" });
    const reset = feed.reset || (epoch !== null && feed.epoch !== epoch);
    epoch = feed.epoch;
    cursor = feed.cursor;
    if (reset) onReset();
    const events = learning ? feed.events.filter((event) => event.turn_id && pending.has(event.turn_id)) : feed.events;
    if (events.length) onEvents(events);
    for (const event of events) {
      if (event.type === "extraction" && event.turn_id) pending.delete(event.turn_id);
    }
  }

  async function loop() {
    try {
      if (priming) await priming;
      if (cursor === null) await poll(0, true);
      while (pending.size) {
        await poll(wait);
        for (const [turn, left] of pending) {
          if (left <= 1) pending.delete(turn);
          else pending.set(turn, left - 1);
        }
      }
    } catch {
      pending.clear();
    } finally {
      controller = null;
      running = null;
    }
  }

  return {
    /** Learn the cursor now (before a turn is sent); a no-op once known or while following. */
    prime() {
      if (cursor !== null || running) return Promise.resolve();
      priming ??= poll(0, true).catch(() => {}).finally(() => {
        priming = null;
        if (!running) controller = null;
      });
      return priming;
    },
    follow(turnId) {
      if (!isUuid(turnId)) return;
      pending.set(turnId.toLowerCase(), maxPolls);
      running ??= loop();
    },
    stop() {
      pending.clear();
      controller?.abort();
    },
    get following() {
      return [...pending.keys()];
    },
    get idle() {
      return running ?? Promise.resolve();
    },
  };
}

function searchKey(text) {
  return String(text ?? "").normalize("NFD").replace(/\p{M}/gu, "").replace(/[đĐ]/g, "d").toLowerCase();
}

const EXPLICIT = /\b(ghi nho|hay nho|nho giup|nho gium|nho ho|nho rang|nho la|nho dum|luu lai|luu vao bo nho|remember|keep in mind|don't forget|dung quen)\b/;
// A copy of memory_extractor.CUES and GATE_WORDS: the page follows exactly the turns the server's
// cheap gate lets through (Unicode word boundaries, as Python's \b).
const CUES = /(?<![\p{L}\p{N}_])(?:tôi|mình|em|tớ|tên|gọi|thích|ghét|muốn|sống|đang làm|dự án|làm việc|my|i'm|i am|call me|prefer|like|working on|project)(?![\p{L}\p{N}_])/iu;
const GATE_WORDS = 4;

/** Whether the user's own message asks Aevra to remember something (a client copy of memory_intent). */
export function looksExplicit(text) {
  return EXPLICIT.test(searchKey(text));
}

/**
 * Whether the page should follow the change feed after a completed turn: the server can auto-save,
 * auto-save is on or the message asks to remember, the turn was not an explicit /tool, and the
 * message passes the extractor's cheap gate (four words, a cue or an explicit request).
 */
export function shouldFollowFeed(memory, text) {
  if (!plainObject(memory) || memory.auto_save_available !== true) return false;
  const message = String(text ?? "").trim();
  if (!message || message.startsWith("/")) return false;
  const explicit = looksExplicit(message);
  if (memory.auto_save === false && !explicit) return false;
  const nfc = message.normalize("NFC");
  return explicit || CUES.test(nfc) || nfc.split(/\s+/).filter(Boolean).length >= GATE_WORDS;
}

/**
 * The /status memory row brought up to date with a fresh GET /memory, so the panel's status line
 * follows edits and toggles without another /status call. Only a working store (harness_store or
 * memory_off) is updated; other reasons describe the server and stay as reported.
 */
export function liveMemoryStatus(status, state) {
  if (!plainObject(status) || !plainObject(state) || !state.enabled) return status;
  if (status.reason !== "harness_store" && status.reason !== "memory_off") return status;
  const use = state.settings?.use_memory !== false;
  return {
    ...status,
    chat: use,
    reason: use ? "harness_store" : "memory_off",
    use_memory: use,
    auto_save: state.settings?.auto_save !== false,
    entries: Array.isArray(state.entries) ? state.entries.length : status.entries,
  };
}

/** Whether the old per-browser default system message still has to be moved into AEVRA.md. */
export function needsMigration(prefs) {
  return typeof prefs?.systemPrompt === "string" && prefs.systemPrompt.trim() !== "" && prefs?.instructionsMigration === "";
}

/**
 * Move the old default system message into the global AEVRA.md once (POST /instructions/migrate).
 * Resolves { state, moved }: state is the new preferences.instructionsMigration ("done": moved, or the
 * file already holds the same text; "conflict": the file holds other text; "too_large": over 8192
 * bytes) and moved says the text was written now. Resolves null to retry at the next boot (network
 * error, server not ready, lost session). `client` is memoryClient(...).
 */
export async function runMigration(client, prefs) {
  if (!needsMigration(prefs)) return null;
  let result;
  try {
    result = await client.migrate(prefs.systemPrompt);
  } catch (error) {
    return error?.code === "instructions_too_large" || error?.status === 413 ? { state: "too_large", moved: false } : null;
  }
  if (result?.migrated === true) return { state: "done", moved: true };
  if (result?.migrated !== false || result.reason !== "instructions_present") return null;
  try {
    const current = await client.instructions();
    if (!current.global) return null;
    return { state: current.global.text.trim() === prefs.systemPrompt.trim() ? "done" : "conflict", moved: false };
  } catch {
    return null;
  }
}

/**
 * The old browser default a new conversation still starts with: only until it reached AEVRA.md, so a
 * failed, conflicting or too large migration never drops the owner's rules from new chats.
 */
export function defaultSystemPrompt(prefs) {
  if (prefs?.instructionsMigration === "done") return "";
  return typeof prefs?.systemPrompt === "string" ? prefs.systemPrompt : "";
}

/**
 * The system message a conversation sends: its own, unless it is the old default that was moved
 * into AEVRA.md, which the server now adds itself (sending it twice would repeat it).
 */
export function effectiveSystemPrompt(conversationPrompt, prefs) {
  const own = typeof conversationPrompt === "string" ? conversationPrompt.trim() : "";
  if (own && prefs?.instructionsMigration === "done" && own === String(prefs.systemPrompt ?? "").trim()) return "";
  return own;
}

/**
 * The default workspace chat may send for AEVRA.md: only an id GET /instructions accepted in this
 * page's session. A refused id stays refused until the setting changes.
 */
export function createWorkspaceGate() {
  let checked = null;
  return {
    forRequest(id) {
      return isUuid(id) && checked?.id === id.toLowerCase() && checked.ok ? checked.id : null;
    },
    mark(id, ok) {
      if (isUuid(id)) checked = { id: id.toLowerCase(), ok: ok === true };
    },
    known(id) {
      return isUuid(id) && checked?.id === id.toLowerCase();
    },
    refused(id) {
      return isUuid(id) && checked?.id === id.toLowerCase() && !checked.ok;
    },
  };
}

/** This page's gate for the default workspace (app.js, the Memory panel and Settings share it). */
export const workspaceGate = createWorkspaceGate();
