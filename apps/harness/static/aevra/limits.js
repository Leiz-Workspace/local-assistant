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

// Quotes and line breaks grow when a request is written: files that fill the bytes the server counts then
// still leave a request (MAX_BYTES of history.js) room for the message and its instructions.
const MAX_WRITTEN_BYTES = 210000;

/** What one attachment takes of MAX_ATTACHMENTS_TOTAL: its evidence bytes, or its share of the request when that is larger. */
function attachmentSize({ name, content }) {
  const written = encoder.encode(JSON.stringify({ name, content })).length + 1;
  return Math.max(evidenceBytes(name, content), Math.ceil(written * (MAX_ATTACHMENTS_TOTAL / MAX_WRITTEN_BYTES)));
}

/** The start of a file that takes at most `room`, cut on a line or else a word in its second half. */
function startOfAttachment(attachment, room) {
  const { name, content } = attachment;
  let low = 0;
  let high = content.length;
  while (low < high) {
    const middle = Math.ceil((low + high) / 2);
    if (attachmentSize({ name, content: content.slice(0, middle) }) <= room) low = middle;
    else high = middle - 1;
  }
  const mark = ["\n", " "].map((sign) => content.lastIndexOf(sign, low)).find((place) => place > 0 && place >= low / 2);
  // Never half an emoji, nor a letter without the marks that follow it.
  while (!mark && low > 0 && /^(?:\p{M}|[\uDC00-\uDFFF])/u.test(content.slice(low, low + 1))) low -= 1;
  return { ...attachment, content: content.slice(0, mark || low), truncated: true };
}

/**
 * The attachments as one question carries them. While they fit together they go as they are; else the short
 * ones go whole and every long one gives its start, an equal share each, marked `truncated`: the server finds
 * the rest by the file's id. No file is left out.
 */
export function fitAttachments(attachments) {
  const sizes = attachments.map(attachmentSize);
  let left = MAX_ATTACHMENTS_TOTAL;
  if (sizes.reduce((sum, size) => sum + size, 0) <= left) return attachments;
  let share = 0;
  for (const [done, size] of [...sizes].sort((one, other) => one - other).entries()) {
    share = Math.floor(left / (sizes.length - done));
    if (size > share) break;
    left -= size;
  }
  return attachments.map((attachment, index) => (sizes[index] <= share ? attachment : startOfAttachment(attachment, share)));
}

/** Told once when the files of a draft no longer go whole. */
export const SHARED_FILES_TEXT = `Các tệp có nhiều chữ hơn mức một câu hỏi mang được (${MAX_ATTACHMENTS_TOTAL / 1024} KB cho mọi tệp), nên mỗi tệp dài chỉ kèm phần đầu. Tệp đã lưu thì Aevra vẫn tìm được trong cả tệp: hãy nói rõ cần tìm gì.`;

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
// The second line of each list is turned into the first by the server (file_formats.CONVERTED_SUFFIXES).
export const IMAGE_EXTENSIONS = ["png", "jpg", "jpeg", "webp", "gif", "bmp", "tif", "tiff", "avif", "heic", "heif",
  "jfif", "svg", "emf", "wmf", "ico", "cur", "psd", "jp2", "j2k", "jpx", "tga", "ppm", "pgm", "pbm", "pnm", "pcx", "icns", "dds"];
export const OFFICE_EXTENSIONS = ["docx", "xlsx", "pptx",
  "doc", "dot", "docm", "dotx", "dotm", "odt", "ott", "rtf", "xls", "xlt", "xlsm", "xlsb", "xltx", "xltm", "ods", "ots", "ppt", "pot", "pps", "pptm", "potx", "potm", "ppsx", "ppsm", "odp", "otp"];
// Files that hold text the browser cannot read: the server sends it back.
export const PACKED_TEXT_EXTENSIONS = ["epub", "eml", "mht", "mhtml", "ipynb", "zip"];
export const DOCUMENT_EXTENSIONS = ["pdf", ...IMAGE_EXTENSIONS, ...OFFICE_EXTENSIONS, ...PACKED_TEXT_EXTENSIONS];
// Recordings and videos (media_prepare.MEDIA_SUFFIXES): the server hears them and keeps the transcript.
export const MEDIA_EXTENSIONS = ["m4a", "mp3", "wav", "ogg", "oga", "opus", "webm", "aac", "flac", "amr", "3gp", "wma", "mp4", "m4v", "mov", "mkv", "avi",
  "mpg", "mpeg", "mts", "m2ts", "ogv", "aif", "aiff", "caf"];
