// A message sent while CORE is paused or a file is being read waits in its box (ADR-228 §5.5).
// Run: node --test tests/test_aevra_waiting_message.mjs
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";

import { byClass, byTag, byText, find } from "./aevra_ui_fake_dom.mjs";

// One scripted upload at a time: finish(status, body) answers the one that runs.
let running = null;
globalThis.XMLHttpRequest = class {
  upload = {};
  status = 0;
  responseText = "";
  open() {}
  setRequestHeader() {}
  send() { running = this; }
  abort() { this.onabort?.(); }
  getResponseHeader() { return null; }
};
const settle = () => new Promise((resolve) => setTimeout(resolve, 5));
async function finish(status, body) {
  await settle();
  Object.assign(running, { status, responseText: JSON.stringify(body) });
  running.onload();
  await settle();
}

const AEVRA = "../apps/harness/static/aevra";
const { createComposer } = await import(`${AEVRA}/ui/composer.js`);
const PAUSED = "CORE đang tạm dừng, dự kiến chạy lại lúc 10:30.";
const PHOTO = { name: "hoa-don.png", type: "image/png", size: 4 };
const READ = { name: "hoa-don.png", content: "Tổng 120.000", size: 10, review_required: false, truncated: false };

/** A composer over a page whose `why(key)` tells what a message waits for. */
function page({ accept = true, isCommand } = {}) {
  const view = { why: () => null, sent: [], parked: [], toasts: [] };
  const composer = createComposer({
    getPreset: () => "auto",
    getSystemPrompt: () => "",
    onOpenContext: () => {},
    waitNote: (key) => view.why(key),
    isCommand,
    onSend: (draft) => { view.sent.push(draft); return accept; },
    onSendParked: (key, draft) => { view.parked.push([key, draft]); return accept; },
  });
  composer.setAttachmentCapabilities({ pdf: true, image: true, office: true, max_upload_bytes: 1e6 });
  composer.useDraft("a");
  const textarea = byTag(composer.node, "textarea")[0];
  return Object.assign(view, {
    composer,
    textarea,
    type: (text) => { textarea.value = text; textarea.dispatch("input"); },
    press: () => composer.node.dispatch("submit"),
    note: () => { const node = byClass(composer.node, "composer-hold")[0]; return node.hidden ? "" : node.children[0].textContent; },
    cancel: () => byText(composer.node, "button", /Hủy chờ/)[0].click(),
    chips: () => byClass(composer.node, "chip-name").map((node) => node.textContent),
    pause: (text = PAUSED) => { view.why = () => text; composer.setPause(text); },
    resume: () => { view.why = () => null; composer.setPause(null); composer.sendHeld(); },
  });
}
const texts = (view) => view.sent.map((draft) => draft.text);

test("a message sent during a pause waits, says why, and goes once when the pause ends", () => {
  const view = page();
  view.pause();
  assert.equal(view.textarea.readOnly || false, false);
  assert.equal(view.note(), PAUSED);
  view.type("thời tiết ở Huế");
  view.press();
  view.press();
  assert.deepEqual(view.sent, []);
  assert.equal(view.textarea.value, "thời tiết ở Huế");
  assert.deepEqual(view.composer.heldKeys(), ["a"]);
  view.composer.sendHeld();
  assert.deepEqual(view.sent, []);
  view.resume();
  view.composer.sendHeld();
  assert.deepEqual(texts(view), ["thời tiết ở Huế"]);
  assert.equal(view.textarea.value, "");
  assert.equal(view.note(), "");
  assert.deepEqual(view.composer.heldKeys(), []);
});

test("a waiting message that is cancelled or edited stays a draft and is not sent", () => {
  for (const change of [(view) => view.cancel(), (view) => view.type("sửa lại"), (view) => view.composer.cancelHeld()]) {
    const view = page();
    view.pause();
    view.type("bản đầu");
    view.press();
    change(view);
    view.resume();
    assert.deepEqual(view.sent, []);
    assert.ok(view.textarea.value);
    assert.deepEqual(view.composer.heldKeys(), []);
    view.press();
    assert.equal(view.sent.length, 1);
  }
});

