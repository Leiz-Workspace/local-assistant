// How many scanned pages of a file are read, over the real page: the line on the chip and under the sent
// message, and when the page asks the server for it. Run: node --test tests/test_aevra_scanned_pages.mjs
import test from "node:test";
import assert from "node:assert/strict";

import { deviceWith, open, refusal, stream } from "./aevra_page.mjs";
import { byClass, find } from "./aevra_ui_fake_dom.mjs";

const id = (number) => `0b0f7a52-3c3e-4c1f-9a43-${String(number).padStart(12, "0")}`;
const path = (number) => `/files/${id(number)}/pages`;
const pages = (read, state = "reading", more = {}) => ({ total: 40, scanned: 40, read, unreadable: 0, over_limit: 0, state, ...more });
const answer = (body) => new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
const asked = (page) => page.calls.map(([target]) => target).filter((target) => target.endsWith("/pages"));
const lines = (root) => byClass(root, "file-pages").filter((node) => !node.hidden).map((node) => node.textContent);
const chipLines = (page) => lines(byClass(page.host, "composer")[0]);
const sentLines = (page) => page.messages().flatMap(lines);

// The timer of the next request: a test reads its wait and runs it, so none depends on the clock.
let due = null;
let overlaps = 0;
const { setTimeout: later, clearTimeout: cancel } = globalThis;
globalThis.setTimeout = (run, delay, ...rest) => {
  if (run.name !== "pollPages") return later(run, delay, ...rest);
  if (due) overlaps += 1;
  due = { run, delay };
  return due;
};
globalThis.clearTimeout = (timer) => { if (timer && timer === due) due = null; else cancel(timer); };
/** Run the waiting request and return how long the page would have waited for it. */
async function ask(page) {
  const { run, delay } = due;
  due = null;
  run();
  await page.settle(20);
  return delay;
}
async function start(options) {
  due = null;
  return open(options);
}

let uploaded = {};
globalThis.XMLHttpRequest = class {
  upload = {};
  open() {}
  setRequestHeader() {}
  abort() { this.onabort?.(); }
  send(file) {
    Object.assign(this, { status: 200, responseText: JSON.stringify({ name: file.name, content: "[Chưa đọc: 1-40]", size: 10, ...uploaded }) });
    queueMicrotask(() => this.onload());
  }
};

/** Attach one file whose upload answers with `reply`. */
async function attach(page, reply, name = "quet.pdf") {
  uploaded = reply;
  page.attach({ name, type: "", size: 4 });
  await page.settle();
}

/** A device whose chat `chat` has one question with these files. */
function withFiles(chat, files, device) {
  const made = deviceWith(chat, ["hỏi"], device ? { device } : {});
  made.stores.messages.get(`${chat}-q1`).attachments = files.map((number) => ({ name: `tep-${number}.pdf`, content: "chữ", size: 4, fileId: id(number) }));
  return made;
}

/** Record what screen readers are told. */
function heard() {
  const node = document.getElementById("announcer");
  const said = [];
  Object.defineProperty(node, "textContent", { configurable: true, get: () => said.at(-1) || "", set: (value) => { if (value) said.push(value); } });
  return said;
}

test("the chip and the sent message count the pages, sending does not wait, and only the end is announced", async () => {
  let now = pages(12);
  const page = await start({ routes: { [path(1)]: () => answer(now) } });
  const said = heard();
  await attach(page, { file_id: id(1), pages: pages(0), omitted_pages: [1, 2, 3] });
  assert.deepEqual(chipLines(page), ["Đã đọc 0/40 trang quét"]);
  assert.deepEqual(page.toasts().filter((text) => /quet\.pdf/.test(text)), []);
  await page.send("tóm tắt");
  assert.deepEqual(page.chats[0].attachments.map((file) => file.file_id), [id(1)]);
  assert.deepEqual([chipLines(page), sentLines(page)], [[], ["Đã đọc 0/40 trang quét"]]);
  const line = byClass(page.messages()[0], "file-pages")[0];
  await ask(page);
  assert.equal(line.textContent, "Đã đọc 12/40 trang quét", "changed in place");
  now = pages(12, "waiting");
  await ask(page);
  assert.deepEqual(sentLines(page), ["Đã đọc 12/40 trang quét · đang chờ"]);
  now = pages(12, "storage_full");
  await ask(page);
  assert.deepEqual(sentLines(page), ["Đã đọc 12/40 trang quét · hết chỗ lưu"]);
  now = pages(40, "done");
  await ask(page);
  assert.deepEqual(sentLines(page), ["Đã đọc đủ 40 trang quét"]);
  // The page waits a moment before it speaks.
  await page.settle(80);
  assert.deepEqual(said.filter((text) => /trang quét/.test(text)), ["quet.pdf: Đã đọc đủ 40 trang quét"]);
  assert.equal(due, null, "a finished file is not asked about again");
  assert.equal(JSON.stringify(page.rows().messages).includes("scanned"), false, "the counts are not stored");
});

