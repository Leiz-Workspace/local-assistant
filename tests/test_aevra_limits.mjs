import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";
import * as limits from "../apps/harness/static/aevra/limits.js";
import {
  DOCUMENT_EXTENSIONS,
  MAX_ATTACHMENTS_TOTAL,
  MAX_ATTACHMENT_BYTES,
  MAX_DOCUMENT_UPLOAD_BYTES,
  MAX_INLINE_PASTE_BYTES,
  PASTE_FILE_NAME,
  classifyOmitted,
  evidenceLayout,
  keptFileId,
  requestAttachment,
  documentAllowed,
  documentBadges,
  mayHavePages,
  normalizePages,
  pagesText,
  documentFitText,
  documentKind,
  evidenceBytes,
  isDocumentFile,
  longDocumentText,
  parsePasteThreshold,
  pastePlacement,
  pastedImageName,
  safeUploadName,
  uploadTooLargeText,
} from "../apps/harness/static/aevra/limits.js";

/** The counts of classifyOmitted; the names have their own test. */
function counts(...args) {
  const { omitted, duplicates } = classifyOmitted(...args);
  return { omitted, duplicates };
}

function file(name, length) {
  return { name, content: "x".repeat(length) };
}

/** A file whose evidence block is exactly `bytes` long. */
function fileOfBytes(name, bytes) {
  return file(name, bytes - evidenceBytes(name, ""));
}

const MIB = 1024 * 1024;

test("attaches a long paste that fits every limit", () => {
  assert.equal(pastePlacement({ attachments: [], text: "a".repeat(5000) }), "attach");
});

test("pastes inline when ten files are already attached", () => {
  const attachments = Array.from({ length: 10 }, (_, index) => file(`f${index}.txt`, 10));
  assert.equal(pastePlacement({ attachments: attachments.slice(1), text: "a".repeat(5000) }), "attach");
  assert.equal(pastePlacement({ attachments, text: "a".repeat(5000) }), "inline");
});

test("pastes inline when the text is larger than one attachment allows", () => {
  assert.equal(pastePlacement({ attachments: [], text: "a".repeat(MAX_ATTACHMENT_BYTES) }), "inline");
});

test("pastes inline instead of dropping text that would exceed the attachment total", () => {
  const attachments = [1, 2, 3].map((index) => file(`f${index}.txt`, 61440));
  const text = "a".repeat(15000);
  assert.ok(evidenceBytes(PASTE_FILE_NAME, text) <= MAX_ATTACHMENT_BYTES);
  assert.equal(pastePlacement({ attachments, text }), "inline");
});

test("attaches when the total lands exactly on the limit, and not one byte over", () => {
  // Three files leave exactly 1000 bytes, well under the per-file limit, so only the total decides.
  const attachments = [fileOfBytes("a.txt", MAX_ATTACHMENT_BYTES), fileOfBytes("b.txt", MAX_ATTACHMENT_BYTES), fileOfBytes("c.txt", MAX_ATTACHMENTS_TOTAL - 2 * MAX_ATTACHMENT_BYTES - 1000)];
  const text = "a".repeat(1000 - evidenceBytes(PASTE_FILE_NAME, ""));
  assert.equal(evidenceBytes(PASTE_FILE_NAME, text), 1000);
  assert.equal(pastePlacement({ attachments, text }), "attach");
  assert.equal(pastePlacement({ attachments, text: `${text}a` }), "inline");
});

test("measures UTF-8 bytes, not characters", () => {
  const text = "ă".repeat(40000);
  assert.ok(text.length < MAX_ATTACHMENT_BYTES);
  assert.equal(pastePlacement({ attachments: [], text }), "inline");
});

test("refuses a paste that would make the message too large", () => {
  const draft = "d".repeat(MAX_INLINE_PASTE_BYTES - 10);
  assert.equal(pastePlacement({ attachments: [], text: "a".repeat(MAX_ATTACHMENT_BYTES), draft }), "refuse");
  assert.equal(pastePlacement({ attachments: [], text: "a".repeat(MAX_ATTACHMENT_BYTES), draft: "" }), "inline");
});

test("pastes whitespace inline because an empty file would be rejected", () => {
  assert.equal(pastePlacement({ attachments: [], text: " ".repeat(5000) }), "inline");
});

test("pastes text with a NUL character inline because a file with it would be rejected", () => {
  assert.equal(pastePlacement({ attachments: [], text: `${"a".repeat(5000)}\u0000` }), "inline");
});

