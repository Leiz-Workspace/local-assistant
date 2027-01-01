// The sidebar search in the text of the chats, and the request to keep the storage.
// Run: node --test tests/test_aevra_chat_search.mjs
import test from "node:test";
import assert from "node:assert/strict";

import { byClass, byTag, find } from "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const { createSidebar } = await import(`${AEVRA}/ui/sidebar.js`);
const store = await import(`${AEVRA}/store.js`);
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function collect(query, ids, signal) {
  const out = [];
  for await (const id of store.searchMessages(query, ids, signal)) out.push(id);
  return out;
}
const row = (convId, role, content) => ({ id: `${convId}-${role}`, convId, role, content, parent: null, children: [] });

test("questions and answers are searched without diacritics, in the given order", async () => {
  await store.saveMessages([row("c1", "user", "Tiền điện tháng này"), row("c2", "assistant", "Đơn giá TIEN  DIEN mới"), row("c3", "user", "thời tiết"), row("c4", "user", undefined)]);
  assert.deepEqual(await collect("tiền điện", ["c2", "c3", "c4", "c1", "missing"]), ["c2", "c1"]);
  assert.deepEqual(await collect("  ", ["c1"]), []);
});

test("a search over several hundred chats leaves the page its turn, and stops when asked", async () => {
  const ids = Array.from({ length: 300 }, (_, index) => `many${index}`);
  await store.saveMessages(ids.map((id) => row(id, "user", "một câu dài ".repeat(50))));
  let ticks = 0;
  const timer = setInterval(() => { ticks += 1; }, 1);
  assert.equal((await collect("cau dai", ids)).length, 300);
  clearInterval(timer);
  assert.ok(ticks > 20, String(ticks));
  const stop = new AbortController();
  const found = [];
  for await (const id of store.searchMessages("cau dai", ids, stop.signal)) {
    found.push(id);
    if (found.length === 3) stop.abort();
  }
  assert.equal(found.length, 3);
});

function sidebarWith(searchMessages) {
  const sidebar = createSidebar({ searchMessages });
  sidebar.render({ projects: [], conversations: [{ id: "c1", title: "Tiền điện", updatedAt: 3 }, { id: "c2", title: "Hóa đơn", updatedAt: 2 }, { id: "c3", title: "Thơ", updatedAt: 1 }], activeId: null, panel: null, streamingIds: new Set() });
  sidebar.openSearch?.();
  const input = byTag(sidebar.node, "input")[0];
  return {
    type: (text) => { input.value = text; input.dispatch("input"); },
    text: () => sidebar.node.textContent,
    headings: () => byClass(sidebar.node, "nav-heading").map((node) => node.textContent),
  };
}

test("titles match at once, texts follow, and a newer query drops the older one", async () => {
  const asked = [];
  const view = sidebarWith(async function* (query, ids, signal) {
    asked.push([query, ids]);
    await wait(query === "tien" ? 60 : 5);
    if (!signal.aborted) yield query === "tien" ? "c2" : "c3";
  });
  view.type("tien");
  assert.match(view.text(), /Tiền điện/);
  assert.doesNotMatch(view.text(), /Hóa đơn/);
  await wait(270);
  // The chats whose title matches are not read; this run is replaced before it yields.
  assert.deepEqual(asked, [["tien", ["c2", "c3"]]]);
  view.type("trang");
  await wait(330);
  assert.match(view.text(), /Có trong nội dung/);
  assert.match(view.text(), /Thơ/);
  assert.doesNotMatch(view.text(), /Hóa đơn/);
  view.type("");
  assert.doesNotMatch(view.text(), /Có trong nội dung/);
});

test("nothing found, a failed store and one letter each end quietly", async () => {
  let runs = 0;
  const view = sidebarWith(async function* () { runs += 1; throw new Error("quota"); });
  view.type("x");
  await wait(300);
  assert.equal(runs, 0);
  view.type("xyz");
  await wait(300);
  assert.equal(runs, 1);
  assert.doesNotMatch(view.text(), /Đang tìm/);
});

test("the browser is asked once to keep the chats, after a real save, whatever it answers", async () => {
  // A database that holds nothing and accepts writes; a fresh module, because the other one runs in memory.
  const write = () => {
    const transaction = { objectStore: () => ({ put() {}, get() { const request = {}; queueMicrotask(() => request.onsuccess()); return request; } }) };
    setTimeout(() => transaction.oncomplete?.(), 5);
    return transaction;
  };
  globalThis.indexedDB = { open() { const request = { result: { transaction: write } }; queueMicrotask(() => request.onsuccess()); return request; } };
  let asked = 0;
  const persist = () => { asked += 1; return Promise.reject(new Error("no")); };
  Object.defineProperty(globalThis, "navigator", { configurable: true, value: { storage: { persist } } });
  const real = await import(`${AEVRA}/store.js?persist`);
  assert.equal(asked, 0);
  await real.saveConversation({ id: "c", updatedAt: 1 });
  await real.saveConversation({ id: "c", updatedAt: 2 });
  assert.equal(asked, 1);
  Object.defineProperty(globalThis, "navigator", { configurable: true, value: {} });
  const old = await import(`${AEVRA}/store.js?old`);
  await old.saveConversation({ id: "c", updatedAt: 1 });
});
