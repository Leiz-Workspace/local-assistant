import assert from "node:assert/strict";
import test from "node:test";

import { byClass, byTag, find } from "./aevra_ui_fake_dom.mjs";

// store.js falls back to memory without IndexedDB.
globalThis.indexedDB = { open() { throw new Error("indexeddb_unavailable"); } };

const AEVRA = "../apps/harness/static/aevra";
const agent = await import(`${AEVRA}/agent.js`);
const { CONNECTOR_ACTION_LABELS, CONNECTOR_READ_LABELS, connectorToolGroups, isConnectorAction } = await import(`${AEVRA}/connector_tools.js`);
const { createChatView } = await import(`${AEVRA}/ui/chat.js`);
const { toolList, renderGoogleConnector } = await import(`${AEVRA}/ui/connectors_panel.js`);
const { ERRORS } = await import(`${AEVRA}/api.js`);
const { CONNECTOR_ERRORS } = await import(`${AEVRA}/codes.js`);
const { answerContent, buildRequest, connectorDecisionNote, sendablePairs } = await import(`${AEVRA}/history.js`);

const {
  CONNECTOR_TAINT_WARNING,
  MAX_CONNECTOR_PREVIEW,
  approveConnectorAction,
  connectorApprovalNotice,
  connectorApprovalView,
  connectorOutcome,
  failedConnectorApproval,
  mergeAgentStep,
  normalizeAgentEvent,
  normalizeConnectorApproval,
  normalizeStoredStep,
  rejectConnectorAction,
  settleAgentSteps,
  storableMessage,
  storableStep,
} = agent;

const REQUEST = "1b4e28ba-2fa1-41d2-883f-0016d3cca427";
const CONVERSATION = "00000000-0000-4000-8000-000000000900";
const TOOL = "google.docs.create";
const PREVIEW = "Tiêu đề: <b>Báo cáo</b>\nNội dung (12 ký tự):\n<script>x</script>";
const RESULT = "Created Google Docs document: Báo cáo\nlink: https://docs.google.com/document/d/x/edit";

function frame(over = {}, approval = {}) {
  return {
    call_id: "0",
    tool: TOOL,
    state: "rejected",
    code: "approval_required",
    bytes: 40,
    truncated: false,
    approval: { request_id: REQUEST, kind: "connector_action", tool: TOOL, preview: PREVIEW, tainted: false, ...approval },
    ...over,
  };
}

const card = (over = {}) => ({ request_id: REQUEST, kind: "connector_action", preview: PREVIEW, tainted: false, status: "pending", ...over });

function fakeApi(replies = {}) {
  const calls = [];
  return {
    calls,
    async post(path, body) {
      calls.push(["POST", path, body]);
      const reply = replies[path];
      if (reply instanceof Error) throw reply;
      return reply ?? {};
    },
  };
}

const failure = (code) => Object.assign(new Error(code), { code });

// --- labels and the stream frame ---------------------------------------------------------------

test("every Google create tool has a Vietnamese label and only those are actions", () => {
  assert.deepEqual(Object.keys(CONNECTOR_ACTION_LABELS), ["google.docs.create", "google.sheets.create", "google.slides.create", "google.gmail.create_draft", "google.calendar.create_event"]);
  assert.equal(Object.keys(CONNECTOR_READ_LABELS).length, 9);
  for (const name of Object.keys(CONNECTOR_ACTION_LABELS)) assert.ok(isConnectorAction(name));
  for (const name of ["google.gmail.read", "google.gmail.delete", "google.drive.delete", "memory.remember", "__proto__", "constructor", 5, null]) assert.equal(isConnectorAction(name), false, String(name));
});

test("a stopped connector call keeps the host card with exactly the closed fields", () => {
  const step = normalizeAgentEvent("tool_result", frame({}, { extra: "<img>", arguments: { title: "x" } }));
  assert.deepEqual(step, { call_id: "0", tool: TOOL, state: "rejected", code: "approval_required", truncated: false, approval: card() });
  assert.equal(normalizeConnectorApproval(frame({}, { tainted: true })).tainted, true);
});

