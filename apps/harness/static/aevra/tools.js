/** Phase 1 chat tools in the web UI: catalog, slash entries, frame normalization, card text and preview data (no DOM, unit-tested in Node). */

import { TEXT_EXTENSIONS } from "./limits.js";
import { TOOL_CATALOG, TOOL_NAMES } from "./tool_capabilities.js";

// Same names as chat_tools.TOOLS on the server, in menu order; generated from the capability registry.
export { TOOL_CATALOG, TOOL_NAMES };
export const MAX_TOOLS_PER_MESSAGE = 4;
export const MAX_ARTIFACTS_PER_MESSAGE = 32;
// The tool name the server stores with an edited picture (KIND_LIMITS image_edit).
export const IMAGE_EDIT_TOOL = "image.edit";
// The tool name the server stores with a song (ADR-234).
export const MUSIC_TOOL = "music.generate";
const MAX_TEXT = 500;
const MAX_LIST = 20;
const MAX_KEYS = 32;
const MAX_DEPTH = 3;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const CODE = /^[a-z][a-z0-9_]{0,63}$/;
const KEY = /^[a-z][a-z0-9_]{0,31}$/;
const TOOL_LABEL = /^[a-z][a-z0-9_.-]{0,63}$/;
const STATES = new Set(["running", "done", "failed"]);

export function toolSpec(name) {
  return TOOL_CATALOG.find((item) => item.name === name) || null;
}

/** Which tools /status says a chat turn can run now: a Set, or null when chat tools are off or unknown. */
export function availableTools(chatTools) {
  if (!chatTools || typeof chatTools !== "object" || chatTools.enabled !== true || !chatTools.tools || typeof chatTools.tools !== "object") return null;
  return new Set(TOOL_NAMES.filter((name) => chatTools.tools[name] === true));
}

/** Slash menu entries for the tools; tools the server has not enabled are listed but disabled. */
export function toolCommands(chatTools) {
  if (!chatTools || typeof chatTools !== "object" || chatTools.enabled !== true) return [];
  const available = availableTools(chatTools) || new Set();
  // The server names music only when its flag is on; without it the menu stays as before.
  return TOOL_CATALOG.filter((spec) => spec.name !== "music" || Object.hasOwn(chatTools.tools || {}, "music")).map((spec) => {
    const enabled = available.has(spec.name);
    return {
      key: `tool:${spec.name}`,
      name: spec.name,
      label: spec.usage,
      description: `${spec.description}${spec.effect === "A" ? " · tạo artifact mới" : ""}${enabled ? "" : " · máy chủ chưa bật"}`,
      icon: spec.icon,
      disabled: !enabled,
      action: { type: "tool", name: spec.name, template: `/${spec.name} ` },
    };
  });
}

/** The tool a message names on its first line, with the server's /command grammar, or null. */
export function commandTool(text) {
  if (typeof text !== "string" || !text.startsWith("/")) return null;
  const line = text.split("\n", 1)[0].replace(/\r$/, "");
  const match = /^\/([a-z][a-z-]{0,15})(?:[ \t]+.*)?$/.exec(line);
  return match && TOOL_NAMES.includes(match[1]) ? match[1] : null;
}

/** A plain http(s) URL without credentials, or null; anything else never becomes a link. */
export function safeHttpUrl(value) {
  if (typeof value !== "string" || value.length > 2048) return null;
  let url;
  try { url = new URL(value); } catch { return null; }
  if (url.protocol !== "https:" && url.protocol !== "http:") return null;
  if (url.username || url.password) return null;
  return url.href;
}

function cleanText(value, max = MAX_TEXT) {
  // Control characters (tab and line breaks aside) never reach the page.
  const text = String(value).replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/g, "");
  return text.length > max ? `${text.slice(0, max - 1)}…` : text;
}

