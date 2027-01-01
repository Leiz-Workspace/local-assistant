// Chats stored on the server, over the real sync.js and store.js of each device (ADR-255 §2.3, §2.4).
// Run: node --test tests/test_aevra_sync.mjs
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

import { closePage, deviceWith, newDevice, open, refusal, stream } from "./aevra_page.mjs";
import { byClass, byTag, byText, find } from "./aevra_ui_fake_dom.mjs";

const SOURCE = fileURLToPath(new URL("../apps/harness/static/aevra", import.meta.url));
const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "aevra-sync-"));
process.on("exit", () => fs.rmSync(scratch, { recursive: true, force: true }));
fs.writeFileSync(path.join(scratch, "package.json"), '{"type":"module"}');
const NOTE = "aevra-chat-sync";
const realNow = Date.now;
const json = (body) => new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
const stampOf = (row) => row.savedAt ?? row.createdAt ?? 0;

/** The four routes with the rules of chat_store.py. `before(path, body)` may answer in their place; `part` is the messages of one answer. */
function newServer(owner = "chu-may") {
  const server = { owner, store: null, stores: 0, rev: 0, chats: new Map(), calls: [], before: () => null, part: 100 };
  const start = () => { server.store ||= `kho${(server.stores += 1)}`; };
  const changed = (chat) => { server.rev += 1; chat.rev = server.rev; };
  const handlers = {
    "/chats/list": (body) => {
      if (body.start) start();
      return { owner: server.owner, on: Boolean(server.store), store: server.store, chats: server.store ? [...server.chats].map(([id, chat]) => [id, chat.rev, chat.goneAt]) : [] };
    },
    "/chats/merge": ({ id, back = false, chat: row, have, gone }) => {
      let chat = server.chats.get(id);
      if (chat?.goneAt && !back) return { store: server.store, rev: chat.rev, done: true, chat: null, messages: [], gone: [], want: [], more: false, gone_at: chat.goneAt };
      if ((!chat || chat.goneAt) && !row) return refusal("chat_not_found", 404);
      let touched = false;
      let answer = null;
      if (!chat || chat.goneAt) {
        chat = { row, messages: new Map(), revs: new Map(), goneAt: null };
        server.chats.set(id, chat);
        touched = true;
      } else if (row && stampOf(row) > stampOf(chat.row)) {
        chat.row = row;
        touched = true;
      } else if (!row || stampOf(row) < stampOf(chat.row)) answer = chat.row;
      for (const message of gone) if (chat.messages.get(message) !== null) { chat.messages.set(message, null); touched = true; }
      if (touched) changed(chat);
      const known = new Map(have);
      const want = have.filter(([message, stamp]) => { const stored = chat.messages.get(message); return stored === undefined || (stored && stampOf(stored) < stamp); }).map(([message]) => message);
      const missing = [...chat.messages.values()].filter((stored) => stored && (known.get(stored.id) ?? -1) < stampOf(stored));
      const more = missing.length > server.part;
      return { store: server.store, rev: chat.rev, done: !want.length && !more, chat: answer, messages: missing.slice(0, server.part), gone: have.filter(([message]) => chat.messages.get(message) === null).map(([message]) => message), want, more, gone_at: null };
    },
    "/chats/messages": ({ id, base, messages }) => {
      const chat = server.chats.get(id);
      const same = chat.rev === base;
      const newer = messages.filter((row) => { const stored = chat.messages.get(row.id); return stored === undefined || (stored && stampOf(stored) < stampOf(row)); });
      if (newer.length) changed(chat);
      for (const row of newer) { chat.messages.set(row.id, row); chat.revs.set(row.id, chat.rev); }
      return { store: server.store, rev: chat.rev, same };
    },
    "/chats/delete": ({ chats, store }) => {
      if (store) {
        Object.assign(server, { store: null, chats: new Map() });
        return { deleted: 1 };
      }
      for (const [id, had] of server.store ? chats : []) {
        assert.ok(Number.isInteger(had));
        const { messages = new Map(), revs } = server.chats.get(id) || {};
        if ([...messages].some(([message, row]) => row && revs.get(message) > had)) continue;
        server.chats.set(id, { rev: (server.rev += 1), goneAt: realNow(), messages: new Map(), revs: new Map() });
      }
      return { deleted: 1 };
    },
  };
  server.answer = (target, body) => {
    server.calls.push([target, body]);
    const early = server.before(target, body);
    if (early) return early;
    if (target !== "/chats/list") {
      assert.ok(body.owner, "every request names its account");
      if (body.owner !== server.owner) return refusal("chat_account_changed", 409);
    }
    if (target !== "/chats/list" && target !== "/chats/delete" && !server.store) return refusal("chat_store_off", 409);
    // As the server: an id is one plain word.
    assert.match([body.id, ...(body.chats || []).map(([id]) => id), ...(body.gone || []), ...(body.have || []).map(([id]) => id), ...(body.messages || []).map((row) => row.id)].join(""), /^[A-Za-z0-9_-]*$/);
    const answer = handlers[target](structuredClone(body));
    return answer instanceof Response ? answer : json(structuredClone(answer));
  };
  server.routes = Object.fromEntries(Object.keys(handlers).map((target) => [target, (body) => server.answer(target, body)]));
  server.texts = () => [...server.chats.values()].flatMap((chat) => [...chat.messages.values()].filter(Boolean).map((row) => row.content));
  return server;
}