test("the card is dropped unless every part is exactly what the host sends", () => {
  const cases = [
    frame({ tool: "google.gmail.read" }, { tool: "google.gmail.read" }),
    frame({ tool: "google.drive.delete" }, { tool: "google.drive.delete" }),
    frame({ state: "completed" }),
    frame({ code: "approval_unavailable" }),
    frame({}, { tool: "google.sheets.create" }),
    frame({}, { kind: "memory_proposal" }),
    frame({}, { request_id: "not-a-uuid" }),
    frame({}, { request_id: REQUEST.toUpperCase() }),
    frame({}, { preview: "   " }),
    frame({}, { preview: 5 }),
    frame({}, { preview: "x".repeat(MAX_CONNECTOR_PREVIEW + 1) }),
    frame({}, { tainted: "yes" }),
    frame({ approval: null }),
  ];
  for (const payload of cases) {
    const step = normalizeAgentEvent("tool_result", payload);
    assert.ok(step === null || !("approval" in step), JSON.stringify(payload).slice(0, 160));
  }
  assert.equal(normalizeConnectorApproval(frame({}, { preview: "ă".repeat(MAX_CONNECTOR_PREVIEW) })).status, "pending");
});

test("the card survives merging and the failed stream that ends the turn", () => {
  let steps = mergeAgentStep([], normalizeAgentEvent("tool_call", { call_id: "0", tool: TOOL, effect: "A", approval: "needed" }));
  steps = mergeAgentStep(steps, normalizeAgentEvent("tool_result", frame()));
  steps = settleAgentSteps(steps, { code: "approval_required" });
  assert.equal(steps.length, 1);
  assert.deepEqual(steps[0].approval, card());
  assert.equal(steps[0].effect, "A");
});

// --- Duyệt / Từ chối ------------------------------------------------------------------------------

test("Duyệt posts only the id and the conversation and returns the host result frame", async () => {
  const path = `/connectors/actions/${REQUEST}/approve`;
  const api = fakeApi({ [path]: { request_id: REQUEST, tool: TOOL, state: "completed", code: null, result: RESULT } });
  assert.deepEqual(await approveConnectorAction(api, card(), CONVERSATION), { status: "approved", result: RESULT });
  assert.deepEqual(api.calls, [["POST", path, { conversation_id: CONVERSATION }]]);
  const failed = fakeApi({ [path]: { request_id: REQUEST, tool: TOOL, state: "failed", code: "google_not_found" } });
  assert.deepEqual(await approveConnectorAction(failed, card(), "not-a-uuid"), { status: "failed", code: "google_not_found" });
  assert.deepEqual(failed.calls[0][2], { conversation_id: null });
  for (const reply of [{}, { request_id: "other", state: "completed", result: "x" }, { request_id: REQUEST, state: "completed" }, { request_id: REQUEST, state: "failed", code: "Bad Code" }, null]) {
    await assert.rejects(approveConnectorAction(fakeApi({ [path]: reply }), card(), CONVERSATION), (error) => error.code === "approval_unavailable");
  }
});

test("Từ chối posts the reject path; a call already gone counts as rejected, a used one does not", async () => {
  const path = `/connectors/actions/${REQUEST}/reject`;
  const api = fakeApi({ [path]: { request_id: REQUEST, tool: TOOL, state: "rejected" } });
  assert.deepEqual(await rejectConnectorAction(api, card(), CONVERSATION), { status: "rejected" });
  assert.deepEqual(api.calls, [["POST", path, { conversation_id: CONVERSATION }]]);
  for (const code of ["connector_action_not_found", "connector_action_expired"]) {
    assert.deepEqual(await rejectConnectorAction(fakeApi({ [path]: failure(code) }), card(), CONVERSATION), { status: "rejected" });
  }
  await assert.rejects(rejectConnectorAction(fakeApi({ [path]: failure("connector_action_used") }), card(), CONVERSATION), (error) => error.code === "connector_action_used");
});

test("a card without a valid id never posts", async () => {
  for (const approval of [null, {}, { request_id: "x" }, { request_id: `${REQUEST}/../x` }]) {
    const api = fakeApi();
    await assert.rejects(approveConnectorAction(api, approval, CONVERSATION), (error) => error.code === "connector_action_not_found");
    // Nothing can be pending without an id, so the card just reads as rejected.
    assert.deepEqual(await rejectConnectorAction(api, approval, CONVERSATION), { status: "rejected" });
    assert.deepEqual(api.calls, []);
  }
});