const MEDIA_TYPES = { "audio/mpeg": "mp3", "audio/mp4": "m4a", "audio/x-m4a": "m4a", "audio/wav": "wav", "audio/x-wav": "wav", "audio/ogg": "ogg", "audio/webm": "webm", "audio/aac": "aac", "audio/flac": "flac", "audio/amr": "amr", "audio/3gpp": "3gp", "video/mp4": "mp4", "video/quicktime": "mov", "video/webm": "webm", "video/3gpp": "3gp", "audio/aiff": "aiff", "audio/x-aiff": "aiff", "video/mpeg": "mpg", "video/mp2t": "m2ts", "video/ogg": "ogv" };
// Text and code files are read in the browser, then kept by the server so later turns can open them by id;
// one over the per-file text limit is cut by the server, which sends back its first part. The server's list
// is PLAIN_TEXT_SUFFIXES plus txt, md, csv.
export const TEXT_EXTENSIONS = ["txt", "md", "markdown", "json", "jsonl", "csv", "tsv", "yaml", "yml", "toml", "ini", "cfg", "conf", "log", "xml", "html", "htm", "css", "scss", "js", "mjs", "cjs", "ts", "tsx", "jsx", "py", "rb", "go", "rs", "java", "kt", "c", "h", "cpp", "hpp", "cc", "cs", "php", "sh", "bash", "zsh", "sql", "swift", "dart", "lua", "r", "scala", "vue", "svelte", "tex", "rst", "adoc", "bib", "proto", "graphql", "gradle", "dockerfile", "makefile"];
const UPLOAD_EXTENSIONS = [...DOCUMENT_EXTENSIONS, ...TEXT_EXTENSIONS, ...MEDIA_EXTENSIONS];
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
/** The file picker's list for recordings and videos. */
export const MEDIA_ACCEPT = ["audio/*", "video/*", ...MEDIA_EXTENSIONS.map((extension) => `.${extension}`)].join(",");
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

/**
 * "pdf", "image", "office", "text" (read by the server alone), "media" (a recording or video) or null for any
 * other file, which is text if it is anything.
 */
export function documentKind(file) {
  const own = fileExtension(file?.name);
  const extension = DOCUMENT_EXTENSIONS.includes(own) ? own : DOCUMENT_TYPES[file?.type] || "";
  if (extension === "pdf") return "pdf";
  if (OFFICE_EXTENSIONS.includes(extension)) return "office";
  if (IMAGE_EXTENSIONS.includes(extension)) return "image";
  if (PACKED_TEXT_EXTENSIONS.includes(extension)) return "text";
  // The suffix goes first: some systems call a TypeScript file (.ts) a video. A type the server does not know is
  // no recording: it would be sent whole and refused then.
  const media = MEDIA_EXTENSIONS.includes(own) || (!TEXT_EXTENSIONS.includes(own) && Object.hasOwn(MEDIA_TYPES, file?.type || ""));
  return media ? "media" : null;
}

/** The recording a kept transcript belongs to ("họp.m4a" for "họp.m4a.txt"), or null for any other file. */
export function recordingName(name) {
  const stem = fileExtension(name) === "txt" ? name.slice(0, -".txt".length) : "";
  return MEDIA_EXTENSIONS.includes(fileExtension(stem)) ? stem : null;
}

export function isDocumentFile(file) {
  return documentKind(file) !== null;
}

/** Whether the server's /status capabilities allow this document kind. */
export function documentAllowed(kind, capabilities) {
  if (kind === "office") return Boolean(capabilities?.office);
  if (kind === "text") return Boolean(capabilities?.text);
  if (kind === "media") return Boolean(capabilities?.media);
  if (!capabilities?.pdf) return false;
  return kind === "pdf" || (kind === "image" && Boolean(capabilities.image));
}