// The browsers below share this process, its globals and navigator.locks. A round that one of them
// planned for later would run among the chats of another and keep the lock from it, so a round runs
// only when a test asks for it. The page of open() plans its own.
const later = globalThis.setTimeout;
const exceptRounds = (run, ...rest) => (run.name === "tick" ? 0 : later(run, ...rest));

let copies = 0;
/** One browser: its chats, its localStorage, its clock and its own copy of the modules. */
async function browser(server, { device = newDevice(), on = true, late = 0 } = {}) {
  closePage();
  const kept = new Map(on ? [[NOTE, JSON.stringify({ on: true, kept: false, owner: server.owner, gone: [] })]] : []);
  const copy = path.join(scratch, String(++copies));
  fs.cpSync(SOURCE, copy, { recursive: true, filter: (name) => !/\.(png|svg|woff2?|ico|css|webp)$/.test(name) });
  const self = { copy, device, kept, server, received: [], busy: [], note: () => JSON.parse(kept.get(NOTE) || "null") };
  /** Do something as this browser. */
  self.as = async (action) => {
    globalThis.localStorage = { getItem: (key) => kept.get(key) ?? null, setItem: (key, value) => kept.set(key, String(value)), removeItem: (key) => kept.delete(key) };
    globalThis.indexedDB = device;
    globalThis.fetch = async (url, options) => self.server.answer(String(url).replace("/api/v1/harness", ""), JSON.parse(options.body));
    globalThis.setTimeout = exceptRounds;
    Date.now = () => realNow() + late;
    self.sync ||= await import(pathToFileURL(path.join(self.copy, "sync.js")));
    self.store ||= await import(pathToFileURL(path.join(self.copy, "store.js")));
    try {
      return await action(self);
    } finally {
      globalThis.setTimeout = later;
      Date.now = realNow;
    }
  };
  /** One round, as at the start of the page. */
  self.round = () => self.as(() => self.sync.startSync({ busy: () => self.busy, onRows: (ids) => self.received.push(...ids) }));
  /** Another session in the same browser: the page is loaded again, as the login does. */
  self.login = (next) => {
    self.server = next;
    self.reload();
  };
  self.reload = () => {
    const again = path.join(scratch, String(++copies));
    fs.cpSync(copy, again, { recursive: true });
    self.copy = again;
    self.sync = self.store = null;
  };
  self.text = () => self.as(() => self.sync.syncText());
  self.chats = () => [...device.stores.conversations.keys()].sort();
  self.contents = () => [...device.stores.messages.values()].map((row) => row.content).sort();
  self.said = (content) => [...device.stores.messages.values()].find((row) => row.content === content);
  self.edit = (id, content) => self.as(() => self.store.saveMessages([{ ...device.stores.messages.get(id), content }]));
  /** A question and an answer more in a chat, as a turn stores them. */
  self.ask = (chat, content) => self.as(async () => {
    const conversation = device.stores.conversations.get(chat);
    const [ask, answer] = [crypto.randomUUID(), crypto.randomUUID()];
    const now = Date.now();
    await self.store.saveTurn({ ...conversation, currNode: answer, updatedAt: now }, [
      { id: ask, convId: chat, parent: conversation.currNode, children: [answer], role: "user", content, createdAt: now },
      { id: answer, convId: chat, parent: ask, children: [], role: "assistant", content: `đáp ${content}`, status: "done", createdAt: now + 1 }]);
  });
  return self;
}

