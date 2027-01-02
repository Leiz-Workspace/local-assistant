// One rule for a turn, over the real page: it is on the device and answered, or nothing of it is left and its
// text is back in a box (ADR-228 §5.5). Run: node --test tests/test_aevra_page_turns.mjs
import test from "node:test";
import assert from "node:assert/strict";

import { VIDEO, deviceWith, failNext, newDevice, open, refusal, sleep, stream } from "./aevra_page.mjs";
import { byClass, find } from "./aevra_ui_fake_dom.mjs";

// The upload that runs; finish() answers it.
let upload = null;
globalThis.XMLHttpRequest = class {
  upload = {};
  status = 0;
  open() {}
  setRequestHeader() {}
  send() { upload = this; }
  abort() { this.onabort?.(); }
  getResponseHeader() { return null; }
};
const PHOTO = { name: "hoa-don.png", type: "image/png", size: 4 };
async function finish(page, wait = 60) {
  Object.assign(upload, { status: 200, responseText: JSON.stringify({ name: PHOTO.name, content: "Tổng 120.000", size: 10 }) });
  upload.onload();
  await page.settle(wait);
}
const textFile = (name, content, ms = 0) => ({ name, type: "text/plain", size: content.length, text: async () => { await sleep(ms); return content; } });
const confirm = async (page) => { page.dialog().dispatch("submit"); await page.settle(); };
const sent = (page) => page.chats.map((body) => body.messages.at(-1).content);
const labelled = (page, label) => find(page.host, (node) => node.attrs["aria-label"] === label);
const contents = (page) => page.rows().messages.map((row) => row.content);
/** An answer that is still being written until `go` is called. */
function held() {
  let go;
  const gate = new Promise((resolve) => { go = resolve; });
  return { go, reply: async () => { await gate; return stream("xong"); } };
}

test("a chat that got a message while the delete dialog was open is not deleted beyond what it said", async () => {
  for (const running of [true, false]) {
    const page = await open({ device: deviceWith("a", ["q1", "q2"]), hash: "#/chat/a" });
    const answer = held();
    page.reply = answer.reply;
    page.attach(PHOTO);
    await page.settle();
    await page.send("tổng?");
    labelled(page, "Xóa")[2].click();
    assert.match(page.dialog().textContent, /Xóa 2 tin nhắn/);
    await finish(page);
    if (!running) { answer.go(); await page.settle(); }
    assert.deepEqual(sent(page), ["tổng?"]);
    await confirm(page);
    assert.match(page.toasts().join(), /chưa xóa/);
    answer.go();
    await page.settle();
    assert.deepEqual(contents(page), ["q1", "đáp q1", "q2", "đáp q2", "tổng?", "xong"]);
    if (running) continue;
    labelled(page, "Xóa")[2].click();
    assert.match(page.dialog().textContent, /Xóa 4 tin nhắn/);
    await confirm(page);
    assert.deepEqual(contents(page), ["q1", "đáp q1"]);
  }
});

test("a message that could not be stored comes back with its files, each removable on its own", async () => {
  const page = await open({ device: deviceWith("a", ["q1"], { title: "Kho hàng" }), hash: "#/chat/a" });
  page.attach(textFile("a.txt", "một"), textFile("b.txt", "hai"));
  await page.settle();
  failNext(page.device, "put", "messages");
  await page.send("so sánh");
  assert.deepEqual([page.box().value, page.chips()], ["so sánh", ["a.txt", "b.txt"]]);
  const toasts = page.toasts().filter((text) => /Kho hàng/.test(text));
  assert.equal(toasts.length, 1);
  assert.match(toasts[0], /đặt lại vào khung soạn.*hết chỗ trống/);
  labelled(page, "Bỏ tệp a.txt")[0].click();
  assert.deepEqual(page.chips(), ["b.txt"]);
  page.press();
  await page.settle();
  assert.deepEqual(page.chats[0].attachments.map((file) => file.name), ["b.txt"]);
  assert.deepEqual(contents(page), ["q1", "đáp q1", "so sánh", "trả lời"]);
});

