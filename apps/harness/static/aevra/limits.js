/** Attachment and paste limits shared by the composer and settings; no DOM access, so Node tests can import it. */
export const MAX_ATTACHMENTS = 10;
// Byte limits mirror the server: each file's evidence ("Attached file: name" header plus text) and the total.
export const MAX_ATTACHMENT_BYTES = 65536;
export const MAX_ATTACHMENTS_TOTAL = 196608;
export const MAX_INLINE_PASTE_BYTES = 200000;
export const MAX_PASTE_THRESHOLD = 100000;
export const PASTE_FILE_NAME = "van-ban-dan.txt";
// A project's instructions use the same per-file byte bound as AEVRA.md; the composed system
// message carries at most one conversation block and one project block (P6.3).
export const MAX_PROJECT_INSTRUCTIONS_BYTES = 8192;
export const MAX_COMPOSED_INSTRUCTIONS_BYTES = 2 * 8192;

const encoder = new TextEncoder();

export function evidenceBytes(name, text) {
  return encoder.encode(`Attached file: ${name}\n\n${text}`).length;
}

const KEPT_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** The kept-upload id the extraction route returned (a UUID), or null when the upload was not kept. */
export function keptFileId(value) {
  return typeof value === "string" && KEPT_ID.test(value) ? value.toLowerCase() : null;
}

/** One attachment as the chat request sends it: name, text, the stored file's id when kept, and `cut` when the text is only its start. */
export function requestAttachment({ name, content, fileId, truncated }) {
  const id = keptFileId(fileId);
  return { name, content, ...(id ? { file_id: id } : {}), ...(truncated === true ? { cut: true } : {}) };
}

export function attachedBytes(attachments) {
  return attachments.reduce((sum, attachment) => sum + evidenceBytes(attachment.name, attachment.content), 0);
}

/**
 * Decide where a long paste goes: "attach" when it fits every attachment limit, otherwise "inline"
 * when the message stays within MAX_INLINE_PASTE_BYTES, otherwise "refuse".
 */
export function pastePlacement({ attachments, text, draft = "" }) {
  const bytes = evidenceBytes(PASTE_FILE_NAME, text);
  const attachable = text.trim().length > 0
    && !text.includes("\u0000")
    && attachments.length < MAX_ATTACHMENTS
    && bytes <= MAX_ATTACHMENT_BYTES
    && attachedBytes(attachments) + bytes <= MAX_ATTACHMENTS_TOTAL;
  if (attachable) return "attach";
  return encoder.encode(draft + text).length <= MAX_INLINE_PASTE_BYTES ? "inline" : "refuse";
}

/** Read the paste-to-file threshold field: blank or invalid input keeps the current value; only an explicit 0 turns it off. */
export function parsePasteThreshold(raw, current) {
  const text = String(raw ?? "").trim();
  if (!/^\d+$/.test(text)) return current;
  return Math.min(MAX_PASTE_THRESHOLD, Number(text));
}

/**
 * Cut an instructions block to its byte bound on a character boundary, or "" when it is empty
 * or the bound leaves nothing. Multi-byte text never comes back half a character.
 */
export function cutInstructionsBytes(text, maxBytes = MAX_PROJECT_INSTRUCTIONS_BYTES) {
  const body = typeof text === "string" ? text.trim() : "";
  if (!body) return "";
  if (encoder.encode(body).length <= maxBytes) return body;
  let end = body.length;
  while (end > 0 && encoder.encode(body.slice(0, end)).length > maxBytes) end = Math.floor(end / 2);
  while (end > 0 && (body.charCodeAt(end) & 0xc0) === 0x80) end -= 1;
  return body.slice(0, end);
}

/**
 * The system message a turn sends (P6.3): the conversation's own instructions, then the project's,
 * each trimmed and cut to its byte bound. The global AEVRA.md is not part of this string — the
 * server adds it itself after the policy, and sending it twice would repeat it.
 */
export function composeSystemPrompt({ conversationPrompt = "", projectInstructions = "" } = {}) {
  const parts = [cutInstructionsBytes(conversationPrompt), cutInstructionsBytes(projectInstructions, MAX_PROJECT_INSTRUCTIONS_BYTES)].filter(Boolean);
  if (!parts.length) return "";
  return parts.join("\n\n").slice(0, MAX_COMPOSED_INSTRUCTIONS_BYTES);
}