/** A laptop with two chats, stored on the server, and a phone that has them from there. */
async function twoDevices({ late = 0 } = {}) {
  const server = newServer();
  server.store = "kho0";
  const laptop = await browser(server, { device: deviceWith("c2", ["ba"], { device: deviceWith("c1", ["một", "hai"]) }) });
  const phone = await browser(server, { late });
  await laptop.round();
  await phone.round();
  assert.deepEqual(phone.contents(), laptop.contents());
  assert.deepEqual(phone.received.sort(), ["c1", "c2"]);
  return { server, laptop, phone };
}

test("with saving off nothing is asked of the server, and an unchanged row keeps its stamp", async () => {
  const server = newServer();
  const alone = await browser(server, { device: deviceWith("c1", ["một"]), on: false });
  await alone.round();
  await alone.ask("c1", "hai");
  const { conversations, messages } = alone.device.stores;
  const [chat, row] = [conversations.get("c1"), alone.said("hai")];
  await alone.as(() => new Promise((resolve) => setTimeout(resolve, 5)));
  await alone.as(() => alone.store.saveTurn(Object.fromEntries(Object.entries(chat).reverse()), [{ ...row, children: [] }]));
  assert.equal(conversations.get("c1").savedAt, chat.savedAt);
  assert.equal(messages.get(row.id).savedAt, row.savedAt);
  await alone.edit(row.id, "hai, sửa");
  assert.ok(messages.get(row.id).savedAt > row.savedAt);
  assert.ok(conversations.get("c1").savedAt > chat.savedAt, "an edited message makes its chat one to send");
  await alone.as(() => alone.store.deleteConversation("c1"));
  await alone.round();
  assert.deepEqual(server.calls, []);
  assert.deepEqual(alone.note(), null);
});

test("two devices end up with the same chats, whatever each did alone", async () => {
  const cases = [
    ["a turn on each side", async ({ laptop, phone }) => { await laptop.ask("c1", "máy tính"); await phone.ask("c1", "điện thoại"); },
      (texts) => assert.ok(["máy tính", "điện thoại", "đáp máy tính", "đáp điện thoại"].every((text) => texts.includes(text)))],
    ["the same message on both: the later edit", async ({ laptop, phone }) => { await laptop.edit("c1-a1", "bản cũ"); await new Promise((resolve) => setTimeout(resolve, 5)); await phone.edit("c1-a1", "bản mới"); },
      (texts) => assert.ok(texts.includes("bản mới") && !texts.includes("bản cũ"))],
    ["a deleted message", ({ laptop }) => laptop.as(() => laptop.store.deleteMessages(["c1-q2", "c1-a2"])), (texts) => assert.ok(!texts.includes("hai"))],
    ["a deleted chat", ({ phone }) => phone.as(() => phone.store.deleteConversation("c2")), (texts) => assert.ok(!texts.includes("ba"))],
    ["all chats deleted", ({ laptop }) => laptop.as(() => laptop.store.deleteAll()), (texts) => assert.deepEqual(texts, [])],
    ["a chat deleted here and gone on with there", async ({ laptop, phone }) => { await laptop.as(() => laptop.store.deleteConversation("c1")); await laptop.round(); await phone.ask("c1", "tiếp"); },
      (texts) => assert.ok(texts.includes("tiếp") && texts.includes("một"))],
  ];
  // The phone's clock may be an hour fast or slow.
  for (const late of [0, 3600000, -3600000]) {
    for (const [name, act, check] of cases) {
      if (late && name.startsWith("the same message")) continue;
      const pair = await twoDevices({ late });
      await act(pair);
      for (const device of [pair.laptop, pair.phone, pair.laptop, pair.phone]) await device.round();
      const texts = pair.laptop.contents();
      check(texts);
      assert.deepEqual(pair.phone.contents(), texts, `${name}, ${late}`);
      assert.deepEqual(pair.phone.chats(), pair.laptop.chats());
      assert.deepEqual(pair.server.texts().sort(), texts);
      assert.deepEqual(pair.laptop.note().gone, []);
    }
  }
});

test("an edit after a message came from a device with a fast clock is still the later one", async () => {
  const { laptop, phone } = await twoDevices({ late: 3600000 });
  await phone.edit("c1-a1", "từ điện thoại");
  await phone.round();
  await laptop.round();
  await laptop.edit("c1-a1", "sửa trên máy tính");
  await laptop.round();
  await phone.round();
  assert.ok(phone.contents().includes("sửa trên máy tính"));
});