test("a first message whose storing fails leaves no chat behind, wherever the user is", async () => {
  // The first write makes the chat, the second one stores the turn; either may fail.
  for (const [store, nth] of [["conversations", 1], ["conversations", 2], ["messages", 1]]) {
    for (const away of [false, true]) {
      const page = await open({ device: deviceWith("a", ["q1"]) });
      const arm = () => { let count = 0; page.device.fail = (kind, name) => kind === "put" && name === store && (count += 1) === nth; };
      if (away) {
        await page.pause(true);
        await page.send("câu đầu");
        await page.go("#/chat/a");
        arm();
        await page.pause(false);
      } else {
        arm();
        await page.send("câu đầu");
      }
      assert.match(page.toasts().join(), /tin nhắn trong "Chat mới"; nó đã được đặt lại vào khung soạn/);
      assert.deepEqual([sent(page), page.listed(), page.rows().chats.length, page.rows().messages.length], [[], ["a"], 1, 2]);
      if (away) await page.go("#/");
      assert.deepEqual([page.hash(), page.box().value], ["#/", "câu đầu"]);
      page.press();
      await page.settle();
      assert.deepEqual([sent(page), page.box().value], [["câu đầu"], ""]);
      assert.deepEqual(page.rows().messages.filter((row) => row.convId !== "a").map((row) => [row.content, row.status]), [["câu đầu", undefined], ["trả lời", "done"]]);
    }
  }
});

test("a chat list that cannot be read never stops a turn", async () => {
  for (const nth of [1, 2, 3]) {
    const page = await open();
    let count = 0;
    page.device.fail = (kind, name) => kind === "list" && name === "conversations" && (count += 1) === nth;
    await page.send("câu đầu");
    assert.deepEqual([sent(page), page.box().value, page.toasts()], [["câu đầu"], "", []], String(nth));
    assert.match(page.messages().at(-1).textContent, /trả lời/);
    assert.deepEqual(page.rows().messages.map((row) => row.status), [undefined, "done"]);
  }
  // The new chat is known although the list was never read again: its next message waits and goes.
  const page = await open({ device: deviceWith("a", ["q1"]) });
  page.device.fail = (kind) => kind === "list";
  await page.send("câu đầu");
  await page.pause(true);
  await page.send("câu hai");
  await page.go("#/chat/a");
  await page.pause(false);
  assert.deepEqual(sent(page), ["câu đầu", "câu hai"]);
});

test("Tạo lại and Gửi bản sửa undo themselves when storing fails", async () => {
  for (const store of ["messages", "conversations"]) {
    const page = await open({ device: deviceWith("a", ["q1"], { title: "Kho hàng" }), hash: "#/chat/a" });
    failNext(page.device, "put", store);
    page.act("refresh").click();
    await page.settle();
    assert.match(page.toasts().join(), /Kho hàng.*câu trả lời cũ vẫn còn/);
    assert.match(page.messages().at(-1).textContent, /đáp q1/);
    // The edited text is back in its editor.
    page.act("edit").click();
    page.act("editor").value = "q1 sửa";
    failNext(page.device, "put", store);
    byClass(page.host, "message-editor")[0].dispatch("submit");
    await page.settle();
    assert.equal(page.act("editor").value, "q1 sửa");
    assert.match(page.toasts().at(-1), /Kho hàng.*đặt lại/);
    assert.deepEqual(contents(page), ["q1", "đáp q1"]);
    byClass(page.host, "message-editor")[0].dispatch("submit");
    await page.settle();
    assert.deepEqual(sent(page), ["q1 sửa"]);
    // The next question follows the shown path, after a reload too.
    await page.send("q2");
    const again = await open({ device: page.device, hash: "#/chat/a" });
    assert.match(again.messages().map((node) => node.textContent).join("|"), /q1 sửa.*trả lời.*q2.*trả lời/);
  }
});