test("the chip shows the size of the file, not of the text found in it so far", async () => {
  const page = await start();
  await attach(page, { file_id: id(1), pages: pages(0) });
  const chip = byClass(page.host, "chip")[0] ?? byClass(page.host, "composer")[0];
  assert.match(chip.textContent, /4 B/);
  assert.doesNotMatch(chip.textContent, /10 B/);
});

test("a file without scans, or not kept, shows no line; the first is asked about once after a turn", async () => {
  const page = await start({ routes: { [path(1)]: () => refusal("file_pages_not_found", 404) } });
  await attach(page, { file_id: id(1), pages: null });
  await attach(page, { file_id: null, pages: null, omitted_pages: [5, 6] }, "khong-luu.pdf");
  await attach(page, { file_id: id(2) }, "anh.png");
  // Only the file the server does not read on says so on its chip.
  assert.deepEqual(byClass(page.host, "chip-badge").map((node) => node.textContent), ["2 trang quét chưa đọc"]);
  assert.equal(due, null);
  await page.send("hỏi");
  assert.equal(page.chats.length, 1);
  await ask(page);
  assert.deepEqual([asked(page), sentLines(page), due], [[path(1)], [], null]);
});

test("a file kept before its pages were followed is counted once a turn has the server look into it", async () => {
  let reply = () => refusal("file_pages_not_found", 404);
  const page = await start({ device: withFiles("a", [1]), hash: "#/chat/a", routes: { [path(1)]: () => reply() } });
  await ask(page);
  assert.deepEqual([asked(page).length, due], [1, null]);
  // The file is queued for its first examination: nothing to show yet, but the page asks on.
  reply = () => answer({ ...pages(0, "waiting"), total: 0, scanned: 0 });
  await page.send("trang 20 nói gì?");
  assert.equal(await ask(page), 2000);
  assert.deepEqual([sentLines(page), due.delay], [[], 2000]);
  await ask(page);
  assert.deepEqual([sentLines(page), due.delay], [[], 4000]);
  reply = () => answer(pages(4));
  await ask(page);
  assert.deepEqual([sentLines(page), due.delay], [["Đã đọc 4/40 trang quét"], 2000]);
});

test("the wait doubles up to 30 s while nothing changes and starts again after a change", async () => {
  let read = 3;
  const page = await start({ device: withFiles("a", [1]), hash: "#/chat/a", routes: { [path(1)]: () => answer(pages(read)) } });
  const waits = [];
  for (let turn = 0; turn < 7; turn += 1) waits.push(await ask(page));
  // The first count is news too.
  assert.deepEqual(waits, [2000, 2000, 4000, 8000, 16000, 30000, 30000]);
  read = 4;
  assert.deepEqual([await ask(page), await ask(page), await ask(page)], [30000, 2000, 4000]);
});

test("a hidden tab does not ask; showing it asks after the shortest wait", async () => {
  const page = await start({ device: withFiles("a", [1]), hash: "#/chat/a", routes: { [path(1)]: () => answer(pages(3)) } });
  await ask(page);
  await ask(page);
  document.hidden = true;
  page.fire("visibilitychange");
  assert.equal(due, null);
  document.hidden = false;
  page.fire("visibilitychange");
  assert.equal(due.delay, 2000);
});

test("a refusal removes the line, stops the asking and shows no error", async () => {
  for (const [code, status] of [["file_not_found", 404], ["file_pages_not_found", 404], ["api_key_path_denied", 403]]) {
    const page = await start({ routes: { [path(1)]: () => refusal(code, status) } });
    await attach(page, { file_id: id(1), pages: pages(4) });
    assert.deepEqual(chipLines(page), ["Đã đọc 4/40 trang quét"]);
    const before = page.toasts().length;
    await ask(page);
    assert.deepEqual([chipLines(page), due, page.toasts().length], [[], null, before], code);
    assert.deepEqual(page.chips(), ["quet.pdf"]);
  }
});