// Agent step states whose result the server sends to the final answer (ANSWER_STATES in routes.py).
const AGENT_RESULT_STATES = new Set(["completed", "failed"]);

/**
 * The evidence layout of an answered turn, for classifyOmitted. An explicit /tool turn sends
 * [tool result, attachments...]; an agent turn that executed a completed or failed step sends
 * [latest result, attachments..., older results...]; any other turn sends the attachments only.
 */
export function evidenceLayout(message) {
  if (Array.isArray(message?.tools) && message.tools.length) return { toolSlot: true };
  const steps = Array.isArray(message?.agentSteps) ? message.agentSteps : [];
  if (steps.some((step) => AGENT_RESULT_STATES.has(step?.state))) return { toolSlot: true, olderResults: true };
  return {};
}

/**
 * Split the server's omitted attachments into ones the model never saw and duplicates whose identical
 * earlier copy was included. Evidence indices follow the request's evidence order: on a /tool or agent
 * turn the latest tool result takes slot 0 (`toolSlot`), so attachment i is evidence i + 1 and slot 0 is
 * not an attachment. On an agent turn older results follow the attachments (`olderResults`), so indices
 * past the attachments are tool results and never counted as attachments; nor are the files of earlier
 * messages (`earlierFiles`), which come after the attachments too. `names` are the files the model never
 * saw, each once.
 */
export function classifyOmitted(context, attachments, { toolSlot = false, olderResults = false, earlierFiles = false } = {}) {
  const offset = toolSlot ? 1 : 0;
  const end = olderResults || earlierFiles ? offset + attachments.length : Infinity;
  const omittedEvidence = (Array.isArray(context?.omitted_evidence) ? context.omitted_evidence : [])
    .filter((entry) => !(Number.isInteger(entry?.index) && (entry.index < offset || entry.index >= end)));
  const included = new Set(Array.isArray(context?.included_evidence) ? context.included_evidence : []);
  let duplicates = 0;
  const names = new Set();
  for (const entry of omittedEvidence) {
    const current = attachments[entry?.index - offset];
    const first = entry?.reason === "duplicate_evidence" && current
      ? attachments.findIndex((item) => item.name === current.name && item.content === current.content)
      : -1;
    if (first !== -1 && first + offset < entry.index && included.has(first + offset)) duplicates += 1;
    else if (current) names.add(current.name);
  }
  return { omitted: omittedEvidence.length - duplicates, duplicates, names: [...names] };
}

/** The note under an answer whose request had no room for some files; older messages hold only the count. */
export function omittedFilesText(count, names) {
  const list = Array.isArray(names) && names.length ? `: ${names.join(", ")}` : "";
  return `Model không nhận được ${count} tệp đính kèm (vượt ngân sách context hoặc kích thước)${list}.`;
}

// A dropped folder can hold hundreds of files; the message names this many.
const MAX_REFUSED_NAMES = 12;

/**
 * One message for the files of one choice that were not attached. `refused` holds {name, reason, text}:
 * a single file shows its own `text`; several are named in order, grouped by their short `reason`.
 */
export function refusedFilesText(refused, received = 0) {
  if (!refused.length) return "";
  if (refused.length === 1) return refused[0].text;
  const groups = new Map();
  for (const { name, reason } of refused.slice(0, MAX_REFUSED_NAMES)) groups.set(reason, [...(groups.get(reason) || []), name]);
  const more = refused.length - MAX_REFUSED_NAMES;
  const list = [...groups].map(([reason, names]) => `${names.join(", ")} (${reason})`).join("; ");
  return `${received ? `Đã nhận ${received} tệp. ` : ""}Không nhận ${refused.length} tệp: ${list}${more > 0 ? ` và ${more} tệp khác` : ""}.`;
}

/**
 * The names of this turn's attachments the model read only the start of, each once: the server lists
 * them in `shortened`, with the indices of the omitted list. A server without that field reports none.
 */
export function shortenedFiles(context, attachments, { toolSlot = false } = {}) {
  const rows = Array.isArray(context?.shortened) ? context.shortened : [];
  return [...new Set(rows.map((entry) => attachments[entry?.index - (toolSlot ? 1 : 0)]?.name).filter(Boolean))];
}