test("an answer broken off after some text can be continued and stays in the chat", async () => {
  const page = await open({ device: deviceWith("a", []), hash: "#/chat/a", reply: () => stream("nửa câu trả lời", { cut: true }) });
  await page.send("kể chuyện");
  page.reply = () => stream("phần còn lại");
  page.act("continue").click();
  await page.settle();
  assert.deepEqual(page.chats[1].messages.map((item) => item.content), ["kể chuyện", "nửa câu trả lời", "Viết tiếp câu trả lời trên, từ đúng chỗ dừng."]);
});

test("an answer that cannot be stored is tried again, then the user is told to copy it", async () => {
  for (const times of [1, 9]) {
    const page = await open({ device: deviceWith("a", ["q1"], { title: "Kho hàng" }), hash: "#/chat/a" });
    page.reply = () => { failNext(page.device, "put", "messages", times); return stream("trả lời dài"); };
    await page.send("q2", 600);
    assert.match(page.messages().at(-1).textContent, /trả lời dài/);
    if (times === 1) assert.deepEqual([page.toasts(), page.rows().messages.at(-1).status], [[], "done"]);
    else assert.match(page.toasts().join(), /Không lưu được câu trả lời trong "Kho hàng".*sao chép/);
  }
});

test("a turn the server refuses because CORE is paused waits for CORE and runs once", async () => {
  const page = await open({ device: deviceWith("a", ["q1"]), hash: "#/chat/a" });
  const paused = { enabled: true, mode: "paused", job_kind: "video", jobs: [] };
  page.reply = () => { page.gpu = paused; return refusal("core_paused", 503); };
  await page.send("q2", 400);
  assert.equal(page.chats.length, 1);
  assert.match(page.messages().at(-1).textContent, /model chạy lại/);
  page.reply = () => stream("đáp q2");
  await page.pause(false);
  await page.settle(300);
  assert.deepEqual([page.chats.length, contents(page).at(-1), page.toasts()], [2, "đáp q2", []]);
  // The measurement before a turn meets the pause as well; Stop ends the waiting.
  page.gpu = paused;
  page.routes["/context/usage"] = () => refusal("core_paused", 503);
  page.fire("visibilitychange");
  await page.send("q3", 300);
  page.press();
  await page.settle();
  assert.deepEqual([page.chats.length, page.rows().messages.at(-1).status, page.toasts()], [2, "stopped", []]);
});

test("a message written while an answer waits for CORE waits too, and Enter does not stop that answer", async () => {
  const paused = { enabled: true, mode: "paused", job_kind: "video", jobs: [] };
  const page = await open({ device: deviceWith("a", ["q1"]), hash: "#/chat/a" });
  page.reply = () => { page.gpu = paused; return refusal("core_paused", 503); };
  await page.send("q2", 700);
  assert.match(page.note(), /sẽ chờ và tự gửi/);
  page.type("q3");
  page.box().dispatch("keydown", { key: "Enter", preventDefault() {} });
  assert.match(page.note(), /Tin nhắn đang chờ/);
  page.reply = (body) => stream(`đáp ${body.messages.at(-1).content}`);
  await page.pause(false);
  await page.settle(500);
  assert.deepEqual(contents(page), ["q1", "đáp q1", "q2", "đáp q2", "q3", "đáp q3"]);
  assert.equal(page.box().value, "");
});

test("a chat stays busy until its answer is stored, so nothing works on the copy without it", async () => {
  for (const act of ["waiting", "opened"]) {
    const page = await open({ device: deviceWith("b", ["b1"], { device: deviceWith("a", ["q1"]) }), hash: "#/chat/a" });
    page.reply = () => { failNext(page.device, "put", "messages"); return stream("đáp mới"); };
    page.type("q2");
    page.press();
    await page.settle(act === "waiting" ? 5 : 0);
    if (act === "waiting") {
      page.type("tổng?");
      page.box().dispatch("keydown", { key: "Enter", preventDefault() {} });
    }
    await page.go("#/chat/b");
    await page.go("#/chat/a");
    await page.settle(500);
    const kept = page.rows().messages.filter((row) => row.convId === "a").map((row) => row.content);
    assert.deepEqual(kept.slice(0, 4), ["q1", "đáp q1", "q2", "đáp mới"], act);
    assert.doesNotMatch(page.messages().map((node) => node.textContent).join(" "), /bị dừng trước khi hoàn tất/, act);
    assert.deepEqual(page.toasts(), [], act);
  }
});