test("a quiet round asks once; a write in the middle of an exchange is merged by the next round", async () => {
  const { server, laptop, phone } = await twoDevices();
  await laptop.round();
  server.calls = [];
  await laptop.round();
  assert.deepEqual(server.calls.map(([target]) => target), ["/chats/list"]);
  await laptop.ask("c1", "máy tính");
  // The phone writes between the merge of the laptop and its messages.
  server.before = (target) => {
    if (target !== "/chats/messages") return null;
    server.before = () => null;
    server.chats.get("c1").revs.set("p1", server.rev + 1);
    server.chats.get("c1").messages.set("p1", { id: "p1", convId: "c1", parent: "c1-a2", children: [], role: "user", content: "chen vào", createdAt: realNow() });
    server.chats.get("c1").rev = server.rev += 1;
    return null;
  };
  await laptop.round();
  assert.equal(laptop.contents().includes("chen vào"), false);
  await laptop.round();
  await phone.round();
  assert.ok(laptop.contents().includes("chen vào"));
  assert.deepEqual(phone.contents(), laptop.contents());
});

test("a page closed midway, answers in parts and a large message lose nothing", async () => {
  const server = newServer();
  server.store = "kho0";
  server.part = 2;
  const questions = Array.from({ length: 5 }, (_, index) => `câu ${index}`);
  const laptop = await browser(server, { device: deviceWith("c1", questions) });
  laptop.device.stores.messages.get("c1-a3").content = "dài ".repeat(220000);
  laptop.device.stores.messages.get("c1-a4").content = "lớn ".repeat(400000);
  laptop.device.stores.messages.get("c1-q5").content = "vừa ".repeat(200000);
  let sent = 0;
  server.before = (target) => (target === "/chats/messages" && (sent += 1) === 2 ? refusal("network", 503) : null);
  await laptop.round();
  assert.equal(await laptop.text(), "Chưa lưu được, sẽ thử lại. Hội thoại vẫn còn trong trình duyệt này.");
  assert.equal(laptop.device.stores.conversations.get("c1").sync, undefined);
  await laptop.round();
  assert.match(await laptop.text(), /^Đã lưu 1 hội thoại, lần cuối lúc \d\d:\d\d\. 1 tin nhắn quá lớn nên chỉ nằm trong trình duyệt này\.$/);
  assert.equal(server.chats.get("c1").messages.size, 9);
  const phone = await browser(server);
  await phone.round();
  assert.equal(phone.contents().length, 9);
  assert.deepEqual(phone.contents(), server.texts().sort());
});

test("a full server keeps the chats here and says so", async () => {
  const server = newServer();
  server.store = "kho0";
  const laptop = await browser(server, { device: deviceWith("c1", ["một"]) });
  server.before = (target) => (target === "/chats/merge" ? refusal("chat_store_full", 507) : null);
  await laptop.round();
  assert.equal(await laptop.text(), "Máy chủ hết chỗ để lưu thêm hội thoại. Hội thoại mới vẫn còn trong trình duyệt này; hãy báo người quản lý máy chủ.");
  assert.equal(laptop.contents().length, 2);
});

test("a chat being written is left alone, here and in another tab; an old half answer goes as stopped", async () => {
  const server = newServer();
  server.store = "kho0";
  const device = deviceWith("c3", ["ba"], { device: deviceWith("c2", ["hai"], { device: deviceWith("c1", ["một"]) }) });
  Object.assign(device.stores.messages.get("c2-a1"), { status: "streaming", createdAt: realNow() });
  Object.assign(device.stores.messages.get("c3-a1"), { status: "streaming", createdAt: realNow() - 2 * 3600000 });
  const laptop = await browser(server, { device });
  laptop.busy = ["c1"];
  await laptop.round();
  assert.deepEqual([...server.chats.keys()], ["c3"]);
  assert.equal(server.chats.get("c3").messages.get("c3-a1").status, "stopped");
});

test("the copy deleted elsewhere turns saving off here; turned on again, no browser has lost a chat", async () => {
  const { server, laptop, phone } = await twoDevices();
  const before = laptop.contents();
  await laptop.as(() => laptop.sync.disableSync({ remove: true }));
  await phone.round();
  assert.equal(phone.note().on, false);
  assert.match(await phone.text(), /^Bản trên máy chủ đã được xóa từ máy khác/);
  await laptop.as(() => laptop.sync.enableSync());
  await laptop.round();
  await phone.as(() => phone.sync.enableSync());
  await phone.round();
  await laptop.round();
  for (const device of [laptop, phone]) assert.deepEqual(device.contents(), before);
  assert.deepEqual(server.texts().sort(), before);
});