test("a failed decision keeps the buttons only while a retry can work", () => {
  const describeError = (error) => CONNECTOR_ERRORS[error.code] || "lỗi";
  for (const code of ["connector_action_expired", "connector_action_not_found", "connector_action_conversation_mismatch"]) {
    for (const approving of [false, true]) {
      const state = failedConnectorApproval(card(), failure(code), describeError, { approving });
      assert.equal(state.final, true, code);
      assert.equal(state.sent, undefined, code);
      assert.equal(connectorApprovalView({ tool: TOOL, approval: state }).buttons, false, code);
    }
  }
  // Decided elsewhere (another tab, or an earlier Duyệt whose reply was lost): it may have run.
  const used = failedConnectorApproval(card(), failure("connector_action_used"), describeError);
  assert.deepEqual([used.status, used.code], ["uncertain", "connector_action_used"]);
  assert.equal(connectorApprovalView({ tool: TOOL, approval: used }).buttons, false);
  const busy = failedConnectorApproval(card(), failure("connector_disabled"), describeError);
  assert.equal(busy.final, false);
  assert.equal(connectorApprovalView({ tool: TOOL, approval: busy }).buttons, true);
  assert.equal(failedConnectorApproval(card(), {}, describeError).code, "approval_unavailable");
});

test("a Duyệt whose reply was lost never ends in a note saying nothing ran", async () => {
  const describeError = (error) => CONNECTOR_ERRORS[error.code] || ERRORS[error.code] || "lỗi";
  const live = { call_id: "0", tool: TOOL, state: "rejected", code: "approval_required" };
  const message = (approval) => ({ status: "error", error: "approval_required", agentSteps: [{ ...live, approval }] });
  // The connection dropped (or the server answered 5xx) after the click: the call may have reached Google.
  for (const code of ["network_unavailable", "approval_unavailable", "internal_error"]) {
    const sent = failedConnectorApproval(card(), failure(code), describeError, { approving: true });
    assert.deepEqual([sent.status, sent.sent, sent.final], ["error", true, false], code);
    const view = connectorApprovalView({ tool: TOOL, approval: sent });
    assert.equal(view.buttons, true);
    assert.match(view.line, /máy chủ không bao giờ chạy một thẻ hai lần/);
    const note = connectorApprovalNotice(message(sent));
    assert.deepEqual([note.kind, note.retry], ["sent", false]);
    assert.doesNotMatch(note.text, /chưa thực hiện gì/);
  }
  // A Từ chối that fails the same way did not run anything.
  assert.equal(failedConnectorApproval(card(), failure("network_unavailable"), describeError).sent, undefined);
  // Refused before the record was consumed: nothing ran, the card can still be decided.
  for (const code of ["connector_disabled", "session_required"]) {
    assert.equal(failedConnectorApproval(card(), failure(code), describeError, { approving: true }).sent, undefined, code);
  }
  const sentCard = card({ status: "error", code: "network_unavailable", sent: true });
  // The second click: the record was taken by the first one, or the app restarted and lost it.
  for (const code of ["connector_action_used", "connector_action_not_found", "connector_action_expired"]) {
    const state = failedConnectorApproval(sentCard, failure(code), describeError, { approving: true });
    assert.deepEqual([state.status, state.code], ["uncertain", code], code);
    assert.equal("sent" in state || "message" in state || "final" in state, false);
    const view = connectorApprovalView({ tool: TOOL, approval: state });
    assert.equal(view.buttons, false);
    assert.match(view.line, /có thể đã được thực hiện/);
    const note = connectorApprovalNotice(message(state));
    assert.deepEqual([note.kind, note.retry], ["uncertain", false]);
    assert.doesNotMatch(note.text, /không có gì được thực hiện/);
  }
  // Từ chối after a lost Duyệt: a record gone or expired is not a clean rejection any more.
  const path = `/connectors/actions/${REQUEST}/reject`;
  for (const code of ["connector_action_not_found", "connector_action_expired"]) {
    const error = await rejectConnectorAction(fakeApi({ [path]: failure(code) }), sentCard, CONVERSATION).catch((thrown) => thrown);
    assert.equal(error.code, code);
    assert.equal(failedConnectorApproval(sentCard, error, describeError).status, "uncertain");
  }
  // The uncertain outcome is stored and shown again after a reload.
  const stored = storableStep({ ...live, effect: "A", truncated: false, approval: failedConnectorApproval(sentCard, failure("connector_action_used"), describeError) });
  assert.deepEqual([stored.approval_outcome, stored.approval_code], ["uncertain", "connector_action_used"]);
  const reloaded = normalizeStoredStep(stored);
  assert.equal(connectorApprovalView(reloaded).buttons, false);
  assert.equal(connectorApprovalNotice({ status: "error", error: "approval_required", agentSteps: [reloaded] }).kind, "uncertain");
});