/** Copy an untrusted JSON value into a bounded plain structure: short strings, finite numbers, small lists and objects. */
export function boundedValue(value, depth = 0) {
  if (value === null || typeof value === "boolean") return value;
  if (typeof value === "number") return Number.isFinite(value) ? value : null;
  if (typeof value === "string") return cleanText(value);
  if (depth >= MAX_DEPTH) return null;
  if (Array.isArray(value)) return value.slice(0, MAX_LIST).map((item) => boundedValue(item, depth + 1));
  if (typeof value === "object") {
    const out = {};
    for (const key of Object.keys(value).slice(0, MAX_KEYS)) {
      if (KEY.test(key)) out[key] = boundedValue(value[key], depth + 1);
    }
    return out;
  }
  return null;
}

/** Validate one `event: tool` payload into the record a message keeps, or null when it is malformed. */
export function normalizeTool(payload) {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) return null;
  const { id, name, state } = payload;
  if (typeof id !== "string" || !UUID.test(id) || !TOOL_NAMES.includes(name) || !STATES.has(state)) return null;
  const count = (value) => (Number.isInteger(value) && value >= 0 && value <= 1e9 ? value : 0);
  const result = payload.result && typeof payload.result === "object" && !Array.isArray(payload.result) ? boundedValue(payload.result) : {};
  return {
    id,
    name,
    state,
    effect: payload.effect === "A" ? "A" : "R",
    arguments: typeof payload.arguments === "string" ? cleanText(payload.arguments, 200) : "",
    code: typeof payload.code === "string" && CODE.test(payload.code) ? payload.code : null,
    bytes: count(payload.bytes),
    truncated: payload.truncated === true,
    seconds: Number.isFinite(payload.seconds) && payload.seconds >= 0 && payload.seconds <= 86400 ? payload.seconds : null,
    result,
  };
}

/** Put a tool record into a message's list: the same id replaces its running frame. */
export function mergeTool(list, record) {
  const current = Array.isArray(list) ? list.filter(Boolean) : [];
  const index = current.findIndex((item) => item.id === record.id);
  if (index >= 0) return current.map((item, position) => (position === index ? record : item));
  return [...current, record].slice(-MAX_TOOLS_PER_MESSAGE);
}

/** Validate one `event: artifact` payload (the stored manifest's public fields), or null. */
export function normalizeArtifact(payload) {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) return null;
  const { id, name, media_type: media, size } = payload;
  if (typeof id !== "string" || !UUID.test(id)) return null;
  if (typeof name !== "string" || !name.length || name.length > 255 || /[\u0000-\u001f\u007f/\\]/.test(name)) return null;
  if (typeof media !== "string" || !/^[a-z]+\/[a-z0-9.+-]{1,120}$/.test(media)) return null;
  if (!Number.isInteger(size) || size < 0 || size > 1e10) return null;
  return {
    id,
    name,
    media_type: media,
    size,
    tool: typeof payload.tool === "string" && TOOL_LABEL.test(payload.tool) ? payload.tool : null,
    created_at: typeof payload.created_at === "string" && payload.created_at.length <= 40 ? payload.created_at : null,
  };
}

/** Add an artifact to a message's list once, keeping the last MAX_ARTIFACTS_PER_MESSAGE. */
export function mergeArtifact(list, record) {
  const current = Array.isArray(list) ? list.filter(Boolean) : [];
  if (current.some((item) => item.id === record.id)) return current;
  return [...current, record].slice(-MAX_ARTIFACTS_PER_MESSAGE);
}

/** Add an edited picture to an answer; false when the answer is full, so no older file is ever dropped. */
export function attachEdited(message, record) {
  const current = Array.isArray(message.artifacts) ? message.artifacts.filter(Boolean) : [];
  if (current.length >= MAX_ARTIFACTS_PER_MESSAGE && !current.some((item) => item.id === record.id)) return false;
  message.artifacts = mergeArtifact(current, record);
  return true;
}

