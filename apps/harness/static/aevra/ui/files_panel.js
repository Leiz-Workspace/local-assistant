/**
 * Index state of kept files (ADR-209 §10.2, ADR-221 §4.3): the badge labels and the Index or
 * "Thử lại" button of the composer chips and the project page's file rows, and the poll backoff.
 * A file is indexed from its chip, from its project row (assigning a file to a project starts its
 * index), or by auto-index when it is on. With auto-index on (rag.auto_index from /status) a
 * deferred or failed file offers "Thử lại"; with it off every restartable state keeps "Index".
 * Built with h() only, so it stays strict-CSP compatible.
 */
import { describe, fileIndexStatus, indexFile } from "../api.js";
import { h } from "./dom.js";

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
// States whose button reads "Thử lại" while auto-index is on: an index was tried and did not finish.
export const RETRYABLE = new Set(["failed", "deferred"]);
// Whether the server runs auto-index (ASSISTANT_RAG_AUTO_INDEX): off until /status says so.
let autoIndex = false;

/** Record the server's auto-index switch (status.rag.auto_index); only `true` turns it on. */
export function setAutoIndex(value) {
  autoIndex = value === true;
}

export function autoIndexOn() {
  return autoIndex;
}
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

/** The badge node of one state (shared by the panel and the composer chips). */
export function badgeNode(state) {
  const badge = indexBadge(state);
  if (!badge) return null;
  return h("span", { class: `chip-badge chip-badge-${badge.tone} rag-badge`, text: badge.label, dataset: { indexState: indexState(state) } });
}

/** The error line of an index request: the calm hint for index_not_ready, else describe(). */
export function indexErrorText(error) {
  return error?.code === "index_not_ready" ? NOT_READY_HINT : describe(error);
}

/**
 * The Index button of one file ("Thử lại" for a deferred or failed file while auto-index is on),
 * or null when its state does not allow one. `disabled` keeps the button visible but inert while
 * the server cannot index.
 */
export function indexButton(fileId, name, state, onIndex, { disabled = false } = {}) {
  if (!canIndex(state) || !ITEM_ID.test(String(fileId || ""))) return null;
  const retry = autoIndex && RETRYABLE.has(indexState(state));
  return h("button", {
    type: "button",
    class: "chip-link rag-index",
    text: retry ? "Thử lại" : "Index",
    "aria-label": retry ? `Thử lại index tệp ${name}` : `Index tệp ${name}`,
    disabled: disabled === true,
    title: disabled === true ? "RAG chưa sẵn sàng trên máy chủ" : null,
    on: { click: () => onIndex(fileId) },
  });
}

/**
 * Start indexing one file without waiting; returns the journal state the server reported. With
 * auto-index on, the server may already be retrying a deferred or failed file whose badge is not
 * polled, so its current state is read first and a file that is no longer restartable is not
 * indexed again.
 */
export async function startIndex(fileId) {
  if (autoIndex) {
    let current = null;
    try {
      current = indexState((await fileIndexStatus(fileId))?.state);
    } catch {
      // The index request below reports any real error.
    }
    if (current !== null && !canIndex(current)) return current;
  }
  const row = await indexFile(fileId);
  return indexState(row?.state || "queued");
}