test("a message sent while a photo is read goes with its text once the reading is done", async () => {
  const view = page();
  await view.composer.addFiles([PHOTO]);
  view.type("tổng bao nhiêu?");
  view.press();
  assert.match(view.note(), /đọc xong tệp/);
  assert.deepEqual(view.sent, []);
  await finish(200, READ);
  assert.deepEqual(view.sent.map((draft) => [draft.text, draft.attachments.map((file) => file.content)]), [["tổng bao nhiêu?", ["Tổng 120.000"]]]);
  view.composer.sendHeld();
  assert.equal(view.sent.length, 1);
  assert.deepEqual(view.chips(), []);
});

test("a photo that meets a busy or paused model is read again and its message goes once", async () => {
  const real = globalThis.setTimeout;
  globalThis.setTimeout = (run, delay, ...rest) => real(run, delay === 3000 ? 1 : delay, ...rest);
  try {
    const view = page();
    await view.composer.addFiles([PHOTO]);
    view.type("tổng bao nhiêu?");
    view.press();
    for (const [status, body] of [[503, { detail: { code: "inference_busy" } }], [503, { detail: { code: "core_paused" } }], [524, null]]) {
      const before = running;
      await finish(status, body);
      await settle();
      assert.notEqual(running, before, `asked again after ${status}`);
      assert.deepEqual([view.sent.length, view.chips().length, view.composer.heldKeys().length], [0, 1, 1]);
    }
    await finish(200, READ);
    assert.deepEqual(view.sent.map((draft) => draft.attachments.map((file) => file.content)), [["Tổng 120.000"]]);
    // While CORE is paused the file is not sent again and again; a removed one is never sent.
    const paused = page();
    await paused.composer.addFiles([PHOTO]);
    paused.composer.setPause(PAUSED);
    await finish(503, { detail: { code: "core_paused" } });
    const waiting = running;
    await settle();
    assert.equal(running, waiting);
    find(paused.composer.node, (node) => node.classes().includes("chip-remove"))[0].click();
    paused.composer.setPause(null);
    await settle();
    assert.equal(running, waiting);
    assert.deepEqual(paused.chips(), []);
  } finally {
    globalThis.setTimeout = real;
  }
});

test("a photo that cannot be read, or is removed, leaves the message in the box unsent", async () => {
  const failed = page();
  await failed.composer.addFiles([PHOTO]);
  failed.type("tổng bao nhiêu?");
  failed.press();
  await finish(422, { detail: { code: "extraction_failed" } });
  failed.composer.sendHeld();
  assert.deepEqual(failed.sent, []);
  assert.equal(failed.textarea.value, "tổng bao nhiêu?");
  assert.deepEqual(failed.composer.heldKeys(), []);
  const removed = page();
  await removed.composer.addFiles([PHOTO]);
  removed.type("tổng bao nhiêu?");
  removed.press();
  find(removed.composer.node, (node) => node.classes().includes("chip-remove"))[0].click();
  removed.composer.sendHeld();
  await settle();
  assert.deepEqual(removed.sent, []);
  assert.equal(removed.textarea.value, "tổng bao nhiêu?");
});

test("the pause may end before the photo is read, and the other way round", async () => {
  const view = page();
  view.pause();
  await view.composer.addFiles([PHOTO]);
  view.type("tổng?");
  view.press();
  view.resume();
  assert.deepEqual(view.sent, []);
  assert.match(view.note(), /đọc xong tệp/);
  await finish(200, READ);
  assert.deepEqual(texts(view), ["tổng?"]);
  const other = page();
  other.pause();
  await other.composer.addFiles([PHOTO]);
  other.type("tổng?");
  other.press();
  await finish(200, READ);
  assert.deepEqual(other.sent, []);
  other.resume();
  assert.deepEqual(texts(other), ["tổng?"]);
});