/** The note under an answer whose request had room for only the start of some files. */
export function shortenedFilesText(names) {
  if (names.length === 1) return `Tệp dài nên model chỉ đọc phần đầu của ${names[0]}.`;
  return `Tệp dài nên model chỉ đọc phần đầu của ${names.length} tệp: ${names.join(", ")}.`;
}

/**
 * The files of earlier messages to name under an answer, as {name, shown: "none" | "part", kept?} (ADR-252). The
 * server lists in `earlier_unread` the ones worth telling, by their place in the request's `files`.
 */
export function unreadEarlierFiles(context, files) {
  const rows = Array.isArray(context?.earlier_unread) ? context.earlier_unread : [];
  return rows
    .filter((row) => files[row?.index]?.name && ["none", "part"].includes(row.shown))
    .map((row) => ({ name: files[row.index].name, shown: row.shown, ...(row.kept === true ? { kept: true } : {}) }));
}

/** The note under an answer that did not read these files of earlier messages, or only their start; a kept file need not be sent again. */
export function unreadEarlierText(rows) {
  const part = (shown, words) => {
    const names = rows.filter((row) => row.shown === shown).map((row) => row.name);
    return names.length ? [`${words} ${names.join(", ")}`] : [];
  };
  const gone = rows.filter((row) => row.kept !== true).map((row) => row.name);
  let hint = "Muốn hỏi về tệp nào, hãy đính kèm lại tệp đó.";
  if (gone.length < rows.length) hint = `Nếu cần phần chưa đọc, bạn hỏi rõ điều muốn tìm để Aevra tìm trong cả tệp.${gone.length ? ` Riêng ${gone.join(", ")} thì cần đính kèm lại.` : ""}`;
  return `Trong các tệp gửi ở tin nhắn trước, lượt này ${[...part("none", "chưa đọc"), ...part("part", "chỉ đọc phần đầu của")].join("; ")}. ${hint}`;
}