// --- views and storage ------------------------------------------------------------------------------

test("the view follows the card through pending, busy, approved, rejected and failed", () => {
  const pending = connectorApprovalView({ tool: TOOL, approval: card() });
  assert.equal(pending.title, "Tạo tài liệu Google Docs");
  assert.equal(pending.preview, PREVIEW);
  assert.equal(pending.warning, "");
  assert.ok(pending.buttons && !pending.busy);
  assert.equal(connectorApprovalView({ tool: TOOL, approval: card({ tainted: true }) }).warning, CONNECTOR_TAINT_WARNING);
  assert.ok(CONNECTOR_TAINT_WARNING.startsWith("Nội dung bên ngoài đã được đọc trong lượt này"));
  const busy = connectorApprovalView({ tool: TOOL, approval: card({ status: "busy" }) });
  assert.ok(busy.buttons && busy.busy);
  const approved = connectorApprovalView({ tool: TOOL, approval: card({ status: "approved", result: RESULT }) });
  assert.equal(approved.result, RESULT);
  assert.equal(approved.buttons, false);
  assert.match(approved.line, /Đã duyệt và thực hiện xong/);
  assert.match(connectorApprovalView({ tool: TOOL, approval: card({ status: "rejected" }) }).line, /Đã từ chối/);
  const failed = connectorApprovalView({ tool: TOOL, approval: card({ status: "failed", code: "google_not_found" }) }, (code) => ERRORS[code]);
  assert.equal(failed.tone, "error");
  assert.ok(failed.line.includes("Không tìm thấy mục này trên Google"));
  assert.equal(connectorApprovalView({ tool: "google.gmail.read", approval: card() }), null);
  assert.equal(connectorApprovalView({ tool: TOOL }), null);
});

test("only the outcome and the result are stored; a reload never replays the approval", () => {
  const live = { call_id: "0", tool: TOOL, state: "rejected", code: "approval_required", truncated: false, effect: "A" };
  const pending = storableStep({ ...live, approval: card() });
  assert.equal("approval" in pending, false);
  assert.equal("approval_outcome" in pending, false);
  const approved = storableStep({ ...live, approval: card({ status: "approved", result: RESULT }) });
  assert.deepEqual({ outcome: approved.approval_outcome, result: approved.approval_result }, { outcome: "approved", result: RESULT });
  assert.equal(JSON.stringify(approved).includes(REQUEST), false);
  assert.equal(JSON.stringify(approved).includes("<script>"), false);
  const failed = storableStep({ ...live, approval: card({ status: "failed", code: "google_forbidden" }) });
  assert.deepEqual([failed.approval_outcome, failed.approval_code], ["failed", "google_forbidden"]);
  const reloaded = normalizeStoredStep(approved);
  assert.deepEqual(connectorOutcome(reloaded), { status: "approved", result: RESULT });
  const view = connectorApprovalView(reloaded);
  assert.equal(view.result, RESULT);
  assert.equal(view.buttons, false);
  // A forged stored step cannot bring a card back.
  assert.equal(normalizeStoredStep({ ...live, approval: card() }).approval, undefined);
  const message = storableMessage({ id: "a", role: "assistant", agentSteps: [{ ...live, approval: card({ status: "rejected" }) }] });
  assert.deepEqual(message.agentSteps[0].approval_outcome, "rejected");
});

test("the note under a stopped turn replaces the generic approval error", () => {
  const live = { call_id: "0", tool: TOOL, state: "rejected", code: "approval_required" };
  const message = (step) => ({ status: "error", error: "approval_required", agentSteps: [step] });
  assert.deepEqual(connectorApprovalNotice(message({ ...live, approval: card() })).kind, "pending");
  assert.equal(connectorApprovalNotice(message({ ...live, approval: card() })).retry, false);
  assert.equal(connectorApprovalNotice(message({ ...live, approval: card({ status: "approved", result: RESULT }) })).kind, "approved");
  assert.equal(connectorApprovalNotice(message({ ...live, approval_outcome: "rejected" })).kind, "rejected");
  const final = connectorApprovalNotice(message({ ...live, approval: failedConnectorApproval(card(), failure("connector_action_expired"), () => "x") }));
  assert.deepEqual([final.kind, final.retry], ["final", true]);
  assert.deepEqual(connectorApprovalNotice(message(live)).kind, "unknown");
  assert.equal(connectorApprovalNotice({ status: "error", error: "approval_required", agentSteps: [{ ...live, tool: "memory.remember" }] }), null);
});