test("counts a duplicate only when its first copy reached the model", () => {
  const attachments = [{ name: "a.txt", content: "same" }, { name: "a.txt", content: "same" }, { name: "b.txt", content: "big" }];
  const sentOnce = { included_evidence: [0], omitted_evidence: [{ index: 1, reason: "duplicate_evidence" }, { index: 2, reason: "token_budget" }] };
  assert.deepEqual(counts(sentOnce, attachments), { omitted: 1, duplicates: 1 });
  const neverSent = { included_evidence: [2], omitted_evidence: [{ index: 0, reason: "token_budget" }, { index: 1, reason: "duplicate_evidence" }] };
  assert.deepEqual(counts(neverSent, attachments), { omitted: 2, duplicates: 0 });
  assert.deepEqual(counts(null, attachments), { omitted: 0, duplicates: 0 });
  assert.deepEqual(counts({ omitted_evidence: [{ index: 9, reason: "duplicate_evidence" }] }, attachments), { omitted: 1, duplicates: 0 });
});

test("names each attachment the model did not receive once", () => {
  const attachments = [{ name: "a.pdf", content: "1" }, { name: "b.txt", content: "2" }, { name: "b.txt", content: "2" }];
  const omitted = (index, reason = "token_budget") => ({ index, reason });
  assert.deepEqual(classifyOmitted({ included_evidence: [1], omitted_evidence: [omitted(0), omitted(2, "duplicate_evidence")] }, attachments).names, ["a.pdf"]);
  assert.deepEqual(classifyOmitted({ omitted_evidence: [omitted(0), omitted(1), omitted(2, "duplicate_evidence")] }, attachments).names, ["a.pdf", "b.txt"]);
  // Tool and agent turns shift the indices; a tool result or an unknown index has no file name.
  const layout = { toolSlot: true, olderResults: true };
  assert.deepEqual(classifyOmitted({ omitted_evidence: [omitted(0), omitted(1), omitted(4)] }, attachments, layout).names, ["a.pdf"]);
  assert.deepEqual(classifyOmitted({ omitted_evidence: [omitted(9), null, {}] }, attachments).names, []);
  assert.deepEqual(classifyOmitted(null, attachments).names, []);
});

test("keeps the saved threshold for blank or invalid input", () => {
  for (const raw of ["", "   ", "abc", "-5", "12.5", "1e3", undefined, null]) {
    assert.equal(parsePasteThreshold(raw, 2500), 2500, String(raw));
  }
});

test("accepts an explicit zero and clamps large values", () => {
  assert.equal(parsePasteThreshold("0", 2500), 0);
  assert.equal(parsePasteThreshold(" 3000 ", 2500), 3000);
  assert.equal(parsePasteThreshold("150000", 2500), 100000);
});

test("document limits mirror the extraction route", () => {
  assert.equal(MAX_DOCUMENT_UPLOAD_BYTES, 50 * 1024 * 1024);
  // The extracted text keeps the 64/192 KiB limits (32K context); only the raw upload grew.
  assert.equal(MAX_ATTACHMENT_BYTES, 64 * 1024);
  assert.equal(MAX_ATTACHMENTS_TOTAL, 192 * 1024);
});

test("the document picker offers every raster the server converts (ADR-019 2026-12-17)", () => {
  const accept = limits.DOCUMENT_ACCEPT.split(",");
  for (const extension of ["pdf", "png", "jpg", "jpeg", "webp", "gif", "bmp", "tif", "tiff", "avif", "heic", "heif", "docx", "xlsx", "pptx"]) {
    assert.ok(accept.includes(`.${extension}`), extension);
  }
  for (const type of ["application/pdf", "image/png", "image/jpeg", "image/webp", "image/gif", "image/bmp", "image/tiff", "image/avif", "image/heic", "image/heif"]) {
    assert.ok(accept.includes(type), type);
  }
  for (const name of ["anim.gif", "scan.TIF", "photo.HEIC", "p.heif", "x.avif", "b.bmp"]) {
    assert.equal(documentKind({ name, type: "" }), "image", name);
  }
  assert.equal(documentKind({ name: "IMG_0001", type: "image/heic" }), "image");
  assert.equal(safeUploadName("IMG_0001", "image/heic"), "IMG_0001.heic");
});

