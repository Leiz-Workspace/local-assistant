// Answers the server keeps while they are written, over the real page (ADR-259): the page follows them again
// after a lost connection or a reload. Run: node --test tests/test_aevra_turns.mjs
import test from "node:test";
import assert from "node:assert/strict";

import { deviceWith, newDevice, open, refusal, sleep, stream } from "./aevra_page.mjs";
import { byClass, byTag, find } from "./aevra_ui_fake_dom.mjs";

const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const delta = (content) => ({ choices: [{ delta: { content } }] });
const frame = (data, event = null) => `${event ? `event: ${event}\n` : ""}data: ${typeof data === "string" ? data : JSON.stringify(data)}\n\n`;
const DONE = frame("[DONE]");
const LOST = /Mất kết nối, đang nối lại/;
const QUIET = { on: false, kept: false, owner: null, gone: [] };

// One browser for all pages of a test: what localStorage keeps.
const kept = new Map();
globalThis.localStorage = { getItem: (key) => kept.get(key) ?? null, setItem: (key, value) => kept.set(key, String(value)), removeItem: (key) => kept.delete(key) };
test.beforeEach(() => kept.clear());

/** The routes of kept answers as the spec fixes them. `up` false is a server that cannot be reached. */
function newServer(account = "chu-may") {
  const server = { account, up: true, turns: new Map(), open: new Set(), most: 0, posts: [], told: [], streams: [], lists: 0, oldWay: false, saved: true };
  const begin = (turn) => frame({ state: "begin", saved: server.saved, account: turn.account }, "turn");
  const follower = (turn, signal) => new Response(new ReadableStream({
    start(controller) {
      const one = { turn, write: (text) => controller.enqueue(new TextEncoder().encode(text)), end: () => { server.open.delete(one); try { controller.close(); } catch { /* closed already */ } }, cut: () => { server.open.delete(one); try { controller.error(new Error("reset")); } catch { /* closed already */ } } };
      signal.addEventListener("abort", () => { server.open.delete(one); try { controller.error(signal.reason); } catch { /* closed already */ } });
      server.open.add(one);
      server.most = Math.max(server.most, server.open.size);
      if (turn.state === "parked") turn.state = "running";
      // Joined, as the server does for a late follower.
      one.write(begin(turn) + (turn.text ? frame(delta(turn.text)) : "") + turn.frames.join(""));
      if (turn.end) { one.write(turn.end); one.end(); }
    },
  }), { status: 200, headers: { "Content-Type": "text/event-stream" } });
  const followers = (id) => [...server.open].filter((one) => one.turn.id === id);
  server.add = (id, chat, { text = "", state = "running", end = "", owner = server.account } = {}) => server.turns.set(id, { id, chat, account: owner, text, frames: [], state: end ? "finished" : state, end }).get(id);
  server.say = (id, text) => { server.turns.get(id).text += text; followers(id).forEach((one) => one.write(frame(delta(text)))); };
  server.raw = (id, text) => { server.turns.get(id).frames.push(text); followers(id).forEach((one) => one.write(text)); };
  server.finish = (id, end = DONE) => { Object.assign(server.turns.get(id), { end, state: "finished" }); followers(id).forEach((one) => { one.write(end); one.end(); }); };
  /** A new attempt: what was written goes, and followers hear begin again. */
  server.again = (id) => { const turn = server.turns.get(id); Object.assign(turn, { text: "", frames: [] }); followers(id).forEach((one) => one.write(begin(turn))); };
  server.cut = () => [...server.open].forEach((one) => one.cut());
  const offline = () => { throw new TypeError("network"); };
  const checked = (headers, next) => (headers["Aevra-Turn"] === server.account ? next() : refusal("chat_account_changed", 409));
  server.reply = (body, signal, headers) => {
    server.posts.push([body.turn_id, headers["Aevra-Turn"]]);
    if (!server.up) offline();
    if (server.oldWay) return stream("kiểu cũ", { cut: server.oldWay === "cut" });
    // What ended before it did anything is kept for its reason only: the same id starts afresh.
    const before = server.turns.get(body.turn_id);
    const known = before && !(before.end.startsWith("event: error") && !before.text && !before.frames.length);
    return checked(headers, () => follower(known ? before : server.add(body.turn_id, body.conversation_id), signal));
  };
  server.routes = (target, body, signal, headers) => {
    if (!server.up) offline();
    if (target === "/turns") {
      server.lists += 1;
      // A page that asks without end fails its test instead of holding it.
      if (server.lists > 200) offline();
      return json({ account: server.account, turns: [...server.turns.values()].filter((turn) => turn.account === server.account).map((turn) => ({ turn_id: turn.id, conversation_id: turn.chat, state: turn.state })) });
    }
    return checked(headers, () => {
      if (target === "/turns/forget") {
        server.told.push(["forget", ...body.conversation_ids]);
        [...server.turns.values()].filter((turn) => turn.account === server.account && body.conversation_ids.includes(turn.chat)).forEach((turn) => server.drop(turn.id));
        return json({});
      }
      const [, , id, what] = target.split("/");
      if (what === "stream") server.streams.push(id);
      else server.told.push([what, id]);
      const turn = server.turns.get(id);
      if (!turn || turn.account !== server.account) return refusal("turn_not_found", 404);
      if (what === "stream") return follower(turn, signal);
      if (what === "stop") server.drop(id);
      return json({});
    });
  };
  server.drop = (id) => { const gone = followers(id); server.turns.delete(id); gone.forEach((one) => one.end()); };
  return server;
}

