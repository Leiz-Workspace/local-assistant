/**
 * Hold the conversation of script.json with a running app, the way the page does (ADR-255 §5).
 *
 *   node run.mjs --app http://127.0.0.1:7199 --worktree <path> --state <file> --files <folder> \
 *     --token-file <file> --from 1 --to 25 [--preset auto]
 *   node run.mjs … --second     another conversation: keeps this one on the server, waits for its short
 *                               record (call it again after 16 minutes) and asks in new chats
 *
 * `--worktree` names the page whose own modules build, measure and compact every request, so an older
 * version can be measured with the same script. `--files` holds quet12.pdf and what files.py writes. The
 * state is written after every turn and every answer: the next call goes on where the last one stopped.
 * Questions go on a copy of the chat, so asking does not refresh a fact. Only a loopback app is taken.
 */
import { randomUUID } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { parseArgs } from "node:util";
import { SCRIPT } from "./score.mjs";

const RECORD_MS = 16 * 60 * 1000;
const sleep = (ms) => new Promise((done) => setTimeout(done, ms));

/** The address of the app; anything but this machine is refused. */
export function loopback(address) {
  const url = new URL(address);
  if (url.protocol !== "http:" || !["127.0.0.1", "localhost", "[::1]"].includes(url.hostname)) throw new Error("--app must be a loopback address");
  return url.origin;
}

/** Events of a response body as [event, data]. */
async function* events(response) {
  let buffer = "";
  for await (const chunk of response.body.pipeThrough(new TextDecoderStream())) {
    buffer += chunk.replace(/\r\n/g, "\n");
    for (let end; (end = buffer.indexOf("\n\n")) >= 0; buffer = buffer.slice(end + 2)) {
      const lines = buffer.slice(0, end).split("\n");
      const data = lines.filter((line) => line.startsWith("data:")).map((line) => line.slice(5).trim()).join("\n");
      if (data) yield [lines.find((line) => line.startsWith("event:"))?.slice(6).trim() || "", data];
    }
  }
}

/** The product API with a bearer token; a refusal is an Error with the server's code. */
function client(app, token) {
  const failed = (code, status) => Object.assign(new Error(`${code} (${status})`), { code, status });
  const send = async (route, body, headers = { "Content-Type": "application/json" }, options = {}) => {
    const response = await fetch(`${app}/api/v1/harness${route}`, {
      method: body === undefined ? "GET" : "POST",
      headers: { Authorization: `Bearer ${token}`, ...headers },
      body: body === undefined || Buffer.isBuffer(body) ? body : JSON.stringify(body),
      ...options,
    });
    if (response.ok) return response;
    const detail = (await response.json().catch(() => ({}))).detail;
    throw failed(detail?.code || "http_error", response.status);
  };
  const json = async (...args) => (await send(...args)).json();
  return {
    json,
    usage: (body, { signal } = {}) => json("/context/usage", body, undefined, { signal }),
    async compact(body, { signal } = {}) {
      for await (const [event, data] of events(await send("/context/compact", body, undefined, { signal }))) {
        if (event === "error") throw failed(JSON.parse(data).code, 200);
        if (event === "compact") return JSON.parse(data);
      }
      throw failed("compact_unfinished", 200);
    },
    async chat(body) {
      let text = "";
      let context = null;
      for await (const [event, data] of events(await send("/chat/stream", body))) {
        if (data === "[DONE]") return { text, context };
        if (event === "error") throw failed(JSON.parse(data).code, 200);
        if (event === "context") context = JSON.parse(data);
        if (!event) text += JSON.parse(data).choices?.map((choice) => choice.delta?.content || "").join("") || "";
      }
      throw failed("incomplete_completion", 200);
    },
    async attach(folder, name) {
      const data = fs.readFileSync(path.join(folder, name));
      const file = await json("/attachments/extract", data, { "Content-Type": "application/octet-stream", "X-Aevra-Filename": encodeURIComponent(name), "X-Aevra-Pages": "background" });
      // The scan is read in the background; the questions on it come after that.
      while (file.file_id && ["reading", "waiting"].includes((await json(`/files/${file.file_id}/pages`).catch(() => ({}))).state)) await sleep(2000);
      return { id: randomUUID(), name: file.name || name, content: file.content, size: data.length, fileId: file.file_id || null, truncated: file.truncated };
    },
  };
}

/** One question to the app on a path of messages; the answer, with what the page would keep of it. */
async function ask({ page, api, preset }, chat, pathNow, { earlierChats = false } = {}) {
  const { C, H, L } = page;
  const settings = { preset, strategy: "evidence-first" };
  const threshold = C.effectiveThreshold(null, {});
  const attachments = (pathNow.at(-1).attachments || []).map(L.requestAttachment);
  const pictures = C.earlierPictures(pathNow);
  // As envelopeBytes of app.js, which cannot be loaded without a page.
  const envelope = (files) => (files.length ? H.byteSize(files.map(({ name, content }) => ({ name, content }))) : 0) + 2048;
  const files = C.earlierFiles(pathNow, H.MAX_BYTES - envelope([...attachments, ...pictures]));
  const maxBytes = H.MAX_BYTES - envelope([...attachments, ...pictures, ...files]);
  const common = { ...settings, threshold, attachments, conversationId: chat.id, isUuid: () => true, earlierPictures: pictures, earlierFiles: files, conversationArtifactIds: C.conversationArtifactIds(pathNow) };
  const prepared = await C.autoCompactBeforeSend({
    path: pathNow,
    record: chat.record,
    threshold,
    build: (record) => C.requestFor(pathNow, { record, threshold, system: "", maxBytes }),
    body: (request) => C.chatBody(request, common),
    preset,
    conversationId: chat.id,
    convId: chat.id,
    usage: api.usage,
    compact: api.compact,
    save: async () => {},
    newId: randomUUID,
    now: Date.now,
    sleep,
  });
  if (prepared.failed || prepared.usageFailed) throw new Error(`compaction failed: ${prepared.failed || prepared.usageFailed}`);
  const body = C.chatBody(prepared.request, { ...common, turnId: randomUUID(), conversationFileIds: C.conversationFileIds(pathNow), earlierChats });
  const { text, context } = await api.chat(body);
  return { text, context, record: prepared.record, rounds: prepared.rounds, recalled: body.earlier_turns?.length || 0 };
}