test("tells the owner what the server did to an image", () => {
  assert.equal(limits.imageNoticeText("a.png", { image: null }), "");
  assert.equal(limits.imageNoticeText("a.png", {}), "");
  const kept = { source_format: "png", converted: false, renamed: false, downscaled: false, frames: 1, width: 8, height: 8, source_width: 8, source_height: 8 };
  assert.equal(limits.imageNoticeText("a.png", { image: kept }), "");
  assert.equal(limits.imageNoticeText("a.webp", { image: { ...kept, source_format: "webp", renamed: true } }), "a.webp: nội dung là ảnh WEBP nên đã đổi đuôi tệp theo nội dung.");
  const heic = { ...kept, source_format: "heif", converted: true, downscaled: true, width: 5163, height: 3872, source_width: 8064, source_height: 6048 };
  assert.equal(limits.imageNoticeText("IMG.jpg", { image: heic }), "IMG.jpg: đã chuyển ảnh HEIC/HEIF sang JPEG để đọc; thu nhỏ từ 8064×6048 còn 5163×3872.");
  const gif = { ...kept, source_format: "gif", converted: true, frames: 12 };
  assert.equal(limits.imageNoticeText("anim.png", { image: gif }), "anim.png: đã chuyển ảnh GIF sang PNG để đọc; chỉ đọc khung đầu trong 12 khung.");
});

test("recognizes documents by extension or MIME type", () => {
  assert.equal(documentKind({ name: "Báo cáo.PDF", type: "" }), "pdf");
  assert.equal(documentKind({ name: "scan.jpeg", type: "" }), "image");
  assert.equal(documentKind({ name: "image", type: "image/webp" }), "image");
  assert.equal(documentKind({ name: "notes.txt", type: "text/plain" }), null);
  assert.equal(documentKind({ name: "anim.gif", type: "image/gif" }), "image");
  assert.equal(documentKind({ name: "layers.psd", type: "image/vnd.adobe.photoshop" }), "image");
  assert.equal(documentKind({ name: "report.docx", type: "" }), "office");
  assert.equal(documentKind({ name: "Bảng.XLSX", type: "" }), "office");
  assert.equal(documentKind({ name: "deck", type: "application/vnd.openxmlformats-officedocument.presentationml.presentation" }), "office");
  assert.equal(documentKind({ name: "macro.docm", type: "" }), "office");
  assert.equal(documentKind({ name: "old.doc", type: "application/msword" }), "office");
  assert.equal(documentKind({ name: "notes.md", type: "text/markdown" }), null);
  assert.equal(isDocumentFile({ name: "a.png", type: "image/png" }), true);
  assert.equal(isDocumentFile({ name: ".pdf", type: "" }), false);
});

test("allows a document kind only when /status says so", () => {
  const core = { pdf: true, image: true };
  const unrestricted = { pdf: true, image: false };
  assert.equal(documentAllowed("pdf", core), true);
  assert.equal(documentAllowed("image", core), true);
  assert.equal(documentAllowed("pdf", unrestricted), true);
  assert.equal(documentAllowed("image", unrestricted), false);
  assert.equal(documentAllowed("pdf", { pdf: false, image: true }), false);
  assert.equal(documentAllowed("pdf", null), false);
  assert.equal(documentAllowed("office", { pdf: true, image: false, office: true }), true);
  assert.equal(documentAllowed("office", { pdf: true, image: true }), false);
  assert.equal(documentAllowed("text", { pdf: true, text: true }), true);
  assert.equal(documentAllowed("text", null), false);
});

