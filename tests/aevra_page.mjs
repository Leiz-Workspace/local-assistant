// The real app.js over stand-ins: a small DOM, an IndexedDB that can fail and a scripted server.
// open() starts a fresh page (its own copy of every module); a device passed on keeps its chats.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import { FakeEl, byClass, byTag, byText } from "./aevra_ui_fake_dom.mjs";

const SOURCE = fileURLToPath(new URL("../apps/harness/static/aevra", import.meta.url));
const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "aevra-page-"));
process.on("exit", () => fs.rmSync(scratch, { recursive: true, force: true }));
fs.writeFileSync(path.join(scratch, "package.json"), '{"type":"module"}');

const later = globalThis.setTimeout;
export const sleep = (ms) => new Promise((resolve) => later(resolve, ms));
let current = null;
let pages = 0;

// Long waits run ten times faster, and a timer of an earlier page does nothing any more.
for (const [name, stop] of [["setTimeout", "clearTimeout"], ["setInterval", "clearInterval"]]) {
  const real = globalThis[name];
  const cancel = globalThis[stop];
  globalThis[name] = (run, delay = 0, ...rest) => {
    const page = current;
    const timer = real(() => (page === current ? run(...rest) : cancel(timer)), delay >= 500 ? delay / 10 : delay);
    timer.unref?.();
    return timer;
  };
}
FakeEl.prototype.remove = function remove() {
  if (this.parent) this.parent.children = this.parent.children.filter((child) => child !== this);
  this.parent = null;
};
globalThis.BroadcastChannel = undefined;
globalThis.confirm = () => false;

/** Close the page: its timers do nothing any more, as when the next one opens. */
export function closePage() {
  current = null;
}

/** What one browser keeps: its stores, and `fail`, asked before each write or read of a store. */
export function newDevice() {
  const stores = { conversations: new Map(), messages: new Map(), compact: new Map(), projects: new Map() };
  const device = { stores, fail: () => false, delay: 0 };
  const transaction = (names, mode = "readonly") => {
    const list = [].concat(names);
    const writes = [];
    // As in a browser, a transaction lives on while a request of it has not been answered.
    let asked = 0;
    const answer = (value) => {
      const request = { result: undefined };
      asked += 1;
      later(() => { request.result = value; request.onsuccess?.(); later(() => { asked -= 1; }, 0); }, 0);
      return request;
    };
    let error = null;
    let over = false;
    const tx = { abort() { over = true; tx.error = new Error("AbortError"); later(() => tx.onabort?.(), 0); } };
    const refuse = (kind, name) => {
      if (!error && device.fail(kind, name)) error = new DOMException("full", "QuotaExceededError");
    };
    tx.objectStore = (name) => {
      if (!list.includes(name)) throw new Error("NotFoundError");
      const rows = stores[name];
      const all = () => {
        if (!device.fail("list", name)) return answer([...rows.values()].map((row) => structuredClone(row)));
        const request = {};
        later(() => { request.error = new Error("UnknownError"); request.onerror?.(); }, 0);
        return request;
      };
      return {
        put(value) { refuse("put", name); const copy = structuredClone(value); writes.push(() => rows.set(copy.id, copy)); return answer(copy.id); },
        delete(id) { refuse("delete", name); writes.push(() => rows.delete(id)); return answer(); },
        clear() { writes.push(() => rows.clear()); return answer(); },
        get: (id) => answer(structuredClone(rows.get(id))),
        getAll: all,
        index: () => ({ getAll: (key) => answer([...rows.values()].filter((row) => row.convId === key).map((row) => structuredClone(row))) }),
      };
    };
    const finish = () => {
      if (over) return;
      if (asked) return void later(finish, 1);
      if (error) {
        tx.error = error;
        tx.onerror?.();
        return;
      }
      writes.forEach((write) => write());
      tx.oncomplete?.();
    };
    later(finish, mode === "readwrite" ? 3 + device.delay : 3);
    return tx;
  };
  device.open = () => {
    const request = {};
    const db = { objectStoreNames: { contains: () => true }, transaction, close() {} };
    later(() => { request.result = db; request.onsuccess?.(); }, 0);
    return request;
  };
  return device;
}

export const VIDEO = { available: true, reason: "configured", sizes: [[832, 480], [480, 832]], seconds: 5, fps: 16, minutes: 13 };
const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
export const refusal = (code, status) => json({ detail: { code } }, status);
/** A finished stream: the frames, then [DONE]; `cut` breaks the connection instead. */
export function stream(text, { cut = false } = {}) {
  const encoder = new TextEncoder();
  return new Response(new ReadableStream({
    async start(controller) {
      controller.enqueue(encoder.encode(`data: ${JSON.stringify({ choices: [{ delta: { content: text } }] })}\n\n`));
      await sleep(1);
      if (cut) return controller.error(new Error("reset"));
      controller.enqueue(encoder.encode("data: [DONE]\n\n"));
      controller.close();
    },
  }), { status: 200, headers: { "Content-Type": "text/event-stream" } });
}