/** The largest file of one kind the server takes: recordings and PDFs may be larger, as they come in parts. */
export function uploadLimitFor(kind, capabilities) {
  const usual = capabilities?.max_upload_bytes || MAX_DOCUMENT_UPLOAD_BYTES;
  if (kind === "media") return capabilities?.media?.max_bytes || usual;
  return (kind === "pdf" && capabilities?.max_pdf_bytes) || usual;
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
  else extension = DOCUMENT_TYPES[type] || MEDIA_TYPES[type] || "";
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

/**
 * Badges for an extracted document: model-read pages need review, and a cut document says so. Unread
 * scans get one only when the server does not read on by itself; else the line of pagesText tells.
 */
export function documentBadges(result) {
  const badges = [];
  if (!result?.pages && result?.omitted_pages?.length) badges.push({ label: `${result.omitted_pages.length} trang quét chưa đọc`, tone: "warn" });
  if (result?.review_required) badges.push({ label: "OCR · cần kiểm tra", tone: "warn" });
  if (result?.truncated) badges.push({ label: "Đã cắt bớt", tone: "info" });
  return badges;
}

const PAGE_STATES = ["reading", "waiting", "storage_full", "done"];
const PAGE_COUNTS = ["total", "scanned", "read", "unreadable", "over_limit"];
const RECORDING_COUNTS = ["minutes", "done", "frames", "seen"];

/** Whether the server may read scanned pages of this attachment, pictures in it or a recording, after the upload. */
export function mayHavePages(file) {
  return Boolean(keptFileId(file?.fileId)) && (["pdf", "office"].includes(documentKind(file)) || recordingName(file.name) !== null);
}

/** The `pages` object of an upload or of GET /files/{id}/pages, or null for none or an invalid one. */
export function normalizePages(value) {
  if (!value || !PAGE_STATES.includes(value.state) || !PAGE_COUNTS.every((key) => Number.isInteger(value[key]) && value[key] >= 0)) return null;
  const pages = Object.fromEntries([...PAGE_COUNTS, "state"].map((key) => [key, value[key]]));
  const { recording } = value;
  if (recording && RECORDING_COUNTS.every((key) => Number.isInteger(recording[key]) && recording[key] >= 0)) {
    pages.recording = Object.fromEntries(RECORDING_COUNTS.map((key) => [key, recording[key]]));
  }
  return pages;
}

/** Whether a recording is still being heard, so a question about it had better wait. One without room is not. */
export function stillHearing(pages) {
  return Boolean(pages?.recording) && ["reading", "waiting"].includes(pages.state);
}

/** How far a recording is written down, and how many pictures of a video were looked at. */
function recordingText({ recording: { minutes, done, frames, seen }, ...pages }) {
  const parts = [];
  if (pages.state === "done") {
    if (pages.unreadable && !pages.read) return "Không chép được lời của tệp này";
    parts.push(done >= minutes ? `Đã chép lời đủ ${minutes} phút` : `Đã chép lời ${done}/${minutes} phút`);
    if (frames) parts.push(`đã xem ${seen} hình`);
    if (pages.unreadable) parts.push(`${pages.unreadable} chỗ không nghe hoặc không xem được`);
  } else {
    // Nothing is known of it before its sound was taken out.
    parts.push(pages.scanned ? `Đang chép lời: ${done}/${minutes} phút` : "Đang chuẩn bị nghe…");
    if (frames) parts.push(`đã xem ${seen}/${frames} hình`);
    if (pages.state === "waiting") parts.push("đang chờ");
    if (pages.state === "storage_full") parts.push("hết chỗ lưu");
  }
  return parts.join(" · ");
}

/** How many scanned pages of a PDF, pictures of an Office file or minutes of a recording are read; "" when it has none. */
export function pagesText(name, pages) {
  if (pages?.recording) return recordingText(pages);
  const count = pages ? pages.scanned + pages.over_limit : 0;
  if (!count) return "";
  const scan = fileExtension(name) === "pdf";
  const unit = scan ? "trang quét" : "hình";
  const parts = [pages.state === "done" && pages.read === count ? `Đã đọc đủ ${count} ${unit}` : `Đã đọc ${pages.read}/${count} ${unit}`];
  if (pages.unreadable) parts.push(`${pages.unreadable} ${scan ? "trang" : "hình"} không đọc được`);
  if (pages.over_limit) parts.push(scan ? "tệp quá dài" : "tệp quá nhiều hình");
  // The server gives a page up until its next start when it could not be prepared or read twice.
  const left = pages.scanned - pages.read - pages.unreadable;
  if (pages.state === "done" && left > 0) parts.push(`${left} ${scan ? "trang" : "hình"} chưa đọc được`);
  if (pages.state === "waiting") parts.push("đang chờ");
  if (pages.state === "storage_full") parts.push("hết chỗ lưu");
  return parts.join(" · ");
}

const KIB = 1024;
const MIB = 1024 * 1024;

function kilobytes(bytes) {
  return `${Math.max(0, Math.ceil(bytes / KIB))} KB`;
}

function megabytes(bytes) {
  const value = bytes / MIB;
  if (value >= KIB) return `${Number((value / KIB).toFixed(1))} GB`;
  return `${Number.isInteger(value) ? value : value.toFixed(1)} MB`;
}

/** A size in the largest unit that fits, for lists and totals. */
export function sizeText(bytes) {
  return bytes < MIB ? kilobytes(bytes) : megabytes(bytes);
}

function lastPage(pages) {
  const list = Array.isArray(pages) ? pages.filter((page) => Number.isInteger(page) && page > 0) : [];
  return list.length ? Math.max(...list) : 0;
}

/** What was done to a PDF too large to be read as it was; "" for any other file. */
export function shrunkPdfText(name, result) {
  if (!Number.isInteger(result?.shrunk_bytes) || !Number.isInteger(result.upload_bytes)) return "";
  return `${name}: đã thu nhỏ ảnh trong PDF từ ${megabytes(result.upload_bytes)} còn ${megabytes(result.shrunk_bytes)} để đọc. Bản gốc vẫn ở máy bạn.`;
}

/** The refusal shown before uploading a document larger than the server's raw upload limit. */
export function uploadTooLargeText(name, size, limit = MAX_DOCUMENT_UPLOAD_BYTES, kind = null) {
  if (kind === "media") return `${name}: tệp ${megabytes(size)} lớn hơn giới hạn tải lên ${megabytes(limit)} mỗi tệp. Hãy cắt thành nhiều phần.`;
  if (kind === "office") return `${name}: tệp ${megabytes(size)} lớn hơn giới hạn tải lên ${megabytes(limit)}, thường do ảnh hoặc video bên trong. Trong Word/PowerPoint, chọn ảnh rồi bấm Nén ảnh (Compress Pictures), lưu lại rồi gửi.`;
  return `${name}: tệp ${megabytes(size)} lớn hơn giới hạn tải lên ${megabytes(limit)} mỗi tệp. Hãy tách tệp hoặc chỉ gửi các trang cần thiết.`;
}

/**
 * Explain a long document the server cut at a page boundary: it is read page by page, and this
 * turn carries only the first pages that fit the per-file text limit. Empty when nothing was cut.
 */
const UNIT_TEXT = {
  page: { label: "trang", read: "đọc theo trang" },
  slide: { label: "slide", read: "đọc theo slide" },
  sheet: { label: "trang tính", read: "đọc theo trang tính" },
};

export function longDocumentText(name, result) {
  if (!result?.truncated) return "";
  const unit = UNIT_TEXT[result.unit || "page"];
  const limit = `(tối đa ${MAX_ATTACHMENT_BYTES / KIB} KB chữ mỗi tệp)`;
  if (!unit) return `${name}: tệp dài nên lượt này chỉ gồm phần đầu ${limit}. ${keptFileId(result.file_id) ? `Tệp vẫn được lưu nguyên: muốn hỏi phần sau, hãy nói rõ cần tìm gì hoặc ${result.unit === "minute" ? "phút" : "dòng"} nào.` : "Muốn hỏi phần sau, hãy chép riêng phần đó."}`;
  const last = lastPage(result.included_pages);
  const count = Number.isInteger(result.page_count) && result.page_count >= last ? result.page_count : 0;
  const scope = last ? `lượt này gồm đến ${unit.label} ${last}${count ? `/${count}` : ""}` : "lượt này chỉ gồm phần đầu";
  return `${name}: tệp dài nên được ${unit.read}; ${scope} ${limit}. ${keptFileId(result.file_id) ? `Tệp vẫn được lưu nguyên: muốn hỏi phần sau, hãy nói rõ cần tìm gì hoặc ${unit.label} nào.` : "Tệp không được lưu lại nên Aevra không đọc được phần sau."}`;
}

/** Why an extracted document cannot be attached at all, or "" when it can. Room for its text is made by fitAttachments. */
export function documentFitText(name, content) {
  if (typeof content !== "string" || !content.trim()) return `${name}: không trích được chữ nào từ tệp.`;
  const bytes = evidenceBytes(name, content);
  return bytes > MAX_ATTACHMENT_BYTES ? `${name}: phần chữ ${kilobytes(bytes)} vượt ${MAX_ATTACHMENT_BYTES / KIB} KB cho một tệp.` : "";
}
