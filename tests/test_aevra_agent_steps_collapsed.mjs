import assert from "node:assert/strict";
import test from "node:test";

import { byClass, find } from "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const { createChatView } = await import(`${AEVRA}/ui/chat.js`);
const { stepsSummaryView } = await import(`${AEVRA}/agent.js`);

const RUN = { language: "python", code: "print(1)", status: "completed", exit_code: 0, stdout: "1\n", stderr: "", elapsed_ms: 10, files: [] };

function render(agentSteps, extra = {}) {
  const view = createChatView({ onRerender() {}, onCopy() {} });
  const user = { id: "u1", role: "user", content: "Sửa file", parent: null, children: ["a1"] };
  const assistant = { id: "a1", role: "assistant", content: "Xong", reasoning: "", status: "done", parent: "u1", children: [], agentSteps, ...extra };
  view.render({ conversation: { id: "c", title: "t" }, nodes: new Map([["u1", user], ["a1", assistant]]), path: [user, assistant], streamingId: null, busy: false, compact: null });
  return view;
}

test("the summary counts steps and code runs, and names a running step", () => {
  const done = stepsSummaryView([{ tool: "code.run", state: "completed" }, { tool: "code.run", state: "completed" }, { tool: "file.read_range", state: "completed" }]);
  assert.equal(done.text, "Đã làm 3 bước · chạy code 2 lần");
  assert.equal(done.running, false);
  const failed = stepsSummaryView([{ tool: "code.run", state: "failed", code: "code_failed" }]);
  assert.match(failed.text, /1 bước lỗi/);
  const running = stepsSummaryView([{ tool: "code.run", state: "completed" }, { tool: "code.run", state: "running" }]);
  assert.equal(running.running, true);
  assert.notEqual(running.text, "");
  assert.deepEqual(stepsSummaryView(null), { running: false, count: 0, codeRuns: 0, failed: 0, text: "Đã làm 0 bước" });
});

test("code steps sit in a collapsed block that the owner opens, not on the page", () => {
  const view = render([
    { call_id: "1", tool: "code.run", state: "completed", code_run: RUN },
    { call_id: "2", tool: "code.run", state: "completed", code_run: RUN },
  ]);
  const block = byClass(view.node, "agent-process");
  assert.equal(block.length, 1);
  assert.equal(block[0].tagName, "DETAILS");
  assert.ok(!block[0].attrs.open, "closed by default");
  const summary = find(block[0], (node) => node.tagName === "SUMMARY")[0];
  assert.match(summary.textContent, /Đã làm 2 bước · chạy code 2 lần/);
  // The step rows (with their programs) live inside the block.
  assert.equal(byClass(block[0], "agent-step").length, 2);
});

test("a step without code is also inside the block, and no block appears without steps", () => {
  const view = render([{ call_id: "1", tool: "file.read_range", state: "completed" }]);
  assert.equal(byClass(view.node, "agent-process").length, 1);
  assert.equal(byClass(render([]).node, "agent-process").length, 0);
});

test("a running tool that waits for the graphics card says so, and only then", async () => {
  const { MEDIA_WAITING, waitingText } = await import(`${AEVRA}/tools.js`);
  const said = (waiting, extra) => {
    const view = createChatView({ onRerender() {}, onCopy() {} });
    const user = { id: "u1", role: "user", content: "Vẽ mèo", parent: null, children: ["a1"] };
    const message = { id: "a1", role: "assistant", content: "", reasoning: "", status: "streaming", parent: "u1", children: [], waiting, ...extra };
    view.render({ conversation: { id: "c", title: "t" }, nodes: new Map([["u1", user], ["a1", message]]), path: [user, message], streamingId: "a1", busy: true, compact: null });
    return byClass(view.node, "pending").map((node) => node.textContent);
  };
  const media = waitingText({ state: "waiting", holder: "media" });
  assert.equal(media, MEDIA_WAITING);
  for (const running of [{ agentSteps: [{ call_id: "1", tool: "image.generate", state: "running" }] }, { tools: [{ id: "t", name: "image", state: "running" }] }]) {
    assert.deepEqual(said(media, running), [MEDIA_WAITING]);
    // "queued", 0 ends the wait; the running tool speaks for itself again.
    assert.deepEqual(said(waitingText({ state: "queued", ahead: 0 }), running), []);
    assert.deepEqual(said(undefined, running), []);
  }
});
