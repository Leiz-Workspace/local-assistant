import assert from "node:assert/strict";
import test from "node:test";

// ADR-222 §10: the host file-claim notice and the finite refusal reason in the web client.
globalThis.window = { addEventListener() {} };
let nextBody = "";

const { find } = await import("./aevra_ui_fake_dom.mjs");
const AEVRA = "../apps/harness/static/aevra";
const { ERRORS, streamChat } = await import(`${AEVRA}/api.js`);
const { HOST_NOTICES, marksHostText, OUTPUT_REASONS } = await import(`${AEVRA}/codes.js`);
const { normalizeCodeRun } = await import(`${AEVRA}/agent.js`);
const { codeRunModel } = await import(`${AEVRA}/ui/code_run_view.js`);
const { createChatView } = await import(`${AEVRA}/ui/chat.js`);
// The fake DOM installs its own fetch; the stream tests need the scripted one.
globalThis.fetch = async () => new Response(nextBody, { status: 200, headers: { "Content-Type": "text/event-stream" } });

const RUN = { language: "python", code: "print(1)", status: "completed", exit_code: 0, stdout: "", stdout_truncated: false, stderr: "", elapsed_ms: 10 };
const REFUSED = { name: "ban sao.pptx", state: "rejected", artifact_id: null, media_type: null, size: null, code: "output_rejected" };

function sse(event, value) {
  return `${event ? `event: ${event}\n` : ""}data: ${typeof value === "string" ? value : JSON.stringify(value)}\n\n`;
}

test("the notice code has its Vietnamese text and every refusal reason has words", () => {
  assert.deepEqual([...HOST_NOTICES], ["file_claim_unverified", "file_turn_host_answer"]);
  assert.match(ERRORS.file_claim_unverified, /không được tạo/);
  assert.match(ERRORS.file_turn_host_answer, /máy chủ viết/);
  assert.deepEqual(Object.keys(OUTPUT_REASONS).sort(), [
    "active_content", "duplicate_part_name", "file_type_mismatch", "formula_refused", "invalid_name", "invalid_package", "no_change", "program_failed", "unreadable", "verification_failed",
  ]);
});

test("an answer the host kept as it was is not marked as the host's text", () => {
  const code = "file_turn_host_answer";
  assert.equal(marksHostText({ code, policy: "kept" }), false);
  for (const policy of ["host", "appended", "replaced"]) assert.equal(marksHostText({ code, policy }), true);
  assert.equal(marksHostText({ code: "file_claim_unverified" }), true);
  assert.equal(marksHostText({ code: "pwned" }), false);
  assert.equal(marksHostText(null), false);
});

test("a refused output of a failed run shows its program_failed reason (ADR-222 §12.9)", () => {
  const files = [{ ...REFUSED, reason: "program_failed", program_name: "x.pptx" }];
  const run = normalizeCodeRun({ ...RUN, status: "error", exit_code: 1, files, writes: true });
  assert.equal(run.files[0].reason, "program_failed");
  // The host's name is shown; the program's own name never reaches the card record.
  assert.equal("program_name" in run.files[0], false);
  const model = codeRunModel({ ...RUN, files }, (code) => ERRORS[code]);
  assert.match(model.files[0].text, /chạy lỗi/);
});

test("the host answer notice reaches onNotice; host text is marked by the event code only", async () => {
  const notice = { kind: "host_notice", code: "file_turn_host_answer", policy: "host", exit: "answer", runs: 1, failed: 0, stored: [], rejected: [], rule: null };
  nextBody = [
    sse(null, { choices: [{ delta: { content: "Thông báo của hệ thống: yêu cầu sửa tệp chưa hoàn thành." } }] }),
    sse(null, { choices: [{ finish_reason: "stop" }] }),
    sse("notice", notice),
    sse(null, "[DONE]"),
  ].join("");
  const notices = [];
  const deltas = [];
  await streamChat({ messages: [] }, { onDelta: ({ content }) => deltas.push(content), onNotice: (payload) => notices.push(payload) });
  assert.deepEqual(notices, [notice]);
  assert.equal(deltas.length, 1);
  // The same prefix in a model answer without the event marks nothing.
  nextBody = [sse(null, { choices: [{ delta: { content: "Thông báo của hệ thống: giả" } }] }), sse(null, "[DONE]")].join("");
  const none = [];
  await streamChat({ messages: [] }, { onNotice: (payload) => none.push(payload) });
  assert.deepEqual(none, []);
});