test("a lost connection or a busy server keeps the line and asks later", async () => {
  let reply = () => { throw new TypeError("offline"); };
  const page = await start({ routes: { [path(1)]: () => reply() } });
  await attach(page, { file_id: id(1), pages: pages(4) });
  const waits = [await ask(page)];
  reply = () => refusal("api_key_rate_limited", 429);
  waits.push(await ask(page));
  reply = () => refusal("artifact_store_unavailable", 503);
  waits.push(await ask(page));
  assert.deepEqual(chipLines(page), ["Đã đọc 4/40 trang quét"]);
  reply = () => answer(pages(9));
  waits.push(await ask(page));
  assert.deepEqual([waits, chipLines(page)], [[2000, 4000, 8000, 16000], ["Đã đọc 9/40 trang quét"]]);
});

test("at most ten files are asked about, one after the other, the newest question first", async () => {
  const device = withFiles("a", [1, 2, 3, 4, 5, 6]);
  // A second question with six more files.
  const second = withFiles("b", [7, 8, 9, 10, 11, 12]).stores.messages.get("b-q1");
  const rows = device.stores.messages;
  rows.set("a-q2", { ...second, id: "a-q2", convId: "a", parent: "a-a1", children: [], createdAt: Date.now() });
  rows.get("a-a1").children = ["a-q2"];
  device.stores.conversations.get("a").currNode = "a-q2";
  let running = 0;
  let most = 0;
  const reply = async () => {
    most = Math.max(most, running += 1);
    await new Promise((resolve) => later(resolve, 2));
    running -= 1;
    return answer(pages(1));
  };
  const page = await start({ device, hash: "#/chat/a", routes: Object.fromEntries(Array.from({ length: 12 }, (_, index) => [path(index + 1), reply])) });
  await ask(page);
  await page.settle(150);
  assert.deepEqual(asked(page), [7, 8, 9, 10, 11, 12, 1, 2, 3, 4].map(path));
  assert.equal(most, 1);
});

test("another chat ends the asking in the middle of a request, and so do a panel and a deleted chat", async () => {
  const device = withFiles("a", [1]);
  withFiles("b", [2], device);
  let release;
  const late = new Promise((resolve) => { release = resolve; });
  const page = await start({ device, hash: "#/chat/a", routes: { [path(1)]: async () => { await late; return answer(pages(7)); }, [path(2)]: () => answer(pages(2)) } });
  await ask(page);
  await page.go("#/chat/b");
  assert.equal(due.delay, 2000);
  release();
  await page.settle(20);
  await ask(page);
  assert.deepEqual([asked(page), sentLines(page)], [[path(1), path(2)], ["Đã đọc 2/40 trang quét"]]);
  await page.go("#/chat/a");
  assert.deepEqual(sentLines(page), [], "the late answer was dropped");
  await page.go("#/panel/context");
  await ask(page);
  assert.deepEqual([asked(page).length, due], [2, null]);
  await page.go("#/chat/b");
  assert.equal(due.delay, 2000);
  find(page.host, (node) => node.attrs["aria-label"] === "Thao tác hội thoại")[0].click();
  find(document.body, (node) => node.tagName === "BUTTON" && /Xóa hội thoại/.test(node.textContent))[0].click();
  page.dialog().dispatch("submit");
  await page.settle();
  assert.equal(device.stores.conversations.has("b"), false);
  assert.equal(due, null);
});

test("another chat with the same file starts again at the shortest wait", async () => {
  const device = withFiles("a", [1]);
  withFiles("b", [1], device);
  const page = await start({ device, hash: "#/chat/a", routes: { [path(1)]: () => answer(pages(7)) } });
  for (let turn = 0; turn < 3; turn += 1) await ask(page);
  assert.equal(due.delay, 8000);
  await page.go("#/chat/b");
  assert.deepEqual([due.delay, sentLines(page)], [2000, ["Đã đọc 7/40 trang quét"]]);
});

