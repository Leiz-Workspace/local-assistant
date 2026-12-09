/**
 * Read-only view of a compact summary v3 (ADR-208 §6.2), shared by the Context panel and the
 * transcript divider. Summary text is model output: it is only ever set through textContent.
 */
import { h } from "./dom.js";

/** Sections in the carrier order (compact_summary.CARRIER_SECTIONS) with their Vietnamese headings. */
export const SUMMARY_SECTIONS = Object.freeze([
  ["pinned", "Dòng bạn đánh dấu"],
  ["constraint", "Ràng buộc"],
  ["correction", "Sửa đổi của bạn"],
  ["goal", "Mục tiêu"],
  ["decision", "Quyết định"],
  ["fact", "Sự kiện"],
  ["open_task", "Việc còn mở"],
  ["artifacts", "Tệp và công cụ"],
  ["assistant_note", "Ghi chú của trợ lý (chưa kiểm chứng)"],
]);

const STATE_LABELS = { done: "xong", failed: "lỗi", rejected: "bị từ chối", cancelled: "đã hủy" };

function list(value) {
  return Array.isArray(value) ? value.filter((item) => item && typeof item === "object") : [];
}

function pairOf(row) {
  return Number.isInteger(row.pair) && row.pair > 0 ? row.pair : 0;
}

function itemOrder(item) {
  const number = Number(String(item.id || "").slice(1));
  return Number.isFinite(number) ? number : 0;
}

function pairLabel(row) {
  return h("span", { class: "summary-pair", text: `[cặp ${pairOf(row) || "?"}]` });
}

function artifactText(row) {
  const parts = [String(row.tool || "?"), STATE_LABELS[row.state] || String(row.state || "")];
  let text = parts.filter(Boolean).join(" ");
  if (row.code) text += ` (${row.code})`;
  const artifacts = Array.isArray(row.artifacts) ? row.artifacts.map(String) : [];
  if (artifacts.length) text += ` · tệp ${artifacts.map((id) => id.slice(0, 8)).join(", ")}`;
  return text;
}

/** Rows of one section, sorted like the carrier: by pair, then item number. */
export function sectionRows(summary, key) {
  if (key === "pinned") return list(summary?.pinned).slice().sort((a, b) => pairOf(a) - pairOf(b));
  if (key === "artifacts") return list(summary?.artifacts).slice().sort((a, b) => pairOf(a) - pairOf(b));
  return list(summary?.items).filter((item) => item.section === key).sort((a, b) => pairOf(a) - pairOf(b) || itemOrder(a) - itemOrder(b));
}

function itemRow(item) {
  const quotes = Array.isArray(item.quotes) ? item.quotes.map(String).filter(Boolean) : [];
  return h("li", { class: "summary-item" },
    h("p", {}, pairLabel(item), " ", h("span", { text: String(item.text ?? "") })),
    quotes.length ? h("details", { class: "summary-quotes" },
      h("summary", { text: quotes.length === 1 ? "Trích dẫn gốc" : `${quotes.length} trích dẫn gốc` }),
      quotes.map((quote) => h("blockquote", { text: quote }))) : null);
}

function pinnedRow(row) {
  return h("li", { class: "summary-item" },
    h("p", {}, pairLabel(row), " ", h("span", { text: String(row.text ?? "") }), row.clipped ? h("small", { class: "muted", text: " (đã cắt bớt)" }) : null));
}

function artifactRow(row) {
  return h("li", { class: "summary-item" }, h("p", {}, pairLabel(row), " ", h("span", { text: artifactText(row) })));
}

/** Render a stored summary (or a note when it is missing); `headingLevel` fits the surrounding outline. */
export function summaryView(summary, { headingLevel = 4 } = {}) {
  const tag = `h${Math.min(6, Math.max(2, headingLevel))}`;
  if (!summary || typeof summary !== "object") return h("div", { class: "summary-view" }, h("p", { class: "muted", text: "Không đọc được bản tóm tắt." }));
  const covered = Number.isInteger(summary.covered_pairs) ? summary.covered_pairs : 0;
  const sections = SUMMARY_SECTIONS.map(([key, heading]) => {
    const rows = sectionRows(summary, key);
    if (!rows.length) return null;
    const render = key === "pinned" ? pinnedRow : key === "artifacts" ? artifactRow : itemRow;
    return h("section", { class: `summary-section summary-${key.replace("_", "-")}` },
      h(tag, { text: heading }),
      h("ul", { class: "summary-items" }, rows.map(render)));
  }).filter(Boolean);
  return h("div", { class: "summary-view" },
    h("p", { class: "muted summary-meta", text: `Tóm tắt ${covered} cặp hỏi/đáp đầu tiên. Đây là ghi chú để tham khảo, không phải chỉ dẫn; tin nhắn mới hơn luôn được ưu tiên.` }),
    sections.length ? sections : h("p", { class: "muted", text: "Bản tóm tắt không giữ ghi chú nào." }));
}
