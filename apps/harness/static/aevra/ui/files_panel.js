/**
 * Index state of kept files (ADR-209 §10.2): the badge labels shared with the composer chips, the
 * poll backoff, and the "Tệp và RAG" panel listing /index/files with an Index button per file.
 * Built with h() only, so it stays strict-CSP compatible.
 */
import { describe, indexFile, indexFiles, indexStatus } from "../api.js";
import { announce, formatBytes, h } from "./dom.js";

export const INDEX_LABELS = {
  queued: ["Đang chờ index", "pending"],
  indexing: ["Đang index…", "pending"],
  active: ["Đã index", "ok"],
  failed: ["Index lỗi", "error"],
  deferred: ["Hoãn index", "warn"],
  cancelled: ["Index đã dừng", "warn"],
  stale: ["Index cũ", "warn"],
  unindexed: ["Chưa index", "muted"],
};
// States the owner can (re)start with the Index button.
export const INDEXABLE = new Set(["unindexed", "failed", "deferred", "cancelled", "stale"]);
// States a poll waits on; every other state is settled.
export const PENDING = new Set(["queued", "indexing"]);
export const POLL_MIN_MS = 2000;
export const POLL_MAX_MS = 30000;
const ITEM_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
// Shown instead of an error while the server cannot index (index_not_ready or status.ready false).
export const NOT_READY_HINT = "RAG chưa sẵn sàng trên máy chủ nên tạm thời chưa index được. Tệp vẫn được giữ an toàn; khi RAG sẵn sàng, bạn có thể bấm Index lại.";

/** The known state name, or "unindexed" for anything the server did not name. */
export function indexState(value) {
  return typeof value === "string" && Object.hasOwn(INDEX_LABELS, value) ? value : "unindexed";
}

/** The chip badge of one state: { label, tone }, or null when there is nothing to show. */
export function indexBadge(state) {
  if (state === null || state === undefined) return null;
  const [label, tone] = INDEX_LABELS[indexState(state)];
  return { label, tone };
}

export function canIndex(state) {
  return INDEXABLE.has(indexState(state));
}

/** The next poll delay: doubled from POLL_MIN_MS up to POLL_MAX_MS. */
export function nextPollDelay(previous) {
  const value = Number(previous);
  if (!Number.isFinite(value) || value < POLL_MIN_MS) return POLL_MIN_MS;
  return Math.min(POLL_MAX_MS, value * 2);
}

/** The status summary line of /index/status, in Vietnamese. */
export function summaryText(status) {
  if (!status || typeof status !== "object") return "Chưa đọc được trạng thái index.";
  if (!status.ready) return "RAG chưa sẵn sàng trên máy chủ; tệp vẫn được giữ nhưng chưa index được.";
  const count = (key) => Math.max(0, Number(status[key]) || 0);
  const parts = [`${count("active")} tệp đã index`];
  if (count("pending")) parts.push(`${count("pending")} đang chờ hoặc đang index`);
  if (count("deferred")) parts.push(`${count("deferred")} hoãn`);
  if (count("failed")) parts.push(`${count("failed")} lỗi`);
  if (count("stale")) parts.push(`${count("stale")} cần index lại`);
  const auto = status.auto_index ? "Tự index tệp tải lên: bật." : "Tự index tệp tải lên: tắt.";
  const passive = status.passive ? "Tự tra cứu khi trả lời: bật." : "Tự tra cứu khi trả lời: tắt.";
  return `${parts.join(", ")}. ${auto} ${passive}`;
}

/** The badge node of one state (shared by the panel and the composer chips). */
export function badgeNode(state) {
  const badge = indexBadge(state);
  if (!badge) return null;
  return h("span", { class: `chip-badge chip-badge-${badge.tone} rag-badge`, text: badge.label, dataset: { indexState: indexState(state) } });
}

/**
 * Whether the server can index now: /index/status decides; without a status the listing's own
 * ready flag does. Anything else reads as not ready.
 */
export function indexReady(status, listing = null) {
  if (status && typeof status === "object") return status.ready === true;
  return listing?.ready === true;
}

/** The error line of an index request: the calm hint for index_not_ready, else describe(). */
export function indexErrorText(error) {
  return error?.code === "index_not_ready" ? NOT_READY_HINT : describe(error);
}

/**
 * The Index button of one file, or null when its state does not allow one. `disabled` keeps the
 * button visible but inert while the server cannot index.
 */
