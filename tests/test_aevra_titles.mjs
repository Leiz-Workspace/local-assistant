// The names of chats and the branches below them, over the real page (ADR-261).
// Run: node --test tests/test_aevra_titles.mjs
import test from "node:test";
import assert from "node:assert/strict";

import { deviceWith, open, refusal, sleep } from "./aevra_page.mjs";
import { byClass } from "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const { chatTrees } = await import(`${AEVRA}/tree.js`);
const { isStandIn, titleFrom, titleRequest } = await import(`${AEVRA}/titles.js`);
const store = await import(`${AEVRA}/store.js`);

const json = (body) => new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
const naming = (title) => ({ "/titles": async () => json({ title }) });
const asked = (page) => page.calls.filter(([target]) => target === "/titles").map(([, body]) => body);
const titles = (page) => page.rows().chats.map((chat) => chat.title);

test("a chat is named after its content once its first answer is there, on either stack", async () => {
  for (const profile of ["core", "unrestricted"]) {
    const status = { profile, attachments: {}, gpu: { exclusive_jobs: true } };
    const page = await open({ routes: { ...naming("Giá thuê kho"), "/status": async () => json(status) } });
    await page.send("chào bạn\ncho mình hỏi giá thuê kho", 150);
    assert.deepEqual(asked(page).map((body) => body.messages), [[{ role: "user", content: "chào bạn\ncho mình hỏi giá thuê kho", files: [] }, { role: "assistant", content: "trả lời", files: [] }]]);
    assert.deepEqual([titles(page), page.listed(), page.rows().chats[0].profile], [["Giá thuê kho"], ["Giá thuê kho"], profile]);
    // A named chat is left alone.
    await page.send("còn gì nữa?", 150);
    assert.equal(asked(page).length, 1);
    assert.equal(page.rows().messages.length, 4);
  }
});

test("without a name the first words stay and the next answer asks again", async () => {
  const page = await open({ routes: { "/titles": async () => refusal("inference_busy", 503) } });
  await page.send("giá thuê kho?", 150);
  assert.deepEqual([titles(page), page.toasts()], [["giá thuê kho?"], []]);
  page.routes = naming("Giá thuê kho");
  await page.send("ở Bình Dương", 150);
  assert.deepEqual(asked(page)[1].messages.map((message) => message.content), ["giá thuê kho?", "trả lời", "ở Bình Dương", "trả lời"]);
  assert.deepEqual(titles(page), ["Giá thuê kho"]);
});

test("a chat that only greeted so far keeps its words until it is about something", async () => {
  const page = await open({ routes: naming(null) });
  await page.send("chào bạn", 150);
  assert.deepEqual([titles(page), page.toasts()], [["chào bạn"], []]);
  page.routes = naming("Giá thuê kho");
  await page.send("giá thuê kho?", 150);
  assert.deepEqual([titles(page), asked(page).length], [["Giá thuê kho"], 2]);
});

test("a name typed while the model thinks is kept, and a deleted chat does not come back", async () => {
  for (const end of ["rename", "delete"]) {
    let go;
    const gate = new Promise((resolve) => { go = resolve; });
    const page = await open({ routes: { "/titles": async () => { await gate; return json({ title: "Tên của model" }); } } });
    await page.send("giá thuê kho?", 150);
    const { conversations, messages } = page.device.stores;
    const [chat] = conversations.values();
    if (end === "rename") conversations.set(chat.id, { ...chat, title: "Tên của tôi" });
    else { conversations.clear(); messages.clear(); }
    go();
    await sleep(60);
    assert.deepEqual(titles(page), end === "rename" ? ["Tên của tôi"] : []);
  }
});

test("a message sent while the name comes keeps its place in the chat", async () => {
  let go;
  const gate = new Promise((resolve) => { go = resolve; });
  const page = await open({ routes: { "/titles": async () => { await gate; return json({ title: "Kho" }); } } });
  await page.send("một", 100);
  page.type("hai");
  page.press();
  go();
  await sleep(150);
  const { chats, messages } = page.rows();
  assert.deepEqual([chats[0].title, chats[0].currNode], ["Kho", messages.at(-1).id]);
});

test("only a name nobody gave is a stand-in", () => {
  const nodes = new Map([["q", { id: "q", role: "user", parent: null, content: "/search giá kho\nthêm", createdAt: 1 }]]);
  assert.equal(titleFrom("/search giá kho\nthêm"), "giá kho");
  assert.equal(isStandIn({ title: "giá kho" }, nodes), true);
  assert.equal(isStandIn({ title: "Hội thoại mới" }, new Map()), true);
  assert.equal(isStandIn({ title: "Kho của tôi" }, nodes), false);
  assert.equal(isStandIn({ title: "Nhánh của A" }, nodes), false);
  assert.equal(isStandIn({ title: "Nhánh của A", forkedFrom: "a" }, nodes), true);
});