/* Documents (ADR-201 S2, ADR-202): PDFs, images and Office files go to the server's extraction route and come back as text. */
// GIF, BMP, TIFF, AVIF and HEIC/HEIF are converted to PNG or JPEG in the server sandbox; a
// mislabelled PNG/JPEG/WEBP is renamed after its content (ADR-019 amendment 2026-12-17).
export const IMAGE_EXTENSIONS = ["png", "jpg", "jpeg", "webp", "gif", "bmp", "tif", "tiff", "avif", "heic", "heif"];
export const DOCUMENT_EXTENSIONS = ["pdf", ...IMAGE_EXTENSIONS, "docx", "xlsx", "pptx"];
export const OFFICE_EXTENSIONS = ["docx", "xlsx", "pptx"];
// Text and code files are read in the browser, then kept by the server so later turns can open them by id;
// one over the per-file text limit is cut by the server, which sends back its first part. The server's list
// is PLAIN_TEXT_SUFFIXES plus txt, md, csv.
export const TEXT_EXTENSIONS = ["txt", "md", "markdown", "json", "jsonl", "csv", "tsv", "yaml", "yml", "toml", "ini", "cfg", "conf", "log", "xml", "html", "htm", "css", "scss", "js", "mjs", "cjs", "ts", "tsx", "jsx", "py", "rb", "go", "rs", "java", "kt", "c", "h", "cpp", "hpp", "cc", "cs", "php", "sh", "bash", "zsh", "sql", "swift", "dart", "lua", "r", "scala", "vue", "svelte", "tex", "rst", "adoc", "bib", "proto", "graphql", "gradle", "dockerfile", "makefile"];
const UPLOAD_EXTENSIONS = [...DOCUMENT_EXTENSIONS, ...TEXT_EXTENSIONS];
export const DOCUMENT_TYPES = {
  "application/pdf": "pdf",
  "image/png": "png",
  "image/jpeg": "jpg",
  "image/webp": "webp",
  "image/gif": "gif",
  "image/bmp": "bmp",
  "image/x-ms-bmp": "bmp",
  "image/tiff": "tiff",
  "image/avif": "avif",
  "image/heic": "heic",
  "image/heif": "heif",
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
  "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
};
/** The file picker accept list for documents and images: every suffix and MIME type the route reads. */
export const DOCUMENT_ACCEPT = [...DOCUMENT_EXTENSIONS.map((extension) => `.${extension}`), ...Object.keys(DOCUMENT_TYPES).filter((type) => type === "application/pdf" || type.startsWith("image/"))].join(",");
// The server spools the raw upload to disk (QW5); only the extracted text is bounded by the limits above.
export const MAX_DOCUMENT_UPLOAD_BYTES = 50 * 1024 * 1024;
const RESERVED_NAMES = /^(con|prn|aux|nul|com[1-9]|lpt[1-9])$/i;
// Characters the server refuses in a display name: path syntax, wildcards and percent signs.
const UNSAFE_NAME = /[/\\:%*?"<>|\u0000-\u001f\u007f-\u009f]/g;

export function fileExtension(name) {
  const text = String(name || "");
  const dot = text.lastIndexOf(".");
  return dot > 0 ? text.slice(dot + 1).toLowerCase() : "";
}

/** "pdf", "image", "office" or null: what the extraction route would make of this file. */
export function documentKind(file) {
  const extension = DOCUMENT_EXTENSIONS.includes(fileExtension(file?.name)) ? fileExtension(file.name) : DOCUMENT_TYPES[file?.type] || "";
  if (extension === "pdf") return "pdf";
  if (OFFICE_EXTENSIONS.includes(extension)) return "office";
  return IMAGE_EXTENSIONS.includes(extension) ? "image" : null;
}

/** Whether the server keeps this kind of text file, and cuts it when it is too long for the browser path. */
export function serverTextFile(file) {
  return TEXT_EXTENSIONS.includes(fileExtension(file?.name));
}

export function isDocumentFile(file) {
  return documentKind(file) !== null;
}

/** Whether the server's /status capabilities allow this document kind. */
export function documentAllowed(kind, capabilities) {
  if (kind === "office") return Boolean(capabilities?.office);
  if (kind === "text") return Boolean(capabilities?.text);
  if (!capabilities?.pdf) return false;
  return kind === "pdf" || (kind === "image" && Boolean(capabilities.image));
}

function utf8Length(text) {
  return encoder.encode(text).length;
}

/**
 * A display name the server accepts: NFC, no path or control characters, no leading or trailing
 * dots or spaces, a supported extension (taken from the MIME type when missing) and at most 255 bytes.
 */
export function safeUploadName(name, type = "") {
  let base = String(name || "").normalize("NFC").replace(UNSAFE_NAME, "_").trim();
  let extension = fileExtension(base);
  if (UPLOAD_EXTENSIONS.includes(extension)) base = base.slice(0, -(extension.length + 1));
  else extension = DOCUMENT_TYPES[type] || "";
  base = base.replace(/^[\s.]+|[\s.]+$/g, "");
  if (!base) base = extension === "pdf" ? "tai-lieu" : "anh";
  if (RESERVED_NAMES.test(base.split(".")[0])) base = `_${base}`;
  const suffix = extension ? `.${extension}` : "";
  while (utf8Length(base + suffix) > 255 || (base + suffix).length > 256) base = [...base].slice(0, -1).join("");
  return (base.replace(/[\s.]+$/, "") || "tep") + suffix;
}

/** A unique name for an image pasted from the clipboard, which browsers all call image.png. */
export function pastedImageName(type, now = new Date()) {
  const pad = (value) => String(value).padStart(2, "0");
  const stamp = `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}-${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`;
  return `anh-dan-${stamp}.${DOCUMENT_TYPES[type] || "png"}`;
}

const IMAGE_FORMAT_NAMES = { png: "PNG", jpg: "JPEG", webp: "WEBP", mpo: "JPEG nhiều ảnh", gif: "GIF", bmp: "BMP", tiff: "TIFF", avif: "AVIF", heif: "HEIC/HEIF" };

/**
 * Tell the owner what the server did to an image before reading it: renamed after its real
 * format, converted to PNG/JPEG, downscaled, or only its first frame read. Empty when nothing changed.
 */
export function imageNoticeText(name, result) {
  const image = result?.image;
  if (!image || (!image.converted && !image.renamed)) return "";
  const source = IMAGE_FORMAT_NAMES[image.source_format] || "ảnh";
  if (!image.converted) return `${name}: nội dung là ảnh ${source} nên đã đổi đuôi tệp theo nội dung.`;
  const extension = fileExtension(name);
  const target = extension === "jpg" || extension === "jpeg" ? "JPEG" : extension.toUpperCase();
  const parts = [`${name}: đã chuyển ảnh ${source} sang ${target} để đọc`];
  if (image.downscaled) parts.push(`thu nhỏ từ ${image.source_width}×${image.source_height} còn ${image.width}×${image.height}`);
  if (image.frames > 1) parts.push(`chỉ đọc khung đầu trong ${image.frames} khung`);
  return `${parts.join("; ")}.`;
}

/** Badges for an extracted document: model-read pages need review, and a cut document says so. */
export function documentBadges(result) {
  const badges = [];
  if (result?.review_required) badges.push({ label: "OCR · cần kiểm tra", tone: "warn" });
  if (result?.truncated) badges.push({ label: "Đã cắt bớt", tone: "info" });
  return badges;
}

const KIB = 1024;
const MIB = 1024 * 1024;

function kilobytes(bytes) {
  return `${Math.max(0, Math.ceil(bytes / KIB))} KB`;
}

function megabytes(bytes) {
  const value = bytes / MIB;
  return `${Number.isInteger(value) ? value : value.toFixed(1)} MB`;
}

function lastPage(pages) {
  const list = Array.isArray(pages) ? pages.filter((page) => Number.isInteger(page) && page > 0) : [];
  return list.length ? Math.max(...list) : 0;
}

/** The refusal shown before uploading a document larger than the server's raw upload limit. */
export function uploadTooLargeText(name, size, limit = MAX_DOCUMENT_UPLOAD_BYTES) {
  return `${name}: tệp ${megabytes(size)} lớn hơn giới hạn tải lên ${megabytes(limit)} mỗi tệp. Hãy tách tệp hoặc chỉ gửi các trang cần thiết.`;
}

/**
 * Explain a long document the server cut at a page boundary: it is read page by page, and this
 * turn carries only the first pages that fit the per-file text limit. Empty when nothing was cut.
 */
const UNIT_TEXT = {
  page: { label: "trang", read: "đọc theo trang", rest: "các trang đó" },
  slide: { label: "slide", read: "đọc theo slide", rest: "các slide đó" },
  sheet: { label: "trang tính", read: "đọc theo trang tính", rest: "các trang tính đó" },
};

export function longDocumentText(name, result) {
  if (!result?.truncated) return "";
  const unit = UNIT_TEXT[result.unit || "page"];
  const limit = `(tối đa ${MAX_ATTACHMENT_BYTES / KIB} KB chữ mỗi tệp)`;
  if (!unit) return `${name}: tệp dài nên lượt này chỉ gồm phần đầu ${limit}. ${keptFileId(result.file_id) ? "Tệp vẫn được lưu nguyên: muốn hỏi phần sau, hãy nói rõ cần tìm gì hoặc dòng nào." : "Muốn hỏi phần sau, hãy chép riêng phần đó."}`;
  const last = lastPage(result.included_pages);
  const count = Number.isInteger(result.page_count) && result.page_count >= last ? result.page_count : 0;
  const scope = last ? `lượt này gồm đến ${unit.label} ${last}${count ? `/${count}` : ""}` : "lượt này chỉ gồm phần đầu";
  return `${name}: tệp dài nên được ${unit.read}; ${scope} ${limit}. Muốn hỏi phần sau, hãy gửi riêng ${unit.rest}.`;
}

/**
 * Explain why an extracted document cannot join this turn's attachments, or "" when it fits.
 * `others` are the attachments already on the draft.
 */
export function documentFitText(name, content, others = []) {
  if (typeof content !== "string" || !content.trim()) return `${name}: không trích được chữ nào từ tệp.`;
  const bytes = evidenceBytes(name, content);
  if (bytes > MAX_ATTACHMENT_BYTES) return `${name}: phần chữ ${kilobytes(bytes)} vượt ${MAX_ATTACHMENT_BYTES / KIB} KB cho một tệp.`;
  const used = attachedBytes(others);
  if (used + bytes <= MAX_ATTACHMENTS_TOTAL) return "";
  const free = MAX_ATTACHMENTS_TOTAL - used;
  return `${name}: cần ${kilobytes(bytes)} chữ nhưng lượt này chỉ còn ${kilobytes(free)} (tối đa ${MAX_ATTACHMENTS_TOTAL / KIB} KB cho mọi tệp). Bỏ bớt tệp khác hoặc gửi tệp này ở lượt sau.`;
}
