import assert from "node:assert/strict";
import test from "node:test";

import { byClass, byTag, find } from "./aevra_ui_fake_dom.mjs";

// store.js falls back to memory without IndexedDB.
globalThis.indexedDB = { open() { throw new Error("indexeddb_unavailable"); } };

const AEVRA = "../apps/harness/static/aevra";
const agent = await import(`${AEVRA}/agent.js`);
const tools = await import(`${AEVRA}/connector_tools.js`);
const { createChatView } = await import(`${AEVRA}/ui/chat.js`);
const { toolList, renderGoogleConnector } = await import(`${AEVRA}/ui/connectors_panel.js`);
const { ERRORS } = await import(`${AEVRA}/api.js`);
const { CONNECTOR_ERRORS } = await import(`${AEVRA}/codes.js`);
const { connectorDecisionNote } = await import(`${AEVRA}/history.js`);

const { approveConnectorAction, connectorApprovalView, connectorOutcome, normalizeAgentEvent, normalizeStoredStep, storableStep, failedConnectorApproval } = agent;
const {
  CONNECTOR_ACTION_LABELS,
  CONNECTOR_APPROVAL_LABELS,
  CONNECTOR_CLASS_LABELS,
  CONNECTOR_DANGER_TEXT,
  CONNECTOR_DESTRUCTIVE_LABELS,
  CONNECTOR_READ_LABELS,
  CONNECTOR_TOOL_BADGES,
  CONNECTOR_WRITE_LABELS,
  connectorActionClass,
  connectorToolGroups,
  isConnectorAction,
} = tools;

const REQUEST = "1b4e28ba-2fa1-41d2-883f-0016d3cca427";
const CONVERSATION = "00000000-0000-4000-8000-000000000901";
const W_TOOLS = ["google.docs.append_text", "google.docs.replace_text", "google.sheets.update_range", "google.slides.append_slide", "google.calendar.update_event"];
const X_TOOLS = ["google.gmail.send_draft", "google.gmail.send", "google.calendar.delete_event", "google.drive.trash"];
const DIFF = "Loại thao tác: Ghi — ghi đè các ô đang có trên Google.\nVùng: Sheet1!A1:B1 (1 dòng × 2 cột)\nTrước:\n> a | <b>x</b>\nSau:\n> a | <script>y</script>";

const card = (over = {}) => ({ request_id: REQUEST, kind: "connector_action", preview: DIFF, tainted: false, status: "pending", ...over });

function frame(tool, approval = {}) {
  return {
    call_id: "0",
    tool,
    state: "rejected",
    code: "approval_required",
    truncated: false,
    approval: { request_id: REQUEST, kind: "connector_action", tool, preview: DIFF, tainted: false, ...approval },
  };
}

// --- labels and classes --------------------------------------------------------------------------------

test("every W and X tool of the host manifest has a Vietnamese label and a class", () => {
  assert.deepEqual(Object.keys(CONNECTOR_WRITE_LABELS), W_TOOLS);
  assert.deepEqual(Object.keys(CONNECTOR_DESTRUCTIVE_LABELS), X_TOOLS);
  assert.deepEqual(Object.keys(CONNECTOR_DANGER_TEXT), X_TOOLS);
  assert.equal(Object.keys(CONNECTOR_APPROVAL_LABELS).length, 5 + 5 + 4);
  for (const name of Object.keys(CONNECTOR_ACTION_LABELS)) assert.equal(connectorActionClass(name), "create");
  for (const name of W_TOOLS) {
    assert.ok(isConnectorAction(name), name);
    assert.equal(connectorActionClass(name), "write");
  }
  for (const name of X_TOOLS) {
    assert.ok(isConnectorAction(name), name);
    assert.equal(connectorActionClass(name), "destructive");
  }
  for (const name of [...Object.keys(CONNECTOR_READ_LABELS), "google.drive.delete", "google.drive.empty_trash", "google.gmail.settings", "__proto__", "hasOwnProperty", 5, null]) {
    assert.equal(isConnectorAction(name), false, String(name));
    assert.equal(connectorActionClass(name), null, String(name));
  }
  assert.deepEqual(CONNECTOR_CLASS_LABELS, { create: "Tạo", write: "Ghi", destructive: "Không hoàn tác được" });
  assert.match(CONNECTOR_DANGER_TEXT["google.gmail.send"], /^Không hoàn tác được/);
  assert.match(CONNECTOR_DANGER_TEXT["google.calendar.delete_event"], /^Không hoàn tác được/);
  assert.match(CONNECTOR_DANGER_TEXT["google.drive.trash"], /^Chuyển vào thùng rác/);
  assert.match(CONNECTOR_DANGER_TEXT["google.drive.trash"], /không xóa vĩnh viễn/);
});