test("a file still being read when two drafts are joined finishes in the joined box", async () => {
  const page = await open();
  page.device.delay = 60;
  let count = 0;
  page.device.fail = (kind, name) => kind === "put" && name === "messages" && (count += 1) === 1;
  // The first turn is being stored in its new chat; what is typed meanwhile belongs to that chat.
  await page.send("câu đầu", 90);
  assert.notEqual(page.hash(), "#/");
  let read;
  page.attach({ name: "a.txt", type: "text/plain", size: 5, text: () => new Promise((resolve) => { read = () => resolve("chữ a"); }) });
  await page.go("#/");
  await page.settle(300);
  // The chat went away, so its draft joined the one of Chat mới; only now the file is read.
  assert.deepEqual([page.chips(), page.chats.length], [["a.txt"], 0]);
  read();
  page.device.delay = 0;
  await page.settle();
  page.press();
  await page.settle(300);
  assert.equal(page.chats.length, 1);
  assert.match(JSON.stringify(page.chats[0]), /chữ a/);
});

test("a server that says paused for ever while its state says running ends the turn with the reason", async () => {
  const page = await open({ device: deviceWith("a", ["q1"]), hash: "#/chat/a", reply: () => refusal("core_paused", 503) });
  await page.send("q2", 2500);
  assert.ok(page.chats.length > 1 && page.chats.length < 10, String(page.chats.length));
  assert.equal(page.rows().messages.at(-1).error, "core_paused");
});

test("a message sent while text files are read waits for all of them", async () => {
  const page = await open({ device: deviceWith("a", ["q1"]), hash: "#/chat/a" });
  page.attach(textFile("a.txt", "một", 60), textFile("b.txt", "hai", 60));
  await page.send("tóm tắt", 10);
  assert.deepEqual([page.chips(), sent(page)], [["a.txt", "b.txt"], []]);
  assert.match(page.note(), /đọc xong tệp/);
  await page.settle(250);
  assert.deepEqual(page.chats.map((body) => body.attachments.map((file) => [file.name, file.content])), [[["a.txt", "một"], ["b.txt", "hai"]]]);
  // One that cannot be read leaves the message in the box and says so.
  page.attach(textFile("c.txt", "\u0000", 30));
  await page.send("còn tệp này?", 150);
  assert.deepEqual([sent(page).length, page.box().value, page.chips(), page.note()], [1, "còn tệp này?", [], ""]);
  assert.match(page.toasts().join(), /c\.txt: không đọc được.*Chưa gửi tin nhắn|Chưa gửi tin nhắn.*c\.txt: không đọc được/);
});

const CLIP = "cái clip hôm qua hay không";
const LOST = { "/generations/wish": () => refusal("session_required", 401), "/ui/session/bootstrap": () => refusal("session_required", 401) };
async function reconnect(page) {
  page.routes = {};
  page.button(/Kết nối lại/)[0].click();
  await page.settle(300);
}

test("a message whose clip check meets a lost session goes on waiting and goes after Kết nối lại", async () => {
  for (const waited of [true, false]) {
    const page = await open({ device: deviceWith("a", ["q1"]), hash: "#/chat/a", video: VIDEO });
    if (waited) await page.pause(true);
    page.routes = LOST;
    await page.send(CLIP);
    if (waited) await page.pause(false);
    await page.settle();
    assert.match(page.note(), /phiên được kết nối lại/);
    await reconnect(page);
    assert.deepEqual(sent(page), [CLIP]);
  }
});

test("signing out or closing the page ends a clip check, so nothing goes later by itself", async () => {
  for (const leave of [(page) => page.button(/Đăng xuất/)[0].click(), (page) => page.fire("pagehide")]) {
    const page = await open({ device: deviceWith("a", ["q1"]), hash: "#/chat/a", video: VIDEO });
    page.routes = { "/generations/wish": async () => { await sleep(100); return new Response('{"clip":null}', { status: 200 }); } };
    await page.send(CLIP);
    leave(page);
    await page.settle(200);
    if (page.button(/Kết nối lại/).length) await reconnect(page);
    await page.settle(200);
    assert.deepEqual([sent(page), page.box().value], [[], CLIP]);
  }
});