const visit = (server, options = {}) => open({ reply: server.reply, turns: server.routes, ...options });
const [CHAT, TURN] = [crypto.randomUUID(), crypto.randomUUID()];
/** A device with a question whose answer a closed page left unfinished. */
function unfinished(chat = CHAT, turn = TURN, { device = newDevice(), account = "chu-may", age = 0, content = "" } = {}) {
  deviceWith(chat, ["hỏi"], { device, title: `chat ${chat.slice(0, 4)}` });
  const { conversations, messages } = device.stores;
  const row = { ...messages.get(`${chat}-a1`), id: turn, status: "streaming", content, createdAt: Date.now() - age, ...(account ? { account } : {}) };
  messages.delete(`${chat}-a1`);
  messages.set(turn, row);
  messages.get(`${chat}-q1`).children = [turn];
  conversations.get(chat).currNode = turn;
  return device;
}
const shown = (page) => page.messages().at(-1).textContent;
const answerOf = (page) => byClass(page.messages().at(-1), "answer")[0]?.innerHTML || "";
const row = (page, id = TURN) => page.device.stores.messages.get(id);
const stopButton = (page) => find(page.host, (node) => node.attrs["aria-label"]?.startsWith("Dừng câu trả lời trong"))[0];
const retry = (page) => byClass(page.host, "message").some((node) => byTag(node, "button").some((button) => button.textContent === "Thử lại"));
/** Ask a question and give its turn id. */
async function asked(page, server, text = "hỏi gì đó") {
  await page.send(text);
  return server.posts.at(-1)[0];
}

test("an answer that is not interrupted is stored once, told as received and keeps no account", async () => {
  const server = newServer();
  const page = await visit(server);
  const id = await asked(page, server);
  assert.deepEqual(server.posts, [[id, "chu-may"]]);
  assert.equal(row(page, id).account, "chu-may");
  server.say(id, "một ");
  server.say(id, "hai");
  server.finish(id);
  await page.settle();
  assert.deepEqual([row(page, id).content, row(page, id).status, "account" in row(page, id)], ["một hai", "done", false]);
  assert.ok(row(page, id).timing.totalMs > 0);
  assert.deepEqual(server.told, [["received", id]]);
});

test("a cut stream is followed again and its text is not doubled; a new attempt starts from empty", async () => {
  const server = newServer();
  const page = await visit(server);
  const id = await asked(page, server);
  server.say(id, "phần đầu ");
  server.cut();
  await page.settle(20);
  assert.match(shown(page), LOST);
  assert.equal(retry(page), false);
  server.say(id, "phần sau");
  await page.settle(200);
  assert.equal(server.posts.length, 1, "the question is asked once");
  assert.equal(server.open.size, 1);
  assert.doesNotMatch(shown(page), LOST);
  // The model was lost: the server writes the answer again.
  server.again(id);
  server.say(id, "viết lại");
  server.finish(id);
  await page.settle();
  assert.deepEqual([row(page, id).content, row(page, id).status], ["viết lại", "done"]);
  assert.equal(row(page, id).timing, undefined, "a stream that came again says nothing about the time");
});

test("an answer that lost the model says that it goes on, also under its text, until it is written again", async () => {
  const server = newServer();
  const page = await visit(server);
  const id = await asked(page, server);
  server.say(id, "nửa câu");
  server.raw(id, frame({ state: "waiting", holder: "core" }, "status"));
  await page.settle(20);
  assert.match(answerOf(page), /nửa câu/);
  assert.match(shown(page), /tự làm tiếp/);
  assert.equal(retry(page), false);
  server.again(id);
  await page.settle(20);
  assert.doesNotMatch(shown(page), /tự làm tiếp|nửa câu/);
  server.say(id, "cả câu");
  server.finish(id, frame({ code: "turn_gave_up" }, "error"));
  await page.settle();
  assert.deepEqual([row(page, id).content, row(page, id).error, "reconnecting" in row(page, id)], ["cả câu", "turn_gave_up", false]);
  assert.match(shown(page), /bị gián đoạn và Aevra không tự làm tiếp/);
  assert.deepEqual(server.told, [["received", id]]);
});

test("what the user took back of the memory stays so when the frames come again", async () => {
  const server = newServer();
  const page = await visit(server);
  const id = await asked(page, server);
  const change = crypto.randomUUID();
  const event = { seq: 1, type: "saved", conversation_id: row(page, id).convId, turn_id: id, change_id: change, origin: "explicit", undoable: true, ops: [{ op: "add", section: "preferences", text: "thích trà" }] };
  server.raw(id, frame(event, "memory"));
  await page.settle(20);
  page.act("memory-undo").click();
  await page.settle(20);
  server.cut();
  await page.settle(200);
  server.say(id, "đáp");
  server.finish(id);
  await page.settle();
  assert.deepEqual(row(page, id).memory.items.map((item) => [item.change_id, item.status]), [[change, "undone"]]);
});