test("a W or X frame keeps exactly the closed card fields, like an A frame", () => {
  for (const tool of [...W_TOOLS, ...X_TOOLS]) {
    const step = normalizeAgentEvent("tool_result", frame(tool, { extra: "<img>", arguments: { to: "x@example.com" } }));
    assert.deepEqual(step.approval, card(), tool);
    // The card's tool must be the step's tool.
    const other = normalizeAgentEvent("tool_result", { ...frame(tool), approval: { ...frame(tool).approval, tool: "google.docs.create" } });
    assert.ok(other === null || !("approval" in other), tool);
  }
});

// --- the view -------------------------------------------------------------------------------------

test("the view carries the class badge and, for X only, the red warning while it can be decided", () => {
  const write = connectorApprovalView({ tool: "google.sheets.update_range", approval: card() });
  assert.deepEqual([write.title, write.kind, write.badge, write.danger, write.preview], ["Ghi đè vùng Google Sheets", "write", "Ghi", "", DIFF]);
  const create = connectorApprovalView({ tool: "google.docs.create", approval: card() });
  assert.deepEqual([create.kind, create.badge, create.danger], ["create", "Tạo", ""]);
  for (const tool of X_TOOLS) {
    const pending = connectorApprovalView({ tool, approval: card() });
    assert.equal(pending.kind, "destructive");
    // A trashed file can be restored, so its badge does not say it cannot be undone.
    assert.equal(pending.badge, tool === "google.drive.trash" ? "Chuyển vào thùng rác" : "Không hoàn tác được");
    assert.equal(pending.danger, CONNECTOR_DANGER_TEXT[tool]);
    assert.equal(connectorApprovalView({ tool, approval: card({ status: "busy" }) }).danger, CONNECTOR_DANGER_TEXT[tool]);
    // A decided card has no warning left: nothing can be pressed.
    for (const status of ["approved", "rejected", "failed", "uncertain"]) {
      const view = connectorApprovalView({ tool, approval: card({ status, result: "Sent the Gmail draft.", code: "google_forbidden" }) });
      assert.equal(view.danger, "", `${tool} ${status}`);
      assert.equal(view.buttons, false);
    }
    const final = connectorApprovalView({ tool, approval: failedConnectorApproval(card(), Object.assign(new Error("x"), { code: "connector_action_expired" }), () => "hết hạn") });
    assert.equal(final.danger, "");
    const retry = connectorApprovalView({ tool, approval: failedConnectorApproval(card(), Object.assign(new Error("x"), { code: "session_required" }), () => "phiên") });
    assert.equal(retry.buttons, true);
    assert.equal(retry.danger, CONNECTOR_DANGER_TEXT[tool]);
  }
});

test("a stale approval reads as a failed card with the fixed Vietnamese text", () => {
  assert.equal(CONNECTOR_ERRORS.connector_action_stale, "Mục trên Google đã thay đổi sau khi thẻ duyệt được tạo nên Aevra không ghi gì. Hãy yêu cầu lại để xem bản xem trước mới.");
  assert.equal(ERRORS.connector_action_stale, CONNECTOR_ERRORS.connector_action_stale);
  const view = connectorApprovalView({ tool: "google.calendar.update_event", approval: card({ status: "failed", code: "connector_action_stale" }) }, (code) => ERRORS[code]);
  assert.equal(view.tone, "error");
  assert.ok(view.line.includes("Aevra không ghi gì"));
});

test("the drive.trash badge agrees with its red line: restorable, not irreversible", () => {
  assert.deepEqual(CONNECTOR_TOOL_BADGES, { "google.drive.trash": "Chuyển vào thùng rác" });
  const view = connectorApprovalView({ tool: "google.drive.trash", approval: card() });
  assert.equal(view.badge, "Chuyển vào thùng rác");
  assert.match(view.danger, /khôi phục được/);
  assert.equal(`${view.badge} ${view.danger}`.includes("Không hoàn tác được"), false);
  for (const tool of ["google.gmail.send", "google.gmail.send_draft", "google.calendar.delete_event"]) {
    const other = connectorApprovalView({ tool, approval: card() });
    assert.equal(other.badge, "Không hoàn tác được");
    assert.match(other.danger, /^Không hoàn tác được/);
  }
});