test("every chat has its own waiting message; one that is not open is sent too, once", async () => {
  const view = page();
  view.pause();
  view.type("câu của a");
  view.press();
  view.composer.useDraft("b");
  assert.equal(view.textarea.value, "");
  view.type("câu của b");
  view.press();
  assert.deepEqual(view.composer.heldKeys().sort(), ["a", "b"]);
  view.resume();
  view.composer.sendHeld();
  assert.deepEqual(texts(view), ["câu của b"]);
  assert.deepEqual(view.parked.map(([key, draft]) => [key, draft.text]), [["a", "câu của a"]]);
  view.composer.useDraft("a");
  assert.equal(view.textarea.value, "");
  // Refused by the page: the text is back in that chat's box and does not wait any more.
  const refused = page({ accept: false });
  refused.pause();
  refused.type("câu của a");
  refused.press();
  refused.composer.useDraft("b");
  refused.resume();
  refused.composer.sendHeld();
  assert.equal(refused.parked.length, 1);
  refused.composer.useDraft("a");
  assert.equal(refused.textarea.value, "câu của a");
  assert.deepEqual(refused.composer.heldKeys(), []);
});

test("deleting the chat drops its waiting message with a visible note", () => {
  const host = document.body;
  const before = byClass(host, "toast").length;
  const view = page();
  view.pause();
  view.type("câu của a");
  view.press();
  view.composer.useDraft("b");
  view.composer.dropDraft("a");
  view.resume();
  assert.deepEqual([view.sent, view.parked], [[], []]);
  const shown = byClass(host, "toast").slice(before).map((node) => node.textContent);
  assert.ok(shown.some((text) => /Đã bỏ tin nhắn đang chờ gửi/.test(text)), String(shown));
});

test("an answer that ends lets a message go by itself; a page command never waits", async () => {
  const view = page({ isCommand: (text) => text.startsWith("/video") });
  view.pause();
  view.type("/video mèo");
  view.press();
  assert.deepEqual(texts(view), ["/video mèo"]);
  view.type("xin chào");
  view.press();
  // Nothing calls the composer here: it looks by itself every second.
  view.why = () => null;
  await new Promise((resolve) => setTimeout(resolve, 1100));
  assert.deepEqual(texts(view), ["/video mèo", "xin chào"]);
});

const app = fs.readFileSync(new URL(`${AEVRA}/app.js`, import.meta.url), "utf8");

/** ask, sendParked and continueAnswer of app.js over stand-ins. */
function sender({ conversations = [], stored = {}, writable = true, clip = false, active = null, fail = false } = {}) {
  const code = app.slice(app.indexOf("function answerNode("), app.indexOf("async function regenerate("));
  const seen = { toasts: [], generated: [], sent: [], created: 0, saved: [], back: [] };
  const state = { pending: new Set(), deleted: new Set(), conversations, active, draftSystemPrompt: null };
  let ids = 0;
  const names = {
    state, DRAFT: "draft", settings: {}, videoAbility: { available: true },
    composer: { setBusy: () => {}, putBack: (key, draft) => seen.back.push([key, draft.text]) }, isBusy: (key) => state.pending.has(key), activeId: () => state.active?.conversation.id || null,
    toast: (text) => seen.toasts.push(text), describe: (error) => error.message, ApiError: class {}, newId: () => `n${++ids}`, titleFrom: (text) => text, UNNAMED: "Hội thoại mới",
    addNode: (nodes, node) => nodes.set(node.id, node), saveTurn: async (conversation, items) => { if (fail) throw new Error("QuotaExceededError"); seen.saved.push(...items); }, syncBusy: () => {}, renderChat: () => {}, chatHost: {}, refreshConversations: async () => {},
    generate: async (open, id) => { seen.generated.push([open.conversation.id, id]); },
    writable: () => writable, mentionsClip: () => clip, composeSystemPrompt: () => "", defaultSystemPrompt: () => "", projectInstructionsFor: () => "", tooLarge: () => false,
    readConversation: async (id) => stored[id] || null,
    createConversation: async () => { seen.created += 1; return { conversation: { id: "new", currNode: null, title: "Hội thoại mới" }, nodes: new Map() }; },
    send: (draft) => { seen.sent.push(draft); return true; },
    turns: { known: () => null }, isUuid: () => true,
  };
  const made = new Function(...Object.keys(names), `${code}\nreturn { sendParked, continueAnswer };`)(...Object.values(names));
  return { seen, state, ...made };
}
const DRAFTED = { text: "câu chờ", attachments: [], skill: null, plain: false };