test("a message in the clip check still goes when another chat is opened", async () => {
  const page = await open({ device: deviceWith("b", ["b1"], { device: deviceWith("a", ["q1"]) }), hash: "#/chat/a", video: VIDEO });
  page.routes = { "/generations/wish": async () => { await sleep(80); return new Response('{"clip":null}', { status: 200 }); } };
  await page.send(CLIP, 10);
  await page.go("#/chat/b");
  await page.settle(300);
  assert.deepEqual(sent(page), [CLIP]);
  assert.equal(page.rows().messages.find((row) => row.content === CLIP).convId, "a");
});

test("a waiting message that goes elsewhere leaves the clip check of Chat mới running", async () => {
  const page = await open({ device: deviceWith("a", ["q1"]), hash: "#/chat/a", video: VIDEO });
  page.attach(PHOTO);
  await page.settle();
  await page.send("tổng?");
  await page.go("#/");
  page.routes = { "/generations/wish": async () => { await sleep(300); return new Response('{"clip":null}', { status: 200 }); } };
  await page.send(CLIP, 10);
  await finish(page, 120);
  assert.deepEqual(sent(page), ["tổng?"]);
  assert.equal(labelled(page, "Dừng tạo câu trả lời").length, 1);
  await page.settle(400);
  assert.deepEqual(sent(page), ["tổng?", CLIP]);
});

test("a chat deleted while its message is being stored stays deleted and nothing is sent", async () => {
  const page = await open({ device: deviceWith("a", ["q1"]), hash: "#/chat/a" });
  await page.pause(true);
  await page.send("câu chờ");
  labelled(page, "Thao tác hội thoại")[0].click();
  find(document.body, (node) => node.tagName === "BUTTON" && /Xóa hội thoại/.test(node.textContent))[0].click();
  page.device.delay = 150;
  page.gpu = { enabled: true, mode: "shared", jobs: [] };
  while (page.box().value) await sleep(5);
  await confirm(page);
  await page.settle(500);
  assert.deepEqual([sent(page), page.rows(), page.listed()], [[], { chats: [], messages: [] }, []]);
  assert.match(page.toasts().join(), /tin nhắn.*vì hội thoại của nó đã bị xóa/);
});

test("the messages of several chats that go at once are measured one after another", async () => {
  const device = newDevice();
  for (const id of ["a", "b", "c", "d", "e"]) deviceWith(id, [`${id}1`], { device });
  const page = await open({ device, hash: "#/chat/a" });
  // The server keeps one measurement per owner and gives up the older one (context_routes.py).
  let running = null;
  let superseded = 0;
  page.routes["/context/usage"] = async () => {
    if (running) running.replaced = true;
    const mine = running = {};
    await sleep(100);
    if (running === mine) running = null;
    if (mine.replaced) { superseded += 1; return refusal("context_usage_superseded", 409); }
    return new Response(JSON.stringify({ input_tokens: 1, untrimmed_tokens: 1, input_limit: 9, auto_compact: { ratio: 0.8, trigger_tokens: 1e9 } }), { status: 200 });
  };
  await page.pause(true);
  for (const id of ["a", "b", "c", "d", "e"]) { await page.go(`#/chat/${id}`); await page.send(`câu ${id}`); }
  await page.pause(false);
  await page.settle(900);
  assert.deepEqual([sent(page).sort(), superseded, page.toasts()], [["câu a", "câu b", "câu c", "câu d", "câu e"], 0, []]);
});

