/** Attachment and paste limits shared by the composer and settings; no DOM access, so Node tests can import it. */
export const MAX_ATTACHMENTS = 4;
// Byte limits mirror the server: each file's evidence ("Attached file: name" header plus text) and the total.
export const MAX_ATTACHMENT_BYTES = 65536;
export const MAX_ATTACHMENTS_TOTAL = 196608;
export const MAX_INLINE_PASTE_BYTES = 200000;
export const MAX_PASTE_THRESHOLD = 100000;
export const PASTE_FILE_NAME = "van-ban-dan.txt";

const encoder = new TextEncoder();

export function evidenceBytes(name, text) {
  return encoder.encode(`Attached file: ${name}\n\n${text}`).length;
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
 * Split the server's omitted attachments into ones the model never saw and duplicates whose identical
 * earlier copy was included. Evidence indices follow the order of the request's attachments.
 */
export function classifyOmitted(context, attachments) {
  const omittedEvidence = Array.isArray(context?.omitted_evidence) ? context.omitted_evidence : [];
  const included = new Set(Array.isArray(context?.included_evidence) ? context.included_evidence : []);
  let duplicates = 0;
  for (const entry of omittedEvidence) {
    const current = attachments[entry?.index];
    const first = entry?.reason === "duplicate_evidence" && current
      ? attachments.findIndex((item) => item.name === current.name && item.content === current.content)
      : -1;
    if (first !== -1 && first < entry.index && included.has(first)) duplicates += 1;
  }
  return { omitted: omittedEvidence.length - duplicates, duplicates };
}

/* Documents (ADR-201 S2): PDFs and images go to the server's extraction route and come back as text. */
export const DOCUMENT_EXTENSIONS = ["pdf", "png", "jpg", "jpeg", "webp"];
export const IMAGE_EXTENSIONS = ["png", "jpg", "jpeg", "webp"];
export const DOCUMENT_TYPES = { "application/pdf": "pdf", "image/png": "png", "image/jpeg": "jpg", "image/webp": "webp" };
export const MAX_DOCUMENT_UPLOAD_BYTES = 10 * 1024 * 1024;
const RESERVED_NAMES = /^(con|prn|aux|nul|com[1-9]|lpt[1-9])$/i;
// Characters the server refuses in a display name: path syntax, wildcards and percent signs.
const UNSAFE_NAME = /[/\\:%*?"<>|\u0000-\u001f\u007f-\u009f]/g;

export function fileExtension(name) {
  const text = String(name || "");
  const dot = text.lastIndexOf(".");
  return dot > 0 ? text.slice(dot + 1).toLowerCase() : "";
}

/** "pdf", "image" or null: what the extraction route would make of this file. */
export function documentKind(file) {
  const extension = DOCUMENT_EXTENSIONS.includes(fileExtension(file?.name)) ? fileExtension(file.name) : DOCUMENT_TYPES[file?.type] || "";
  if (extension === "pdf") return "pdf";
  return IMAGE_EXTENSIONS.includes(extension) ? "image" : null;
}

export function isDocumentFile(file) {
  return documentKind(file) !== null;
}

/** Whether the server's /status capabilities allow this document kind. */
export function documentAllowed(kind, capabilities) {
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
  if (DOCUMENT_EXTENSIONS.includes(extension)) base = base.slice(0, -(extension.length + 1));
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

/** Badges for an extracted document: model-read pages need review, and a cut document says so. */
export function documentBadges(result) {
  const badges = [];
  if (result?.review_required) badges.push({ label: "OCR · cần kiểm tra", tone: "warn" });
  if (result?.truncated) badges.push({ label: "Đã cắt bớt", tone: "info" });
  return badges;
}
