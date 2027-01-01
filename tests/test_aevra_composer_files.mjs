// Choosing files in the composer: long text files go to the server, and refused files are named together.
import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

import { byClass, find } from "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const toastHost = () => byClass(globalThis.document.body, "toasts")[0];
const { createComposer } = await import(`${AEVRA}/ui/composer.js`);
const { createChatView } = await import(`${AEVRA}/ui/chat.js`);
const { TEXT_EXTENSIONS, evidenceBytes, refusedFilesText, omittedFilesText } = await import(`${AEVRA}/limits.js`);
const host = toastHost();

const uploads = [];
let reply = (upload) => ({ status: 200, body: { name: upload.name, content: "phần đầu", truncated: true, unit: "document", file_id: "0b0f7a52-3c3e-4c1f-9a43-6f7c1d2e9a10" } });
globalThis.XMLHttpRequest = class {
  constructor() { this.headers = {}; this.upload = {}; }
  open() {}
  setRequestHeader(key, value) { this.headers[key] = value; }
  abort() { this.onabort?.(); }
  send(file) {
    const upload = { file, name: decodeURIComponent(this.headers["X-Aevra-Filename"]), media: this.headers["Content-Type"] };
    uploads.push(upload);
    const { status, body } = reply(upload);
    this.status = status;
    this.responseText = JSON.stringify(body);
    queueMicrotask(() => this.onload());
  }
};

// How long the composer waits for the server to keep a file; not a toast.
const KEEP_WAIT_MS = 20000;

/** The toasts one action adds, with the time each stays on screen. */
async function toasts(action) {
  const before = host.children.length;
  const waits = [];
  const real = globalThis.setTimeout;
  globalThis.window.setTimeout = (fn, ms) => { if (ms >= 1000 && ms !== KEEP_WAIT_MS) waits.push(ms); return 0; };
  try {
    await action();
    for (let turn = 0; turn < 50; turn += 1) await new Promise((resolve) => setImmediate(resolve));
  } finally {
    globalThis.window.setTimeout = real;
  }
  return host.children.slice(before).map((node, index) => ({ text: node.textContent, error: node.classes().includes("toast-error"), ms: waits[index * 2] }));
}

function composer(capabilities = { pdf: true, image: true, office: true, text: true, max_upload_bytes: 50 * 1024 * 1024 }) {
  const made = createComposer({ getPreset: () => "auto", getSystemPrompt: () => "" });
  made.setAttachmentCapabilities(capabilities);
  uploads.length = 0;
  return made;
}

const text = (name, body = "chữ", type = "") => ({ name, type, size: new TextEncoder().encode(body).length, text: async () => body });
const names = (made) => byClass(made.node, "chip-name").map((chip) => chip.textContent);

test("every text and code type over 64 KB goes to the server instead of being refused", async () => {
  const long = "dòng nhật ký\n".repeat(6000);
  for (const name of ["app.log", "ghi-chu.txt", "data.json", "bang.tsv", "trang.html", "cau-hinh.yaml", "main.py"]) {
    const made = composer();
    const shown = await toasts(() => made.addFiles([text(name, long, name.endsWith(".html") ? "text/html" : "")]));
    assert.deepEqual(uploads.map((upload) => [upload.name, upload.media]), [[name, "application/octet-stream"]], name);
    assert.equal(shown.length, 1, name);
    assert.equal(shown[0].error, false);
    assert.match(shown[0].text, /chỉ gồm phần đầu .*Tệp vẫn được lưu nguyên/);
  }
});

test("a text file up to 64 KB is read whole in the page, and the server only keeps a copy", async () => {
  const made = composer();
  const header = "Attached file: a.log\n\n".length;
  assert.deepEqual(await toasts(() => made.addFiles([text("a.log", "x".repeat(65536 - header))])), []);
  assert.deepEqual([names(made), uploads.map((upload) => upload.name)], [["a.log"], ["a.log"]]);
  const off = composer({ pdf: false, text: false });
  await toasts(() => off.addFiles([text("a.log", "x".repeat(65536 - header))]));
  assert.deepEqual([names(off), uploads.length], [["a.log"], 0]);
  assert.match((await toasts(() => off.addFiles([text("b.log", "x".repeat(65536 - header + 1))])))[0].text, /^b\.log: vượt 64 KB/);
});