test("a project keeps its files and instructions when one part of it is changed", async () => {
  const project = { id: "p1", name: "Dự án A", createdAt: 1, instructions: "Trả lời ngắn.", fileIds: ["0f8fad5b-d9cb-469f-a165-000000000001"] };
  const device = newDevice();
  device.stores.projects.set("p1", project);
  const page = await open({ hash: "#/project/p1", device });
  const fill = async (label, value) => {
    [document.body, page.host].flatMap((root) => find(root, (node) => node.tagName === "BUTTON" && label.test(node.textContent)))[0].click();
    await page.settle();
    const field = find(page.dialog(), (node) => ["INPUT", "TEXTAREA"].includes(node.tagName))[0];
    field.value = value;
    page.dialog().dispatch("submit");
    await page.settle();
  };
  labelled(page, "Thao tác với dự án Dự án A")[0].click();
  await fill(/Đổi tên/, "Dự án B");
  assert.deepEqual(page.device.stores.projects.get("p1"), { ...project, name: "Dự án B" });
  await fill(/Hướng dẫn dự án/, "Trả lời kỹ.");
  assert.deepEqual(page.device.stores.projects.get("p1"), { ...project, name: "Dự án B", instructions: "Trả lời kỹ." });
});

test("the project of a new chat survives a failed first try", async () => {
  const device = newDevice();
  device.stores.projects.set("p1", { id: "p1", name: "Dự án A", createdAt: 1 });
  for (const nth of [1, 2]) {
    device.stores.conversations.clear();
    device.stores.messages.clear();
    const page = await open({ device, hash: "#/project/p1" });
    page.button(/Chat mới trong dự án/)[0].click();
    await page.settle();
    let count = 0;
    device.fail = (kind, name) => kind === "put" && name === "conversations" && (count += 1) === nth;
    await page.send("câu đầu");
    page.press();
    await page.settle();
    assert.deepEqual(page.rows().chats.map((row) => row.projectId), ["p1"]);
  }
});

test("a waiting message goes when the answer before it ends behind an open panel", async () => {
  const page = await open({ device: deviceWith("a", ["q1"]), hash: "#/chat/a" });
  const answer = held();
  page.reply = answer.reply;
  page.attach(PHOTO);
  await page.settle();
  await page.send("tổng?");
  page.act("refresh").click();
  await page.settle();
  await page.go("#/panel/artifacts");
  answer.go();
  await finish(page, 300);
  assert.deepEqual([sent(page), page.hash()], [["q1", "tổng?"], "#/panel/artifacts"]);
});

test("the clip form stays open with its values while the chat is busy", async () => {
  const device = deviceWith("a", ["q1"]);
  Object.assign(device.stores.messages.get("a-a1"), { content: "", video: { id: "123e4567-e89b-42d3-a456-426614174000", state: "failed", width: 832, height: 480, seconds: 5 } });
  device.stores.messages.get("a-q1").content = "/video mèo chạy";
  const page = await open({ device, hash: "#/chat/a", video: VIDEO });
  const answer = held();
  page.reply = answer.reply;
  page.attach(PHOTO);
  await page.settle();
  await page.send("tổng?");
  page.button(/^Tạo lại$/)[0].click();
  await page.settle();
  assert.match(page.dialog().textContent, /Tạo video/);
  await finish(page);
  const made = () => page.calls.filter(([url]) => url === "/generations").length;
  const prompt = () => find(page.dialog(), (node) => node.tagName === "TEXTAREA")[0].value;
  await confirm(page);
  assert.deepEqual([made(), prompt()], [0, "mèo chạy"]);
  assert.match(page.dialog().textContent, /Đợi câu trả lời hiện tại xong/);
  answer.go();
  await page.settle(200);
  await confirm(page);
  assert.equal(made(), 1);
});