test("a waiting message of a chat that is not open is asked at the end of that chat", async () => {
  const stored = { a: { conversation: { id: "a", currNode: "last", title: "t" }, nodes: new Map() } };
  const open = { conversation: { id: "b", currNode: null, title: "b" }, nodes: new Map() };
  const run = sender({ conversations: [{ id: "a", title: "t" }], stored, active: open });
  assert.equal(run.sendParked("a", DRAFTED), true);
  await settle();
  assert.deepEqual(run.seen.saved.map((item) => [item.convId, item.role, item.parent]), [["a", "user", "last"], ["a", "assistant", "n1"]]);
  assert.deepEqual(run.seen.generated, [["a", "n2"]]);
  assert.equal(run.state.active, open);
  // From "Chat mới" the chat is made only now.
  const fresh = sender();
  assert.equal(fresh.sendParked("draft", DRAFTED), true);
  await settle();
  assert.deepEqual([fresh.seen.created, fresh.seen.generated], [1, [["new", "n2"]]]);
});

test("a waiting message is never sent to a deleted, locked or clip-asking chat", async () => {
  const gone = sender();
  assert.equal(gone.sendParked("a", DRAFTED), true);
  const between = sender({ conversations: [{ id: "a" }], stored: {} });
  between.sendParked("a", DRAFTED);
  await settle();
  for (const run of [gone, between]) {
    assert.deepEqual(run.seen.generated, []);
    assert.match(run.seen.toasts.join(), /đã bị xóa/);
    assert.equal(run.state.pending.size, 0);
  }
  assert.equal(sender({ conversations: [{ id: "a" }], writable: false }).sendParked("a", DRAFTED), false);
  const clip = sender({ conversations: [{ id: "a", title: "t" }], clip: true });
  assert.equal(clip.sendParked("a", DRAFTED), false);
  assert.match(clip.seen.toasts.join(), /mở hội thoại đó/);
});

test("a waiting message that could not be stored is put back into the box of its chat", async () => {
  const last = { id: "last", children: [] };
  const stored = { a: { conversation: { id: "a", currNode: "last", title: "t" }, nodes: new Map([["last", last]]) } };
  const run = sender({ conversations: [{ id: "a", title: "Kho hàng" }], stored, fail: true });
  assert.equal(run.sendParked("a", DRAFTED), true);
  await settle();
  assert.deepEqual([run.seen.back, run.seen.generated, run.state.pending.size], [[["a", "câu chờ"]], [], 0]);
  assert.match(run.seen.toasts.join(), /Kho hàng.*đặt lại vào khung soạn/);
  assert.deepEqual([stored.a.conversation.currNode, [...stored.a.nodes.keys()]], ["last", ["last"]]);
});

