// The Artifacts panel over the real page: the files Aevra made in the open conversation.
// Run: node --test tests/test_aevra_artifacts_panel.mjs
import test from "node:test";
import assert from "node:assert/strict";

import { deviceWith, open, refusal, sleep } from "./aevra_page.mjs";
import { byClass, find } from "./aevra_ui_fake_dom.mjs";
import { madeFiles } from "../apps/harness/static/aevra/ui/artifacts_panel.js";

const DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document";
const id = (digit) => `${String(digit).repeat(8)}-1111-4111-8111-111111111111`;
const file = (digit, name, media = DOCX, size = 2048) => ({ id: id(digit), name, media_type: media, size, tool: "file.create_docx", created_at: "2027-01-02T04:00:00Z" });
const json = (body) => new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
const kept = (...files) => ({ "/artifacts": () => json({ items: files, used_bytes: 1, quota_bytes: 2 }) });
const panel = (page) => byClass(page.host, "card")[0];
const names = (page) => byClass(panel(page), "chip-name").map((node) => node.textContent);

/** Chat "a" with two answers, `files` on the first and `more` on the second. */
function chat(files, more = []) {
  const device = deviceWith("a", ["q1", "q2"]);
  device.stores.messages.get("a-a1").artifacts = files;
  device.stores.messages.get("a-a2").artifacts = more;
  return device;
}

async function openPanel(device, routes) {
  const page = await open({ device, hash: "#/chat/a", routes });
  await page.go("#/panel/artifacts");
  await page.settle();
  return page;
}

test("files are listed once, newest first, with those of another version of an answer", () => {
  const [one, two, three] = [file(1, "a.docx"), file(2, "b.docx"), file(3, "c.docx")];
  const rows = madeFiles([
    { id: "m3", createdAt: 3, artifacts: [one, three] },
    { id: "m1", createdAt: 1, artifacts: [one, null] },
    { id: "q", createdAt: 2 },
    { id: "m2", createdAt: 2, artifacts: [{ ...two, created_at: null }] },
  ]);
  assert.deepEqual(rows.map(({ artifact, messageId }) => [artifact.name, messageId]), [["c.docx", "m3"], ["b.docx", "m2"], ["a.docx", "m1"]]);
  // A file without a time of its own takes that of its answer.
  assert.equal(rows[1].at, new Date(2).toISOString());
  assert.deepEqual(madeFiles([]), []);
});

test("the panel shows the files of the open chat only, with their buttons, picture and player", async () => {
  const files = [file(1, "thông báo.docx"), file(2, "ảnh.png", "image/png"), file(3, "nhạc.mp3", "audio/mpeg")];
  const device = chat([files[0]], files.slice(1));
  deviceWith("b", ["khác"], { device });
  device.stores.messages.get("b-a1").artifacts = [file(4, "khác.docx")];
  const page = await openPanel(device, kept(...files, file(4, "khác.docx")));
  assert.deepEqual(names(page), ["nhạc.mp3", "ảnh.png", "thông báo.docx"]);
  assert.match(panel(page).textContent, /3 tệp, mới nhất ở trên/);
  const count = (act) => panel(page).querySelectorAll(`[data-act="${act}"]`).length;
  assert.deepEqual([count("download"), count("preview"), count("thumbnail"), count(`player-${id(3)}`)], [3, 2, 1, 1]);
  // A preview opens beside the list, on its right as it does beside the chat.
  const areas = byClass(page.host, "workspace")[0].children;
  assert.ok(areas.findIndex((node) => node.id === "preview-panel") > areas.findIndex((node) => node.contains(panel(page))));
  // The chat keeps its own picture: the one in the panel is another element.
  await page.go("#/chat/a");
  assert.equal(byClass(page.host, "messages")[0].querySelectorAll('[data-act="thumbnail"]').length, 1);
  await page.go("#/chat/b");
  await page.go("#/panel/artifacts");
  assert.deepEqual(names(page), ["khác.docx"]);
});

test("a file the server no longer keeps has no buttons; a list that cannot be read calls none gone", async () => {
  const files = [file(1, "còn.docx"), file(2, "mất.docx")];
  const page = await openPanel(chat(files), kept(files[0]));
  assert.deepEqual(names(page), ["còn.docx"]);
  assert.match(panel(page).textContent, /mất\.docx2\.0 KB · không còn trên máy chủ/);
  const failing = await openPanel(chat(files), { "/artifacts": () => refusal("artifact_store_unavailable", 503) });
  assert.deepEqual(names(failing), ["mất.docx", "còn.docx"]);
});

test("without an open chat or without files the panel says so", async () => {
  const bare = await open({ hash: "#/panel/artifacts" });
  assert.match(panel(bare).textContent, /Chưa mở hội thoại nào.*Mở một hội thoại/);
  // An address saved before Runs / Jobs was removed.
  const old = await open({ hash: "#/panel/runs" });
  assert.equal(old.hash(), "#/panel/artifacts");
  assert.match(panel(old).textContent, /Chưa mở hội thoại nào/);
  const empty = await openPanel(chat([]), {});
  assert.match(panel(empty).textContent, /Hội thoại này chưa có tệp nào/);
  assert.equal(empty.calls.some(([target]) => target === "/artifacts"), false);
  // Deleting the open chat from the sidebar leaves nothing of it in the panel, which stays open.
  const page = await openPanel(chat([file(1, "a.docx")]), kept(file(1, "a.docx")));
  assert.deepEqual(names(page), ["a.docx"]);
  const pressed = (root, pattern) => find(root, (node) => node.tagName === "BUTTON" && pattern.test(`${node.attrs["aria-label"] || ""} ${node.textContent}`))[0].click();
  pressed(byClass(page.host, "conversation")[0], /Thao tác/);
  pressed(document.body, /^ Xóa$|Xóa hội thoại/);
  page.dialog().dispatch("submit");
  await page.settle(200);
  assert.deepEqual([page.rows().chats.length, page.hash()], [0, "#/panel/artifacts"]);
  assert.match(panel(page).textContent, /Chưa mở hội thoại nào/);
});

test("a file made while the panel is open appears at once, and is never called gone by an older list", async () => {
  const made = file(5, "mới.docx");
  let go;
  let list;
  const gate = new Promise((resolve) => { go = resolve; });
  const listed = new Promise((resolve) => { list = resolve; });
  const old = file(1, "cũ.docx");
  const page = await open({ device: chat([old]), hash: "#/chat/a", routes: { "/artifacts": async () => { await listed; return json({ items: [old] }); } } });
  page.reply = async () => {
    await gate;
    return new Response(`event: artifact\ndata: ${JSON.stringify(made)}\n\ndata: ${JSON.stringify({ choices: [{ delta: { content: "xong" } }] })}\n\ndata: [DONE]\n\n`, { status: 200, headers: { "Content-Type": "text/event-stream" } });
  };
  await page.send("tạo tệp");
  await page.go("#/panel/artifacts");
  assert.deepEqual(names(page), ["cũ.docx"]);
  go();
  await page.settle(150);
  assert.deepEqual(names(page), ["mới.docx", "cũ.docx"]);
  list();
  await sleep(40);
  assert.deepEqual(names(page), ["mới.docx", "cũ.docx"]);
  assert.equal(page.hash(), "#/panel/artifacts");
});