test("steps, files and notes are not doubled either, and a stream that ends without an end is lost", async () => {
  const server = newServer();
  const page = await visit(server);
  const id = await asked(page, server);
  server.raw(id, frame({ id: crypto.randomUUID(), name: "a.docx", size: 5, media_type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document", tool: "file.create_docx", created_at: null }, "artifact"));
  server.raw(id, frame({ name: "search", call_id: "c1", state: "done", label: "x" }, "tool"));
  await page.settle(20);
  [...server.open].forEach((one) => one.end());
  await page.settle(200);
  server.say(id, "xong");
  server.finish(id);
  await page.settle();
  assert.equal(row(page, id).artifacts.length, 1);
  assert.ok((row(page, id).tools || []).length <= 1);
  assert.deepEqual([row(page, id).content, row(page, id).status], ["xong", "done"]);
});

test("a question whose sending was lost is asked again under the same id", async () => {
  const server = newServer();
  const page = await visit(server);
  server.up = false;
  await page.send("hỏi");
  assert.match(shown(page), LOST);
  assert.equal(retry(page), false);
  server.up = true;
  await page.settle(250);
  const ids = new Set(server.posts.map(([id]) => id));
  assert.equal(ids.size, 1);
  assert.ok(server.posts.length > 1);
  const [id] = ids;
  server.say(id, "đáp");
  server.finish(id);
  await page.settle();
  assert.deepEqual([row(page, id).content, page.rows().messages.length], ["đáp", 2]);
});

test("a connection that says nothing for a minute counts as lost", async () => {
  const server = newServer();
  const page = await visit(server);
  const id = await asked(page, server);
  const [silent] = server.open;
  // A comment keeps it open.
  await page.settle(4000);
  silent.write(": ping\n\n");
  await page.settle(4000);
  assert.ok(server.open.has(silent));
  await page.settle(2500);
  assert.equal(server.open.has(silent), false);
  assert.equal(server.open.size, 1);
  server.say(id, "đáp");
  server.finish(id);
  await page.settle();
  assert.equal(row(page, id).content, "đáp");
});

test("a reload in the middle goes on with the answer, in the open chat and in one that is not open", async () => {
  for (const hash of [`#/chat/${CHAT}`, "#/"]) {
    const server = newServer();
    const device = unfinished();
    server.add(TURN, CHAT, { text: "nửa đầu" });
    const page = await visit(server, { device, hash });
    await page.settle(30);
    if (hash === "#/") {
      assert.equal(server.open.size, 0, "a chat that is not on the screen holds no connection");
      assert.ok(stopButton(page));
    } else {
      assert.equal(retry(page), false);
      assert.match(answerOf(page), /nửa đầu/);
    }
    server.say(TURN, " nửa sau");
    server.finish(TURN);
    await page.settle(1700);
    assert.deepEqual([row(page).content, row(page).status], ["nửa đầu nửa sau", "done"]);
    assert.equal(server.posts.length, 0);
    assert.deepEqual(server.told, [["received", TURN]]);
  }
});

test("after a reload without a connection the answer shows that it is being reconnected, not as failed", async () => {
  const server = newServer();
  server.up = false;
  server.add(TURN, CHAT, { text: "đã có" });
  const page = await visit(server, { device: unfinished(), hash: `#/chat/${CHAT}` });
  assert.match(shown(page), LOST);
  assert.equal(retry(page), false);
  assert.equal(row(page).status, "streaming");
  server.up = true;
  // The browser says that the network is back.
  page.fire("online");
  await page.settle(50);
  assert.match(answerOf(page), /đã có/);
  server.finish(TURN);
  await page.settle();
  assert.equal(row(page).content, "đã có");
});

test("an answer the server does not have is shown as interrupted, as before", async () => {
  const server = newServer();
  const page = await visit(server, { device: unfinished(), hash: `#/chat/${CHAT}` });
  await page.settle();
  assert.equal(retry(page), true);
  assert.match(shown(page), /incomplete_completion/);
  // Only shown: another stack, whose server is not running now, may still have it.
  assert.equal(row(page).status, "streaming");
  server.add(TURN, CHAT, { text: "vẫn còn", end: DONE });
  const again = await visit(server, { device: page.device, hash: `#/chat/${CHAT}` });
  await again.settle();
  assert.deepEqual([row(again).content, row(again).status], ["vẫn còn", "done"]);
});

test("an older server without /turns leaves the page as it was", async () => {
  const page = await open({ device: unfinished(), hash: `#/chat/${CHAT}` });
  await page.settle();
  assert.equal(retry(page), true);
  page.reply = (_body, _signal, headers) => { assert.equal(headers["Aevra-Turn"], undefined); return stream("nửa", { cut: true }); };
  await page.send("câu nữa");
  assert.equal(page.chats.length, 1);
  assert.match(shown(page), /incomplete_completion|network_unavailable/);
  const last = page.rows().messages.at(-1);
  assert.deepEqual([last.content, last.status, "account" in last], ["nửa", "error", false]);
  // Nothing else of it is asked for, in the next minute either.
  await page.settle(1700);
  assert.ok(page.calls.filter(([target]) => target.startsWith("/turns")).every(([target]) => target === "/turns"));
  assert.ok(page.calls.filter(([target]) => target === "/turns").length <= 2);
});

test("an answer the server runs the old way is never asked for twice", async () => {
  const server = newServer();
  server.oldWay = "cut";
  const page = await visit(server);
  await page.send("hỏi", 300);
  assert.equal(server.posts.length, 1);
  const last = page.rows().messages.at(-1);
  assert.deepEqual([last.content, last.status], ["kiểu cũ", "error"]);
  server.oldWay = true;
  await page.send("hỏi nữa");
  assert.deepEqual([page.rows().messages.at(-1).content, page.rows().messages.at(-1).status], ["kiểu cũ", "done"]);
});

test("the end another tab stored first stays, whatever this one had", async () => {
  for (const [status, content] of [["done", "bản đủ"], ["stopped", "bản dừng"]]) {
    const server = newServer();
    const device = unfinished();
    server.add(TURN, CHAT, { text: "nửa" });
    const page = await visit(server, { device, hash: `#/chat/${CHAT}` });
    await page.settle(30);
    // The other tab stores its end, and the server drops the turn.
    device.stores.messages.set(TURN, { ...row(page), status, content, account: undefined });
    server.drop(TURN);
    await page.settle(300);
    assert.deepEqual([row(page).content, row(page).status], [content, status]);
    assert.match(answerOf(page), new RegExp(content));
  }
  // The same when both tabs get the whole answer.
  const server = newServer();
  const device = unfinished();
  server.add(TURN, CHAT, { text: "cả hai" });
  const page = await visit(server, { device, hash: `#/chat/${CHAT}` });
  device.stores.messages.set(TURN, { ...row(page), status: "done", content: "đã sửa tay", edited: true });
  server.finish(TURN);
  await page.settle();
  assert.deepEqual([row(page).content, row(page).edited], ["đã sửa tay", true]);
  assert.match(answerOf(page), /đã sửa tay/);
});

test("a broken answer keeps its text when its turn is gone, and another stack may still finish it", async () => {
  const server = newServer();
  const page = await visit(server);
  const id = await asked(page, server);
  server.say(id, "nửa câu");
  await page.settle(20);
  server.drop(id);
  await page.settle(300);
  // No false end on the device: each stack keeps its own answers, and this may be the other one.
  assert.deepEqual([row(page, id).content, row(page, id).status, row(page, id).account], ["nửa câu", "streaming", "chu-may"]);
  assert.equal(retry(page), true);
  assert.match(shown(page), /incomplete_completion/);
  assert.equal(stopButton(page), undefined);
  assert.deepEqual(server.told, []);
  server.add(id, row(page, id).convId, { text: "nửa câu và phần còn lại", end: DONE });
  const again = await visit(server, { device: page.device });
  await again.settle(50);
  assert.deepEqual([row(again, id).content, row(again, id).status], ["nửa câu và phần còn lại", "done"]);
});

test("Stop ends the answer on the device first, then on the server", async () => {
  const server = newServer();
  const page = await visit(server);
  const id = await asked(page, server);
  server.say(id, "đang viết");
  await page.settle(20);
  let at = null;
  const routes = page.turns;
  page.turns = (target, ...rest) => { if (target.endsWith("/stop")) at = row(page, id).status; return routes(target, ...rest); };
  page.press();
  await page.settle();
  assert.equal(at, "stopped");
  assert.deepEqual(server.told, [["stop", id]]);
  assert.deepEqual([row(page, id).content, row(page, id).status], ["đang viết", "stopped"]);
});

test("Stop without a connection is told once it is back, in this page and after a reload", async () => {
  for (const reload of [false, true]) {
    const server = newServer();
    let page = await visit(server);
    const id = await asked(page, server);
    server.up = false;
    server.cut();
    await page.settle(20);
    page.press();
    await page.settle();
    assert.equal(row(page, id).status, "stopped");
    assert.ok(server.turns.has(id));
    server.up = true;
    if (reload) page = await visit(server, { device: page.device });
    await page.settle(reload ? 50 : 1700);
    assert.deepEqual(server.told, [["stop", id]]);
    assert.equal(server.turns.has(id), false);
    // Nothing is left to tell: no further question is asked.
    const { lists } = server;
    await page.settle(1700);
    assert.equal(server.lists, lists);
  }
});

test("another account gets neither the question nor the answer, and its row waits for its owner", async () => {
  const server = newServer("an");
  const page = await visit(server);
  const id = await asked(page, server);
  server.say(id, "của An");
  // Somebody else logs in in another tab; then the connection breaks.
  server.account = "binh";
  server.cut();
  await page.settle(300);
  assert.equal(row(page, id).status, "streaming");
  assert.match(shown(page), /tài khoản khác/);
  assert.equal(retry(page), false);
  assert.equal(server.posts.length, 1);
  // The page of the second person leaves it alone too.
  const other = await visit(server, { device: page.device, hash: page.hash() });
  await other.settle();
  assert.match(shown(other), /tài khoản khác/);
  assert.equal(row(other, id).status, "streaming");
  assert.deepEqual(server.told, []);
  // The first one comes back.
  server.account = "an";
  server.finish(id);
  const back = await visit(server, { device: page.device, hash: page.hash() });
  await back.settle();
  assert.deepEqual([row(back, id).content, row(back, id).status], ["của An", "done"]);
});

test("a question lost on the way never goes again under another account", async () => {
  const server = newServer("an");
  const page = await visit(server);
  server.up = false;
  await page.send("chuyện riêng");
  server.up = true;
  server.account = "binh";
  await page.settle(400);
  assert.ok(server.posts.every(([, account]) => account === "an"));
  assert.equal(server.turns.size, 0);
  assert.equal(page.rows().messages.at(-1).status, "streaming");
  // A question refused at once was never taken: it may be asked again after a look at who is there.
  const fresh = await visit(newServer("an"));
  const second = newServer("binh");
  fresh.reply = second.reply;
  await fresh.send("câu mới");
  assert.match(shown(fresh), /chat_account_changed/);
  assert.equal(fresh.rows().messages.at(-1).status, "error");
});

test("signing out tells the stop before the session ends, and waits for it only a moment", async () => {
  for (const hangs of [false, true]) {
    kept.clear();
    const server = newServer();
    const page = await visit(server);
    await asked(page, server);
    const order = [];
    const routes = page.turns;
    page.turns = (target, ...rest) => {
      if (target.endsWith("/stop")) order.push("stop");
      return hangs && target.endsWith("/stop") ? new Promise(() => {}) : routes(target, ...rest);
    };
    page.routes["/ui/logout"] = () => { order.push("logout"); return json({}); };
    const button = find(page.host, (node) => node.tagName === "BUTTON" && /Đăng xuất/.test(node.attrs["aria-label"] || node.textContent))[0];
    button.click();
    await page.settle(350);
    assert.deepEqual(order, ["stop", "logout"]);
    assert.equal(page.rows().messages.at(-1).status, "stopped");
  }
});

test("a deleted chat takes what the server keeps of it along, also when the server is away", async () => {
  for (const away of [false, true]) {
    const server = newServer();
    const device = unfinished();
    server.add(TURN, CHAT, { text: "x", state: "parked" });
    const foreignTurn = server.add(crypto.randomUUID(), crypto.randomUUID(), { text: "của máy khác" });
    let page = await visit(server, { device });
    await page.settle(30);
    if (away) server.up = false;
    find(page.host, (node) => node.attrs["aria-label"]?.startsWith("Thao tác") && node.parent?.dataset.id === CHAT)[0]?.click();
    const remove = find(document.body, (node) => node.attrs.role === "menuitem" && /Xóa/.test(node.textContent))[0];
    remove.click();
    await page.settle(20);
    page.dialog().dispatch("submit");
    await page.settle(100);
    assert.equal(device.stores.conversations.size, 0);
    if (away) {
      assert.ok(server.turns.has(TURN));
      server.up = true;
      page = await visit(server, { device });
      await page.settle(50);
    }
    assert.equal(server.turns.has(TURN), false);
    assert.ok(server.told.some(([what, chat]) => what === "forget" && chat === CHAT));
    assert.ok(server.turns.has(foreignTurn.id), "a chat of another browser is not touched");
    assert.equal(kept.get("aevra-turns-forget"), undefined);
  }
});

test("more unfinished chats than connections: only the one on the screen holds one, and all end", async () => {
  const server = newServer();
  const device = newDevice();
  const pairs = Array.from({ length: 9 }, () => [crypto.randomUUID(), crypto.randomUUID()]);
  for (const [chat, turn] of pairs) {
    unfinished(chat, turn, { device });
    server.add(turn, chat, { text: `đáp ${turn}` });
  }
  const page = await visit(server, { device, hash: `#/chat/${pairs[0][0]}` });
  await page.settle(100);
  assert.deepEqual([server.open.size, server.most], [1, 1]);
  // Another chat takes the connection over, and comes back to a whole text.
  await page.go(`#/chat/${pairs[1][0]}`);
  await page.settle(50);
  assert.deepEqual([...server.open].map((one) => one.turn.id), [pairs[1][1]]);
  server.say(pairs[0][1], " thêm");
  await page.go(`#/chat/${pairs[0][0]}`);
  await page.settle(50);
  assert.ok(answerOf(page).includes(`đáp ${pairs[0][1]} thêm`));
  assert.equal(server.open.size, 1);
  page.press();
  await page.settle();
  assert.deepEqual(server.told, [["stop", pairs[0][1]]]);
  pairs.slice(1).forEach(([, turn]) => server.finish(turn));
  await page.settle(1900);
  for (const [, turn] of pairs.slice(1)) assert.deepEqual([row(page, turn).content, row(page, turn).status], [`đáp ${turn}`, "done"]);
  assert.ok(server.most <= 2, String(server.most));
  assert.equal(server.open.size, 0);
});

test("an answer goes on while its chat is left, and a server that asks for CORE runs it once more", async () => {
  const server = newServer();
  const page = await visit(server);
  const id = await asked(page, server);
  server.say(id, "một");
  await page.go("#/");
  await page.settle(50);
  assert.equal(server.open.size, 0);
  assert.deepEqual(server.told, []);
  server.say(id, " hai");
  server.finish(id);
  await page.settle(1700);
  assert.deepEqual([row(page, id).content, row(page, id).status], ["một hai", "done"]);
  // CORE is paused after the turn began: the same question waits and is asked again.
  const paused = { enabled: true, mode: "paused", job_kind: "video", jobs: [] };
  await page.send("câu hai", 20);
  const second = server.posts.at(-1)[0];
  page.gpu = paused;
  server.finish(second, frame({ code: "core_paused" }, "error"));
  await page.settle(300);
  assert.equal(server.posts.length, 2);
  await page.pause(false);
  await page.settle(300);
  assert.deepEqual(server.posts.map(([turn]) => turn), [id, second, second]);
  server.say(second, "đáp hai");
  server.finish(second);
  await page.settle();
  assert.equal(row(page, second).content, "đáp hai");
});

test("chat saving holds an unfinished answer back while the server keeps it, and sends its end", async () => {
  const server = newServer();
  const device = unfinished(CHAT, TURN, { age: 2 * 3600000 });
  const turn = server.add(TURN, CHAT, { state: "waiting" });
  kept.set("aevra-chat-sync", JSON.stringify({ ...QUIET, on: true, owner: "chu-may" }));
  const sent = [];
  const routes = {
    "/chats/list": () => json({ owner: "chu-may", on: true, store: "kho", chats: [] }),
    "/chats/merge": (body) => json({ store: "kho", rev: 1, done: false, chat: null, messages: [], gone: [], want: body.have.map(([id]) => id), more: false, gone_at: null }),
    "/chats/messages": (body) => { sent.push(...body.messages); return json({ store: "kho", rev: 2, same: true }); },
  };
  // A second tab, where nobody follows it: the page cannot resume, so only the server's word holds it back.
  const page = await visit(server, { device, routes });
  await page.settle(100);
  assert.deepEqual(sent, []);
  turn.text = "xong rồi";
  server.finish(TURN);
  await page.settle(2600);
  const answer = sent.find((item) => item.id === TURN);
  assert.deepEqual([answer.content, answer.status, "account" in answer], ["xong rồi", "done", false]);
});

test("the sync rule alone: an old unfinished row goes as interrupted only when the server has no turn", async () => {
  for (const keeps of [true, false]) {
    const device = unfinished(CHAT, TURN, { age: 2 * 3600000 });
    kept.set("aevra-chat-sync", JSON.stringify({ ...QUIET, on: true, owner: "chu-may" }));
    const asks = [];
    const sent = [];
    const page = await open({ device, routes: {
      "/chats/list": () => json({ owner: "chu-may", on: true, store: "kho", chats: [] }),
      "/chats/merge": (body) => json({ store: "kho", rev: 1, done: false, chat: null, messages: [], gone: [], want: body.have.map(([id]) => id), more: false, gone_at: null }),
      "/chats/messages": (body) => { sent.push(...body.messages); return json({ store: "kho", rev: 2, same: true }); },
    }, turns: (target) => {
      asks.push(target);
      // While it is asked for the page it is not there; the round of the chats finds it.
      return json({ account: "chu-may", turns: keeps && asks.length > 1 ? [{ turn_id: TURN, conversation_id: CHAT, state: "waiting" }] : [] });
    } });
    await page.settle(150);
    const answer = sent.find((item) => item.id === TURN);
    if (keeps) assert.equal(answer, undefined);
    else assert.deepEqual([answer.status, answer.error, "account" in answer], ["error", "incomplete_completion", false]);
  }
});

/** More unfinished answers to the question of a chat, as reloads before this change left them. */
function leftBehind(device, chat, count, { account = null } = {}) {
  const { messages } = device.stores;
  const base = [...messages.values()].find((message) => message.convId === chat && message.role === "assistant");
  return Array.from({ length: count }, (_, index) => {
    const { account: _account, ...old } = base;
    const id = crypto.randomUUID();
    messages.set(id, { ...old, id, status: "streaming", content: "", createdAt: base.createdAt - 1000 - index, ...(account ? { account } : {}) });
    return id;
  });
}
const busy = (page) => stopButton(page) !== undefined;
const errorFrame = (code) => frame({ code }, "error");
const artifact = (name) => frame({ id: crypto.randomUUID(), name, size: 5, media_type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document", tool: "file.create_docx", created_at: null }, "artifact");

test("any number of unfinished rows the server does not know: asked about once, and the chat is free", async () => {
  for (const account of [null, "chu-may"]) {
    const server = newServer();
    const device = unfinished(CHAT, TURN, { account });
    const old = leftBehind(device, CHAT, 7, { account });
    // One whose question is gone as well.
    device.stores.messages.get(old[0]).parent = crypto.randomUUID();
    const page = await visit(server, { device, hash: `#/chat/${CHAT}` });
    await page.settle(400);
    assert.ok(server.lists <= 3, String(server.lists));
    assert.equal(busy(page), false);
    assert.equal(retry(page), true);
    for (const id of [TURN, ...old]) assert.equal(row(page, id).status, "streaming", "no false end on the device");
    // Opened again it is not held either.
    await page.go("#/");
    const { lists } = server;
    page.go(`#/chat/${CHAT}`);
    await page.settle(15);
    assert.equal(busy(page), false);
    await page.settle(300);
    assert.ok(server.lists <= lists + 1, String(server.lists - lists));
    const id = await asked(page, server, "câu mới");
    server.say(id, "đáp");
    server.finish(id);
    await page.settle();
    assert.deepEqual([row(page, id).content, row(page, id).status, busy(page)], ["đáp", "done", false]);
  }
});

test("a new answer that disappears beside an old unfinished row ends, in the open chat and in one left behind", async () => {
  for (const away of [false, true]) {
    const server = newServer();
    const device = unfinished();
    leftBehind(device, CHAT, 2);
    const page = await visit(server, { device, hash: `#/chat/${CHAT}` });
    await page.settle(100);
    const id = await asked(page, server, "câu mới");
    if (away) await page.go("#/");
    const { lists } = server;
    server.drop(id);
    await page.settle(away ? 1800 : 500);
    assert.ok(server.lists <= lists + 4, String(server.lists - lists));
    assert.equal(busy(page), false);
    assert.equal(row(page, id).status, "streaming");
  }
});

test("a row shown as interrupted goes on once the server names it, also in the same page", async () => {
  const server = newServer();
  const page = await visit(server, { device: unfinished(), hash: `#/chat/${CHAT}` });
  await page.settle(100);
  assert.equal(retry(page), true);
  // Another tab had stored the row before it asked.
  server.add(TURN, CHAT, { text: "đáp" });
  await page.go("#/");
  await page.go(`#/chat/${CHAT}`);
  await page.settle(100);
  assert.match(answerOf(page), /đáp/);
  server.finish(TURN);
  await page.settle();
  assert.deepEqual([row(page).content, row(page).status], ["đáp", "done"]);
});

test("parked answers of chats that are not on the screen are taken up one by one, without holding a connection", async () => {
  const server = newServer();
  const device = newDevice();
  const pairs = Array.from({ length: 4 }, () => [crypto.randomUUID(), crypto.randomUUID()]);
  for (const [chat, turn] of pairs) {
    unfinished(chat, turn, { device });
    server.add(turn, chat, { state: "parked" });
  }
  const page = await visit(server, { device });
  await page.settle(150);
  assert.deepEqual([...server.turns.values()].map((turn) => turn.state), ["running", "running", "running", "running"]);
  assert.deepEqual([server.most, server.open.size], [1, 0]);
  assert.deepEqual([...server.streams].sort(), pairs.map(([, turn]) => turn).sort());
  await page.settle(1700);
  assert.equal(server.streams.length, 4, "an answer that runs is left alone");
  // Parked again later, with the page open: the next round takes it up.
  server.turns.get(pairs[0][1]).state = "parked";
  await page.settle(1700);
  assert.equal(server.turns.get(pairs[0][1]).state, "running");
  assert.equal(server.streams.length, 5);
  for (const [, turn] of pairs) { server.say(turn, "xong"); server.finish(turn); }
  await page.settle(1900);
  for (const [, turn] of pairs) assert.deepEqual([row(page, turn).content, row(page, turn).status], ["xong", "done"]);
  assert.equal(server.most, 1);
});

test("a parked answer that cannot be taken up at once is tried again, and Stop does not wait for it", async () => {
  const server = newServer();
  const device = unfinished();
  server.add(TURN, CHAT, { state: "parked" });
  const page = await visit(server, { device, turns: (target, ...rest) => (target.endsWith("/stream") && !server.streams.length ? (server.streams.push("503"), refusal("busy", 503)) : server.routes(target, ...rest)) });
  await page.settle(1900);
  assert.equal(server.turns.get(TURN).state, "running");
  server.turns.get(TURN).state = "parked";
  page.turns = (target, ...rest) => (target.endsWith("/stream") ? new Promise(() => {}) : server.routes(target, ...rest));
  await page.settle(1600);
  stopButton(page).click();
  await page.settle(300);
  assert.equal(row(page).status, "stopped");
  assert.deepEqual(server.told, [["stop", TURN]]);
});

test("an answer that failed before it began tells its reason in a chat that was left", async () => {
  const server = newServer();
  const page = await visit(server);
  const id = await asked(page, server);
  await page.go("#/");
  server.finish(id, errorFrame("inference_busy"));
  await page.settle(1800);
  assert.deepEqual([row(page, id).status, row(page, id).error], ["error", "inference_busy"]);
  assert.equal(server.posts.length, 1);
  assert.deepEqual(server.told, [["received", id]]);
});

test("a question that met a paused CORE is asked again by itself in a chat that was left, and after a reload", async () => {
  for (const reload of [false, true]) {
    const server = newServer();
    let page = await visit(server);
    const id = await asked(page, server);
    await page.go("#/");
    page.gpu = { enabled: true, mode: "paused", job_kind: "video", jobs: [] };
    if (reload) {
      const { device, gpu } = page;
      server.finish(id, errorFrame("core_paused"));
      page = await visit(server, { device, gpu });
    } else {
      server.finish(id, errorFrame("core_paused"));
    }
    await page.settle(1900);
    assert.equal(row(page, id).status, "streaming");
    assert.ok(busy(page), "it waits for CORE");
    await page.pause(false);
    await page.settle(300);
    assert.ok(server.posts.length > 1);
    assert.ok(server.posts.every(([turn]) => turn === id));
    server.say(id, "đáp");
    server.finish(id);
    await page.settle(1800);
    assert.deepEqual([row(page, id).content, row(page, id).status], ["đáp", "done"]);
  }
});

test("a row of another account beside unknown ones keeps saying whose it is", async () => {
  const server = newServer();
  const device = unfinished();
  const [theirs] = leftBehind(device, CHAT, 1, { account: "binh" });
  const page = await visit(server, { device, hash: `#/chat/${CHAT}` });
  await page.settle(100);
  assert.equal(busy(page), false);
  assert.match(shown(page), /incomplete_completion/);
  device.stores.conversations.get(CHAT).currNode = theirs;
  await page.go("#/");
  await page.go(`#/chat/${CHAT}`);
  await page.settle(50);
  assert.match(shown(page), /tài khoản khác/);
  assert.equal(retry(page), false);
});

test("an unfinished row behind a newer one of another account is settled as well", async () => {
  const server = newServer();
  const device = unfinished(CHAT, TURN, { account: "binh" });
  const [own] = leftBehind(device, CHAT, 1, { account: "chu-may" });
  device.stores.conversations.get(CHAT).currNode = own;
  const page = await visit(server, { device, hash: `#/chat/${CHAT}` });
  await page.settle(300);
  assert.equal(busy(page), false);
  assert.equal(retry(page), true);
  assert.match(shown(page), /incomplete_completion/);
  assert.ok(server.lists <= 4, String(server.lists));
  for (const id of [TURN, own]) assert.equal(row(page, id).status, "streaming");
  assert.deepEqual(server.told, []);
  // One the server has goes on.
  server.add(own, CHAT, { text: "của mình", end: DONE });
  const again = await visit(server, { device, hash: `#/chat/${CHAT}` });
  await again.settle(100);
  assert.deepEqual([row(again, own).content, row(again, own).status, row(again).status], ["của mình", "done", "streaming"]);
});

test("a question that waits for CORE and was answered through another tab is not asked once more", async () => {
  const server = newServer();
  const page = await visit(server);
  const id = await asked(page, server);
  page.gpu = { enabled: true, mode: "paused", job_kind: "video", jobs: [] };
  server.finish(id, errorFrame("core_paused"));
  await page.settle(300);
  const { messages } = page.device.stores;
  messages.set(id, { ...messages.get(id), status: "done", content: "của tab kia", account: undefined });
  await page.pause(false);
  await page.settle(300);
  assert.equal(server.posts.length, 1);
  assert.match(answerOf(page), /của tab kia/);
});

test("a question another tab asked again and finished is not asked once more", async () => {
  const server = newServer();
  const device = unfinished();
  server.add(TURN, CHAT, { end: errorFrame("core_paused") });
  const page = await visit(server, { device, hash: `#/chat/${CHAT}`, turns: (target, ...rest) => {
    // The other tab is done while this one reads why the first try failed.
    if (target.endsWith("/stream")) device.stores.messages.set(TURN, { ...device.stores.messages.get(TURN), status: "done", content: "của tab kia", account: undefined });
    return server.routes(target, ...rest);
  } });
  await page.settle(300);
  assert.equal(server.posts.length, 0);
  assert.match(answerOf(page), /của tab kia/);
  assert.equal(row(page).content, "của tab kia");
});

test("Stop from the sidebar keeps what was written since the chat was left, and after a reload", async () => {
  for (const reload of [false, true]) {
    const server = newServer();
    let page = await visit(server);
    const id = await asked(page, server);
    server.say(id, "câu đầu. ");
    await page.settle(20);
    await page.go("#/");
    server.say(id, "câu hai.");
    server.raw(id, artifact("a.docx"));
    server.raw(id, frame({ step: 1, call_id: "0.0", tool: "web.search", effect: "R" }, "tool_call"));
    if (reload) page = await visit(server, { device: page.device });
    await page.settle(50);
    stopButton(page).click();
    await page.settle(400);
    const stored = row(page, id);
    assert.deepEqual([stored.content, stored.status, stored.artifacts.map((file) => file.name), stored.agentSteps.map((step) => step.tool)], ["câu đầu. câu hai.", "stopped", ["a.docx"], ["web.search"]]);
    assert.deepEqual(server.told, [["stop", id]]);
    assert.equal(server.open.size, 0);
    assert.equal(busy(page), false);
  }
});

test("Stop is not held up by a server that says nothing, and a last look without text takes nothing away", async () => {
  for (const hangs of [true, false]) {
    const server = newServer();
    const page = await visit(server);
    const id = await asked(page, server);
    server.say(id, "câu đầu");
    await page.settle(20);
    await page.go("#/");
    // A new attempt has only begun.
    if (!hangs) server.again(id);
    page.turns = (target, ...rest) => (hangs && target.endsWith("/stream") ? new Promise(() => {}) : server.routes(target, ...rest));
    stopButton(page).click();
    await page.settle(400);
    assert.deepEqual([row(page, id).content, row(page, id).status], ["câu đầu", "stopped"]);
    assert.deepEqual(server.told, [["stop", id]]);
  }
});

test("Stop keeps the longer text when only a beginning of it comes in time", async () => {
  // Cut off after the first part: words, or a step before any word.
  for (const steps of [false, true]) {
    const server = newServer();
    const page = await visit(server);
    const id = await asked(page, server);
    const step = (number) => frame({ step: number, call_id: `${number}.0`, tool: "web.search", effect: "R" }, "tool_call");
    if (steps) [1, 2].forEach((number) => server.raw(id, step(number)));
    else ["một ", "hai"].forEach((part) => server.say(id, part));
    await page.settle(20);
    await page.go("#/");
    page.turns = (target, body, signal, headers) => {
      if (!target.endsWith("/stream")) return server.routes(target, body, signal, headers);
      const first = frame({ state: "begin", saved: true, account: "chu-may" }, "turn") + (steps ? step(1) : frame(delta("một ")));
      return new Response(new ReadableStream({ start(controller) {
        signal.addEventListener("abort", () => controller.error(signal.reason));
        controller.enqueue(new TextEncoder().encode(first));
      } }), { status: 200, headers: { "Content-Type": "text/event-stream" } });
    };
    stopButton(page).click();
    await page.settle(400);
    const stored = row(page, id);
    assert.deepEqual([stored.content, stored.agentSteps?.length ?? 0, stored.status], [steps ? "" : "một hai", steps ? 2 : 0, "stopped"]);
    assert.deepEqual(server.told, [["stop", id]]);
  }
});

test("Stop does not wait for a server that hangs when asked what it keeps", async () => {
  const server = newServer();
  const page = await visit(server, { device: unfinished(CHAT, TURN, { content: "câu đầu" }), hash: `#/chat/${CHAT}`, turns: (target, body, signal, headers) => {
    if (target !== "/turns" && !target.endsWith("/stream")) return server.routes(target, body, signal, headers);
    return new Promise((_, reject) => { signal?.addEventListener("abort", () => reject(signal.reason)); });
  } });
  await page.settle(50);
  assert.equal(busy(page), true);
  stopButton(page).click();
  await page.settle(400);
  assert.equal(busy(page), false);
  assert.deepEqual([row(page).content, row(page).status], ["câu đầu", "stopped"]);
});

test("Stop on an answer that was finished meanwhile keeps it as finished", async () => {
  const server = newServer();
  const page = await visit(server);
  const id = await asked(page, server);
  await page.go("#/");
  server.say(id, "cả câu");
  server.finish(id);
  stopButton(page).click();
  await page.settle(400);
  assert.deepEqual([row(page, id).content, row(page, id).status], ["cả câu", "done"]);
  assert.deepEqual(server.told, [["received", id]]);
});

/** Delete a chat through its menu in the sidebar. */
async function removeChat(page, chat = CHAT) {
  find(page.host, (node) => node.attrs["aria-label"]?.startsWith("Thao tác") && node.parent?.dataset.id === chat)[0].click();
  find(document.body, (node) => node.attrs.role === "menuitem" && /Xóa/.test(node.textContent))[0].click();
  await page.settle(20);
  page.dialog().dispatch("submit");
  await page.settle(100);
}

test("a deletion refused because somebody else logged in is told once its account is back", async () => {
  const server = newServer("an");
  const device = unfinished(CHAT, TURN, { account: "an" });
  server.add(TURN, CHAT, { text: "x" });
  const page = await visit(server, { device });
  await page.settle(50);
  server.account = "binh";
  await removeChat(page);
  await page.settle(1700);
  assert.ok(server.turns.has(TURN));
  assert.match(kept.get("aevra-turns-forget"), /"an"/);
  const { lists } = server;
  await page.settle(1700);
  assert.equal(server.lists, lists, "nothing is asked while the other one is here");
  // The other account's page leaves the note alone.
  await (await visit(server, { device })).settle(100);
  assert.ok(server.turns.has(TURN));
  server.account = "an";
  await (await visit(server, { device })).settle(100);
  assert.equal(server.turns.has(TURN), false);
  assert.equal(kept.get("aevra-turns-forget"), undefined);
});

test("a deletion is noted for the account its unfinished answer names, unknown or another one logged in", async () => {
  for (const away of [true, false]) {
    kept.clear();
    const server = newServer("an");
    const device = unfinished(CHAT, TURN, { account: "an" });
    server.add(TURN, CHAT, { text: "x" });
    server.account = "binh";
    server.up = !away;
    const page = await visit(server, { device });
    await page.settle(50);
    await removeChat(page);
    server.up = true;
    await (await visit(server, { device })).settle(100);
    assert.ok(server.turns.has(TURN));
    server.account = "an";
    await (await visit(server, { device })).settle(100);
    assert.equal(server.turns.has(TURN), false, String(away));
    assert.equal(kept.get("aevra-turns-forget"), undefined);
  }
});

test("the words for an answer that was given up name no cause the server did not tell", async () => {
  for (const code of ["turn_changed", "turn_gave_up"]) {
    const server = newServer();
    const page = await visit(server);
    const id = await asked(page, server);
    server.finish(id, errorFrame(code));
    await page.settle();
    assert.match(shown(page), /bị gián đoạn/);
    assert.match(shown(page), /nếu có/);
    assert.doesNotMatch(shown(page), /cập nhật|hai lần/);
  }
});

test("a followed answer goes on beside an open panel, and the next message goes after it", async () => {
  const server = newServer();
  const device = unfinished();
  server.add(TURN, CHAT, { text: "một" });
  const page = await visit(server, { device, hash: `#/chat/${CHAT}` });
  await page.settle(50);
  await page.go("#/panel/connectors");
  assert.equal(server.open.size, 1, "a panel does not leave the chat");
  server.say(TURN, " hai");
  await page.settle(20);
  await page.go(`#/chat/${CHAT}`);
  assert.match(answerOf(page), /một hai/);
  server.finish(TURN);
  await page.settle();
  assert.equal(row(page).content, "một hai");
  await page.send("/calc 1+1");
  assert.deepEqual(page.chats.at(-1).messages.slice(-3).map((message) => message.content), ["hỏi", "một hai", "/calc 1+1"]);
});

test("the context ring learns the tools after an answer that was followed from the start of the page", async () => {
  const server = newServer();
  const device = unfinished();
  server.add(TURN, CHAT, { text: "một" });
  const page = await visit(server, { device, hash: `#/chat/${CHAT}` });
  await page.settle(400);
  const measured = () => page.calls.filter(([target, body]) => target === "/context/usage" && body.catalog).length;
  assert.equal(measured(), 0);
  server.finish(TURN);
  await page.settle(600);
  assert.equal(measured(), 1);
});
