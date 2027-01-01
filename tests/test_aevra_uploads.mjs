// Large files in parts: what happens when the connection breaks, the server is busy or restarted, or the user stops.
import assert from "node:assert/strict";
import test from "node:test";

import { byClass, byTag, find } from "./aevra_ui_fake_dom.mjs";
import { deviceWith, newDevice, open, refusal } from "./aevra_page.mjs";

const { connectionLost, sendInParts } = await import("../apps/harness/static/aevra/uploads.js");

const fault = (code, status = 0) => Object.assign(new Error(code), { code, status });
const bytes = new Uint8Array(20).map((_, index) => index);
const file = () => new File([bytes], "họp.m4a");
const answer = { name: "họp.m4a.txt", content: "chữ" };

/** A server that keeps what it got; `faults` maps the number of a request ("part 2") to what goes wrong there. */
function server(faults = {}) {
  const log = [];
  const counts = {};
  const uploads = new Map();
  let got = [];
  const step = (name) => {
    counts[name] = (counts[name] || 0) + 1;
    log.push(name);
    const wrong = faults[`${name} ${counts[name]}`];
    if (typeof wrong === "function") return wrong();
    if (wrong) throw wrong;
    return undefined;
  };
  const client = {
    async start({ name, size }) {
      step("start");
      const id = `u${uploads.size + 1}`;
      uploads.set(id, { name, size });
      got = [];
      return { id, part_bytes: 8 };
    },
    async part(id, offset, blob, onLoaded) {
      const data = [...new Uint8Array(await blob.arrayBuffer())];
      onLoaded?.(data.length);
      if (offset !== got.length) throw fault("upload_offset_invalid", 409);
      const kept = step("part");
      got.push(...(kept === undefined ? data : data.slice(0, kept)));
      if (kept !== undefined) throw fault("network_unavailable");
      return { received: got.length };
    },
    async received() { step("received"); return { received: got.length }; },
    async finish() { return step("finish") || answer; },
    cancel(id) { log.push(`cancel ${id}`); },
  };
  return { client, log, uploads, got: () => got };
}

/** Send a file without real waits; returns the answer or the refusal, the waits and the phases shown. */
async function run(host, options = {}) {
  const waits = [];
  const phases = [];
  const outcome = await sendInParts(options.file || file(), "họp.m4a", host.client, {
    onProgress: ({ phase }) => { if (phases.at(-1) !== phase) phases.push(phase); },
    wait: async (ms) => { waits.push(ms); if (waits.length > 40) throw new Error("no end"); },
    ...options,
  }).catch((error) => error);
  return { outcome, waits, phases };
}

test("a file goes up in parts, and the wait for its reading is asked about until it ends", async () => {
  const host = server({ "finish 1": () => ({ state: "working" }) });
  const { outcome, phases } = await run(host);
  assert.equal(outcome, answer);
  assert.deepEqual(host.got(), [...bytes]);
  assert.deepEqual(host.log, ["start", "part", "part", "part", "finish", "finish"]);
  assert.deepEqual(phases, ["upload", "extract"]);
});

test("a broken connection goes on from what the server has, half parts too, and waits longer each time", async () => {
  // The second part breaks after 3 bytes; then nobody answers for a while.
  const lost = fault("network_unavailable");
  const host = server({ "part 2": () => 3, "received 1": lost, "received 2": lost, "received 3": fault("request_failed", 502), "received 4": lost });
  const { outcome, waits, phases } = await run(host);
  assert.equal(outcome, answer);
  assert.deepEqual(host.got(), [...bytes]);
  assert.equal(host.log.filter((name) => name === "start").length, 1);
  assert.deepEqual(waits, [2000, 2000, 5000, 15000, 15000]);
  assert.deepEqual(phases, ["upload", "reconnect", "upload", "extract"]);
});

test("a busy server is asked again without sending the file anew, and not while CORE is paused", async () => {
  let pause = 3;
  const host = server({ "start 1": fault("attachment_busy", 429), "finish 1": fault("core_paused", 503), "finish 2": fault("inference_busy", 503) });
  const { outcome, waits, phases } = await run(host, { paused: () => pause > 0 && (pause -= 1) >= 0 });
  assert.equal(outcome, answer);
  assert.deepEqual(host.log, ["start", "start", "part", "part", "part", "finish", "finish", "finish"]);
  assert.equal(waits.length, 6);
  assert.deepEqual(phases, ["server", "upload", "extract", "server", "extract", "server", "extract"]);
});

test("a restarted server gets the file once more, and only once", async () => {
  const gone = fault("upload_not_found", 404);
  const again = server({ "part 2": gone });
  assert.equal((await run(again)).outcome, answer);
  assert.deepEqual([again.uploads.size, again.got()], [2, [...bytes]]);
  const never = server({ "part 2": gone, "finish 1": gone });
  assert.equal((await run(never)).outcome.code, "upload_not_found");
});

