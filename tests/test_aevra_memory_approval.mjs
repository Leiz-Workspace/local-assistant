import assert from "node:assert/strict";
import test from "node:test";

// api.js expects a browser; store.js falls back to memory without IndexedDB.
globalThis.window = { addEventListener() {} };
globalThis.indexedDB = { open() { throw new Error("indexeddb_unavailable"); } };
let nextBody = "";
globalThis.fetch = async () => new Response(nextBody, { status: 200, headers: { "Content-Type": "text/event-stream" } });

const agent = await import("../apps/harness/static/aevra/agent.js");
const { ERRORS, describe, streamChat } = await import("../apps/harness/static/aevra/api.js");
const { memoryApprovalErrorText } = await import("../apps/harness/static/aevra/codes.js");
const store = await import("../apps/harness/static/aevra/store.js");

const {
  MAX_MEMORY_BYTES,
  failedApproval,
  memoryApprovalNotice,
  memoryApprovalView,
  mergeAgentStep,
  normalizeAgentEvent,
  normalizeMemoryApproval,
  normalizeStoredStep,
  saveMemoryApproval,
  settleAgentSteps,
  skipMemoryApproval,
  storableMessage,
  storableStep,
} = agent;

// A propose-mode memory.remember step (ADR-207 §8): request_id is the id of the host-side memory proposal.
const REQUEST = "1b4e28ba-2fa1-41d2-883f-0016d3cca427";
const TEXT = "Mình thích trà xanh không đường.";

function result(over = {}) {
  return {
    call_id: "0",
    tool: "memory.remember",
    state: "rejected",
    code: "approval_required",
    bytes: 40,
    truncated: false,
    approval: { request_id: REQUEST, kind: "memory_proposal", text: TEXT },
    ...over,
  };
}

/** A fake session API that records every call in order and fails the scripted paths. */
function fakeApi(failures = {}) {
  const calls = [];
  return {
    calls,
    async post(path, body) {
      calls.push(["POST", path, body]);
      if (failures[path]) throw Object.assign(new Error(failures[path]), { code: failures[path] });
      return { ok: true };
    },
  };
}

const card = { request_id: REQUEST, text: TEXT, status: "pending" };

// --- the stream frame -----------------------------------------------------------------------------

test("a rejected memory.remember result keeps the host proposal as a pending card", () => {
  const step = normalizeAgentEvent("tool_result", result());
  assert.deepEqual(step, { call_id: "0", tool: "memory.remember", state: "rejected", code: "approval_required", truncated: false, approval: card });
});

test("the approval field is dropped unless every part is exactly what the host sends", () => {
  const cases = [
    result({ tool: "web.search" }),
    result({ state: "completed" }),
    result({ code: "approval_unavailable" }),
    result({ approval: null }),
    result({ approval: "x" }),
    result({ approval: { request_id: "not-a-uuid", kind: "memory_proposal", text: TEXT } }),
    result({ approval: { request_id: REQUEST.toUpperCase(), kind: "memory_proposal", text: TEXT } }),
    result({ approval: { request_id: REQUEST, kind: "patch", text: TEXT } }),
    // The retired whole-file approval of ADR-203 §16 can no longer be saved, so it is no card.
    result({ approval: { request_id: REQUEST, kind: "memory_remember", text: TEXT, content: TEXT } }),
    result({ approval: { request_id: REQUEST, kind: "memory_proposal", text: "   " } }),
    result({ approval: { request_id: REQUEST, kind: "memory_proposal", text: 5 } }),
    result({ approval: { request_id: REQUEST, kind: "memory_proposal", text: "ă".repeat(MAX_MEMORY_BYTES / 2 + 1) } }),
  ];
  for (const payload of cases) {
    const step = normalizeAgentEvent("tool_result", payload);
    assert.ok(step === null || !("approval" in step), JSON.stringify(payload).slice(0, 120));
  }
  const limit = "ă".repeat(MAX_MEMORY_BYTES / 2);
  assert.equal(normalizeMemoryApproval(result({ approval: { request_id: REQUEST, kind: "memory_proposal", text: limit } })).status, "pending");
  // Extra fields of the approval (an old content, anything else) are never kept.
  const extra = normalizeAgentEvent("tool_result", result({ approval: { request_id: REQUEST, kind: "memory_proposal", text: TEXT, content: "x", nonce: "n" } }));
  assert.deepEqual(extra.approval, card);
});

