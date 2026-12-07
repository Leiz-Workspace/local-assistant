import assert from "node:assert/strict";
import test from "node:test";

// api.js expects a browser; store.js falls back to memory without IndexedDB.
globalThis.window = { addEventListener() {} };
globalThis.indexedDB = { open() { throw new Error("indexeddb_unavailable"); } };
let nextBody = "";
globalThis.fetch = async () => new Response(nextBody, { status: 200, headers: { "Content-Type": "text/event-stream" } });

const agent = await import("../apps/harness/static/aevra/agent.js");
const { ERRORS, describe, streamChat } = await import("../apps/harness/static/aevra/api.js");
const { PANEL_ERRORS, memoryApprovalErrorText } = await import("../apps/harness/static/aevra/codes.js");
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

const REQUEST = "1b4e28ba-2fa1-41d2-883f-0016d3cca427";
const WORKSPACE = "6f1c2d3e-4a5b-4c6d-8e9f-0a1b2c3d4e5f";
const TEXT = "Mình thích trà xanh không đường.";
const DIGEST = "a".repeat(64);
const NONCE = "N".repeat(43);

function result(over = {}) {
  return {
    call_id: "0",
    tool: "memory.remember",
    state: "rejected",
    code: "approval_required",
    bytes: 40,
    truncated: false,
    approval: { request_id: REQUEST, kind: "memory_remember", text: TEXT, content: TEXT },
    ...over,
  };
}

function review(over = {}) {
  return {
    request_id: REQUEST,
    kind: "memory_remember",
    artifact: TEXT,
    workspace_id: WORKSPACE,
    scope_digest: DIGEST,
    review_nonce: NONCE,
    state: "pending",
    ...over,
  };
}

/** A fake session API that records every call in order and answers from a script. */
function fakeApi(reviewBody = review(), failures = {}) {
  const calls = [];
  const fail = (path) => {
    if (failures[path]) throw Object.assign(new Error(failures[path]), { code: failures[path] });
  };
  return {
    calls,
    async get(path) {
      calls.push(["GET", path]);
      fail(path);
      return structuredClone(reviewBody);
    },
    async post(path, body) {
      calls.push(["POST", path, body]);
      fail(path);
      return { state: "ok" };
    },
  };
}

const card = { request_id: REQUEST, text: TEXT, content: TEXT, status: "pending" };
// Memory that already holds a fact: the reviewed and written content is that memory, then the new line.
const BASE = "Mình ở Huế.";
const MERGED = `${BASE}\n${TEXT}`;

// --- the stream frame -----------------------------------------------------------------------------

test("a rejected memory.remember result keeps the host approval as a pending card", () => {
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
    result({ approval: { request_id: "not-a-uuid", kind: "memory_remember", text: TEXT, content: TEXT } }),
    result({ approval: { request_id: REQUEST.toUpperCase(), kind: "memory_remember", text: TEXT, content: TEXT } }),
    result({ approval: { request_id: REQUEST, kind: "patch", text: TEXT, content: TEXT } }),
    result({ approval: { request_id: REQUEST, kind: "memory_remember", text: "   ", content: "   " } }),
    result({ approval: { request_id: REQUEST, kind: "memory_remember", text: 5, content: TEXT } }),
    result({ approval: { request_id: REQUEST, kind: "memory_remember", text: "ă".repeat(MAX_MEMORY_BYTES / 2 + 1), content: "ă".repeat(MAX_MEMORY_BYTES / 2 + 1) } }),
    // The whole memory to write is required, must end with the proposed fact and stay within the limit.
    result({ approval: { request_id: REQUEST, kind: "memory_remember", text: TEXT } }),
    result({ approval: { request_id: REQUEST, kind: "memory_remember", text: TEXT, content: 7 } }),
    result({ approval: { request_id: REQUEST, kind: "memory_remember", text: TEXT, content: `${TEXT}\nKhác.` } }),
    result({ approval: { request_id: REQUEST, kind: "memory_remember", text: TEXT, content: `${"a".repeat(MAX_MEMORY_BYTES)}${TEXT}` } }),
  ];
  for (const payload of cases) {
    const step = normalizeAgentEvent("tool_result", payload);
    assert.ok(step === null || !("approval" in step), JSON.stringify(payload).slice(0, 120));
  }
  const limit = "ă".repeat(MAX_MEMORY_BYTES / 2);
  assert.equal(normalizeMemoryApproval(result({ approval: { request_id: REQUEST, kind: "memory_remember", text: limit, content: limit } })).status, "pending");
  assert.deepEqual(normalizeMemoryApproval(result({ approval: { request_id: REQUEST, kind: "memory_remember", text: TEXT, content: MERGED } })), { ...card, content: MERGED });
  // Extra fields of the approval are never kept.
  const extra = normalizeAgentEvent("tool_result", result({ approval: { request_id: REQUEST, kind: "memory_remember", text: TEXT, content: TEXT, review_nonce: NONCE } }));
  assert.deepEqual(extra.approval, card);
});