test("a refusal, and a file that is gone from the machine, end the upload and free the server", async () => {
  const refused = server({ "finish 1": fault("media_too_long", 413) });
  assert.equal((await run(refused)).outcome.code, "media_too_long");
  assert.equal(refused.log.at(-1), "cancel u1");
  // A browser reports a changed file as a broken connection: it must not be tried for ever.
  const host = server({ "part 1": fault("network_unavailable") });
  const changed = { size: 20, slice: () => ({ arrayBuffer: async () => { if (host.log.includes("part")) throw new DOMException("gone", "NotReadableError"); return new ArrayBuffer(8); } }) };
  assert.equal((await run(host, { file: changed })).outcome.code, "upload_file_changed");
  assert.equal(host.log.at(-1), "cancel u1");
  assert.deepEqual([connectionLost(fault("request_failed", 500)), connectionLost(fault("request_failed", 524))], [false, true]);
});

test("stopping while it waits ends it at once and tells the server", async () => {
  const control = new AbortController();
  const host = server({ "part 2": fault("network_unavailable") });
  const running = sendInParts(file(), "họp.m4a", host.client, { signal: control.signal, onProgress: ({ phase }) => { if (phase === "reconnect") setImmediate(() => control.abort()); } });
  await assert.rejects(running, { name: "AbortError" });
  assert.equal(host.log.at(-1), "cancel u1");
});

// --- the whole page ---------------------------------------------------------------------------------

const ID = (number) => `0b0f7a52-3c3e-4c1f-9a43-6f7c1d2e9a1${number}`;
const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const status = () => json({ profile: "core", attachments: { pdf: true, image: true, office: true, text: true, max_upload_bytes: 1e6, part_bytes: 8, media: { extensions: ["m4a"], max_bytes: 1e9, audio_seconds: 7200, video_seconds: 1800 } } });
const heard = (state, done) => ({ total: 9, scanned: 9, read: 3, unreadable: 0, over_limit: 0, state, recording: { minutes: 61, done, frames: 0, seen: 0 } });

/** XMLHttpRequest over the parts of one upload; `parts` collects how many bytes came where. */
function partsOver(parts) {
  globalThis.XMLHttpRequest = class {
    upload = {};
    open(_method, url) { this.url = url; }
    setRequestHeader() {}
    abort() { this.onabort?.(); }
    send(blob) {
      const offset = Number(this.url.split("/").pop());
      parts.push([offset, blob.size]);
      Object.assign(this, { status: 200, responseText: JSON.stringify({ received: offset + blob.size }) });
      queueMicrotask(() => this.onload());
    }
  };
}

test("a question about a recording waits until it is written down, also while a panel is open", async () => {
  const parts = [];
  partsOver(parts);
  let pages = heard("reading", 24);
  const page = await open({ routes: {
    "/status": status,
    "/uploads": () => json({ id: ID(0), part_bytes: 8 }),
    [`/uploads/${ID(0)}/finish`]: () => json({ name: "họp.m4a.txt", content: "đang chép lời", truncated: false, unit: "minute", file_id: ID(1), kept_size: 20, upload_bytes: 20, shrunk_bytes: null, pages: heard("reading", 0) }),
    [`/files/${ID(1)}/pages`]: () => json(pages),
  } });
  page.attach(file());
  await page.settle();
  assert.deepEqual(parts, [[0, 8], [8, 8], [16, 4]]);
  assert.deepEqual(page.calls.find(([target]) => target === "/uploads")[1], { name: "họp.m4a", size: 20, media: "application/octet-stream" });
  assert.deepEqual(page.chips(), ["họp.m4a"]);
  await page.send("tóm tắt cuộc họp");
  assert.equal(page.note(), "Tin nhắn đang chờ, sẽ tự gửi khi Aevra chép lời xong.");
  assert.equal(page.chats.length, 0);
  await page.go("#/panel/connectors");
  await page.settle(260);
  assert.equal(page.chats.length, 0);
  pages = heard("done", 61);
  await page.settle(700);
  assert.equal(page.chats.length, 1);
  assert.equal(page.chats[0].attachments[0].file_id, ID(1));
});

test("Gửi luôn sends the question with what is heard so far, and a full store holds nothing up", async () => {
  partsOver([]);
  const finish = (state) => () => json({ name: "họp.m4a.txt", content: "một phần", truncated: false, unit: "minute", file_id: ID(1), kept_size: 20, pages: heard(state, 24) });
  const routes = (state) => ({ "/status": status, "/uploads": () => json({ id: ID(0), part_bytes: 8 }), [`/uploads/${ID(0)}/finish`]: finish(state), [`/files/${ID(1)}/pages`]: () => json(heard(state, 24)) });
  const page = await open({ routes: routes("waiting") });
  page.attach(file());
  await page.settle();
  await page.send("tóm tắt");
  assert.equal(page.chats.length, 0);
  page.button(/^Gửi luôn$/)[0].click();
  await page.settle();
  assert.equal(page.chats.length, 1);
  const full = await open({ routes: routes("storage_full") });
  full.attach(file());
  await full.settle();
  await full.send("tóm tắt");
  assert.equal(full.chats.length, 1);
});