test("a branch is named after what was said in it, not after what was copied", () => {
  const pair = (n, at) => [{ id: `q${n}`, role: "user", parent: n > 1 ? `a${n - 1}` : null, content: `hỏi ${n}`, createdAt: at, attachments: [{ name: "a.pdf" }] }, { id: `a${n}`, role: "assistant", status: "done", parent: `q${n}`, content: "x".repeat(9000), createdAt: at + 1 }];
  const nodes = new Map([...pair(1, 10), ...pair(2, 20), ...pair(3, 100)].map((row) => [row.id, row]));
  const branch = { id: "b", createdAt: 50, forkedFrom: "a" };
  assert.equal(titleRequest({ ...branch, currNode: "a2" }, nodes, "Kho"), null);
  const request = titleRequest({ ...branch, currNode: "a3" }, nodes, "Kho");
  assert.equal(request.branch_of, "Kho");
  assert.deepEqual(request.messages.map(({ content, files }) => [content.length <= 4000 ? content.slice(0, 5) : "", files]), [["hỏi 3", ["a.pdf"]], ["xxxxx", []]]);
});

const chat = (id, forkedFrom, extra = {}) => ({ id, title: id, ...(forkedFrom ? { forkedFrom } : {}), ...extra });
const shape = (trees) => trees.map(({ conversation, branches }) => (branches.length ? { [conversation.id]: shape(branches) } : conversation.id));

test("branches stand below their chat, which moves up with them", () => {
  assert.deepEqual(shape(chatTrees([chat("new"), chat("b2", "b1"), chat("other"), chat("b1", "a"), chat("a"), chat("c", "a")])), ["new", { a: [{ b1: ["b2"] }, "c"] }, "other"]);
  // A chat that is gone or a pinned branch: the branch stands on its own.
  assert.deepEqual(shape(chatTrees([chat("x", "gone"), chat("p", "a", { pinned: true }), chat("q", "p"), chat("a")])), ["x", { p: ["q"] }, "a"]);
  // Damaged rows lead back to themselves: every chat still shows once.
  assert.deepEqual(shape(chatTrees([chat("c", "a"), chat("a", "b"), chat("b", "a"), chat("s", "s")])), [{ a: ["c"] }, "b", "s"]);
});

test("the sidebar nests a new branch, folds it and remembers that", async () => {
  const kept = new Map();
  globalThis.localStorage = { getItem: (key) => kept.get(key) ?? null, setItem: (key, value) => kept.set(key, value), removeItem: (key) => kept.delete(key) };
  const device = deviceWith("a", ["q1", "q2"], { title: "Kho hàng" });
  deviceWith("z", ["khác"], { title: "Khác", device });
  const page = await open({ device, hash: "#/chat/a", routes: naming("Giá ở Bình Dương") });
  const nested = () => byClass(page.host, "branches").flatMap((list) => byClass(list, "conversation-title").map((node) => node.textContent));
  page.act("branch", 1).click();
  await page.settle(120);
  assert.equal(page.rows().chats.length, 3);
  assert.deepEqual(nested(), ["Nhánh của Kho hàng"]);
  // It is called after its chat until something is said in it.
  assert.deepEqual(asked(page), []);
  await page.send("ở Bình Dương?", 150);
  assert.deepEqual([nested(), asked(page)[0].branch_of], [["Giá ở Bình Dương"], "Kho hàng"]);
  const toggle = () => byClass(page.host, "branch-toggle")[0];
  assert.equal(toggle().attrs["aria-expanded"], "true");
  toggle().click();
  assert.deepEqual([nested(), toggle().attrs["aria-expanded"]], [[], "false"]);
  // Folded by hand it stays so while the list is drawn again, and after a reload elsewhere.
  await page.send("rồi sao?", 150);
  assert.deepEqual(nested(), []);
  const again = await open({ device, hash: "#/chat/z" });
  assert.equal(byClass(again.host, "branches").length, 0);
  // Opening the branch itself shows where it is.
  await again.go(`#/chat/${[...device.stores.conversations.values()].find((row) => row.forkedFrom).id}`);
  assert.equal(byClass(again.host, "branches").length, 1);
});

test("an imported branch stays below its chat, in any order", async () => {
  const row = (id, extra) => ({ id, title: id, messages: [], ...extra });
  await store.importConversations({ format: "aevra-conversations", version: 1, conversations: [row("b", { forkedFrom: "a" }), row("a"), row("c", { forkedFrom: "gone" })] });
  const chats = Object.fromEntries((await store.listConversations()).map((item) => [item.title, item]));
  assert.equal(chats.b.forkedFrom, chats.a.id);
  assert.equal("forkedFrom" in chats.c, false);
  await assert.rejects(store.importConversations({ format: "aevra-conversations", version: 1, conversations: [row("b", { forkedFrom: 3 })] }), /invalid_import/);
});

test("a calculation stays the name of its chat until the user writes words", async () => {
  const sum = "126481294792 + 714234710924 = ?";
  const page = await open({ routes: naming(sum) });
  await page.send(sum, 150);
  assert.deepEqual([titles(page), page.toasts()], [[sum], []]);
  page.routes = naming("Giá thuê kho");
  await page.send("giá thuê kho?", 150);
  assert.deepEqual([titles(page), asked(page).length], [["Giá thuê kho"], 2]);
});