/** A message as the page keeps it. */
function message(chat, role, content, extra = {}) {
  const now = Date.now();
  return { id: randomUUID(), convId: chat.id, parent: chat.path.at(-1)?.id ?? null, role, content, status: "done", createdAt: now, savedAt: now, ...extra };
}

/** One turn of the conversation, kept in the state. */
async function turn(run, state, row) {
  const { chat } = state;
  const attachments = row.file ? [await run.api.attach(run.files, row.file)] : [];
  const question = message(chat, "user", row.text, { attachments });
  const got = await ask(run, chat, [...chat.path, question]);
  if (row.capture) {
    const found = new RegExp(row.capture).exec(got.text)?.[1] || got.text.trim();
    state.captured[row.facts[0]] = found.replace(/[.!\s]+$/u, "");
  }
  chat.path.push(question);
  chat.path.push(message(chat, "assistant", got.text));
  chat.record = got.record;
  for (let round = 0; round < got.rounds; round += 1) state.compactions.push(row.turn);
  state.turn = row.turn;
  return got;
}

/** Keep the conversation on the server as the page does. */
async function keep(api, chat) {
  const last = chat.path.at(-1);
  const row = { id: chat.id, title: "Xưởng mộc và việc nhà", createdAt: chat.path[0].createdAt, updatedAt: last.createdAt, savedAt: Date.now(), currNode: last.id };
  const { owner } = await api.json("/chats/list", { start: true });
  const have = chat.path.map((item) => [item.id, item.savedAt]);
  const { rev, want } = await api.json("/chats/merge", { owner, id: chat.id, chat: row, have, gone: [] });
  const wanted = new Set(want);
  let base = rev;
  for (const item of chat.path.filter(({ id }) => wanted.has(id))) base = (await api.json("/chats/messages", { owner, id: chat.id, base, messages: [item] })).rev;
}

async function main() {
  const { values } = parseArgs({ options: { app: { type: "string", default: "http://127.0.0.1:7199" }, worktree: { type: "string" }, state: { type: "string" }, files: { type: "string" }, "token-file": { type: "string" }, from: { type: "string", default: "1" }, to: { type: "string", default: "100" }, preset: { type: "string", default: "auto" }, second: { type: "boolean", default: false } } });
  const app = loopback(values.app);
  const load = (name) => import(pathToFileURL(path.resolve(values.worktree, "apps/harness/static/aevra", name)).href);
  const run = {
    page: { C: await load("context.js"), H: await load("history.js"), L: await load("limits.js") },
    api: client(app, fs.readFileSync(values["token-file"], "utf8").trim()),
    files: values.files,
    preset: values.preset,
  };
  const state = fs.existsSync(values.state) ? JSON.parse(fs.readFileSync(values.state, "utf8")) : { chat: { id: randomUUID(), path: [], record: null }, turn: 0, captured: {}, compactions: [], answers: {}, second: {} };
  const save = () => {
    fs.writeFileSync(`${values.state}.new`, JSON.stringify(state, null, 1), { mode: 0o600 });
    fs.renameSync(`${values.state}.new`, values.state);
  };
  const say = (mark, started, got) => console.log(`${mark} ${((Date.now() - started) / 1000).toFixed(1)}s rounds=${got.rounds} recalled=${got.recalled} chats=${got.context?.earlier_chats?.length || 0}`);

  if (values.second) {
    if (state.turn < SCRIPT.turns.length) throw new Error("the first conversation is not finished");
    if (!state.keptAt) {
      await keep(run.api, state.chat);
      state.keptAt = Date.now();
      save();
    }
    const left = state.keptAt + RECORD_MS - Date.now();
    if (left > 0) return console.log(`kept; call again in ${Math.ceil(left / 60000)} minutes`);
    const rows = [...SCRIPT.second.map(({ fact, text }) => [fact, text]), ...SCRIPT.never.map((text, index) => [`never${index}`, text])];
    for (const [key, text] of rows.filter(([name]) => state.second[name] === undefined)) {
      const started = Date.now();
      const chat = { id: randomUUID(), path: [], record: null };
      const got = await ask(run, chat, [message(chat, "user", text)], { earlierChats: true });
      state.second[key] = got.text;
      save();
      say(`second ${key}`, started, got);
    }
    return undefined;
  }
  if (Number(values.from) > state.turn + 1) throw new Error(`turn ${state.turn + 1} comes next`);
  for (const row of SCRIPT.turns) {
    if (row.turn > Number(values.to)) break;
    if (row.turn > state.turn) {
      const started = Date.now();
      const got = await turn(run, state, row);
      save();
      say(`turn ${row.turn}`, started, got);
    }
    for (const question of SCRIPT.questions.filter(({ after }) => after === row.turn)) {
      const key = `${question.after}/${question.fact}`;
      if (state.answers[key] !== undefined) continue;
      const started = Date.now();
      const got = await ask(run, state.chat, [...state.chat.path, message(state.chat, "user", question.text)]);
      state.answers[key] = got.text;
      save();
      say(`question ${key}`, started, got);
    }
  }
  return undefined;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) await main();