test("a message put back never overwrites what was typed since, and may wait again", () => {
  const view = page();
  view.composer.putBack("b", { text: "câu cũ", attachments: [], skill: null });
  view.composer.useDraft("b");
  assert.equal(view.textarea.value, "câu cũ");
  view.composer.putBack("b", { text: "trước", attachments: [] });
  assert.equal(view.textarea.value, "trước\n\ncâu cũ");
  view.composer.useDraft("a");
  assert.equal(view.composer.hold("b", { text: "khác", attachments: [] }, true), false);
  assert.equal(view.composer.hold("b", { text: "trước\n\ncâu cũ", attachments: [] }, true), true);
  view.composer.sendHeld();
  assert.deepEqual(view.parked.map(([key, draft]) => [key, draft.plain]), [["b", true]]);
});

/** checkClip of app.js; `answer` runs while the server reads the message. */
function clipChecker({ open, wish, answer = () => {} }) {
  const code = app.slice(app.indexOf("async function checkClip("), app.indexOf("/** Whether a description says how the clip"));
  const seen = { parked: [], plain: [], forms: 0 };
  const state = { pending: new Set(), panel: null, sessionLost: false };
  const names = {
    state, DRAFT: "draft", CLIP_CHECK_MS: 1000, WISH_CHARS: 100, clipChecks: new Map(), activeId: () => open.id, isBusy: () => false, renderChat: () => {}, syncBusy: () => {}, toast: () => {},
    post: async () => { answer(); return wish; }, clipWish: (value) => value, readClipValues: ({ wish: read }) => read, openVideoForm: () => { seen.forms += 1; },
    composer: { setBusy: () => {}, holds: () => true, sendPlain: (draft) => seen.plain.push(draft.text), hold: (key, draft, plain) => seen.parked.push([key, draft.text, plain]) },
  };
  return { seen, checkClip: new Function(...Object.keys(names), `${code}\nreturn checkClip;`)(...Object.values(names)) };
}

test("a message whose chat is left during the clip check goes on waiting", async () => {
  for (const [wish, plain] of [[null, true], [{ prompt: "mèo" }, false]]) {
    const open = { id: "a" };
    const run = clipChecker({ open, wish, answer: () => { open.id = "b"; } });
    await run.checkClip({ key: "a", text: "clip hôm qua", attachments: [] });
    assert.deepEqual(run.seen, { parked: [["a", "clip hôm qua", plain]], plain: [], forms: 0 });
    // A command only tells that its form did not open.
    open.id = "a";
    await run.checkClip({ key: "a", text: "/video mèo", command: "mèo", attachments: [] });
    assert.equal(run.seen.parked.length, 1);
  }
});

