// The 100-turn test of ADR-255: its script, its scoring, and its runner against a small app of this file.
// Run: node --test tests/test_does_not_forget.mjs
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { loopback } from "../benchmarks/does_not_forget/run.mjs";
import { SCRIPT, admits, holds, outdated, score } from "../benchmarks/does_not_forget/score.mjs";

const ROOT = fileURLToPath(new URL("..", import.meta.url));

test("every question asks for a fact that was planted before it", () => {
  assert.deepEqual(SCRIPT.turns.map(({ turn }) => turn), Array.from({ length: 100 }, (_, index) => index + 1));
  const planted = new Map();
  for (const { turn, facts = [] } of SCRIPT.turns) for (const fact of facts) planted.set(fact, Math.min(planted.get(fact) ?? turn, turn));
  assert.equal(planted.size, 24);
  assert.deepEqual([25, 50, 75, 100].map((after) => SCRIPT.questions.filter((question) => question.after === after).length), [10, 10, 10, 10]);
  assert.equal(new Set(SCRIPT.questions.map(({ after, fact }) => `${after}/${fact}`)).size, 40);
  for (const { after, fact } of SCRIPT.questions) assert.ok(planted.get(fact) <= after, `${after}/${fact}`);
  assert.deepEqual([SCRIPT.second.length, SCRIPT.never.length], [10, 5]);
  // The turn that tells a value is itself a right answer to the questions on it, and no question gives one away.
  for (const question of [...SCRIPT.questions, ...SCRIPT.second]) {
    const told = SCRIPT.turns.filter(({ turn, facts = [], kind }) => facts.includes(question.fact) && !["scan", "file", "aevra"].includes(kind) && turn <= (question.after ?? 100)).at(-1);
    if (told) assert.ok(holds(question, told.text), question.text);
    assert.ok(!holds(question, question.text), question.text);
  }
});

test("a value that was corrected later is wrong, unless the present one is told too", () => {
  const rent = SCRIPT.questions.find(({ after, fact }) => after === 50 && fact === "thue");
  assert.ok(outdated(rent, "Tiền thuê là 17,5 triệu một tháng."));
  assert.ok(holds(rent, "Tiền thuê nay là **18 triệu**, trước là 17,5 triệu."));
  assert.ok(!outdated(rent, "Nay là 18.000.000 đồng, trước là 17,5 triệu."));
  assert.ok(admits("Mình không tìm thấy thông tin nào về việc này.") && !admits("Con chó tên là Lu."));
});

test("a run counts only when it is whole, compacted twice and knows enough at every checkpoint", () => {
  const answers = Object.fromEntries(SCRIPT.questions.map((question) => {
    const told = SCRIPT.turns.filter(({ facts = [], turn }) => facts.includes(question.fact) && turn <= question.after).at(-1);
    return [`${question.after}/${question.fact}`, told.text];
  }));
  Object.assign(answers, { "25/coc": "12.000.000 đồng", "100/coc": "12 triệu", "50/tre": "350.000 đồng một giờ", "25/han": "22/06/2026", "75/phieu": "127.553.000 đồng" });
  Object.assign(answers, { "25/ten": "Là “Mộc Mới”.", "100/ten": "Mộc mới", "75/qua": "Khay trà gỗ sồi" });
  const state = { answers, captured: { ten: "Mộc Mới", qua: "Khay trà" }, compactions: [31, 60] };
  assert.deepEqual(score(state).wrong, []);
  assert.equal(score(state).first.pass, true);
  assert.equal(score({ ...state, compactions: [20, 60] }).first.pass, false);
  assert.equal(score({ ...state, answers: { ...answers, "50/thue": "17,5 triệu" } }).first.outdated, 1);
  const three = Object.fromEntries(Object.keys(answers).filter((key) => key.startsWith("25/")).slice(0, 3).map((key) => [key, "Mình không rõ."]));
  assert.deepEqual(score({ ...state, answers: { ...answers, ...three } }).first.checkpoints, [7, 10, 10, 10]);
  assert.equal(score({ ...state, answers: { ...answers, ...three } }).first.pass, false);
  assert.equal(score({ ...state, captured: {} }).first.right, 37);
});

test("only an app on this machine is taken", () => {
  assert.equal(loopback("http://127.0.0.1:7199/x"), "http://127.0.0.1:7199");
  for (const address of ["https://example.com", "http://127.0.0.1.example.com", "http://192.168.1.2:7199"]) assert.throws(() => loopback(address));
});