test("saving off with the copy kept: only deletions still go", async () => {
  const { server, laptop } = await twoDevices();
  await laptop.as(() => laptop.sync.disableSync({ remove: false }));
  server.calls = [];
  await laptop.ask("c1", "riêng ở đây");
  await laptop.round();
  assert.deepEqual(server.calls, []);
  await laptop.as(async () => {
    await laptop.store.deleteMessages(["c1-a2"]);
    await laptop.store.deleteMessages([laptop.said("riêng ở đây").id]);
    await laptop.store.deleteConversation("c2");
  });
  await laptop.round();
  assert.deepEqual(server.texts().sort(), ["hai", "một", "đáp một"]);
  assert.deepEqual(laptop.note().gone, []);
  assert.ok(!JSON.stringify(server.calls).includes("đáp riêng"));
});

const OTHER = /^Chưa lưu lên máy chủ, vì việc lưu ở trình duyệt này gắn với một tài khoản khác\./;

test("another account on the same browser sends nothing and gets nothing", async () => {
  const { laptop } = await twoDevices();
  const other = newServer("người khác");
  other.store = "kho khác";
  other.chats.set("x", { rev: 1, goneAt: null, row: { id: "x", savedAt: 1 }, messages: new Map(), revs: new Map() });
  await laptop.login(other);
  await laptop.round();
  assert.ok(other.calls.every(([target, body]) => target === "/chats/list" && body.start === false));
  assert.deepEqual(laptop.chats(), ["c1", "c2"]);
  assert.match(await laptop.text(), OTHER);
  assert.equal(await laptop.as(() => laptop.sync.enableSync()), false);
  assert.ok(other.calls.every(([target, body]) => target === "/chats/list" && body.start === false));
  // An empty browser may go to the other account for good; nothing of the first one goes along.
  await laptop.as(() => laptop.store.deleteAll());
  assert.equal(await laptop.as(() => laptop.sync.enableSync()), true);
  await laptop.round();
  assert.deepEqual([laptop.note().owner, laptop.note().gone, laptop.chats()], ["người khác", [], ["x"]]);
});

test("the switch of the page: it asks once, sends the chats, and later answers may look into them", async () => {
  Date.now = realNow;
  const kept = new Map();
  globalThis.localStorage = { getItem: (key) => kept.get(key) ?? null, setItem: (key, value) => kept.set(key, String(value)), removeItem: (key) => kept.delete(key) };
  const server = newServer();
  const id = "0f8fad5b-d9cb-469f-a165-000000000001";
  const frame = `event: context\ndata: ${JSON.stringify({ input_tokens: 5, earlier_chats: [{ id, title: "Báo giá thuê kho", at: 1797000000000 }] })}\n\n`;
  const reply = async () => {
    const rest = await stream("Giá đã chốt là 17,5 triệu.").text();
    return new Response(frame + rest, { status: 200, headers: { "Content-Type": "text/event-stream" } });
  };
  const page = await open({ device: deviceWith("c1", ["một"]), hash: "#/chat/c1", routes: server.routes, reply });
  await page.send("Hôm trước chốt giá nào?");
  assert.equal("earlier_chats" in page.chats.at(-1), false);
  assert.deepEqual(server.calls, []);
  const settings = find(page.host, (node) => node.tagName === "BUTTON" && /Cài đặt/.test(node.textContent + (node.attrs["aria-label"] || "")))[0];
  settings.click();
  await page.settle();
  const shown = page.dialog();
  byText(shown, "button", /^Dữ liệu$/)[0].click();
  assert.match(shown.textContent, /không đồng bộ lên máy chủ/);
  const box = byTag(byClass(shown, "toggle")[0], "input")[0];
  box.checked = true;
  box.dispatch("change");
  await page.settle();
  assert.match(page.dialog().textContent, /Gửi 1 hội thoại đang có lên máy chủ Aevra\?/);
  page.dialog().dispatch("submit");
  await page.settle(200);
  assert.equal(server.chats.get("c1").messages.size, 4);
  assert.match(shown.textContent, /Đã lưu 1 hội thoại, lần cuối lúc/);
  assert.doesNotMatch(shown.textContent, /không đồng bộ lên máy chủ/);
  await page.send("Thế còn kho kia?");
  assert.equal(page.chats.at(-1).earlier_chats, true);
  const note = find(page.host, (node) => node.dataset.earlierChats === "true").at(-1);
  assert.equal(note.textContent, `Đã xem lại: Báo giá thuê kho (${new Date(1797000000000).toLocaleDateString("vi-VN", { day: "2-digit", month: "2-digit", year: "numeric" })})`);
  assert.equal(byTag(note, "a")[0].attrs.href, `#/chat/${id}`);
  // A turn made on the phone appears in the open chat.
  const last = page.rows().messages.at(-1);
  await page.settle(700);
  server.chats.get("c1").messages.set("p1", { id: "p1", convId: "c1", parent: last.id, children: [], role: "user", content: "từ điện thoại", createdAt: realNow() });
  server.chats.get("c1").revs.set("p1", server.rev + 1);
  Object.assign(server.chats.get("c1"), { rev: (server.rev += 1), row: { ...server.chats.get("c1").row, currNode: "p1", savedAt: realNow() + 5 } });
  page.fire("visibilitychange");
  await page.settle(150);
  assert.match(page.messages().at(-1).textContent, /từ điện thoại/);
});