test("a tool_call frame never carries an approval card", () => {
  const step = normalizeAgentEvent("tool_call", { call_id: "0", tool: "memory.remember", effect: "W", approval: "needed" });
  assert.equal(step.state, "awaiting");
  assert.equal(typeof step.approval, "undefined");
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

// --- Xem và lưu / Bỏ qua -------------------------------------------------------------------------

test("Xem và lưu reviews, approves with the review's digest and nonce, then saves the same text and workspace", async () => {
  const api = fakeApi();
  assert.equal(await saveMemoryApproval(api, card), "saved");
  assert.deepEqual(api.calls, [
    ["GET", `/approvals/${REQUEST}`],
    ["POST", `/approvals/${REQUEST}/decision`, { decision: "approve", scope_digest: DIGEST, review_nonce: NONCE }],
    ["POST", "/memory/remember", { approval_id: REQUEST, text: TEXT, workspace_id: WORKSPACE }],
  ]);
});

test("a request already approved in the Approvals panel is saved without a second decision", async () => {
  const api = fakeApi(review({ state: "approved", review_nonce: null }));
  assert.equal(await saveMemoryApproval(api, card), "saved");
  assert.deepEqual(api.calls.map(([method, path]) => `${method} ${path}`), [`GET /approvals/${REQUEST}`, "POST /memory/remember"]);
});

test("a review that differs from the card is never approved or saved", async () => {
  for (const changed of [
    review({ artifact: `${TEXT} Và cà phê.` }),
    review({ kind: "patch" }),
    review({ request_id: "2b4e28ba-2fa1-41d2-883f-0016d3cca427" }),
    review({ workspace_id: "nope" }),
  ]) {
    const api = fakeApi(changed);
    await assert.rejects(saveMemoryApproval(api, card), (error) => error.code === "approval_review_mismatch");
    assert.deepEqual(api.calls.map(([method]) => method), ["GET"]);
  }
  const api = fakeApi();
  await assert.rejects(saveMemoryApproval(api, { request_id: "x", text: TEXT }), (error) => error.code === "approval_review_mismatch");
  assert.deepEqual(api.calls, []);
});

test("a rejected, expired or consumed request is refused before any post", async () => {
  for (const state of ["rejected", "expired", "consumed", "invalidated"]) {
    const api = fakeApi(review({ state }));
    await assert.rejects(saveMemoryApproval(api, card), (error) => error.code === "approval_state_conflict");
    assert.deepEqual(api.calls.map(([method]) => method), ["GET"]);
  }
});

test("a refused decision stops before the save; a refused save reports its code", async () => {
  const decided = fakeApi(review(), { [`/approvals/${REQUEST}/decision`]: "approval_review_changed" });
  await assert.rejects(saveMemoryApproval(decided, card), (error) => error.code === "approval_review_changed");
  assert.equal(decided.calls.some(([, path]) => path === "/memory/remember"), false);
  const saved = fakeApi(review(), { "/memory/remember": "approval_scope_changed" });
  await assert.rejects(saveMemoryApproval(saved, card), (error) => error.code === "approval_scope_changed");
  assert.equal(saved.calls.length, 3);
  const missing = fakeApi(review(), { [`/approvals/${REQUEST}`]: "approval_not_found" });
  await assert.rejects(saveMemoryApproval(missing, card), (error) => error.code === "approval_not_found");
  assert.equal(missing.calls.length, 1);
});

test("Bỏ qua rejects a pending request with its fresh review and leaves a decided one alone", async () => {
  const api = fakeApi();
  assert.equal(await skipMemoryApproval(api, card), "skipped");
  assert.deepEqual(api.calls, [
    ["GET", `/approvals/${REQUEST}`],
    ["POST", `/approvals/${REQUEST}/decision`, { decision: "reject", scope_digest: DIGEST, review_nonce: NONCE }],
  ]);
  const decided = fakeApi(review({ state: "approved", review_nonce: null }));
  assert.equal(await skipMemoryApproval(decided, card), "skipped");
  assert.deepEqual(decided.calls.map(([method]) => method), ["GET"]);
  const changed = fakeApi(review({ artifact: "khác" }));
  await assert.rejects(skipMemoryApproval(changed, card), (error) => error.code === "approval_review_mismatch");
  assert.deepEqual(changed.calls.map(([method]) => method), ["GET"]);
});

test("a proposal merged into existing memory reviews and writes the whole content, never only the new line", async () => {
  const merged = { ...card, content: MERGED };
  const api = fakeApi(review({ artifact: MERGED }));
  assert.equal(await saveMemoryApproval(api, merged), "saved");
  assert.deepEqual(api.calls.at(-1), ["POST", "/memory/remember", { approval_id: REQUEST, text: MERGED, workspace_id: WORKSPACE }]);
  // A review of only the new line (or of another memory) does not match what the card showed.
  for (const artifact of [TEXT, `Khác.\n${TEXT}`]) {
    const other = fakeApi(review({ artifact }));
    await assert.rejects(saveMemoryApproval(other, merged), (error) => error.code === "approval_review_mismatch");
    assert.deepEqual(other.calls.map(([method]) => method), ["GET"]);
  }
  const view = memoryApprovalView({ tool: "memory.remember", approval: merged });
  assert.equal(view.text, TEXT);
  assert.equal(view.content, MERGED);
  assert.match(view.contentLabel, /thay cho bản hiện tại/);
  // Into empty memory the content is the fact itself, so nothing extra is shown.
  assert.equal(memoryApprovalView({ tool: "memory.remember", approval: card }).content, "");
});

test("the Approvals panel saves with the reviewed content alone", async () => {
  const api = fakeApi(review({ artifact: MERGED }));
  assert.equal(await saveMemoryApproval(api, { request_id: REQUEST, content: MERGED }), "saved");
  assert.deepEqual(api.calls.at(-1)[2], { approval_id: REQUEST, text: MERGED, workspace_id: WORKSPACE });
  const empty = fakeApi();
  await assert.rejects(saveMemoryApproval(empty, { request_id: REQUEST, content: "  " }), (error) => error.code === "approval_review_mismatch");
  assert.deepEqual(empty.calls, []);
});

test("memory that changed after the proposal is a final refusal with Vietnamese text", async () => {
  const api = fakeApi(review(), { "/memory/remember": "memory_changed" });
  await assert.rejects(saveMemoryApproval(api, card), (error) => error.code === "memory_changed");
  const failed = failedApproval(card, { code: "memory_changed" }, (error) => memoryApprovalErrorText(error, describe));
  assert.equal(failed.final, true);
  assert.match(failed.message, /^Memory đã thay đổi .*\(memory_changed\)$/);
  assert.equal(memoryApprovalView({ tool: "memory.remember", approval: failed }).buttons, false);
  assert.ok(ERRORS.memory_changed && ERRORS.memory_too_large && ERRORS.memory_unavailable);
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
    assert.match(note.text, /Xem và lưu hoặc Bỏ qua/);
  }
  const saved = memoryApprovalNotice(stoppedMessage({ ...card, status: "saved" }));
  assert.deepEqual([saved.kind, saved.retry], ["saved", false]);
  assert.match(saved.text, /đã được lưu vào memory/);
  assert.doesNotMatch(saved.text, /cần bạn duyệt/);
  const skipped = memoryApprovalNotice(stoppedMessage({ ...card, status: "skipped" }));
  assert.deepEqual([skipped.kind, skipped.retry], ["skipped", false]);
  assert.match(skipped.text, /không có gì được lưu/);
  // A request that can never be saved any more: asking again (Retry) is the only way forward.
  const final = memoryApprovalNotice(stoppedMessage(failedApproval(card, { code: "approval_not_found" }, describeError)));
  assert.deepEqual([final.kind, final.retry], ["final", true]);
});

test("a reloaded step keeps its outcome note; one without an outcome points to the Approvals panel", () => {
  for (const outcome of ["saved", "skipped"]) {
    const stored = normalizeStoredStep(storableStep({ call_id: "0", tool: "memory.remember", state: "rejected", code: "approval_required", effect: "W", approval: { ...card, status: outcome } }));
    const message = { status: "error", error: "approval_required", agentSteps: [stored] };
    const note = memoryApprovalNotice(message);
    assert.deepEqual([note.kind, note.retry], [outcome, false]);
  }
  const reloaded = normalizeStoredStep(storableStep({ call_id: "0", tool: "memory.remember", state: "rejected", code: "approval_required", effect: "W", approval: card }));
  const note = memoryApprovalNotice({ status: "error", error: "approval_required", agentSteps: [reloaded] });
  assert.equal(note.kind, "unknown");
  assert.match(note.text, /Phê duyệt/);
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
  const saved = memoryApprovalView({ ...step, approval: { ...card, status: "saved" } });
  assert.equal(saved.line, "Đã lưu vào memory.");
  assert.equal(saved.buttons, false);
  assert.equal(memoryApprovalView({ ...step, approval: { ...card, status: "skipped" } }).buttons, false);
  assert.equal(memoryApprovalView({ ...step, approval: { ...card, status: "bogus" } }), null);
});

test("a failed save shows Vietnamese text and keeps the buttons only while a retry can work", () => {
  const describeError = (error) => memoryApprovalErrorText(error, describe);
  const final = failedApproval(card, { code: "approval_not_found" }, describeError);
  assert.equal(final.final, true);
  assert.equal(final.message, `${PANEL_ERRORS.approval_not_found} (approval_not_found)`);
  const view = memoryApprovalView({ tool: "memory.remember", approval: final });
  assert.equal(view.buttons, false);
  assert.equal(view.tone, "error");
  const transient = failedApproval(card, { code: "inference_busy" }, describeError);
  assert.equal(transient.final, false);
  assert.equal(memoryApprovalView({ tool: "memory.remember", approval: transient }).buttons, true);
  for (const code of ["approval_state_conflict", "approval_scope_changed", "approval_review_mismatch"]) {
    assert.equal(failedApproval(card, { code }, describeError).final, true, code);
  }
  assert.equal(failedApproval(card, {}, describeError).code, "approval_unavailable");
});

test("every code the card or the turn can end with has Vietnamese text", () => {
  for (const code of ["approval_review_mismatch", "approval_state_conflict", "approval_scope_changed", "approval_not_found", "approval_review_changed", "approval_unavailable", "approval_capacity", "approval_workspace_not_found"]) {
    assert.ok(PANEL_ERRORS[code], code);
  }
  for (const code of ["approval_unavailable", "approval_workspace_not_found", "approval_capacity", "approval_artifact_invalid", "approval_scope_invalid", "memory_input_invalid", "invalid_tool_args"]) {
    assert.ok(ERRORS[code], code);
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
  const replay = normalizeStoredStep({ call_id: "0", tool: "memory.remember", state: "rejected", code: "approval_required", effect: "W", approval: { request_id: REQUEST, kind: "memory_remember", text: TEXT, status: "pending" } });
  assert.equal("approval" in replay, false);
  assert.equal(memoryApprovalView(replay), null);
  const outcome = normalizeStoredStep({ call_id: "0", tool: "memory.remember", state: "rejected", code: "approval_required", effect: "W", approval_outcome: "saved" });
  assert.equal(outcome.approval_outcome, "saved");
  assert.equal(memoryApprovalView(outcome).line, "Đã lưu vào memory.");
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
