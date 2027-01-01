// "Viết tiếp" under a cut answer and the small notes of a turn (ADR-203 §15, ADR-208 §5.6, ADR-250).
// Run: node --test tests/test_aevra_answer_notes.mjs
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";

import { find } from "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const { createChatView } = await import(`${AEVRA}/ui/chat.js`);
const { ERRORS } = await import(`${AEVRA}/api.js`);
const { agentStepMessage } = await import(`${AEVRA}/codes.js`);
const { storableMessage } = await import(`${AEVRA}/agent.js`);

function render(answers, { busy = false } = {}) {
  const calls = [];
  const view = createChatView({ onRerender() {}, onCopy() {}, onRegenerate: (id) => calls.push(["again", id]), onContinue: (id) => calls.push(["continue", id]) });
  const nodes = new Map();
  let parent = null;
  answers.forEach((over, index) => {
    const user = { id: `u${index}`, role: "user", content: "hỏi", parent, children: [`a${index}`] };
    const answer = { id: `a${index}`, role: "assistant", content: "trả lời", reasoning: "", status: "done", parent: user.id, children: index + 1 < answers.length ? [`u${index + 1}`] : [], ...over };
    nodes.set(user.id, user);
    nodes.set(answer.id, answer);
    parent = answer.id;
  });
  view.render({ conversation: { id: "c", title: "t" }, nodes, path: [...nodes.values()], streamingId: null, busy, compact: null });
  return { view, calls, act: (name) => find(view.node, (node) => node.dataset.act === name), text: view.node.textContent };
}
const CUT = { status: "error", error: "stream_limit" };

test("the last cut answer with text offers Viết tiếp beside Thử lại", () => {
  for (const error of ["incomplete_completion", "stream_timeout", "stream_limit", "network_unavailable", "inference_unavailable"]) {
    const { act, calls } = render([{ ...CUT, error }]);
    assert.equal(act("retry").length, 1);
    act("continue")[0].click();
    assert.deepEqual(calls, [["continue", "a0"]]);
  }
  assert.equal(render([CUT], { busy: true }).act("continue")[0].disabled, true);
});

test("no Viết tiếp without text, at an approval card, or above the last answer", () => {
  for (const answers of [[{ ...CUT, content: " " }], [{ ...CUT, error: "approval_required" }], [{ status: "stopped" }], [{}], [CUT, {}]]) {
    assert.equal(render(answers).act("continue").length, 0);
  }
  assert.equal(render([CUT, {}]).act("retry").length, 1);
});

test("left-out history, a turn without thinking and a host notice each keep their own line", () => {
  const { view, text } = render([{ hostNotice: "file_claim_unverified", historyLeftOut: true, unthought: true }]);
  assert.match(text, /không đọc các cặp hỏi\/đáp cũ nhất/);
  assert.match(text, /Lượt này trả lời không qua bước suy nghĩ/);
  assert.equal(find(view.node, (node) => node.dataset.hostNotice === "file_claim_unverified").length, 1);
  assert.doesNotMatch(render([{}]).text, /suy nghĩ|cũ nhất/);
  // The fallback notice already says that pairs were left out: one line, not two.
  const both = render([{ historyLeftOut: true, context: { input_tokens: 5, compact: { applied: false }, fallback_dropped_pairs: 2 } }]);
  assert.equal(find(both.view.node, (node) => node.dataset.historyLeftOut).length, 0);
  assert.deepEqual(storableMessage({ historyLeftOut: true, unthought: true }), { historyLeftOut: true, unthought: true });
});

test("the note of a cut step speaks of the text that was cut, not of a tool call", () => {
  const { text } = render([{ undecided: true }]);
  assert.match(text, /bị cắt giữa chừng/);
  assert.doesNotMatch(text, /Lệnh gọi công cụ/);
  // A cut tool call is told on its own step.
  assert.match(agentStepMessage("incomplete_completion", (code) => ERRORS[code]), /Lệnh gọi công cụ.*chưa chạy/);
});

const app = fs.readFileSync(new URL(`${AEVRA}/app.js`, import.meta.url), "utf8");
/** One of the frameHandlers() in app.js over stand-ins, called with each payload. */
function frames(name, next, payloads, constants) {
  const start = app.lastIndexOf(`\n    ${name}: (payload) => {`) + 1;
  const code = app.slice(start, app.indexOf(`\n    ${next}`, start)).trim().replace(/,\s*$/, "").slice(`${name}: `.length);
  const names = { assistant: {}, redraw() {}, waitingText: () => "", announce() {}, CORE_WAITING: "x", setLine() {}, ERRORS: {}, state: {}, active: {}, ...constants };
  const run = new Function(...Object.keys(names), `return ${code};`)(...Object.values(names));
  payloads.forEach((payload) => run(payload));
  return names.assistant;
}

test("only used: false marks a turn without thinking; the two notices do not replace each other", async () => {
  assert.equal(frames("onStatus", "on", [{ state: "thought", used: false }], {}).unthought, true);
  for (const payload of [{ state: "thought" }, { state: "thought", used: true }, { state: "looked", used: false }]) assert.equal(frames("onStatus", "on", [payload], {}).unthought, undefined);
  const { HISTORY_LEFT_OUT, marksHostText } = await import(`${AEVRA}/codes.js`);
  const marks = [{ code: "file_claim_unverified" }, { code: "history_left_out" }, { code: "unknown" }];
  for (const payloads of [marks, [...marks].reverse()]) {
    const { hostNotice, historyLeftOut } = frames("onNotice", "on", payloads, { HISTORY_LEFT_OUT, marksHostText });
    assert.deepEqual([hostNotice, historyLeftOut], ["file_claim_unverified", true]);
  }
});