const PREVIEW_BY_SUFFIX = {
  // Text and code are shown as plain text, markup included, never rendered.
  ...Object.fromEntries(TEXT_EXTENSIONS.map((extension) => [extension, "text"])),
  pdf: "pages", docx: "pages", pptx: "pages",
  png: "image", jpg: "image", jpeg: "image", webp: "image",
  xlsx: "table", csv: "table",
  md: "markdown",
  svg: "svg",
};

/** The preview the server can build for a stored file, from its name, or null when none exists. */
export function previewKind(item) {
  const name = typeof item?.name === "string" ? item.name : "";
  const dot = name.lastIndexOf(".");
  if (dot < 1) return null;
  return PREVIEW_BY_SUFFIX[name.slice(dot + 1).toLowerCase()] || null;
}

const FORMATS_BY_SUFFIX = {
  docx: [["pdf", "PDF", "Giữ nguyên trình bày, để gửi hoặc in"]],
  pptx: [["pdf", "PDF", "Mỗi slide một trang"]],
  xlsx: [["csv", "CSV", "Chỉ số liệu; nhiều trang tính thì tải một tệp ZIP"], ["pdf", "PDF", "Để xem hoặc in"]],
  csv: [["xlsx", "Excel (XLSX)", "Mở bằng Excel"], ["pdf", "PDF", "Để xem hoặc in"]],
  md: [["docx", "Word (DOCX)", "Mở bằng Word"], ["pdf", "PDF", "Để xem hoặc in"]],
  txt: [["docx", "Word (DOCX)", "Mở bằng Word"], ["pdf", "PDF", "Để xem hoặc in"]],
};

/** The other formats the server can turn a stored file into while it is downloaded (CONVERT_PAIRS). */
export function downloadFormats(item) {
  const name = typeof item?.name === "string" ? item.name : "";
  const dot = name.lastIndexOf(".");
  return (dot < 1 ? null : FORMATS_BY_SUFFIX[name.slice(dot + 1).toLowerCase()]) || [];
}

/** The name of a converted download; several sheets as CSV arrive as one ZIP. */
export function convertedName(name, format, type = "") {
  return `${name.slice(0, name.lastIndexOf("."))}.${type.startsWith("application/zip") ? "zip" : format}`;
}

function plural(count, word) {
  return `${Number(count).toLocaleString("vi-VN")} ${word}`;
}