test("the browser knows every kind the server converts or hears", () => {
  const read = (file) => fs.readFileSync(new URL(`../src/infrastructure/${file}.py`, import.meta.url), "utf8");
  const formats = read("file_formats");
  const lists = formats.slice(formats.indexOf("OFFICE_TARGETS = {"), formats.indexOf("CONVERTED_SUFFIXES = "));
  // The suffixes without what each of them becomes.
  const suffixes = [...lists.replace(/: "[a-z]+"|, "(?:docx|xlsx|pptx)"/g, "").matchAll(/"([a-z0-9 ]+)"/g)].flatMap((match) => match[1].split(" "));
  assert.ok(suffixes.length > 45, String(suffixes.length));
  for (const suffix of suffixes) assert.ok(DOCUMENT_EXTENSIONS.includes(suffix), suffix);
  const media = [.../\nMEDIA_SUFFIXES = frozenset\(\s*"""([^"]*)/.exec(read("media_prepare"))[1].matchAll(/[a-z0-9]+/g)].map((match) => match[0]);
  assert.deepEqual([...limits.MEDIA_EXTENSIONS].sort(), media.sort());
  // Some systems call TypeScript a video, and a phone may send a recording without a suffix.
  assert.equal(documentKind({ name: "app.ts", type: "video/mp2t" }), null);
  assert.equal(documentKind({ name: "Ghi am 1", type: "audio/x-m4a" }), "media");
  assert.equal(safeUploadName("Ghi am 1", "audio/x-m4a"), "Ghi am 1.m4a");
  assert.equal(documentKind({ name: "cuộc họp.mpg", type: "video/mpeg" }), "media");
  // A recording the server cannot hear is refused by the page as the other files it does not know.
  assert.equal(documentKind({ name: "họp.ra", type: "audio/vnd.rn-realaudio" }), null);
});

test("a recording tells how far it is heard, and only one still being heard is waited for", () => {
  const counts = { total: 200, scanned: 200, read: 80, unreadable: 0, over_limit: 0 };
  const recording = { minutes: 61, done: 24, frames: 0, seen: 0 };
  const line = (values, heard = {}) => limits.pagesText("họp.m4a.txt", limits.normalizePages({ ...counts, ...values, recording: { ...recording, ...heard } }));
  assert.equal(line({ state: "reading" }), "Đang chép lời: 24/61 phút");
  assert.equal(line({ state: "reading", total: 0, scanned: 0, read: 0 }, { done: 0 }), "Đang chuẩn bị nghe…");
  assert.equal(line({ state: "reading" }, { done: 61, frames: 22, seen: 6 }), "Đang chép lời: 61/61 phút · đã xem 6/22 hình");
  assert.equal(line({ state: "done" }, { done: 61, frames: 22, seen: 22 }), "Đã chép lời đủ 61 phút · đã xem 22 hình");
  assert.match(line({ state: "storage_full" }), /hết chỗ lưu$/);
  assert.deepEqual(["reading", "waiting", "storage_full", "done"].map((state) => limits.stillHearing(limits.normalizePages({ ...counts, state, recording }))), [true, true, false, false]);
  assert.equal(limits.stillHearing(limits.normalizePages({ ...counts, state: "reading" })), false);
  assert.equal(limits.mayHavePages({ name: "họp.m4a.txt", fileId: "0b0f7a52-3c3e-4c1f-9a43-6f7c1d2e9a10" }), true);
  assert.equal(limits.recordingName("ghi-chu.txt"), null);
});

test("each kind has its own largest size, and a refusal says what to do", () => {
  const capabilities = { max_upload_bytes: 50 * MIB, max_pdf_bytes: 300 * MIB, media: { max_bytes: 1024 * MIB } };
  assert.deepEqual(["pdf", "office", "media"].map((kind) => limits.uploadLimitFor(kind, capabilities) / MIB), [300, 50, 1024]);
  assert.equal(limits.uploadLimitFor("pdf", null), MAX_DOCUMENT_UPLOAD_BYTES);
  assert.match(uploadTooLargeText("a.mp4", 2048 * MIB, 1024 * MIB, "media"), /tệp 2 GB lớn hơn giới hạn tải lên 1 GB mỗi tệp\. Hãy cắt/);
  assert.match(uploadTooLargeText("a.pptx", 60 * MIB, 50 * MIB, "office"), /Nén ảnh/);
  assert.equal(limits.shrunkPdfText("a.pdf", { upload_bytes: 182 * MIB, shrunk_bytes: 24 * MIB }), "a.pdf: đã thu nhỏ ảnh trong PDF từ 182 MB còn 24 MB để đọc. Bản gốc vẫn ở máy bạn.");
  assert.equal(limits.shrunkPdfText("a.pdf", { upload_bytes: 5, shrunk_bytes: null }), "");
});

test("files that fit go as they are; else short ones stay whole and long ones are cut, never on half a sign", () => {
  const short = { name: "a.txt", content: "ngắn" };
  const mark = { name: "b.txt", content: "\u{1F600}".repeat(16000), fileId: "x" };
  assert.deepEqual(limits.fitAttachments([short, mark]), [short, mark]);
  const list = [short, ...Array.from({ length: 4 }, (_, index) => ({ ...mark, name: `${index}.txt` }))];
  const sent = limits.fitAttachments(list);
  assert.equal(sent[0], short);
  for (const file of sent.slice(1)) {
    assert.equal(file.truncated, true);
    assert.ok(file.content.isWellFormed() && file.content.length > 20000 && list[1].content.startsWith(file.content));
  }
  assert.ok(sent.reduce((sum, file) => sum + evidenceBytes(file.name, file.content), 0) <= MAX_ATTACHMENTS_TOTAL);
  // Quotes double in the request: the files together still leave it room.
  const quotes = limits.fitAttachments(Array.from({ length: 10 }, (_, index) => ({ name: `${index}.csv`, content: '"a","b"\n'.repeat(8000) })));
  assert.ok(new TextEncoder().encode(JSON.stringify(quotes.map(({ name, content }) => ({ name, content })))).length <= 212000);
});

test("keeps Office and text suffixes in upload names", () => {
  assert.equal(safeUploadName("Báo cáo:quý.docx"), "Báo cáo_quý.docx".normalize("NFC"));
  assert.equal(safeUploadName("data.csv"), "data.csv");
  assert.equal(safeUploadName("nhật ký: 01.LOG", "text/plain"), "nhật ký_ 01.log".normalize("NFC"));
  assert.equal(safeUploadName("deck", "application/vnd.openxmlformats-officedocument.presentationml.presentation"), "deck.pptx");
});

test("explains a cut deck, workbook or text by its own unit", () => {
  assert.equal(
    longDocumentText("deck.pptx", { truncated: true, unit: "slide", included_pages: [1, 2, 3], page_count: 40 }),
    "deck.pptx: tệp dài nên được đọc theo slide; lượt này gồm đến slide 3/40 (tối đa 64 KB chữ mỗi tệp). Tệp không được lưu lại nên Aevra không đọc được phần sau.",
  );
  assert.match(longDocumentText("a.xlsx", { truncated: true, unit: "sheet", included_pages: [1], page_count: 2 }), /đến trang tính 1\/2 /);
  assert.equal(
    longDocumentText("a.md", { truncated: true, unit: "document", included_pages: [1], page_count: 1 }),
    "a.md: tệp dài nên lượt này chỉ gồm phần đầu (tối đa 64 KB chữ mỗi tệp). Muốn hỏi phần sau, hãy chép riêng phần đó.",
  );
  assert.equal(
    longDocumentText("a.log", { truncated: true, unit: "document", file_id: "0b0f7a52-3c3e-4c1f-9a43-6f7c1d2e9a10" }),
    "a.log: tệp dài nên lượt này chỉ gồm phần đầu (tối đa 64 KB chữ mỗi tệp). Tệp vẫn được lưu nguyên: muốn hỏi phần sau, hãy nói rõ cần tìm gì hoặc dòng nào.",
  );
});

test("makes names the server accepts", () => {
  assert.equal(safeUploadName("a/b\\c:d%e*f?.pdf"), "a_b_c_d_e_f_.pdf");
  assert.equal(safeUploadName(" ..hidden.pdf "), "hidden.pdf");
  assert.equal(safeUploadName("ends with dot..pdf"), "ends with dot.pdf");
  assert.equal(safeUploadName("tab\tname.png"), "tab_name.png");
  assert.equal(safeUploadName("CON.pdf"), "_CON.pdf");
  assert.equal(safeUploadName("", "application/pdf"), "tai-lieu.pdf");
  assert.equal(safeUploadName("clipboard", "image/png"), "clipboard.png");
  assert.equal(safeUploadName("scan.tiff", "image/jpeg"), "scan.tiff");
  assert.equal(safeUploadName("layers.psd", "image/jpeg"), "layers.psd");
});

test("normalizes Vietnamese names to NFC and keeps the extension when shortening", () => {
  const decomposed = "Hóa đơn.pdf".normalize("NFD");
  assert.equal(safeUploadName(decomposed), "Hóa đơn.pdf".normalize("NFC"));
  const long = safeUploadName(`${"ệ".repeat(200)}.pdf`);
  assert.ok(new TextEncoder().encode(long).length <= 255);
  assert.ok(long.endsWith(".pdf"));
  assert.ok(!long.includes("\ufffd"));
});

test("names pasted images uniquely by time", () => {
  const at = new Date(2026, 10, 30, 9, 5, 7);
  assert.equal(pastedImageName("image/png", at), "anh-dan-20261130-090507.png");
  assert.equal(pastedImageName("image/jpeg", at), "anh-dan-20261130-090507.jpg");
  assert.equal(pastedImageName("", at), "anh-dan-20261130-090507.png");
});

test("labels model-read and cut documents", () => {
  assert.deepEqual(documentBadges({ review_required: false, truncated: false }), []);
  assert.deepEqual(documentBadges({ review_required: true, truncated: true }).map((badge) => badge.label), ["OCR · cần kiểm tra", "Đã cắt bớt"]);
  assert.deepEqual(documentBadges(null), []);
  // Unread scans are told here only when the server does not go on reading them.
  assert.deepEqual(documentBadges({ omitted_pages: [5, 6], pages: null }), [{ label: "2 trang quét chưa đọc", tone: "warn" }]);
  assert.deepEqual(documentBadges({ omitted_pages: [5, 6], pages: { state: "reading" } }), []);
});

test("counts the scanned pages of a PDF and the pictures of an Office file", () => {
  const pages = (more) => ({ total: 40, scanned: 40, read: 12, unreadable: 0, over_limit: 0, state: "reading", ...more });
  const cases = [
    ["a.pdf", pages(), "Đã đọc 12/40 trang quét"],
    ["a.pdf", pages({ state: "waiting" }), "Đã đọc 12/40 trang quét · đang chờ"],
    ["a.pdf", pages({ state: "storage_full" }), "Đã đọc 12/40 trang quét · hết chỗ lưu"],
    ["a.pdf", pages({ read: 40, state: "done" }), "Đã đọc đủ 40 trang quét"],
    // The rest of the file is still being looked through for scans.
    ["a.pdf", pages({ read: 40 }), "Đã đọc 40/40 trang quét"],
    ["a.pdf", pages({ read: 38, unreadable: 2, state: "done" }), "Đã đọc 38/40 trang quét · 2 trang không đọc được"],
    ["a.pdf", pages({ read: 37, unreadable: 2, state: "done" }), "Đã đọc 37/40 trang quét · 2 trang không đọc được · 1 trang chưa đọc được"],
    ["a.pdf", pages({ total: 400, scanned: 200, read: 200, over_limit: 150, state: "done" }), "Đã đọc 200/350 trang quét · tệp quá dài"],
    ["a.docx", pages({ scanned: 8, read: 3 }), "Đã đọc 3/8 hình"],
    ["a.pptx", pages({ scanned: 8, read: 7, unreadable: 1, state: "done" }), "Đã đọc 7/8 hình · 1 hình không đọc được"],
    ["a.pdf", pages({ scanned: 0, read: 0 }), ""],
    ["a.pdf", null, ""],
    ["a.pdf", undefined, ""],
  ];
  for (const [name, value, text] of cases) assert.equal(pagesText(name, value), text);
  assert.deepEqual(normalizePages({ ...pages(), extra: "x" }), pages());
  for (const bad of [null, {}, "x", pages({ state: "<b>" }), pages({ read: -1 }), pages({ scanned: "40" })]) assert.equal(normalizePages(bad), null);
});

test("only a kept PDF or Office file may have pages to read", () => {
  const fileId = "0b0f7a52-3c3e-4c1f-9a43-6f7c1d2e9a10";
  for (const name of ["a.pdf", "a.DOCX", "a.xlsx", "a.pptx"]) assert.equal(mayHavePages({ name, fileId }), true, name);
  for (const file of [{ name: "a.txt", fileId }, { name: "a.png", fileId }, { name: "a.pdf" }, { name: "a.pdf", fileId: "../x" }, null]) assert.equal(mayHavePages(file), false);
});

test("refuses an oversized document with its size and the limit", () => {
  assert.equal(
    uploadTooLargeText("sach.pdf", 63 * MIB),
    "sach.pdf: tệp 63 MB lớn hơn giới hạn tải lên 50 MB mỗi tệp. Hãy tách tệp hoặc chỉ gửi các trang cần thiết.",
  );
  assert.match(uploadTooLargeText("a.pdf", 50 * MIB + 1), /tệp 50\.0 MB lớn hơn giới hạn tải lên 50 MB/);
  assert.match(uploadTooLargeText("a.pdf", 12.5 * MIB, 10 * MIB), /tệp 12\.5 MB lớn hơn giới hạn tải lên 10 MB/);
});

test("explains a long document as read page by page", () => {
  const result = { truncated: true, included_pages: [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12], page_count: 300 };
  assert.equal(
    longDocumentText("sach.pdf", result),
    "sach.pdf: tệp dài nên được đọc theo trang; lượt này gồm đến trang 12/300 (tối đa 64 KB chữ mỗi tệp). Tệp không được lưu lại nên Aevra không đọc được phần sau.",
  );
  assert.match(longDocumentText("sach.pdf", { ...result, file_id: "0b0f7a52-3c3e-4c1f-9a43-6f7c1d2e9a10" }), /Tệp vẫn được lưu nguyên: muốn hỏi phần sau, hãy nói rõ cần tìm gì hoặc trang nào\.$/);
  // Scanned pages left out in between do not hide the last included page.
  assert.match(longDocumentText("a.pdf", { truncated: true, included_pages: [1, 2, 5], page_count: 9 }), /đến trang 5\/9 /);
});

test("says nothing about a document that was not cut", () => {
  assert.equal(longDocumentText("a.pdf", { truncated: false, included_pages: [1], page_count: 1 }), "");
  assert.equal(longDocumentText("a.pdf", {}), "");
  assert.equal(longDocumentText("a.pdf", null), "");
  assert.equal(longDocumentText("a.pdf", undefined), "");
});

test("drops a page count it cannot trust and falls back without included pages", () => {
  for (const page_count of [undefined, null, "300", 2.5, 0, -1, 3]) {
    assert.match(longDocumentText("a.pdf", { truncated: true, included_pages: [1, 2, 3, 4], page_count }), /đến trang 4 \(/, String(page_count));
  }
  for (const included_pages of [[], undefined, "1-3", [0, -2, 1.5, "4"]]) {
    assert.match(longDocumentText("a.pdf", { truncated: true, included_pages, page_count: 9 }), /lượt này chỉ gồm phần đầu \(/, String(included_pages));
  }
});

test("refuses empty, malformed or per-file oversized extractions", () => {
  for (const content of ["", "  \n\t", null, undefined, 42]) {
    assert.equal(documentFitText("a.pdf", content), "a.pdf: không trích được chữ nào từ tệp.", String(content));
  }
  const over = "a".repeat(MAX_ATTACHMENT_BYTES);
  assert.equal(documentFitText("a.pdf", over), "a.pdf: phần chữ 65 KB vượt 64 KB cho một tệp.");
  const fits = "a".repeat(MAX_ATTACHMENT_BYTES - evidenceBytes("a.pdf", ""));
  assert.equal(documentFitText("a.pdf", fits), "");
});

test("on a tool turn evidence slot 0 is the tool result, so attachment indices shift by one", () => {
  const attachments = [{ name: "a.txt", content: "same" }, { name: "a.txt", content: "same" }, { name: "b.txt", content: "big" }];
  const context = { included_evidence: [0, 1], omitted_evidence: [{ index: 2, reason: "duplicate_evidence" }, { index: 3, reason: "token_budget" }] };
  assert.deepEqual(counts(context, attachments, { toolSlot: true }), { omitted: 1, duplicates: 1 });
  // Without the shift the same report would blame the wrong files.
  assert.deepEqual(counts(context, attachments), { omitted: 2, duplicates: 0 });
  // Slot 0 is never counted as a left-out attachment (the server fails such a turn instead).
  assert.deepEqual(counts({ omitted_evidence: [{ index: 0, reason: "token_budget" }] }, attachments, { toolSlot: true }), { omitted: 0, duplicates: 0 });
});

test("the evidence layout follows the turn: tool slot, agent results or attachments only", () => {
  assert.deepEqual(evidenceLayout({ tools: [{ name: "web.search" }] }), { toolSlot: true });
  for (const state of ["completed", "failed"]) {
    assert.deepEqual(evidenceLayout({ agentSteps: [{ state: "rejected" }, { state }] }), { toolSlot: true, olderResults: true });
  }
  // Rejected, cancelled or running steps send no result, so the turn keeps the attachments-only layout.
  for (const state of ["rejected", "cancelled", "running", "done"]) {
    assert.deepEqual(evidenceLayout({ agentSteps: [{ state }] }), {}, state);
  }
  assert.deepEqual(evidenceLayout({ tools: [], agentSteps: [] }), {});
  assert.deepEqual(evidenceLayout({ agentSteps: [null, "x"] }), {});
  assert.deepEqual(evidenceLayout(null), {});
});

test("on an agent turn dropped older results are not counted as attachments", () => {
  // Evidence: [latest result, a.txt, older result, older result]; the two older results did not fit.
  const one = [{ name: "a.txt", content: "alpha" }];
  const dropped = { included_evidence: [0, 1], omitted_evidence: [{ index: 2, reason: "token_budget" }, { index: 3, reason: "token_budget" }] };
  const layout = evidenceLayout({ agentSteps: [{ state: "completed" }, { state: "failed" }, { state: "completed" }] });
  assert.deepEqual(counts(dropped, one, layout), { omitted: 0, duplicates: 0 });
  // The old call (no slot, no end) blamed the attachment for both results.
  assert.deepEqual(counts(dropped, one), { omitted: 2, duplicates: 0 });
  // A real attachment omission inside the attachment range is still counted.
  const lost = { included_evidence: [0, 2], omitted_evidence: [{ index: 1, reason: "token_budget" }, { index: 3, reason: "token_budget" }] };
  assert.deepEqual(counts(lost, [{ name: "a.txt", content: "alpha" }, { name: "b.txt", content: "beta" }], layout), { omitted: 1, duplicates: 0 });
  // Without attachments every omitted index past the latest result is an older result.
  assert.deepEqual(counts({ omitted_evidence: [{ index: 1, reason: "token_budget" }] }, [], layout), { omitted: 0, duplicates: 0 });
});

test("on an agent turn a duplicate attachment at index 2 is a duplicate", () => {
  const same = [{ name: "a.txt", content: "same" }, { name: "a.txt", content: "same" }];
  const context = { included_evidence: [0, 1, 3], omitted_evidence: [{ index: 2, reason: "duplicate_evidence" }] };
  const layout = { toolSlot: true, olderResults: true };
  assert.deepEqual(counts(context, same, layout), { omitted: 0, duplicates: 1 });
  assert.deepEqual(counts(context, same), { omitted: 1, duplicates: 0 });
  // A duplicate whose first copy did not reach the model is still a left-out attachment.
  const firstLost = { included_evidence: [0], omitted_evidence: [{ index: 1, reason: "token_budget" }, { index: 2, reason: "duplicate_evidence" }] };
  assert.deepEqual(counts(firstLost, same, layout), { omitted: 2, duplicates: 0 });
  // Slot 0 (the required latest result) is never an attachment.
  assert.deepEqual(counts({ omitted_evidence: [{ index: 0, reason: "token_budget" }] }, same, layout), { omitted: 0, duplicates: 0 });
});

test("a kept upload id rides with its attachment only when it is a UUID", () => {
  const id = "0B0F7A52-3C3E-4C1F-9A43-6F7C1D2E9A10";
  assert.equal(keptFileId(id), id.toLowerCase());
  for (const value of [null, undefined, "", "../x", 7, `${id} `]) assert.equal(keptFileId(value), null);
  assert.deepEqual(requestAttachment({ name: "a.docx", content: "x", fileId: id, size: 3 }), { name: "a.docx", content: "x", file_id: id.toLowerCase() });
  assert.deepEqual(requestAttachment({ name: "a.txt", content: "x", fileId: "../x" }), { name: "a.txt", content: "x" });
});

// --- P6.3 project instructions -----------------------------------------------------------------------

test("cutInstructionsBytes trims and cuts on a character boundary", () => {
  const { cutInstructionsBytes, MAX_PROJECT_INSTRUCTIONS_BYTES } = limits;
  assert.equal(cutInstructionsBytes("  "), "");
  assert.equal(cutInstructionsBytes("  trả lời ngắn  "), "trả lời ngắn");
  // Exactly at the bound passes; one byte more is cut inside the multibyte word, never mid-character.
  const fill = "ệ".repeat(MAX_PROJECT_INSTRUCTIONS_BYTES / 3);
  assert.equal(cutInstructionsBytes(fill), fill);
  const cut = cutInstructionsBytes(`${fill}ệ`);
  assert.ok(cut.length <= fill.length);
  assert.equal(new TextEncoder().encode(cut).length <= MAX_PROJECT_INSTRUCTIONS_BYTES, true);
  // A valid UTF-8 string round-trips: no half character at the end.
  assert.equal(cut.endsWith("ệ") || !cut, true);
});

test("composeSystemPrompt joins conversation and project instructions under the byte bound", () => {
  const { composeSystemPrompt, MAX_COMPOSED_INSTRUCTIONS_BYTES } = limits;
  assert.equal(composeSystemPrompt({}), "");
  assert.equal(composeSystemPrompt({ conversationPrompt: "  a  " }), "a");
  assert.equal(composeSystemPrompt({ projectInstructions: "b" }), "b");
  assert.equal(composeSystemPrompt({ conversationPrompt: "a", projectInstructions: "b" }), "a\n\nb");
  // An over-long project block is cut to its own bound before joining.
  const big = "x".repeat(9000);
  const composed = composeSystemPrompt({ projectInstructions: big });
  assert.ok(new TextEncoder().encode(composed).length <= MAX_COMPOSED_INSTRUCTIONS_BYTES);
  // Together they never exceed the composed bound either.
  const both = composeSystemPrompt({ conversationPrompt: "y".repeat(8192), projectInstructions: "z".repeat(8192) });
  assert.ok(new TextEncoder().encode(both).length <= MAX_COMPOSED_INSTRUCTIONS_BYTES);
});