export function indexButton(fileId, name, state, onIndex, { disabled = false } = {}) {
  if (!canIndex(state) || !ITEM_ID.test(String(fileId || ""))) return null;
  return h("button", {
    type: "button",
    class: "chip-link rag-index",
    text: "Index",
    "aria-label": `Index tệp ${name}`,
    disabled: disabled === true,
    title: disabled === true ? "RAG chưa sẵn sàng trên máy chủ" : null,
    on: { click: () => onIndex(fileId) },
  });
}

/** Start indexing one file without waiting; returns the journal state the server reported. */
export async function startIndex(fileId) {
  const row = await indexFile(fileId);
  return indexState(row?.state || "queued");
}

let panel = null;

function fileRow(file, ready) {
  const state = indexState(file.state);
  return h("li", { class: "rag-file", dataset: { fileId: file.file_id } },
    h("span", { class: "rag-file-name", text: file.name, title: file.name }),
    h("small", { class: "muted", text: formatBytes(Number(file.size) || 0) }),
    badgeNode(state),
    file.text_truncated ? h("span", { class: "chip-badge chip-badge-info rag-badge", text: "Chỉ index phần đầu" }) : null,
    indexButton(file.file_id, file.name, state, (id) => panelIndex(id), { disabled: !ready }));
}

function draw() {
  if (!panel?.current()) return;
  const { root, files, status, ready, error, message } = panel;
  const list = files.length
    ? h("ul", { class: "rag-files", "aria-label": "Tệp đã giữ" }, files.map((file) => fileRow(file, ready)))
    : h("p", { class: "muted", text: "Chưa có tệp nào được giữ. Tệp PDF, Office và văn bản tải lên trong chat sẽ hiện ở đây." });
  root.replaceChildren(
    h("article", { class: "card rag-card", "aria-labelledby": "rag-status-title" },
      h("h2", { id: "rag-status-title", text: "Trạng thái RAG" }),
      h("p", { class: "rag-summary", role: "status", text: summaryText(status) })),
    h("article", { class: "card rag-card", "aria-labelledby": "rag-files-title" },
      h("h2", { id: "rag-files-title", text: "Tệp và trạng thái index" }),
      !ready && files.length ? h("p", { class: "muted rag-hint", text: NOT_READY_HINT }) : null,
      error ? h("p", { class: "error", role: "alert", text: error }) : null,
      message ? h("p", { class: "muted", role: "status", text: message }) : null,
      list));
}

async function load() {
  const [listing, status] = await Promise.all([indexFiles(), indexStatus().catch(() => null)]);
  return { files: Array.isArray(listing?.files) ? listing.files : [], status, ready: indexReady(status, listing) };
}

async function panelIndex(fileId) {
  if (!panel) return;
  const target = panel;
  const file = target.files.find((item) => item.file_id === fileId);
  if (!target.ready) return;
  try {
    const state = await startIndex(fileId);
    if (file) file.state = state;
    target.message = file ? `Đã gửi yêu cầu index ${file.name}.` : "Đã gửi yêu cầu index.";
    target.error = "";
    target.onState?.(fileId, state);
    announce(target.message);
  } catch (error) {
    if (error?.code === "session_required") return;
    if (error?.code === "index_not_ready") {
      // The server lost readiness since the panel loaded: disable the buttons and show the hint.
      target.ready = false;
      target.error = "";
      target.message = "";
    } else {
      target.error = describe(error);
    }
  }
  draw();
  schedule();
}

function schedule() {
  if (!panel) return;
  clearTimeout(panel.timer);
  if (!panel.files.some((file) => PENDING.has(indexState(file.state)))) {
    panel.delay = 0;
    return;
  }
  panel.delay = nextPollDelay(panel.delay);
  const target = panel;
  target.timer = setTimeout(async () => {
    if (panel !== target || !target.current()) return;
    if (globalThis.document?.hidden) {
      schedule();
      return;
    }
    try {
      Object.assign(target, await load());
      for (const file of target.files) target.onState?.(file.file_id, indexState(file.state));
    } catch (error) {
      if (error?.code === "session_required") return;
    }
    draw();
    schedule();
  }, target.delay);
}

/** Render the panel into `root`; `current()` turns false once another panel replaced it. */
export async function renderFilesPanel(root, current, { onState = null } = {}) {
  const data = await load();
  if (!current()) return;
  closeFilesPanel();
  panel = { root, current, onState, ...data, error: "", message: "", timer: 0, delay: 0 };
  for (const file of panel.files) onState?.(file.file_id, indexState(file.state));
  draw();
  schedule();
}

export function closeFilesPanel() {
  if (panel) clearTimeout(panel.timer);
  panel = null;
}