/** A browser that keeps the chats of An, An's phone, and the account of Bình, who saves on another device. */
async function shared() {
  const { server: an, laptop, phone } = await twoDevices();
  const binh = newServer("bình");
  binh.store = "kho bình";
  return { an, binh, laptop, phone };
}

/** What each of the two may find at the server and on An's phone, whatever was done in between. */
async function separate({ an, binh, laptop, phone }, wanted, name) {
  await laptop.login(an);
  for (const device of [laptop, phone, laptop, phone]) await device.round();
  assert.deepEqual(an.texts().sort(), [...wanted].sort(), name);
  assert.deepEqual(phone.contents(), [...wanted].sort(), name);
  assert.deepEqual(binh.texts(), [], name);
  assert.ok(![...an.chats.values()].some((chat) => chat.row?.title.includes("Bình")), `${name}: no title of Bình's`);
  assert.ok(wanted.every((text) => laptop.contents().includes(text)), `${name}: all of An's chats are here`);
}

const OF_AN = ["ba", "hai", "một", "đáp ba", "đáp hai", "đáp một"];
const newChat = (device, id, text) => device.as(async () => {
  const now = Date.now();
  await device.store.saveConversation({ id, title: text, createdAt: now, updatedAt: now, currNode: null, systemPrompt: "" });
  await device.store.saveTurn({ id, title: text, createdAt: now, updatedAt: now, currNode: `${id}-q`, systemPrompt: "" }, [{ id: `${id}-q`, convId: id, parent: null, children: [], role: "user", content: text, createdAt: now }]);
});

test("two people on one browser: whatever the second does, and in whatever order, the first loses and gets nothing", async () => {
  const acts = {
    writes: (laptop) => newChat(laptop, "b1", "bí mật của Bình"),
    "goes on in a chat of An": (laptop) => laptop.ask("c1", "chen của Bình"),
    edits: (laptop) => laptop.edit("c1-a1", "Bình sửa"),
    renames: (laptop) => laptop.as(() => laptop.store.saveConversation({ ...laptop.device.stores.conversations.get("c1"), title: "Bình đặt" })),
    "deletes one": (laptop) => laptop.as(() => laptop.store.deleteConversation("c2")),
    "deletes messages": (laptop) => laptop.as(() => laptop.store.deleteMessages(["c1-q2", "c1-a2"])),
    "deletes all": (laptop) => laptop.as(() => laptop.store.deleteAll()),
  };
  for (const [name, act] of Object.entries(acts)) {
    // Before the page's first round, after it, or while saving is off and the copy is kept.
    for (const when of ["at once", "after a round", "saving off"]) {
      const four = await shared();
      const { an, binh, laptop, phone } = four;
      if (when === "saving off") await laptop.as(() => laptop.sync.disableSync({ remove: false }));
      await laptop.login(binh);
      if (when !== "at once") await laptop.round();
      await act(laptop);
      await laptop.round();
      assert.deepEqual(laptop.note().gone, [], `${name}, ${when}`);
      await phone.ask("c2", "chuyện mới của An");
      await phone.round();
      if (when === "saving off") {
        await laptop.login(an);
        await laptop.round();
        assert.equal(an.texts().length, 8);
        await laptop.as(() => laptop.sync.enableSync());
      }
      const mine = [...OF_AN, "chuyện mới của An", "đáp chuyện mới của An"];
      if (name === "deletes messages" || name === "edits") {
        // Nothing tells An's page of it until the chat changes; the server and the phone have the whole chat.
        await laptop.login(an);
        for (const device of [laptop, phone]) await device.round();
        for (const texts of [an.texts().sort(), phone.contents()]) assert.deepEqual(texts, [...mine].sort(), `${name}, ${when}`);
      } else await separate(four, mine, `${name}, ${when}`);
      if (name === "writes") {
        assert.ok(laptop.contents().includes("bí mật của Bình"));
        assert.match(await laptop.text(), / 1 hội thoại tạo lúc dùng tài khoản khác chỉ nằm trong trình duyệt này\.$/);
      }
    }
  }
});