test("a tool_call frame never carries an approval card, and effect M is kept", () => {
  const step = normalizeAgentEvent("tool_call", { call_id: "0", tool: "memory.remember", effect: "W", approval: "needed" });
  assert.equal(step.state, "awaiting");
  assert.equal(typeof step.approval, "undefined");
  // ADR-207 §7.3: an auto-applied memory.remember reports its host effect M.
  assert.equal(normalizeAgentEvent("tool_call", { call_id: "1", tool: "memory.remember", effect: "M", approval: "none" }).effect, "M");
  assert.equal(normalizeAgentEvent("tool_call", { call_id: "1", tool: "memory.remember", effect: "Z" }).effect, "R");
});

test("the card survives merging and the failed stream that ends the turn", () => {
  let steps = mergeAgentStep([], normalizeAgentEvent("tool_call", { call_id: "0", tool: "memory.remember", effect: "W", approval: "needed" }));
  steps = mergeAgentStep(steps, normalizeAgentEvent("tool_result", result()));
  steps = settleAgentSteps(steps, { code: "approval_required" });
  assert.equal(steps.length, 1);
  assert.deepEqual(steps[0].approval, card);
  assert.equal(steps[0].effect, "W");
});

test("streamChat hands the step with its approval to onAgent, then rejects with approval_required", async () => {
  nextBody = [
    `event: tool_call\ndata: ${JSON.stringify({ call_id: "0", tool: "memory.remember", effect: "W", approval: "needed" })}\n\n`,
    `event: tool_result\ndata: ${JSON.stringify(result())}\n\n`,
    `event: error\ndata: ${JSON.stringify({ code: "approval_required", message: "x" })}\n\n`,
  ].join("");
  let steps = [];
  await assert.rejects(
    streamChat({ messages: [] }, { onAgent: (event, payload) => { steps = mergeAgentStep(steps, normalizeAgentEvent(event, payload)); } }),
    (error) => error.code === "approval_required",
  );
  assert.deepEqual(steps[0].approval, card);
});

// --- Lưu / Bỏ qua -------------------------------------------------------------------------------

test("Lưu accepts the proposal by its id and nothing else", async () => {
  const api = fakeApi();
  assert.equal(await saveMemoryApproval(api, card), "saved");
  assert.deepEqual(api.calls, [["POST", `/memory/proposals/${REQUEST}/accept`, {}]]);
});

test("Bỏ qua rejects the proposal; one already gone counts as skipped", async () => {
  const api = fakeApi();
  assert.equal(await skipMemoryApproval(api, card), "skipped");
  assert.deepEqual(api.calls, [["POST", `/memory/proposals/${REQUEST}/reject`, {}]]);
  const gone = fakeApi({ [`/memory/proposals/${REQUEST}/reject`]: "memory_proposal_not_found" });
  assert.equal(await skipMemoryApproval(gone, card), "skipped");
  const busy = fakeApi({ [`/memory/proposals/${REQUEST}/reject`]: "memory_unavailable" });
  await assert.rejects(skipMemoryApproval(busy, card), (error) => error.code === "memory_unavailable");
});

test("a card without a valid proposal id never posts", async () => {
  for (const approval of [null, {}, { request_id: "x", text: TEXT }, { request_id: `${REQUEST}/../x`, text: TEXT }]) {
    const api = fakeApi();
    await assert.rejects(saveMemoryApproval(api, approval), (error) => error.code === "memory_proposal_not_found");
    assert.deepEqual(api.calls, []);
  }
});

test("an expired, emptied or missing proposal is a final refusal with Vietnamese text", async () => {
  const describeError = (error) => memoryApprovalErrorText(error, describe);
  for (const code of ["memory_proposal_expired", "memory_proposal_empty", "memory_proposal_not_found"]) {
    const api = fakeApi({ [`/memory/proposals/${REQUEST}/accept`]: code });
    await assert.rejects(saveMemoryApproval(api, card), (error) => error.code === code);
    const failed = failedApproval(card, { code }, describeError);
    assert.equal(failed.final, true, code);
    assert.ok(failed.message.endsWith(`(${code})`) && failed.message.startsWith(ERRORS[code]), failed.message);
    assert.equal(memoryApprovalView({ tool: "memory.remember", approval: failed }).buttons, false);
  }
  // A full memory or a busy server can work later: the buttons stay.
  for (const code of ["memory_capacity", "memory_unavailable", "network_unavailable"]) {
    assert.equal(failedApproval(card, { code }, describeError).final, false, code);
  }
});

// --- the note under a turn that stopped at a memory proposal --------------------------------------

function stoppedMessage(approval, over = {}) {
  const step = { call_id: "0", tool: "memory.remember", state: "rejected", code: "approval_required", effect: "W", ...(approval ? { approval } : {}), ...over };
  return { id: "a", role: "assistant", status: "error", error: "approval_required", agentSteps: [{ call_id: "1", tool: "web.search", state: "completed" }, step] };
}