test("a long text file is still refused when the server cannot take it, or when it is over the upload limit", async () => {
  const long = "x".repeat(70000);
  const off = await toasts(() => composer({ pdf: false, text: false }).addFiles([text("a.log", long)]));
  assert.deepEqual(off, [{ text: "a.log: vượt 64 KB văn bản cho một tệp.", error: true, ms: 8000 }]);
  const nul = await toasts(() => composer({ pdf: false, text: false }).addFiles([text("a.log", "a\u0000b")]));
  assert.equal(nul[0].text, "a.log: không đọc được dưới dạng văn bản.");
  let read = false;
  const huge = { name: "to.log", type: "", size: 50 * 1024 * 1024 + 1, text: async () => { read = true; return "x"; } };
  const big = await toasts(() => composer().addFiles([huge]));
  assert.match(big[0].text, /^to\.log: tệp 50\.0 MB lớn hơn giới hạn tải lên 50 MB/);
  assert.equal(read, false);
  assert.equal(uploads.length, 0);
});

test("a failed upload is named for the long toast time", async () => {
  const before = reply;
  reply = () => ({ status: 415, body: { detail: "invalid_file_content" } });
  try {
    const made = composer();
    const shown = await toasts(() => made.addFiles([text("a.log", "x".repeat(70000))]));
    assert.equal(shown.length, 1);
    assert.match(shown[0].text, /^a\.log: /);
    assert.deepEqual([shown[0].error, shown[0].ms], [true, 8000]);
    assert.deepEqual(names(made), []);
  } finally {
    reply = before;
  }
});

test("files over the count are named in one long message", async () => {
  const made = composer();
  const files = Array.from({ length: 13 }, (_, index) => index + 1).map((number) => text(`tep-${number}.txt`));
  const shown = await toasts(() => made.addFiles(files));
  assert.deepEqual(shown, [{ text: "Đã nhận 10 tệp. Không nhận 3 tệp: tep-11.txt, tep-12.txt, tep-13.txt (tối đa 10 tệp mỗi lượt).", error: true, ms: 8000 }]);
  assert.equal(names(made).length, 10);
  assert.deepEqual((await toasts(() => made.addFiles([text("them.txt")]))).map((item) => item.text), ["them.txt: tối đa 10 tệp mỗi lượt."]);
});

test("one message groups the reasons, and the files after a refused one are still attached", async () => {
  const made = composer();
  const shown = await toasts(() => made.addFiles([
    { name: "phim.mkv", type: "video/x-matroska", size: 10 }, text("rong.txt", "  "),
    { name: "to.pdf", type: "application/pdf", size: 60 * 1024 * 1024 }, { name: "am.flac", type: "audio/flac", size: 5 }, text("dung.txt"),
  ]));
  assert.deepEqual(shown.map((item) => item.text), ["Đã nhận 1 tệp. Không nhận 4 tệp: phim.mkv, am.flac (máy chủ chưa đọc được loại này); rong.txt (tệp rỗng); to.pdf (quá 50 MB)."]);
  assert.equal(names(made).length, 1);
});

test("a file nobody knows by its name, or that is not UTF-8, goes to the server to be looked at", async () => {
  const made = composer();
  await toasts(() => made.addFiles([{ name: "ban-ve.xyz", type: "", size: 9 }, text("cu.txt", "ti\uFFFDng Vi\uFFFDt"), text("Dockerfile", "x".repeat(70000))]));
  assert.deepEqual(uploads.map((upload) => upload.name), ["ban-ve.xyz", "cu.txt", "Dockerfile"]);
  const old = composer({ pdf: true, image: true, office: true });
  assert.match((await toasts(() => old.addFiles([{ name: "ban-ve.xyz", type: "", size: 9 }])))[0].text, /chưa đọc được loại tệp này/);
});