test("signing out forgets the counts and stops; the next account is asked about afresh", async () => {
  const page = await start({ device: withFiles("a", [1]), hash: "#/chat/a", routes: { [path(1)]: () => answer(pages(7)) } });
  await ask(page);
  assert.deepEqual(sentLines(page), ["Đã đọc 7/40 trang quét"]);
  page.routes[path(1)] = () => refusal("file_not_found", 404);
  page.button(/Đăng xuất/)[0].click();
  await page.settle();
  assert.equal(due, null);
  page.button(/Kết nối lại/)[0].click();
  await page.settle(100);
  assert.deepEqual([sentLines(page), due.delay], [[], 2000]);
  await ask(page);
  assert.deepEqual([sentLines(page), due], [[], null]);
});

test("redrawing the chat during a request plans no second one", async () => {
  let release;
  const late = new Promise((resolve) => { release = resolve; });
  const page = await start({ device: withFiles("a", [1]), hash: "#/chat/a", routes: { [path(1)]: async () => { await late; return answer(pages(7)); } } });
  await ask(page);
  await page.send("câu nữa");
  assert.equal(page.chats.length, 1);
  assert.deepEqual([asked(page), due], [[path(1)], null]);
  release();
  await page.settle(20);
  assert.deepEqual([sentLines(page), due.delay], [["Đã đọc 7/40 trang quét"], 2000]);
});

test("a new file is asked about after the shortest wait, whatever the wait of the others", async () => {
  const page = await start({ device: withFiles("a", [1]), hash: "#/chat/a", routes: { [path(1)]: () => answer(pages(7)), [path(2)]: () => answer(pages(1)) } });
  for (let turn = 0; turn < 4; turn += 1) await ask(page);
  assert.equal(due.delay, 16000);
  await attach(page, { file_id: id(2), pages: pages(0) });
  assert.equal(due.delay, 2000);
});

test("an upload that ends in a hidden tab, or after signing out, starts no asking", async () => {
  const page = await start({ routes: { [path(1)]: () => answer(pages(4)) } });
  document.hidden = true;
  await attach(page, { file_id: id(1), pages: pages(0) });
  assert.deepEqual([chipLines(page), due], [["Đã đọc 0/40 trang quét"], null]);
  document.hidden = false;
  page.fire("visibilitychange");
  assert.equal(due.delay, 2000);
  page.button(/Đăng xuất/)[0].click();
  await page.settle();
  page.fire("visibilitychange");
  assert.deepEqual([asked(page), due], [[], null]);
  // The browser remembers that it signed out, also for the next page.
  page.button(/Kết nối lại/)[0].click();
  await page.settle(100);
});

test("a file that was finished before the chat was opened is not announced", async () => {
  const page = await start({ device: withFiles("a", [1]), hash: "#/chat/a", routes: { [path(1)]: () => answer(pages(40, "done")) } });
  const said = heard();
  await ask(page);
  await page.settle(80);
  assert.deepEqual(sentLines(page), ["Đã đọc đủ 40 trang quét"]);
  assert.deepEqual(said.filter((text) => /trang quét/.test(text)), []);
});

test("the waiting line names the page read before the answer, then goes", async () => {
  let go;
  const gate = new Promise((resolve) => { go = resolve; });
  const encoder = new TextEncoder();
  const frame = (payload) => encoder.encode(`event: status\ndata: ${JSON.stringify(payload)}\n\n`);
  const reply = () => new Response(new ReadableStream({
    async start(controller) {
      controller.enqueue(frame({ state: "reading_page", page: 57 }));
      await gate;
      controller.enqueue(frame({ state: "read_page" }));
      await new Promise((resolve) => setTimeout(resolve, 60));
      const rest = await stream("Trang 57 nói về giá.").text();
      controller.enqueue(encoder.encode(rest));
      controller.close();
    },
  }), { status: 200, headers: { "Content-Type": "text/event-stream" } });
  const page = await start({ reply });
  await page.send("trang 57 nói gì");
  const text = () => page.messages().at(-1).textContent;
  assert.match(text(), /Đang đọc trang 57…/);
  go();
  await page.settle(30);
  assert.doesNotMatch(text(), /Đang đọc trang/);
  await page.settle(120);
  assert.match(text(), /Trang 57 nói về giá\./);
});

test("no request was ever planned while another one was", () => {
  assert.equal(overlaps, 0);
});