/** Chats whose first question has files and whose first answer made some; `[sent, made]` by chat. */
function chatsWith(files) {
  const device = newDevice();
  for (const [id, [sent, made]] of Object.entries(files)) {
    deviceWith(id, ["hỏi"], { device });
    device.stores.messages.get(`${id}-q1`).attachments = sent.map((number) => ({ name: `tep-${number}.txt`, content: "chữ", size: 4, fileId: ID(number) }));
    device.stores.messages.get(`${id}-a1`).artifacts = made.map((number) => ({ id: ID(number), name: `ra-${number}.docx`, media_type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document", size: 5, tool: "docx" }));
  }
  return device;
}

test("deleting a chat offers only its own files, off by default, and never one used elsewhere", async () => {
  const device = chatsWith({ a: [[1, 2, 3, 6], [4]], b: [[2], []] });
  device.stores.projects.set("p", { id: "11111111-1111-4111-8111-111111111111", name: "Dự án", instructions: "", fileIds: [ID(3)], createdAt: 1, updatedAt: 1 });
  const removed = [];
  const gone = (path) => () => { removed.push(path); return path.endsWith(ID(4)) ? refusal("artifact_not_found", 404) : json({ removed: true }); };
  // File 6 is no longer on the server, so it is not counted.
  const routes = { "/files": () => json({ items: [1, 2, 3].map((number) => ({ id: ID(number) })) }), "/artifacts": () => json({ items: [{ id: ID(4) }] }), [`/files/${ID(1)}`]: gone(`/files/${ID(1)}`), [`/artifacts/${ID(4)}`]: gone(`/artifacts/${ID(4)}`) };
  const ask = async (page) => {
    find(page.host, (node) => node.attrs["aria-label"] === "Thao tác hội thoại")[0].click();
    find(document.body, (node) => node.tagName === "BUTTON" && /Xóa hội thoại/.test(node.textContent))[0].click();
    await page.settle(120);
    const row = byClass(page.dialog(), "checkbox-row")[0];
    return { row, tick: row && byTag(row, "input")[0] };
  };
  const page = await open({ device, hash: "#/chat/a", routes });
  const { row, tick } = await ask(page);
  assert.match(row.textContent, /Xóa cả 2 tệp chỉ dùng trong hội thoại này/);
  assert.match(page.dialog().textContent, /Chỉ tính các hội thoại và dự án trên trình duyệt này\. Trình duyệt khác có thể vẫn đang dùng tệp đó\./);
  assert.ok(!tick.checked);
  page.dialog().dispatch("submit");
  await page.settle(120);
  assert.deepEqual([device.stores.conversations.has("a"), removed], [false, []]);

  const again = await open({ device: chatsWith({ a: [[1], [4]] }), hash: "#/chat/a", routes });
  (await ask(again)).tick.checked = true;
  again.dialog().dispatch("submit");
  await again.settle(120);
  assert.deepEqual(removed, [`/files/${ID(1)}`, `/artifacts/${ID(4)}`]);
  assert.ok(again.toasts().some((text) => /Đã xóa hội thoại và 2 tệp\./.test(text)));

  // A list that cannot be read offers nothing, and the chat can still be deleted.
  const blind = await open({ device: chatsWith({ a: [[1], []] }), hash: "#/chat/a", routes: { "/files": () => refusal("artifacts_unavailable", 503) } });
  assert.equal((await ask(blind)).row, undefined);
});

test("the list of kept files shows the room, asks before it deletes and shows the list again", async () => {
  const kept = [{ id: ID(1), name: "họp.m4a.txt", size: 2048, last_used_at: "2026-12-30T08:00:00Z" }];
  const page = await open({ routes: {
    "/files": () => json({ items: kept, used_bytes: 3 * 1024 ** 3, quota_bytes: 10 * 1024 ** 3 }),
    [`/files/${ID(1)}`]: () => { kept.length = 0; return json({ removed: true }); },
  } });
  find(page.host, (node) => node.attrs["aria-label"] === "Thêm tệp, skill hoặc system message")[0].click();
  find(document.body, (node) => node.tagName === "BUTTON" && /Tệp đã gửi/.test(node.textContent))[0].click();
  await page.settle();
  const list = page.dialog();
  assert.match(list.textContent, /Đã dùng 3 GB, còn trống 7 GB trong 10 GB/);
  assert.match(list.textContent, /họp\.m4a2 KB · dùng lần cuối/);
  const press = async (answer) => {
    page.button(/^Xóa$/, list)[0].click();
    assert.match(page.dialog().textContent, /Xóa "họp\.m4a" khỏi máy chủ\?/);
    answer(page.dialog());
    await page.settle();
  };
  await press((question) => page.button(/^Hủy$/, question)[0].click());
  assert.equal(kept.length, 1);
  await press((question) => question.dispatch("submit"));
  assert.match(list.textContent, /Chưa có tệp nào được giữ/);
});