test("ten long files all stay on the draft and go cut to fit; one that comes back is whole again", async () => {
  const before = reply;
  const long = "Một dòng chữ có dấu.\n".repeat(2000);
  const id = (number) => `0b0f7a52-3c3e-4c1f-9a43-6f7c1d2e9a${number + 10}`;
  reply = ({ name }) => ({ status: 200, body: { name, content: long, truncated: false, unit: "page", file_id: id(Number(name.slice(4, -4))), kept_size: 9 } });
  try {
    let sent = null;
    const made = createComposer({ getPreset: () => "auto", getSystemPrompt: () => "", onSend: (message) => { sent = message; } });
    made.setAttachmentCapabilities({ pdf: true, image: true, office: true, text: true });
    made.useDraft("chat");
    const shown = await toasts(() => made.addFiles([...Array.from({ length: 9 }, (_, index) => ({ name: `tep-${index}.pdf`, type: "application/pdf", size: 9 })), { ...text("tep-9.log", "ngắn") }]));
    assert.deepEqual(shown.map((item) => /mỗi tệp dài chỉ kèm phần đầu/.test(item.text)), [true]);
    assert.equal(names(made).length, 10);
    find(made.node, (node) => node.tagName === "TEXTAREA")[0].value = "tóm tắt";
    made.node.dispatch("submit");
    assert.equal(sent.attachments.length, 10);
    assert.ok(sent.attachments.reduce((sum, file) => sum + evidenceBytes(file.name, file.content), 0) <= 192 * 1024);
    assert.ok(new TextEncoder().encode(JSON.stringify(sent.attachments)).length < 220000);
    for (const [index, file] of sent.attachments.slice(0, 9).entries()) {
      assert.deepEqual([file.fileId, file.truncated], [id(index), true]);
      assert.ok(long.startsWith(file.content) && file.content.endsWith("dấu.") && file.content.length > 10000, file.name);
    }
    assert.deepEqual([sent.attachments[9].content, sent.attachments[9].truncated], ["ngắn", undefined]);
    made.putBack("chat", sent);
    assert.ok(made.attached().slice(0, 9).every((item) => item.content === long && !item.truncated));
  } finally {
    reply = before;
  }
});

test("the refusal text covers none, one and a very long list", () => {
  assert.equal(refusedFilesText([], 3), "");
  const refused = Array.from({ length: 15 }, (_, index) => ({ name: `f${index + 1}`, reason: "r", text: "một" }));
  assert.equal(refusedFilesText(refused.slice(0, 1), 2), "một");
  assert.equal(refusedFilesText(refused), "Không nhận 15 tệp: f1, f2, f3, f4, f5, f6, f7, f8, f9, f10, f11, f12 (r) và 3 tệp khác.");
});

test("the note under the answer names the files the model did not receive", () => {
  assert.equal(omittedFilesText(2, ["a.pdf", "b.docx"]), "Model không nhận được 2 tệp đính kèm (vượt ngân sách context hoặc kích thước): a.pdf, b.docx.");
  // A message saved before the names were kept.
  assert.equal(omittedFilesText(1, undefined), "Model không nhận được 1 tệp đính kèm (vượt ngân sách context hoặc kích thước).");
  const user = { id: "u", role: "user", content: "hỏi", parent: null, children: ["a"] };
  const answer = { id: "a", role: "assistant", content: "đáp", reasoning: "", status: "done", parent: "u", children: [], omitted: 1, omittedNames: ["<b>to</b>.pdf"] };
  const view = createChatView({ onRerender() {}, onCopy() {} });
  view.render({ conversation: { id: "c", title: "t" }, nodes: new Map([["u", user], ["a", answer]]), path: [user, answer], streamingId: null, busy: false, compact: null });
  const note = find(view.node, (node) => node.tagName === "P" && /không nhận được/.test(node.textContent))[0];
  assert.match(note.textContent, /: <b>to<\/b>\.pdf\.$/);
  assert.equal(note.rawHtml, undefined);
});