test("two people on one browser: what the first did before, between and after the second still counts", async () => {
  const four = await shared();
  const { an, binh, laptop, phone } = four;
  // An writes and deletes without a network, and Bình logs in before anything was sent.
  laptop.server = { answer: () => refusal("network", 503) };
  await newChat(laptop, "a1", "An viết trước");
  await laptop.as(() => laptop.store.deleteConversation("c2"));
  await laptop.login(binh);
  await laptop.ask("a1", "chen của Bình");
  await newChat(laptop, "b1", "bí mật của Bình");
  await laptop.as(() => laptop.store.deleteConversation("c1"));
  await laptop.round();
  await laptop.login(an);
  // An goes on right away, below what Bình wrote.
  await laptop.ask("a1", "An viết tiếp");
  await separate(four, ["một", "hai", "đáp một", "đáp hai", "An viết trước", "An viết tiếp", "đáp An viết tiếp"], "in turns");
  assert.equal(phone.said("An viết tiếp").parent, "a1-q", "on the phone the chat goes on where An had left it");
  // An deletes the chat on the phone: here only what Bình wrote in it stays, as a chat of Bình's.
  await phone.as(() => phone.store.deleteConversation("a1"));
  await phone.round();
  await laptop.round();
  const left = laptop.device.stores.conversations.get("a1");
  assert.deepEqual([left.title, left.by, left.sync], ["chen của Bình", "bình", undefined]);
  assert.ok(!laptop.contents().some((text) => text.includes("An viết")) && laptop.contents().includes("chen của Bình"));
  await laptop.round();
  assert.ok(!an.texts().some((text) => /An viết|Bình/.test(text)));
  // Bình's page and An's page write in turns in an unmarked browser: a login in between is always asked for.
  await laptop.login(binh);
  await laptop.ask("a1", "Bình lại viết");
  await laptop.login(an);
  await laptop.round();
  assert.ok(!an.texts().some((text) => text.includes("Bình")));
});

test("a login during a round, or while nobody knows who is there, mixes nothing", async () => {
  const { an, binh, laptop, phone } = await shared();
  await laptop.ask("c1", "của An");
  await laptop.ask("c2", "cũng của An");
  // Bình logs in in another tab between two requests of the round.
  an.before = (target) => {
    if (target !== "/chats/messages") return null;
    laptop.server = binh;
    return refusal("chat_account_changed", 409);
  };
  await laptop.round();
  an.before = () => null;
  assert.deepEqual([binh.texts(), an.texts().length], [[], 6]);
  assert.equal(await laptop.text(), "Đang kết nối với máy chủ…");
  await laptop.round();
  assert.match(await laptop.text(), OTHER);
  await laptop.login(an);
  // The server does not answer yet: what is written waits for a name, and a deletion too.
  laptop.server = { answer: () => refusal("network", 503) };
  await newChat(laptop, "a1", "chưa rõ ai");
  await laptop.as(() => laptop.store.deleteConversation("c2"));
  assert.equal(laptop.device.stores.messages.get("a1-q").by, "");
  assert.deepEqual(laptop.note().gone, []);
  laptop.server = an;
  for (const device of [laptop, phone]) await device.round();
  assert.equal(laptop.device.stores.messages.get("a1-q").by, undefined);
  assert.ok(phone.contents().includes("chưa rõ ai"));
  assert.ok(phone.contents().includes("của An") && !phone.chats().includes("c2"));
  // The same after a logout: somebody else may stand there, so nothing is sent as An's.
  let there = false;
  await laptop.as(() => laptop.sync.startSync({ ready: () => there }));
  await laptop.as(() => laptop.store.deleteConversation("c1"));
  assert.equal(await laptop.as(() => laptop.sync.deletesEverywhere()), false);
  there = true;
  await laptop.as(() => laptop.sync.sessionBegan());
  await laptop.round();
  assert.deepEqual(laptop.note().gone, []);
  assert.ok(laptop.chats().includes("c1") && an.chats.get("c1").goneAt === null);
});