test("the note follows the card: no generic approval error and no Retry while it is pending, saved or skipped", () => {
  const describeError = (error) => memoryApprovalErrorText(error, describe);
  for (const approval of [card, { ...card, status: "busy" }, failedApproval(card, { code: "inference_busy" }, describeError)]) {
    const note = memoryApprovalNotice(stoppedMessage(approval));
    assert.equal(note.kind, "pending");
    assert.equal(note.retry, false);
    assert.match(note.text, /Lưu hoặc Bỏ qua/);
  }
  const saved = memoryApprovalNotice(stoppedMessage({ ...card, status: "saved" }));
  assert.deepEqual([saved.kind, saved.retry], ["saved", false]);
  assert.match(saved.text, /đã được lưu vào bộ nhớ/);
  assert.doesNotMatch(saved.text, /cần bạn duyệt/);
  const skipped = memoryApprovalNotice(stoppedMessage({ ...card, status: "skipped" }));
  assert.deepEqual([skipped.kind, skipped.retry], ["skipped", false]);
  assert.match(skipped.text, /không có gì được lưu/);
  // A proposal that can never be saved any more: asking again (Retry) is the only way forward.
  const final = memoryApprovalNotice(stoppedMessage(failedApproval(card, { code: "memory_proposal_expired" }, describeError)));
  assert.deepEqual([final.kind, final.retry], ["final", true]);
});

test("a reloaded step keeps its outcome note; one without an outcome points to the Memory panel", () => {
  for (const outcome of ["saved", "skipped"]) {
    const stored = normalizeStoredStep(storableStep({ call_id: "0", tool: "memory.remember", state: "rejected", code: "approval_required", effect: "W", approval: { ...card, status: outcome } }));
    const message = { status: "error", error: "approval_required", agentSteps: [stored] };
    const note = memoryApprovalNotice(message);
    assert.deepEqual([note.kind, note.retry], [outcome, false]);
  }
  const reloaded = normalizeStoredStep(storableStep({ call_id: "0", tool: "memory.remember", state: "rejected", code: "approval_required", effect: "W", approval: card }));
  const note = memoryApprovalNotice({ status: "error", error: "approval_required", agentSteps: [reloaded] });
  assert.equal(note.kind, "unknown");
  assert.match(note.text, /mục Memory/);
  assert.match(note.text, /7 ngày/);
});

test("other messages keep the generic error", () => {
  assert.equal(memoryApprovalNotice({ ...stoppedMessage(card), status: "done" }), null);
  assert.equal(memoryApprovalNotice({ ...stoppedMessage(card), error: "approval_unavailable" }), null);
  assert.equal(memoryApprovalNotice({ status: "error", error: "approval_required", agentSteps: [{ call_id: "0", tool: "web.fetch", state: "rejected", code: "approval_required" }] }), null);
  assert.equal(memoryApprovalNotice({ status: "error", error: "approval_required" }), null);
  assert.equal(memoryApprovalNotice(stoppedMessage(null, { state: "failed", code: "tool_failed" })), null);
  assert.equal(memoryApprovalNotice(null), null);
});

// --- what the card shows -------------------------------------------------------------------------

test("the card shows the exact text with its two buttons, then the outcome", () => {
  const step = { call_id: "0", tool: "memory.remember", state: "rejected", code: "approval_required" };
  assert.equal(memoryApprovalView(step), null);
  assert.equal(memoryApprovalView({ ...step, tool: "web.search", approval: card }), null);
  const pending = memoryApprovalView({ ...step, approval: card });
  assert.equal(pending.text, TEXT);
  assert.equal(pending.buttons, true);
  assert.equal(pending.busy, false);
  assert.equal(memoryApprovalView({ ...step, approval: { ...card, status: "busy" } }).busy, true);
  assert.equal(pending.title, "Aevra muốn ghi nhớ");
  assert.equal("content" in pending, false);
  const saved = memoryApprovalView({ ...step, approval: { ...card, status: "saved" } });
  assert.equal(saved.line, "Đã lưu vào bộ nhớ.");
  assert.equal(saved.buttons, false);
  assert.equal(memoryApprovalView({ ...step, approval: { ...card, status: "skipped" } }).buttons, false);
  assert.equal(memoryApprovalView({ ...step, approval: { ...card, status: "bogus" } }), null);
});

test("a failed save shows Vietnamese text and keeps the buttons only while a retry can work", () => {
  const describeError = (error) => memoryApprovalErrorText(error, describe);
  const final = failedApproval(card, { code: "memory_proposal_not_found" }, describeError);
  assert.equal(final.final, true);
  assert.equal(final.message, `${ERRORS.memory_proposal_not_found} (memory_proposal_not_found)`);
  const view = memoryApprovalView({ tool: "memory.remember", approval: final });
  assert.equal(view.buttons, false);
  assert.equal(view.tone, "error");
  const transient = failedApproval(card, { code: "inference_busy" }, describeError);
  assert.equal(transient.final, false);
  assert.equal(memoryApprovalView({ tool: "memory.remember", approval: transient }).buttons, true);
  assert.equal(failedApproval(card, {}, describeError).code, "approval_unavailable");
});