test("an answer is not written again while CORE is paused, and a failed /plan keeps its text", () => {
  for (const name of ["async function regenerate(", "function editMessage("]) {
    const code = app.slice(app.indexOf(name), app.indexOf("addNode(", app.indexOf(name)));
    assert.match(code, /if \(pausedNow\(\) \|\|/);
  }
  assert.match(app, /composer\.putBack\(key, \{ text, attachments, skill \}\);\s*toast\(planRunView\(null, error/);
});

test("a transcript that ends the waiting of a chat that is not open says so", () => {
  const view = page();
  view.pause();
  view.type("câu của a");
  view.press();
  view.composer.useDraft("b");
  const before = byClass(document.body, "toast").length;
  view.composer.insertDictation({ key: "a" }, "thêm lời");
  view.composer.insertDictation({ key: "a" }, "lần nữa");
  const [first, second] = byClass(document.body, "toast").slice(before).map((node) => node.textContent);
  assert.match(first, /không chờ gửi nữa/);
  assert.doesNotMatch(second, /không chờ gửi nữa/);
  view.resume();
  assert.deepEqual(view.parked, []);
});

test("Gửi như tin nhắn while an answer runs waits for it", () => {
  const view = page();
  view.type("làm clip");
  view.composer.setBusy(true);
  view.why = () => "bận";
  view.composer.sendPlain({ text: "làm clip", attachments: [] });
  assert.deepEqual([view.sent, view.composer.heldKeys()], [[], ["a"]]);
  view.composer.setBusy(false);
  view.resume();
  assert.deepEqual(view.sent.map((draft) => [draft.text, draft.plain]), [["làm clip", true]]);
});

test("Viết tiếp sends a plain message with the files of the question, for the last answer only", () => {
  const files = [{ name: "a.txt", content: "x", size: 1 }];
  const nodes = new Map([["u", { id: "u", role: "user", attachments: files }], ["a", { id: "a", role: "assistant", parent: "u" }]]);
  const run = sender({ active: { conversation: { id: "c", currNode: "a" }, nodes } });
  run.continueAnswer("a");
  assert.equal(run.seen.sent.length, 1);
  const { text, ...rest } = run.seen.sent[0];
  assert.match(text, /^Viết tiếp/);
  assert.deepEqual(rest, { attachments: files, skill: null, plain: true });
  run.continueAnswer("u");
  assert.equal(run.seen.sent.length, 1);
});

test("app.js stops the waiting when the page closes or the user signs out, and sends after a pause", () => {
  assert.match(app, /addEventListener\("pagehide", \(\) => \{[^}]*stopWaiting\(\);/);
  assert.match(app.slice(app.indexOf("function stopWaiting("), app.indexOf("async function logout(")), /check\.abort\("stopped"\)[^]*composer\.cancelHeld\(\)/);
  assert.match(app.slice(app.indexOf("async function logout("), app.indexOf("async function switchStack(")), /stopWaiting\(\)/);
  assert.match(app.slice(app.indexOf("function applyGpuState("), app.indexOf("function renderGpu(")), /composer\.sendHeld\(\)/);
});

/* Small text files: the page reads them itself and the server keeps them for later turns. */
const KEPT = "0f8fad5b-d9cb-469f-a165-70867728950e";
const NOTE = { name: "ghi chú.txt", type: "text/plain", size: 9, text: async () => "mua gạo" };
const KEEPS_TEXT = { pdf: true, image: true, office: true, text: true, max_upload_bytes: 1e6 };
const files = (view) => view.sent.map((draft) => draft.attachments);

test("a small text file shows its text at once and its message waits for the id", async () => {
  const view = page();
  view.composer.setAttachmentCapabilities(KEEPS_TEXT);
  running = null;
  await view.composer.addFiles([NOTE]);
  await settle();
  assert.ok(running, "sent to the extraction route");
  const chip = byClass(view.composer.node, "chip-file")[0];
  assert.ok(!chip.classes().includes("chip-pending") && !/Đang/.test(chip.textContent));
  view.type("mua gì?");
  view.press();
  assert.match(view.note(), /đọc xong tệp/);
  // The page's own text stays: the server's comes with a header.
  await finish(200, { name: NOTE.name, content: "Nội dung trích tự động\n\nmua gạo", file_id: KEPT.toUpperCase() });
  assert.deepEqual(files(view), [[{ name: NOTE.name, content: "mua gạo", size: 9, fileId: KEPT }]]);
  assert.deepEqual(view.toasts, []);
});

test("a text file the server refuses or does not keep goes with the text alone, without a word", async () => {
  const said = () => byClass(document.body, "toast").length;
  for (const [status, body] of [[415, { detail: { code: "text_encoding_unsupported" } }], [429, { detail: { code: "attachment_busy" } }], [503, { detail: { code: "core_paused" } }], [200, { name: NOTE.name, content: "x", file_id: null }]]) {
    const view = page();
    view.composer.setAttachmentCapabilities(KEEPS_TEXT);
    const before = said();
    await view.composer.addFiles([NOTE]);
    view.type("mua gì?");
    view.press();
    await finish(status, body);
    assert.deepEqual([files(view), said()], [[[{ name: NOTE.name, content: "mua gạo", size: 9 }]], before], String(status));
  }
});

test("a server that keeps no text files is not asked, and a code file is kept like any text", async () => {
  for (const [capabilities, file] of [[{ ...KEEPS_TEXT, text: false }, NOTE], [null, NOTE]]) {
    const view = page();
    view.composer.setAttachmentCapabilities(capabilities);
    running = null;
    await view.composer.addFiles([file]);
    await settle();
    view.type("mua gì?");
    view.press();
    assert.equal(running, null);
    assert.deepEqual(files(view).map((list) => list.length), [1]);
  }
  const view = page();
  view.composer.setAttachmentCapabilities(KEEPS_TEXT);
  running = null;
  await view.composer.addFiles([{ ...NOTE, name: "a.py" }]);
  await settle();
  assert.notEqual(running, null);
  await finish(415, { detail: { code: "text_encoding_unsupported" } });
});

test("a server that is slow to keep a text file does not hold the message for ever", async () => {
  const real = globalThis.setTimeout;
  globalThis.setTimeout = (run, delay, ...rest) => real(run, delay === 20000 ? 20 : delay, ...rest);
  try {
    const view = page();
    view.composer.setAttachmentCapabilities(KEEPS_TEXT);
    await view.composer.addFiles([NOTE]);
    view.type("mua gì?");
    view.press();
    assert.deepEqual(view.sent, []);
    await new Promise((resolve) => real(resolve, 40));
    assert.deepEqual(files(view), [[{ name: NOTE.name, content: "mua gạo", size: 9 }]]);
    // The next file is still read: the queue went on.
    running = null;
    await view.composer.addFiles([PHOTO]);
    await finish(200, READ);
    assert.deepEqual(view.chips(), [READ.name]);
  } finally {
    globalThis.setTimeout = real;
  }
});

test("a text file keeps its id when a photo of another chat waits for a paused CORE", async () => {
  const real = globalThis.setTimeout;
  globalThis.setTimeout = (run, delay, ...rest) => real(run, { 20000: 200, 3000: 10 }[delay] ?? delay, ...rest);
  const wait = (ms) => new Promise((resolve) => real(resolve, ms));
  try {
    const view = page();
    view.composer.setAttachmentCapabilities(KEEPS_TEXT);
    view.pause();
    await view.composer.addFiles([PHOTO]);
    await finish(503, { detail: { code: "core_paused" } });
    const refused = running;
    view.composer.useDraft("b");
    await view.composer.addFiles([NOTE]);
    view.type("mua gì?");
    view.press();
    // Nearly two waits long: the second one ends right after the pause, before the photo is read.
    await wait(370);
    assert.deepEqual(view.sent, []);
    // The note goes beside the photo, which waits for the pause to end.
    const note = running;
    assert.notEqual(note, refused);
    view.resume();
    await wait(20);
    assert.notEqual(running, note);
    await finish(200, READ);
    running = note;
    await finish(200, { name: NOTE.name, content: "x", file_id: KEPT });
    assert.deepEqual(files(view), [[{ name: NOTE.name, content: "mua gạo", size: 9, fileId: KEPT }]]);
    // With CORE running, a server that never answers still does not hold a message for ever.
    await view.composer.addFiles([NOTE]);
    view.type("còn gì?");
    view.press();
    await wait(300);
    assert.equal(view.sent.length, 2);
  } finally {
    globalThis.setTimeout = real;
  }
});

test("a text file removed, or dropped with its chat, while it is kept sends nothing", async () => {
  const view = page();
  view.composer.setAttachmentCapabilities(KEEPS_TEXT);
  await view.composer.addFiles([NOTE]);
  await settle();
  view.type("mua gì?");
  view.press();
  find(view.composer.node, (node) => node.classes().includes("chip-remove"))[0].click();
  await settle();
  assert.deepEqual([view.sent, view.chips(), view.composer.heldKeys()], [[], [], []]);
  await view.composer.addFiles([NOTE]);
  view.press();
  view.composer.useDraft("b");
  view.composer.dropDraft("a");
  await settle();
  assert.deepEqual([view.sent, view.parked], [[], []]);
});