test("the browser and the server agree on the text and code types", () => {
  const policy = fs.readFileSync(new URL("../src/application/services/file_storage_policy.py", import.meta.url), "utf8");
  const listed = /PLAIN_TEXT_SUFFIXES = frozenset\(\s*"""([^"]*)"""/.exec(policy)[1].trim().split(/\s+/);
  assert.deepEqual([...listed, "txt", "md", "csv"].sort(), [...TEXT_EXTENSIONS].sort());
});

test("a photo the server made smaller can start a clip, and a document shows the size of its file", async () => {
  const { firstFramePictures } = await import(`${AEVRA}/video_job.js`);
  const before = reply;
  const MIB = 1024 * 1024;
  const file = (name, type, size) => ({ name, type, size });
  const id = "0b0f7a52-3c3e-4c1f-9a43-6f7c1d2e9a10";
  try {
    reply = ({ name }) => ({ status: 200, body: { name, content: "[Ảnh]", size: 7, file_id: id, kept_size: name.endsWith(".jpg") ? 5 * MIB : 3 * MIB } });
    const photo = composer();
    await toasts(() => photo.addFiles([file("anh.jpg", "image/jpeg", 24 * MIB)]));
    assert.deepEqual(firstFramePictures([], photo.attached()).map((picture) => picture.id), [id]);
    const report = composer();
    await toasts(() => report.addFiles([file("bao-cao.pdf", "application/pdf", 3 * MIB)]));
    assert.equal(report.attached()[0].size, 3 * MIB);
    // A file that is not kept has the size of what was sent.
    reply = ({ name }) => ({ status: 200, body: { name, content: "[Tệp]", size: 7, file_id: null, kept_size: null } });
    const loose = composer();
    await toasts(() => loose.addFiles([file("bao-cao.pdf", "application/pdf", 3 * MIB)]));
    assert.equal(loose.attached()[0].size, 3 * MIB);
  } finally {
    reply = before;
  }
});

test("two files are sent at once in the order they were chosen, and a busy server is asked again", async () => {
  const real = [globalThis.XMLHttpRequest, globalThis.window.setTimeout];
  const sent = [];
  globalThis.XMLHttpRequest = class extends real[0] {
    send() {
      sent.push(decodeURIComponent(this.headers["X-Aevra-Filename"]));
      this.answer = (status, body) => { this.status = status; this.responseText = JSON.stringify(body); this.onload(); };
      open[sent.at(-1)] = this;
    }
  };
  globalThis.window.setTimeout = (fn, ms) => { if (ms === 3000) queueMicrotask(fn); return 0; };
  const open = {};
  const settle = async () => { for (let turn = 0; turn < 50; turn += 1) await new Promise((resolve) => setImmediate(resolve)); };
  const done = (name) => open[name].answer(200, { name, content: "chữ", file_id: null });
  try {
    const made = composer();
    const chosen = ["1.pdf", "2.pdf", "3.pdf", "4.pdf"];
    made.addFiles(chosen.map((name) => ({ name, type: "application/pdf", size: 10 })));
    await settle();
    assert.deepEqual(sent, ["1.pdf", "2.pdf"]);
    open["1.pdf"].answer(429, { detail: { code: "attachment_busy" } });
    await settle();
    // The refused file keeps its chip and its place; the others wait on.
    assert.deepEqual([sent, names(made)], [["1.pdf", "2.pdf", "1.pdf"], chosen]);
    done("2.pdf");
    await settle();
    assert.deepEqual(sent.slice(3), ["3.pdf"]);
    done("3.pdf");
    done("1.pdf");
    await settle();
    assert.deepEqual([sent.slice(4), names(made)], [["4.pdf"], chosen]);
    done("4.pdf");
    await settle();
  } finally {
    [globalThis.XMLHttpRequest, globalThis.window.setTimeout] = real;
  }
});