test("every code the card or the turn can end with has Vietnamese text", () => {
  for (const code of ["approval_unavailable", "approval_capacity", "memory_input_invalid", "memory_unavailable", "memory_entry_too_long", "memory_secret_refused", "invalid_tool_args",
    "memory_proposal_not_found", "memory_proposal_expired", "memory_proposal_empty", "memory_capacity", "memory_change_not_found", "memory_change_not_undoable", "memory_entry_changed"]) {
    assert.ok(ERRORS[code], code);
    assert.match(ERRORS[code], /[ăâđêôơưàáảãạ]/u, code);
  }
  assert.equal(memoryApprovalErrorText({ code: "memory_unavailable" }, describe).endsWith("(memory_unavailable)"), true);
  assert.ok(!memoryApprovalErrorText({ code: "memory_unavailable" }, describe).startsWith("Yêu cầu thất bại"));
});

// --- persistence never replays an approval -------------------------------------------------------

test("a stored step keeps only the final outcome, never the request id or the text", () => {
  const live = { call_id: "0", tool: "memory.remember", state: "rejected", code: "approval_required", truncated: false, effect: "W", approval: card };
  assert.deepEqual(storableStep(live), { call_id: "0", tool: "memory.remember", state: "rejected", code: "approval_required", truncated: false, effect: "W" });
  assert.deepEqual(storableStep({ ...live, approval: { ...card, status: "saved" } }).approval_outcome, "saved");
  assert.equal(JSON.stringify(storableStep({ ...live, approval: { ...card, status: "skipped" } })).includes(REQUEST), false);
  const plain = { call_id: "1", tool: "web.search", state: "completed" };
  assert.equal(storableStep(plain), plain);
  const message = { id: "m", agentSteps: [plain, live] };
  const stored = storableMessage(message);
  assert.notEqual(stored, message);
  assert.equal(JSON.stringify(stored).includes(REQUEST), false);
  assert.equal(JSON.stringify(stored).includes(TEXT), false);
  assert.deepEqual(message.agentSteps[1].approval, card);
});

test("an imported or reloaded step never brings an approval back", () => {
  const replay = normalizeStoredStep({ call_id: "0", tool: "memory.remember", state: "rejected", code: "approval_required", effect: "W", approval: { request_id: REQUEST, kind: "memory_proposal", text: TEXT, status: "pending" } });
  assert.equal("approval" in replay, false);
  assert.equal(memoryApprovalView(replay), null);
  const outcome = normalizeStoredStep({ call_id: "0", tool: "memory.remember", state: "rejected", code: "approval_required", effect: "W", approval_outcome: "saved" });
  assert.equal(outcome.approval_outcome, "saved");
  assert.equal(memoryApprovalView(outcome).line, "Đã lưu vào bộ nhớ.");
  assert.equal(memoryApprovalView(outcome).buttons, false);
  const forged = normalizeStoredStep({ call_id: "0", tool: "memory.remember", state: "rejected", code: "approval_required", approval_outcome: "pending" });
  assert.equal("approval_outcome" in forged, false);
});

test("saveMessages writes no live approval while the page keeps its card", async () => {
  const conversation = { id: "conv-a", title: "t", createdAt: Date.now(), updatedAt: Date.now(), currNode: "a2" };
  const live = { call_id: "0", tool: "memory.remember", state: "rejected", code: "approval_required", truncated: false, effect: "W", approval: { ...card } };
  const assistant = { id: "a2", convId: "conv-a", role: "assistant", content: "", parent: null, children: [], createdAt: Date.now(), status: "error", error: "approval_required", agentSteps: [live] };
  await store.saveConversation(conversation);
  await store.saveMessages([assistant]);
  assert.deepEqual(assistant.agentSteps[0].approval, card);
  let loaded = await store.loadConversation("conv-a");
  assert.equal(JSON.stringify(loaded.messages).includes(REQUEST), false);
  assert.equal(memoryApprovalView(loaded.messages[0].agentSteps[0]), null);
  assistant.agentSteps[0].approval = { ...card, status: "saved" };
  await store.saveMessages([assistant]);
  loaded = await store.loadConversation("conv-a");
  assert.equal(loaded.messages[0].agentSteps[0].approval_outcome, "saved");
  assert.equal(JSON.stringify(loaded.messages).includes(REQUEST), false);
  const exported = await store.exportConversations(["conv-a"]);
  assert.equal(JSON.stringify(exported).includes(REQUEST), false);
});