test("a deletion without a network does not take what was written elsewhere later", async () => {
  const { an, laptop, phone } = await shared();
  await phone.as(() => phone.store.deleteAll());
  await laptop.ask("c1", "việc của ba ngày sau");
  await newChat(laptop, "sau", "mở sau");
  await laptop.round();
  for (const device of [phone, laptop, phone]) await device.round();
  const wanted = ["hai", "mở sau", "một", "việc của ba ngày sau", "đáp hai", "đáp một", "đáp việc của ba ngày sau"].sort();
  for (const texts of [phone.contents(), laptop.contents(), an.texts().sort()]) assert.deepEqual(texts, wanted);
});

test("a chat deleted while its messages are on the way stays deleted", async () => {
  const { an, laptop, phone } = await shared();
  await laptop.ask("c1", "đang gửi");
  an.before = (target, body) => {
    if (target !== "/chats/messages") return null;
    an.before = () => null;
    return laptop.store.deleteConversation("c1").then(() => an.answer(target, body));
  };
  await laptop.round();
  for (const device of [laptop, phone, laptop]) await device.round();
  for (const device of [laptop, phone]) assert.deepEqual(device.chats(), ["c2"]);
});

test("another stack without a store changes nothing here, and saving goes on when the first is back", async () => {
  const { an, laptop, phone } = await shared();
  await laptop.as(() => laptop.store.deleteConversation("c2"));
  an.before = (target) => (target === "/chats/list" ? json({ owner: an.owner, on: null, store: null, chats: [] }) : refusal("chat_store_unavailable", 503));
  await laptop.round();
  assert.equal(await laptop.text(), "Chưa lưu được, sẽ thử lại. Hội thoại vẫn còn trong trình duyệt này.");
  assert.equal(laptop.note().on, true);
  assert.equal(laptop.note().gone.length, 1);
  await assert.rejects(laptop.as(() => laptop.sync.enableSync()), { code: "chat_store_unavailable" });
  an.before = () => null;
  for (const device of [laptop, phone]) await device.round();
  assert.deepEqual(phone.chats(), ["c1"]);
});

test("a clock set back, and a deletion after an edit of a message from a fast clock", async () => {
  const an = newServer();
  an.store = "kho0";
  const device = deviceWith("c1", ["một"]);
  const fast = await browser(an, { device, late: 7 * 3600000 });
  await fast.ask("c1", "giờ sai");
  await fast.round();
  const phone = await browser(an);
  await phone.round();
  const laptop = await browser(an, { device });
  await laptop.ask("c1", "sau khi sửa giờ");
  assert.ok(laptop.said("sau khi sửa giờ").savedAt > device.stores.conversations.get("c1").sync.at);
  await phone.as(() => phone.store.deleteConversation("c1"));
  await phone.round();
  for (const one of [laptop, phone]) await one.round();
  assert.ok(phone.contents().includes("sau khi sửa giờ") && laptop.contents().includes("sau khi sửa giờ"));
  // The laptop edits what came with a time of the future; both have it, so a deletion there is one here.
  await laptop.edit(laptop.said("giờ sai").id, "sửa ở máy tính");
  await laptop.round();
  await phone.round();
  await phone.as(() => phone.store.deleteConversation("c1"));
  await phone.round();
  for (const one of [laptop, phone]) await one.round();
  assert.deepEqual([laptop.chats(), phone.chats()], [[], []]);
});

test("an edit during an exchange goes with the next round, whatever the clocks say", async () => {
  for (const deleted of [false, true]) {
    const { an, laptop, phone } = await shared();
    // A message with a time of the future is sent, while another one is edited at the time of now.
    await phone.as(() => phone.store.saveMessages([{ ...phone.device.stores.messages.get("c1-a2"), content: "từ mai" }]));
    phone.device.stores.messages.get("c1-a2").savedAt = realNow() + 3600000;
    await phone.round();
    await laptop.round();
    await laptop.edit("c1-a2", "sửa tiếp");
    an.before = (target, body) => {
      if (target !== "/chats/messages") return null;
      an.before = () => null;
      return laptop.store.saveMessages([{ ...laptop.device.stores.messages.get("c1-q1"), content: "sửa giữa chừng" }]).then(() => an.answer(target, body));
    };
    await laptop.round();
    if (deleted) {
      // The phone deletes the chat before it hears of the second edit: that one is not lost.
      await phone.round();
      await phone.as(() => phone.store.deleteConversation("c1"));
      await phone.round();
    }
    for (const device of [laptop, phone]) await device.round();
    assert.ok(phone.contents().includes("sửa giữa chừng") && phone.contents().includes("sửa tiếp"));
  }
});