/** Minutes and seconds of a playing time: 90 -> "1:30". */
function playingTime(seconds) {
  const total = Math.round(seconds);
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}`;
}

const STATE_TEXT = { running: "Đang chạy…", done: "Xong", failed: "Lỗi" };
const TEXT_FORMULA_ROWS = [
  ["text_formulas", "Ô \"=\" ghi dạng văn bản"],
  ["text_formulas_incomplete", "Công thức chưa hoàn chỉnh"],
  ["text_formulas_refused", "Hàm không được phép"],
  ["text_formulas_invalid", "Sai cú pháp công thức"],
];

/**
 * What a tool card shows: its title, state, one-line summary, detail rows, cited sources and notes.
 * Every value is plain text for textContent; only `sources[].url` (checked with safeHttpUrl) becomes a link.
 */
export function toolSummary(record) {
  const spec = toolSpec(record?.name);
  const result = record?.result && typeof record.result === "object" ? record.result : {};
  const rows = [];
  const sources = [];
  let summary = "";
  const text = (value) => (typeof value === "string" ? value : typeof value === "number" ? String(value) : "");
  switch (record?.name) {
    case "search":
      if (Number.isInteger(result.count)) summary = result.count ? `${plural(result.count, "nguồn")}` : "Không có kết quả";
      if (text(result.query)) rows.push(["Truy vấn", text(result.query)]);
      for (const source of Array.isArray(result.sources) ? result.sources : []) {
        const url = safeHttpUrl(source?.url);
        if (url) sources.push({ id: text(source.id) || "", title: text(source.title) || url, url });
      }
      break;
    case "fetch": {
      const url = safeHttpUrl(result.final_url);
      if (text(result.title)) summary = text(result.title);
      if (url) sources.push({ id: "", title: text(result.title) || url, url });
      if (result.upgraded_to_https === true) rows.push(["Ghi chú", "Đã chuyển sang HTTPS"]);
      if (Number.isInteger(result.redirects) && result.redirects > 0) rows.push(["Chuyển hướng", String(result.redirects)]);
      break;
    }
    case "time":
      summary = [text(result.iso), text(result.weekday)].filter(Boolean).join(" · ");
      if (text(result.time_zone)) rows.push(["Múi giờ", text(result.time_zone)]);
      break;
    case "calc":
      if (text(result.value)) summary = `= ${text(result.value)}`;
      if (text(result.expression)) rows.push(["Biểu thức", text(result.expression)]);
      break;
    case "read":
      if (result.listing === true) summary = "Danh sách tệp đã lưu";
      else if (text(result.name)) {
        summary = text(result.name);
        const unit = { page: "trang", slide: "slide", sheet: "trang tính", line: "dòng", paragraph: "đoạn" }[result.unit] || text(result.unit);
        if (Number.isInteger(result.first) && Number.isInteger(result.last)) rows.push(["Phạm vi", `${unit} ${result.first}–${result.last}${Number.isInteger(result.total) ? ` / ${result.total}` : ""}`]);
      }
      break;
    case "kb":
      if (Number.isInteger(result.count)) summary = result.count ? plural(result.count, "đoạn trích") : "Không có đoạn trích phù hợp";
      if (text(result.query)) rows.push(["Truy vấn", text(result.query)]);
      // Indexed files have no URL: each cited excerpt is a plain row, never a link.
      for (const source of (Array.isArray(result.sources) ? result.sources : []).slice(0, MAX_LIST)) {
        const id = text(source?.id);
        const name = text(source?.name) || text(source?.file_id);
        if (!id || !name) continue;
        const score = typeof source.score === "number" && Number.isFinite(source.score) ? ` (điểm ${source.score.toFixed(2)})` : "";
        rows.push([`[${id}]`, `${name}${score}`]);
      }
      break;
    case "image": {
      if (text(result.name)) summary = text(result.name);
      if (Number.isInteger(result.width) && Number.isInteger(result.height)) rows.push(["Kích thước", `${result.width}×${result.height} px`]);
      if (Number.isInteger(result.steps)) rows.push(["Số bước", String(result.steps)]);
      if (Number.isInteger(result.seed)) rows.push(["Seed", String(result.seed)]);
      if (text(result.device)) rows.push(["Thiết bị", text(result.device)]);
      break;
    }
    case "music":
      // The lyrics are part of the answer, so the card does not repeat them.
      summary = text(result.title) || text(result.name);
      if (Number.isFinite(result.duration_seconds) && result.duration_seconds > 0) rows.push(["Thời lượng", playingTime(result.duration_seconds)]);
      if (result.instrumental === true) rows.push(["Loại", "Nhạc không lời"]);
      if (Number.isInteger(result.seed)) rows.push(["Seed", String(result.seed)]);
      break;
    default:
      if (text(result.name)) summary = text(result.name);
      for (const [key, label] of [["blocks", "Khối"], ["slides", "Slide"], ["tables", "Bảng"], ["images", "Ảnh"], ["sheets", "Trang tính"], ["formulas", "Công thức"], ["charts", "Biểu đồ"], ["rows", "Dòng"], ["columns", "Cột"], ["pages", "Trang"], ["paragraphs", "Đoạn đã sửa"], ["run_edits", "Lượt sửa run"]]) {
        if (Number.isInteger(result[key])) rows.push([label, result[key].toLocaleString("vi-VN")]);
      }
      // Cells starting with "=" that were written as text; shown only when there are some.
      for (const [key, label] of TEXT_FORMULA_ROWS) {
        if (Number.isInteger(result[key]) && result[key] > 0) rows.push([label, result[key].toLocaleString("vi-VN")]);
      }
      if (record?.name === "edit-docx" && result.listing_truncated === true) rows.push(["Ghi chú", "Danh sách đoạn bị cắt; sửa tiếp phần sau bằng khoảng N-M"]);
      if (record?.name === "convert" && text(result.source) && text(result.target)) rows.push(["Chuyển", `${text(result.source)} → ${text(result.target)}`]);
  }
  const notes = [];
  if (record?.state === "done" && record.truncated) notes.push("Kết quả bị cắt bớt cho vừa giới hạn một kết quả công cụ.");
  if (record?.state === "done" && record.effect === "A") notes.push("Công cụ lớp A: chỉ tạo tệp mới, không sửa tệp gốc.");
  if (record?.state === "done") notes.push("Kết quả được gửi cho model như dữ liệu chưa kiểm chứng, không phải chỉ dẫn.");
  const meta = [];
  if (record?.state === "done" && record.bytes) meta.push(`${Math.max(1, Math.round(record.bytes / 1024))} KB bằng chứng`);
  if (Number.isFinite(record?.seconds) && record.state !== "running") meta.push(record.seconds < 1 ? `${Math.round(record.seconds * 1000)} ms` : `${record.seconds.toFixed(1)} s`);
  return {
    title: `/${record?.name || "tool"}`,
    label: spec?.title || "Công cụ",
    arguments: typeof record?.arguments === "string" ? record.arguments : "",
    state: STATE_TEXT[record?.state] || "",
    tone: record?.state === "failed" ? "error" : record?.state === "running" ? "running" : "ok",
    summary,
    meta: meta.join(" · "),
    rows,
    sources: sources.slice(0, MAX_LIST),
    notes,
    code: record?.state === "failed" ? record.code || "tool_failed" : null,
  };
}

/**
 * A stopped or failed stream leaves no tool card running. A stopped turn cancels them; a failed
 * one gives them the stream's own code (as agent steps get it), then the card's, then tool_failed.
 */
export function settleToolRecords(list, { stopped = false, code = null } = {}) {
  if (!Array.isArray(list)) return list;
  const streamCode = typeof code === "string" && CODE.test(code) ? code : null;
  return list.map((record) => {
    if (record?.state !== "running") return record;
    if (stopped) return { ...record, state: "failed", code: "tool_cancelled" };
    const own = typeof record.code === "string" && CODE.test(record.code) ? record.code : null;
    return { ...record, state: "failed", code: streamCode || own || "tool_failed" };
  });
}

/** Which part of a long file is read now, and how long the rest takes; pieces the server does not know are left out. */
function readingPartsText({ name, unit, first, last, done, total, left }) {
  const file = typeof name === "string" && name ? `“${name}”` : "tệp";
  if (!Number.isInteger(total) || total < 1 || !Number.isInteger(done)) return `Đang mở ${file}…`;
  // The unit is a word of the host: "trang", "slide", "đoạn".
  const span = typeof unit === "string" && unit && Number.isInteger(first) ? `${unit} ${first}${Number.isInteger(last) && last > first ? `–${last}` : ""}` : "";
  const part = `phần ${Math.min(done + 1, total)}/${total}`;
  const rest = !(left > 0) ? "" : left < 60 ? ", còn chưa đến 1 phút" : `, còn khoảng ${Math.round(left / 60)} phút`;
  return `Đang đọc ${file}: ${span ? `${span} (${part})` : part}${rest}…`;
}

/** The pages or pictures read now: "trang 3, 4 và 5"; a frame for one of them names it as `page`. */
function readingPageText({ page, pages, unit }) {
  const numbers = Array.isArray(pages) && pages.length > 1 ? pages : [page];
  if (!numbers.every(Number.isInteger)) return "";
  const last = numbers.length > 1 ? ` và ${numbers.at(-1)}` : "";
  const list = (last ? numbers.slice(0, -1) : numbers).join(", ");
  return `Đang đọc ${unit === "picture" ? "hình" : "trang"} ${list}${last}…`;
}

/** The notice of a tool that waits for the graphics card: the one also shown while a tool runs. */
export const MEDIA_WAITING = "Đang chờ máy làm xong ảnh hoặc nhạc của yêu cầu trước…";

/** A kept answer that was interrupted waits for the model, which then writes it again (ADR-259). */
export const CORE_WAITING = "Câu trả lời bị ngắt giữa chừng; Aevra đang đợi model rảnh để tự làm tiếp…";

/** The waiting notice for an `event: status` frame, or "" when the frame is not a waiting state. */
export function waitingText(payload) {
  if (payload?.state === "looking") return "Đang xem lại ảnh…";
  if (payload?.state === "reading_page") return readingPageText(payload);
  if (payload?.state === "reading_parts") return readingPartsText(payload);
  if (payload?.state === "checking") return "Đang kiểm tra tệp đính kèm…";
  if (payload?.state === "thinking") return "Đang suy nghĩ để viết câu trả lời…";
  if (payload?.state === "queued") {
    return payload.ahead > 0 ? `Đang chờ ${payload.ahead} lượt trước…` : "Aevra đang xử lý…";
  }
  if (!payload || payload.state !== "waiting") return "";
  if (payload.holder === "media") return MEDIA_WAITING;
  if (payload.holder === "core") return CORE_WAITING;
  return payload.holder === "tool" ? "Đang chờ: một công cụ đang chạy cho yêu cầu khác…" : "Đang chờ: model đang trả lời yêu cầu khác…";
}

function isText(value, max) {
  return typeof value === "string" && value.length <= max;
}

function validSheet(sheet) {
  return sheet && typeof sheet === "object" && (sheet.name === null || sheet.name === undefined || isText(sheet.name, 256))
    && Array.isArray(sheet.columns) && sheet.columns.length <= 64 && sheet.columns.every((item) => isText(item, 4))
    && Array.isArray(sheet.rows) && sheet.rows.length <= 200
    && sheet.rows.every((row) => row && Number.isInteger(row.number) && Array.isArray(row.cells) && row.cells.length <= 64 && row.cells.every((cell) => isText(cell, 1024)));
}

/** Validate a preview body from the server into what the panel renders, or null when it does not match its kind. */
export function normalizePreview(body) {
  if (!body || typeof body !== "object" || typeof body.kind !== "string") return null;
  const base = { name: isText(body.name, 255) ? body.name : "", size: Number.isInteger(body.size) ? body.size : 0, kind: body.kind };
  switch (body.kind) {
    case "pages":
    case "image":
      if (!isText(body.image, 8 * 1024 * 1024) || !/^[A-Za-z0-9+/]+={0,2}$/.test(body.image)) return null;
      if (![body.page, body.page_count].every((value) => Number.isInteger(value) && value >= 1 && value <= 100000) || body.page > body.page_count) return null;
      return { ...base, page: body.page, pageCount: body.page_count, width: Number(body.width) || 0, height: Number(body.height) || 0, image: body.image };
    case "table":
      if (!Array.isArray(body.sheets) || !body.sheets.length || body.sheets.length > 16 || !body.sheets.every(validSheet)) return null;
      return { ...base, sheets: body.sheets.map((sheet) => ({ name: sheet.name || "", columns: sheet.columns, rows: sheet.rows, totalRows: Number.isInteger(sheet.total_rows) ? sheet.total_rows : sheet.rows.length, truncated: sheet.truncated === true })), totalSheets: Number.isInteger(body.total_sheets) ? body.total_sheets : body.sheets.length, truncated: body.truncated === true };
    case "markdown":
    case "text":
      if (!isText(body.text, 512 * 1024)) return null;
      return { ...base, text: body.text, truncated: body.truncated === true };
    case "svg":
      if (!isText(body.svg, 1024 * 1024) || !/^\s*<svg[\s>]/.test(body.svg)) return null;
      return { ...base, svg: body.svg };
    default:
      return null;
  }
}