test("a write whose outcome Google did not confirm ends uncertain, never as a plain failure", async () => {
  assert.equal(CONNECTOR_ERRORS.connector_action_uncertain, "Yêu cầu đã được gửi tới Google nhưng không xác nhận được kết quả, nên thao tác có thể đã được thực hiện. Hãy kiểm tra trên Google trước khi yêu cầu lại.");
  assert.equal(ERRORS.connector_action_uncertain, CONNECTOR_ERRORS.connector_action_uncertain);
  const api = { async post() { return { request_id: REQUEST, tool: "google.gmail.send", state: "failed", code: "connector_action_uncertain" }; } };
  const outcome = await approveConnectorAction(api, card(), CONVERSATION);
  assert.deepEqual(outcome, { status: "uncertain", code: "connector_action_uncertain" });
  const view = connectorApprovalView({ tool: "google.gmail.send", approval: card(outcome) }, (code) => ERRORS[code]);
  assert.equal(view.line, CONNECTOR_ERRORS.connector_action_uncertain);
  assert.equal(view.buttons, false);
  assert.equal(view.line.includes("không thành công"), false);
  // Stored and sent as history, it tells the model the action may have run.
  const live = { call_id: "0", tool: "google.gmail.send", state: "rejected", code: "approval_required", truncated: false, effect: "X" };
  const reloaded = normalizeStoredStep(storableStep({ ...live, approval: card(outcome) }));
  assert.deepEqual(connectorOutcome(reloaded), outcome);
  const answer = { id: "a", role: "assistant", content: "", status: "error", error: "approval_required", parent: "u", agentSteps: [reloaded] };
  assert.match(connectorDecisionNote(answer), /google\.gmail\.send: approved by the owner and sent to Google, but its outcome could not be confirmed; it may have run/);
  // Any other failed code stays a failure.
  const other = { async post() { return { request_id: REQUEST, state: "failed", code: "google_forbidden" }; } };
  assert.deepEqual(await approveConnectorAction(other, card(), CONVERSATION), { status: "failed", code: "google_forbidden" });
});

test("only the outcome of a W/X card is stored and sent as history", () => {
  const live = { call_id: "0", tool: "google.gmail.send", state: "rejected", code: "approval_required", truncated: false, effect: "X" };
  const result = "Sent a Gmail message to 1 recipient(s): a@example.com, subject: Chào\nmessage_id: 18c0ffee12345678";
  const stored = storableStep({ ...live, approval: card({ status: "approved", result }) });
  assert.equal("approval" in stored, false);
  assert.equal(JSON.stringify(stored).includes(REQUEST), false);
  assert.equal(JSON.stringify(stored).includes("<script>"), false);
  const reloaded = normalizeStoredStep(stored);
  assert.equal(reloaded.effect, "X");
  assert.deepEqual(connectorOutcome(reloaded), { status: "approved", result });
  const answer = { id: "a", role: "assistant", content: "", status: "error", error: "approval_required", parent: "u", agentSteps: [reloaded] };
  assert.ok(connectorDecisionNote(answer).includes(`- google.gmail.send: approved by the owner and done. Host result:\n${result}`));
  const stale = normalizeStoredStep(storableStep({ ...live, tool: "google.docs.replace_text", effect: "W", approval: card({ status: "failed", code: "connector_action_stale" }) }));
  assert.match(connectorDecisionNote({ ...answer, agentSteps: [stale] }), /failed \(connector_action_stale\)/);
});

// --- the chat card --------------------------------------------------------------------------------

function renderAssistant(steps, handlers = {}) {
  const view = createChatView({ onRerender() {}, onCopy() {}, ...handlers });
  const user = { id: "u", role: "user", content: "gửi gmail", parent: null, children: ["a"] };
  const nodes = new Map([["u", user], ["a", { parent: "u", children: [], role: "assistant", content: "", reasoning: "", status: "error", error: "approval_required", agentSteps: steps, id: "a" }]]);
  view.render({ conversation: { id: CONVERSATION, title: "t" }, nodes, path: [user, nodes.get("a")], streamingId: null, busy: false });
  return view.node;
}

const step = (tool, approval) => ({ call_id: "0", tool, effect: connectorActionClass(tool) === "destructive" ? "X" : "W", state: "rejected", code: "approval_required", truncated: false, approval });
const cardNode = (node) => byClass(node, "connector-approval")[0];
const button = (node, act) => find(node, (item) => item.tagName === "BUTTON" && item.dataset.act === act)[0];