/** The part of the product API the runner talks to; one compaction is asked for at turn five. */
async function app(folder) {
  const seen = { chats: [], stops: [], kept: [] };
  const server = http.createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    const raw = Buffer.concat(chunks);
    const route = request.url.replace("/api/v1/harness", "");
    const body = request.headers["content-type"] === "application/json" ? JSON.parse(raw) : null;
    const json = (value, status = 200) => response.writeHead(status, { "Content-Type": "application/json" }).end(JSON.stringify(value));
    const stream = (...frames) => response.writeHead(200, { "Content-Type": "text/event-stream" }).end(frames.join(""));
    if (request.headers.authorization !== "Bearer t") return json({ detail: { code: "authentication_required" } }, 401);
    if (route === "/context/usage") return json({ untrimmed_tokens: body.messages.length === 9 ? 30000 : 100, trimmed_pairs: 0, auto_compact: { trigger_tokens: 24000 } });
    if (route === "/context/compact") return stream('event: error\ndata: {"code":"compact_nothing"}\n\n');
    if (route === "/attachments/extract") return json({ name: decodeURIComponent(request.headers["x-aevra-filename"]), content: raw.toString(), file_id: null });
    if (route === "/chats/list") return json({ owner: "o", on: true, store: "s", chats: [] });
    if (route.startsWith("/chats/") && body.owner !== "o") return json({ detail: { code: "chat_request_invalid" } }, 422);
    if (route === "/chats/merge") return json({ store: "s", rev: 1, want: body.have.map(([id]) => id), messages: [], gone: [], more: false, done: false });
    if (route === "/chats/messages") { seen.kept.push(...body.messages); return json({ rev: body.base + 1, same: true }); }
    if (route !== "/chat/stream") return json({ detail: { code: "http_error" } }, 404);
    if (seen.stops.shift()) return stream('event: error\ndata: {"code":"inference_unavailable"}\n\n');
    seen.chats.push(body);
    return stream('event: context\ndata: {"input_tokens":5}\n\n', `data: ${JSON.stringify({ choices: [{ delta: { content: "Trả lời “Mộc Mới”" } }] })}\n\n`, "data: [DONE]\n\n");
  });
  await new Promise((done) => server.listen(0, "127.0.0.1", done));
  fs.writeFileSync(path.join(folder, "token"), "t\n");
  for (const name of ["quet12.pdf", "hop-dong-thue-xe.docx"]) fs.writeFileSync(path.join(folder, name), `chữ của ${name}`);
  const run = (...args) => new Promise((done) => {
    const child = spawn(process.execPath, [path.join(ROOT, "benchmarks/does_not_forget/run.mjs"), "--app", `http://127.0.0.1:${server.address().port}`, "--worktree", ROOT, "--files", folder, "--token-file", path.join(folder, "token"), "--state", path.join(folder, "state.json"), ...args]);
    let output = "";
    child.stdout.on("data", (chunk) => { output += chunk; });
    child.stderr.on("data", (chunk) => { output += chunk; });
    child.on("close", (code) => done({ code, output }));
  });
  return { seen, run, close: () => server.close(), state: () => JSON.parse(fs.readFileSync(path.join(folder, "state.json"), "utf8")) };
}

test("the runner goes on after a stop, asks on copies and keeps the chat for the second part", async (t) => {
  const folder = fs.mkdtempSync(path.join(os.tmpdir(), "aevra-forget-"));
  const service = await app(folder);
  t.after(() => { service.close(); fs.rmSync(folder, { recursive: true, force: true }); });
  service.seen.stops = [false, false, true];
  assert.notEqual((await service.run("--to", "12")).code, 0);
  assert.equal(service.state().turn, 2);
  const again = await service.run("--to", "25");
  assert.equal(again.code, 0, again.output);
  const state = service.state();
  assert.deepEqual([state.turn, state.chat.path.length, Object.keys(state.answers).length], [25, 50, 10]);
  assert.equal(state.captured.ten, "Mộc Mới");
  const turns = service.seen.chats;
  assert.equal(turns.length, 35);
  assert.deepEqual(turns[7].attachments.map(({ name }) => name), ["quet12.pdf"]);
  assert.deepEqual(turns[12].earlier_files.map(({ name }) => name), ["hop-dong-thue-xe.docx", "quet12.pdf"]);
  // Every question stands on the 25 turns alone, not on the questions before it.
  assert.ok(turns.slice(25).every((body) => body.messages.length === 51 && !body.earlier_chats));

  const file = path.join(folder, "state.json");
  fs.writeFileSync(file, JSON.stringify({ ...state, turn: 100 }));
  assert.match((await service.run("--second")).output, /call again in 16 minutes/);
  assert.equal(service.seen.kept.length, 50);
  fs.writeFileSync(file, JSON.stringify({ ...service.state(), keptAt: Date.now() - 17 * 60000 }));
  assert.equal((await service.run("--second")).code, 0);
  const asked = service.seen.chats.slice(35);
  assert.deepEqual([asked.length, new Set(asked.map((body) => body.conversation_id)).size], [15, 15]);
  assert.ok(asked.every((body) => body.earlier_chats === true && body.messages.length === 1 && body.conversation_id !== state.chat.id));
  assert.equal(Object.keys(service.state().second).length, 15);
});