// --- the next turn's history ---------------------------------------------------------------------------

test("a decided card is sent as history so the next turn knows what was created", () => {
  const user = { id: "u", role: "user", content: "Tạo google doc báo cáo tuần", parent: null };
  const stopped = (step) => ({ id: "a", role: "assistant", content: "", status: "error", error: "approval_required", parent: "u", agentSteps: [step] });
  const live = { call_id: "0", tool: TOOL, state: "rejected", code: "approval_required", effect: "A", truncated: false };
  const next = { id: "n", role: "user", content: "tiếp tục, thêm phần kết luận", parent: "a" };
  const approved = stopped(normalizeStoredStep(storableStep({ ...live, approval: card({ status: "approved", result: RESULT }) })));
  const note = connectorDecisionNote(approved);
  assert.ok(note.startsWith("[Host: this turn stopped for the owner's approval of Google actions."));
  assert.ok(note.includes(`- ${TOOL}: approved by the owner and done. Host result:\n${RESULT}`));
  const request = buildRequest([user, approved, next], "", 240000, { tools: false });
  assert.deepEqual(request.messages, [
    { role: "user", content: user.content },
    { role: "assistant", content: note },
    { role: "user", content: next.content },
  ]);
  assert.equal(sendablePairs([user, approved, next]).length, 1);
  assert.match(connectorDecisionNote(stopped({ ...live, approval_outcome: "rejected" })), /rejected by the owner; nothing was done/);
  assert.match(connectorDecisionNote(stopped({ ...live, approval_outcome: "failed", approval_code: "google_forbidden" })), /failed \(google_forbidden\)/);
  assert.match(connectorDecisionNote(stopped({ ...live, approval_outcome: "uncertain", approval_code: "connector_action_used" })), /it may have run/);
  // A card not decided yet, a memory stop and an ordinary answer keep the old history.
  for (const answer of [stopped({ ...live, approval: card() }), stopped(live), stopped({ ...live, tool: "memory.remember", approval_outcome: "saved" })]) {
    assert.equal(connectorDecisionNote(answer), "");
    assert.deepEqual(buildRequest([user, answer, next], "", 240000, { tools: false }).messages, [{ role: "user", content: next.content }]);
  }
  assert.equal(answerContent({ role: "assistant", status: "done", content: "Xong." }), "Xong.");
  assert.equal(answerContent({ role: "assistant", status: "error", error: "approval_required", content: "x" }), "");
  assert.equal(answerContent({ role: "assistant", status: "error", error: "tool_failed", content: "" }), "");
});

// --- the chat card ----------------------------------------------------------------------------------

function renderAssistant(steps, handlers = {}, extra = {}) {
  const view = createChatView({ onRerender() {}, onCopy() {}, ...handlers });
  const user = { id: "u", role: "user", content: "Tạo google doc", parent: null, children: ["a"] };
  const nodes = new Map([["u", user], ["a", { parent: "u", children: [], role: "assistant", content: "", reasoning: "", status: "error", error: "approval_required", agentSteps: steps, ...extra, id: "a" }]]);
  view.render({ conversation: { id: CONVERSATION, title: "t" }, nodes, path: [user, nodes.get("a")], streamingId: null, busy: false });
  return view.node;
}

const step = (approval) => ({ call_id: "0", tool: TOOL, effect: "A", state: "rejected", code: "approval_required", truncated: false, approval });
const cardNode = (node) => byClass(node, "connector-approval")[0];
const button = (node, act) => find(node, (item) => item.tagName === "BUTTON" && item.dataset.act === act)[0];