/** Start the page. `reply(body, signal, headers)` answers /chat/stream, `routes` any other path of the API and `turns(target, body, signal, headers)` those of kept answers; without it the server is an older one. */
export async function open({ device = newDevice(), hash = "#/", video = null, reply = () => stream("trả lời"), routes = {}, turns = null, desktop = null, gpu = { enabled: true, mode: "shared", jobs: [] } } = {}) {
  const host = new FakeEl("div");
  const announcer = new FakeEl("div");
  const listeners = {};
  const on = (event, run) => { (listeners[event] ||= []).push(run); };
  const fire = (event, extra = {}) => {
    const sent = { prevented: false, preventDefault() { sent.prevented = true; }, stopPropagation() {}, ...extra };
    (listeners[event] || []).forEach((run) => run(sent));
    return sent;
  };
  let address = hash;
  const page = { device, host, fire, chats: [], calls: [], gpu, reply, routes, turns, closed: 0 };
  current = page;
  document.body.children = [];
  document.activeElement = document.body;
  document.hidden = false;
  document.addEventListener = on;
  document.getElementById = (id) => ({ app: host, announcer })[id] || null;
  globalThis.addEventListener = on;
  globalThis.close = () => { page.closed += 1; };
  globalThis.aevraDesktop = desktop;
  globalThis.indexedDB = device;
  globalThis.location = {
    hostname: "127.0.0.1",
    get hash() { return address; },
    set hash(value) { address = value; later(() => fire("hashchange"), 0); },
  };
  globalThis.history = { replaceState: (_state, _title, value) => { address = value; } };
  globalThis.fetch = async (url, options = {}) => {
    const target = String(url).replace("/api/v1/harness", "");
    const body = options.body ? JSON.parse(options.body) : null;
    page.calls.push([target, body]);
    if (options.signal?.aborted) throw new DOMException("Aborted", "AbortError");
    const own = page.routes[target];
    if (own) return own(body, options.signal);
    if (target === "/chat/stream") {
      page.chats.push(body);
      return page.reply(body, options.signal, options.headers);
    }
    if (target.startsWith("/turns")) return page.turns ? page.turns(target, body, options.signal, options.headers) : refusal("not_found", 404);
    if (target === "/status") return json({ profile: "core", attachments: { pdf: true, image: true, office: true, max_upload_bytes: 1e6 }, gpu: { exclusive_jobs: true }, ...(video ? { video } : {}) });
    if (target === "/gpu/state") return json(page.gpu);
    if (target === "/context/usage") return json({ input_tokens: 1, untrimmed_tokens: 1, input_limit: 32000, auto_compact: { ratio: 0.8, trigger_tokens: 1e9 } });
    return json({});
  };
  const copy = path.join(scratch, String(++pages));
  fs.cpSync(SOURCE, copy, { recursive: true, filter: (name) => !/\.(png|svg|woff2?|ico|css|webp)$/.test(name) });
  await import(pathToFileURL(path.join(copy, "app.js")));
  await sleep(30);

  const box = () => byTag(byClass(host, "composer")[0], "textarea")[0];
  return Object.assign(page, {
    settle: (ms = 60) => sleep(ms),
    go: async (value) => { location.hash = value; await sleep(40); },
    hash: () => address,
    box,
    type: (text) => { box().value = text; box().dispatch("input"); },
    press: () => byClass(host, "composer")[0].dispatch("submit"),
    send: async (text, wait = 60) => { page.type(text); page.press(); await sleep(wait); },
    chips: () => byClass(byClass(host, "composer")[0], "chip-name").map((node) => node.textContent),
    note: () => { const node = byClass(host, "composer-hold")[0]; return node.hidden ? "" : node.children[0].textContent; },
    toasts: () => byClass(document.body, "toast").map((node) => node.textContent),
    messages: () => byClass(host, "message"),
    act: (name, index = 0) => host.querySelectorAll(`[data-act="${name}"]`)[index],
    button: (label, root = host) => byText(root, "button", label),
    dialog: () => byClass(document.body, "dialog").at(-1) || null,
    listed: () => byClass(host, "conversation-title").map((node) => node.textContent),
    pause: async (paused) => {
      page.gpu = { enabled: true, mode: paused ? "paused" : "shared", job_kind: paused ? "video" : null, jobs: [] };
      // The page asks every five seconds, here every half second.
      await sleep(620);
    },
    attach: (...files) => { const input = byTag(byClass(host, "composer")[0], "input").find((node) => node.attrs.type === "file" || node.type === "file"); input.files = files; input.dispatch("change"); },
    rows: () => ({ chats: [...device.stores.conversations.values()], messages: [...device.stores.messages.values()].sort((a, b) => a.createdAt - b.createdAt) }),
  });
}

/** A device with one chat of answered questions, as an earlier visit left it. */
export function deviceWith(id, questions, { title = id, device = newDevice() } = {}) {
  let parent = null;
  const now = Date.now() - 100000;
  questions.forEach((question, index) => {
    const [ask, answer] = [`${id}-q${index + 1}`, `${id}-a${index + 1}`];
    device.stores.messages.set(ask, { id: ask, convId: id, parent, children: [answer], role: "user", content: question, attachments: [], skill: null, createdAt: now + index * 2 });
    device.stores.messages.set(answer, { id: answer, convId: id, parent: ask, children: [], role: "assistant", content: `đáp ${question}`, reasoning: "", status: "done", createdAt: now + index * 2 + 1 });
    if (parent) device.stores.messages.get(parent).children = [ask];
    parent = answer;
  });
  device.stores.conversations.set(id, { id, title, createdAt: now, updatedAt: now, currNode: parent, pinned: false, preset: "auto", systemPrompt: "", profile: "core" });
  return device;
}

/** Fail the next `times` calls of one kind on one store. */
export function failNext(device, kind, store, times = 1) {
  let left = times;
  device.fail = (asked, name) => asked === kind && name === store && left > 0 && (left -= 1) >= 0;
}