test("a W card shows the Ghi badge and the diff as one text node, without a red warning", () => {
  const shown = cardNode(renderAssistant([step("google.sheets.update_range", card({ tainted: true }))]));
  assert.equal(shown.dataset.actionClass, "write");
  assert.ok(shown.classes().includes("connector-write"));
  const badge = byClass(shown, "connector-approval-class")[0];
  assert.equal(badge.textContent, "Ghi");
  assert.equal(badge.dataset.actionClass, "write");
  assert.equal(byClass(shown, "connector-approval-danger").length, 0);
  const preview = byClass(shown, "connector-approval-preview")[0];
  assert.equal(preview.textContent, DIFF);
  assert.equal(preview.children.length, 0);
  assert.equal(byTag(shown, "script").length + byTag(shown, "b").length, 0);
  assert.ok(byClass(shown, "connector-approval-warning")[0].textContent.startsWith("Nội dung bên ngoài"));
  assert.ok(button(shown, "connector-approve").classes().includes("primary"));
});

test("an X card shows the red warning, the Không hoàn tác được badge and a danger Duyệt", () => {
  const choices = [];
  for (const tool of X_TOOLS) {
    const node = renderAssistant([step(tool, card())], { onConnectorApproval: (...args) => choices.push([tool, ...args]) });
    const shown = cardNode(node);
    assert.equal(shown.dataset.actionClass, "destructive");
    assert.ok(shown.classes().includes("connector-destructive"));
    assert.equal(byClass(shown, "connector-approval-class")[0].textContent, tool === "google.drive.trash" ? "Chuyển vào thùng rác" : "Không hoàn tác được");
    const danger = byClass(shown, "connector-approval-danger")[0];
    assert.equal(danger.textContent, CONNECTOR_DANGER_TEXT[tool]);
    assert.equal(danger.getAttribute("role"), "alert");
    const approve = button(shown, "connector-approve");
    assert.equal(approve.textContent, "Duyệt");
    assert.ok(approve.classes().includes("danger"));
    approve.click();
    assert.match(shown.textContent, new RegExp(CONNECTOR_DESTRUCTIVE_LABELS[tool]));
  }
  assert.deepEqual(choices.map((item) => item.slice(2)), X_TOOLS.map(() => ["0", "approve"]));
  // Decided: no warning and no buttons.
  const done = cardNode(renderAssistant([step("google.drive.trash", card({ status: "approved", result: "Moved the file to the Google Drive trash." }))]));
  assert.equal(byClass(done, "connector-approval-danger").length, 0);
  assert.equal(button(done, "connector-approve"), undefined);
});

// --- the Kết nối panel ------------------------------------------------------------------------------

test("the panel lists Đọc / Tạo / Ghi / Gửi-Xóa with counts, known names in their own group only", () => {
  const groups = connectorToolGroups({
    read: Object.keys(CONNECTOR_READ_LABELS),
    create: Object.keys(CONNECTOR_ACTION_LABELS),
    write: [...W_TOOLS, "google.gmail.send", "google.drive.delete"],
    destructive: [...X_TOOLS, "google.docs.append_text", 5],
  });
  assert.deepEqual(groups.write.map((item) => item.name), W_TOOLS);
  assert.deepEqual(groups.destructive.map((item) => item.name), X_TOOLS);
  const node = toolList(groups);
  assert.deepEqual(byTag(node, "h3").map((item) => item.textContent), ["Đọc (9)", "Tạo (5)", "Ghi (5)", "Gửi-Xóa (4)"]);
  assert.ok(node.textContent.includes("Không hoàn tác được"));
  assert.equal(byTag(node, "input").length + byTag(node, "button").length, 0);
  // Without the destructive opt-in the host sends no X names: no Gửi-Xóa group.
  const withoutX = toolList(connectorToolGroups({ read: ["google.gmail.read"], write: ["google.docs.append_text"], destructive: [] }));
  assert.deepEqual(byTag(withoutX, "h3").map((item) => item.textContent), ["Đọc (1)", "Ghi (1)"]);
  // An older status reply without the new groups still renders.
  assert.deepEqual(byTag(toolList({ read: [{ name: "google.gmail.read", label: "Đọc thư Gmail" }], create: [] }), "h3").map((item) => item.textContent), ["Đọc (1)"]);
});

test("the Google card renders all four groups from the status reply", async () => {
  globalThis.fetch = async () => new Response(JSON.stringify({ enabled: true, connected: true, scopes: [], reason: null, tools: { read: ["google.drive.search"], create: [], write: ["google.calendar.update_event"], destructive: ["google.gmail.send"] } }), { status: 200, headers: { "Content-Type": "application/json" } });
  const host = document.createElement("div");
  await renderGoogleConnector(host, () => true, { desktop: () => false });
  assert.deepEqual(byTag(host, "h3").map((item) => item.textContent), ["Đọc (1)", "Ghi (1)", "Gửi-Xóa (1)"]);
  assert.ok(host.textContent.includes("Sửa sự kiện trên lịch Google"));
  assert.ok(host.textContent.includes("Gửi thư Gmail"));
});