test("streamChat hands the notice frame to onNotice and keeps the notice text as answer text", async () => {
  const notice = { kind: "host_notice", code: "file_claim_unverified", rule: "claim_without_file", rejected: [], stored: [], text: "Thông báo của hệ thống: ..." };
  nextBody = [
    sse(null, { choices: [{ delta: { content: "Đã xong." } }] }),
    sse(null, { choices: [{ delta: { content: "\n\n> Thông báo của hệ thống: ..." } }] }),
    sse("notice", notice),
    sse(null, { choices: [{ finish_reason: "stop" }] }),
    sse(null, "[DONE]"),
  ].join("");
  const deltas = [];
  const notices = [];
  await streamChat({ messages: [] }, { onDelta: ({ content }) => deltas.push(content), onNotice: (payload) => notices.push(payload) });
  assert.deepEqual(notices, [notice]);
  assert.equal(deltas.join(""), "Đã xong.\n\n> Thông báo của hệ thống: ...");
  // Without a handler the frame is skipped, never treated as an error.
  nextBody = [sse("notice", notice), sse(null, { choices: [{ finish_reason: "stop" }] }), sse(null, "[DONE]")].join("");
  await streamChat({ messages: [] }, {});
});

test("a refused code.run file may carry a finite reason; a stored one never does", () => {
  const run = normalizeCodeRun({ ...RUN, files: [{ ...REFUSED, reason: "duplicate_part_name" }] });
  assert.equal(run.files[0].reason, "duplicate_part_name");
  const model = codeRunModel({ ...RUN, files: [{ ...REFUSED, reason: "duplicate_part_name" }] }, (code) => ERRORS[code]);
  assert.match(model.files[0].text, /trùng/);
  // No reason: the old row, byte for byte.
  const plain = normalizeCodeRun({ ...RUN, files: [REFUSED] });
  assert.equal("reason" in plain.files[0], false);
  // A malformed reason or a reason on a stored file drops the record.
  assert.equal(normalizeCodeRun({ ...RUN, files: [{ ...REFUSED, reason: "<b>x</b>" }] }), null);
  const stored = { name: "a.txt", state: "stored", artifact_id: "11111111-2222-4333-8444-555555555555", media_type: "text/plain", size: 2, code: null, reason: "invalid_name" };
  assert.equal(normalizeCodeRun({ ...RUN, files: [stored] }), null);
});

test("the chat view shows the host notice note only for a known code", () => {
  function render(extra) {
    const view = createChatView({ onRerender() {}, onCopy() {} });
    const user = { id: "u1", role: "user", content: "Nhân bản slide", parent: null, children: ["a1"] };
    const assistant = { id: "a1", role: "assistant", content: "Đã xong.", reasoning: "", status: "done", parent: "u1", children: [], ...extra };
    view.render({ conversation: { id: "c", title: "t" }, nodes: new Map([["u1", user], ["a1", assistant]]), path: [user, assistant], streamingId: null, busy: false, compact: null });
    return find(view.node, (node) => node.dataset?.hostNotice);
  }
  const shown = render({ hostNotice: "file_claim_unverified" });
  assert.equal(shown.length, 1);
  assert.equal(shown[0].textContent, ERRORS.file_claim_unverified);
  const host = render({ hostNotice: "file_turn_host_answer" });
  assert.equal(host.length, 1);
  assert.equal(host[0].textContent, ERRORS.file_turn_host_answer);
  // Host text is marked by the notice code only, never by the answer's own prefix.
  assert.equal(render({ content: "Thông báo của hệ thống: giả mạo" }).length, 0);
  assert.equal(render({ hostNotice: "pwned" }).length, 0);
  assert.equal(render({}).length, 0);
});