test("a clip whose turn cannot be stored is cancelled and leaves nothing in the chat", async () => {
  for (const hash of ["#/chat/a", "#/"]) {
    const id = crypto.randomUUID();
    const page = await open({ device: deviceWith("a", ["q1"]), hash, video: VIDEO });
    page.routes["/generations"] = () => new Response(JSON.stringify({ id, state: "created", kind: "video" }), { status: 200 });
    await page.send("/video mèo chạy");
    let count = 0;
    page.device.fail = (kind, name) => kind === "put" && name === "messages" && (count += 1) === 1;
    await confirm(page);
    assert.equal(count, 1);
    assert.match(page.toasts().join(), /Chưa tạo video.*hết chỗ trống/);
    assert.equal(page.calls.filter(([url]) => url === `/generations/${id}/cancel`).length, 1);
    assert.deepEqual([contents(page), page.listed(), page.hash(), page.box().value], [["q1", "đáp q1"], ["a"], hash, "/video mèo chạy"]);
    // The next try starts from the same place.
    page.press();
    await page.settle();
    await confirm(page);
    assert.deepEqual([contents(page).slice(2), page.box().value], [["/video mèo chạy", ""], ""]);
    assert.equal(page.rows().messages[2].parent, hash === "#/" ? null : "a-a1");
  }
});

test("the page asks before it is closed while a message waits", async () => {
  const page = await open({ device: deviceWith("a", ["q1"]), hash: "#/chat/a" });
  assert.equal(page.fire("beforeunload").prevented, false);
  await page.pause(true);
  await page.send("câu chờ");
  await page.go("#/");
  assert.equal(page.fire("beforeunload").prevented, true);
  await page.pause(false);
  assert.deepEqual(sent(page), ["câu chờ"]);
  assert.equal(page.fire("beforeunload").prevented, false);
});

test("the desktop app, which shows no such question itself, asks in the page and can still be closed", async () => {
  const page = await open({ device: deviceWith("a", ["q1"]), hash: "#/chat/a", desktop: { openArtifact() {} } });
  await page.pause(true);
  await page.send("câu chờ");
  assert.equal(page.fire("beforeunload").prevented, true);
  page.fire("beforeunload");
  await page.settle();
  assert.equal(byClass(document.body, "dialog").length, 1);
  await confirm(page);
  assert.equal(page.closed, 1);
  assert.equal(page.fire("beforeunload").prevented, false);
});

test("a chat whose row is behind its messages opens at their end, and the next question knows them", async () => {
  // Another device went on with the chat; then this one, which had not heard of it, gave it a pin.
  const device = deviceWith("c1", ["một", "hai", "ba"]);
  device.stores.conversations.get("c1").currNode = "c1-a2";
  const page = await open({ device, hash: "#/chat/c1" });
  assert.match(page.messages().at(-1).textContent, /đáp ba/);
  await page.send("bốn");
  assert.ok(page.chats[0].messages.some((message) => message.content === "đáp ba"));
  assert.equal(page.rows().messages.find((row) => row.content === "bốn").parent, "c1-a3");
});

test("a title, pin or project changed in another tab survives the next question here", async () => {
  const heard = [];
  globalThis.BroadcastChannel = class { postMessage() {} addEventListener(_name, run) { heard.push(run); } removeEventListener() {} };
  const device = deviceWith("c1", ["một"]);
  Object.assign(device.stores.conversations.get("c1"), { projectId: "p1" });
  const page = await open({ device, hash: "#/chat/c1" });
  globalThis.BroadcastChannel = undefined;
  const { projectId: _projectId, ...row } = device.stores.conversations.get("c1");
  device.stores.conversations.set("c1", { ...row, title: "Tên mới", pinned: true });
  heard.forEach((run) => run({ data: "changed" }));
  await page.settle();
  await page.send("hỏi tiếp ở tab cũ");
  const { title, pinned, ...rest } = page.rows().chats[0];
  assert.deepEqual([title, pinned, "projectId" in rest], ["Tên mới", true, false]);
});

test("an answer without a count of tokens leaves the last count on the ring", async () => {
  const frames = [{ input_tokens: 12000, input_limit: 32000 }, {}];
  const reply = async () => new Response(`event: context\ndata: ${JSON.stringify(frames.shift())}\n\n${await stream("xong").text()}`, { status: 200, headers: { "Content-Type": "text/event-stream" } });
  const page = await open({ device: deviceWith("c1", ["một"]), hash: "#/chat/c1", reply });
  await page.send("hai");
  await page.send("ba");
  const [first, second] = page.rows().messages.filter((row) => row.role === "assistant").slice(-2);
  assert.equal(first.context.input_tokens, 12000);
  assert.equal(second.context, undefined);
});