test("the chat shows the label, the preview as text, Duyệt and Từ chối, and calls back with the step", () => {
  const choices = [];
  const node = renderAssistant([step(card({ tainted: true }))], { onConnectorApproval: (...args) => choices.push(args) });
  const shown = cardNode(node);
  assert.ok(shown);
  assert.equal(shown.dataset.approval, "connector");
  assert.match(shown.textContent, /Tạo tài liệu Google Docs/);
  const preview = byClass(shown, "connector-approval-preview")[0];
  // The preview is one text node: markup in it is shown as characters, never parsed.
  assert.equal(preview.tagName, "PRE");
  assert.equal(preview.textContent, PREVIEW);
  assert.equal(preview.children.length, 0);
  assert.equal(preview.rawHtml, undefined);
  assert.equal(byTag(shown, "script").length, 0);
  assert.equal(byTag(shown, "b").length, 0);
  assert.equal(byClass(shown, "connector-approval-warning")[0].textContent, CONNECTOR_TAINT_WARNING);
  assert.equal(button(shown, "connector-approve").textContent, "Duyệt");
  assert.equal(button(shown, "connector-reject").textContent, "Từ chối");
  button(shown, "connector-approve").click();
  button(shown, "connector-reject").click();
  assert.deepEqual(choices, [["a", "0", "approve"], ["a", "0", "reject"]]);
  // The stopped turn shows the card's note, not the generic approval error with Retry.
  assert.ok(node.textContent.includes("Aevra chưa thực hiện gì trên Google"));
  assert.equal(find(node, (item) => item.classes().includes("message-error")).length, 0);
});

test("after a decision the card keeps its state in the message and shows the result", () => {
  const busy = cardNode(renderAssistant([step(card({ status: "busy" }))]));
  assert.equal(button(busy, "connector-approve").disabled, true);
  const done = cardNode(renderAssistant([step(card({ status: "approved", result: RESULT }))]));
  assert.equal(button(done, "connector-approve"), undefined);
  assert.equal(byClass(done, "connector-approval-result")[0].textContent, RESULT);
  assert.match(done.textContent, /Đã duyệt và thực hiện xong/);
  const rejected = cardNode(renderAssistant([step(card({ status: "rejected" }))]));
  assert.match(rejected.textContent, /Đã từ chối/);
  assert.equal(button(rejected, "connector-reject"), undefined);
  // An untainted card has no warning.
  assert.equal(byClass(cardNode(renderAssistant([step(card())])), "connector-approval-warning").length, 0);
});

// --- the Kết nối panel's tool list ----------------------------------------------------------------

test("the panel lists the tools grouped Đọc / Tạo with counts, known names only", () => {
  const groups = connectorToolGroups({ read: ["google.gmail.read", "google.gmail.read", "evil.<b>", 5], create: ["google.docs.create", "google.gmail.read"] });
  assert.deepEqual(groups, { read: [{ name: "google.gmail.read", label: "Đọc thư Gmail" }], create: [{ name: "google.docs.create", label: "Tạo tài liệu Google Docs" }], write: [], destructive: [] });
  assert.deepEqual(connectorToolGroups(null), { read: [], create: [], write: [], destructive: [] });
  assert.equal(toolList(connectorToolGroups(undefined)), null);
  const node = toolList(connectorToolGroups({ read: Object.keys(CONNECTOR_READ_LABELS), create: Object.keys(CONNECTOR_ACTION_LABELS) }));
  const headings = byTag(node, "h3").map((item) => item.textContent);
  assert.deepEqual(headings, ["Đọc (9)", "Tạo (5)"]);
  assert.ok(node.textContent.includes("Mỗi lần tạo đều cần bạn bấm Duyệt"));
  // Read-only: no toggles or buttons.
  assert.equal(byTag(node, "input").length + byTag(node, "button").length, 0);
});

test("the Google card renders the tool list from the status reply", async () => {
  globalThis.fetch = async (url) => {
    assert.ok(String(url).endsWith("/connectors/google/status"));
    return new Response(JSON.stringify({ enabled: true, connected: true, scopes: [], reason: null, tools: { read: ["google.drive.search"], create: ["google.calendar.create_event"] } }), { status: 200, headers: { "Content-Type": "application/json" } });
  };
  const host = document.createElement("div");
  await renderGoogleConnector(host, () => true, { desktop: () => false });
  const headings = byTag(host, "h3").map((item) => item.textContent);
  assert.deepEqual(headings, ["Đọc (1)", "Tạo (1)"]);
  assert.ok(host.textContent.includes("Tạo sự kiện trên lịch Google"));
});

test("every decision code has Vietnamese text in ERRORS", () => {
  for (const code of ["connector_action_not_found", "connector_action_expired", "connector_action_used", "connector_action_conversation_mismatch", "connector_action_unavailable"]) {
    assert.ok(CONNECTOR_ERRORS[code], code);
    assert.equal(ERRORS[code], CONNECTOR_ERRORS[code], code);
  }
});
