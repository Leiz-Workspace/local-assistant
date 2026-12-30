import assert from "node:assert/strict";
import test from "node:test";
import { MAX_MESSAGES, boundedHistory, buildRequest, byteSize, cutAnswer } from "../apps/harness/static/aevra/history.js";

function conversation(turns) {
  const messages = [];
  for (let index = 0; index < turns; index += 1) {
    messages.push({ role: "user", content: `u${index}` }, { role: "assistant", content: `a${index}` });
  }
  messages.push({ role: "user", content: "current" });
  return messages;
}

test("keeps a short conversation unchanged", () => {
  const messages = conversation(3);
  assert.deepEqual(boundedHistory(messages), messages);
});

test("trims by message count to whole pairs ending with the current turn", () => {
  const kept = boundedHistory(conversation(128));
  assert.equal(kept.length, 255);
  assert.equal(kept[0].role, "user");
  assert.equal(kept.at(-1).content, "current");
  kept.forEach((message, index) => assert.equal(message.role, index % 2 ? "assistant" : "user"));
});

test("trims by bytes without starting on an assistant turn", () => {
  const messages = conversation(10);
  const kept = boundedHistory(messages, { maxBytes: byteSize(messages.at(-1)) + byteSize(messages.at(-2)) + 1 });
  assert.deepEqual(kept, [messages.at(-1)]);
  assert.deepEqual(boundedHistory([]), []);
});

function path(pairs, current = "current") {
  const messages = [];
  for (let index = 0; index < pairs; index += 1) {
    messages.push({ role: "user", content: `u${index}` }, { role: "assistant", content: `a${index}`, status: "done" });
  }
  messages.push({ role: "user", content: current });
  return messages;
}

test("buildRequest counts dropped question/answer pairs, not messages", () => {
  const full = path(3);
  const keep = byteSize({ role: "user", content: "u2" }) + byteSize({ role: "assistant", content: "a2" }) + byteSize({ role: "user", content: "current" });
  const request = buildRequest(full, "", keep);
  assert.deepEqual(request.messages.map((message) => message.content), ["u2", "a2", "current"]);
  assert.equal(request.droppedPairs, 2);
  assert.equal(buildRequest(full, "", 1e9).droppedPairs, 0);
});

test("buildRequest returns null when the current turn alone does not fit", () => {
  assert.equal(buildRequest(path(1, "x".repeat(500)), "", 100), null);
});

test("buildRequest skips answers that failed or are empty", () => {
  const messages = [
    { role: "user", content: "u0" }, { role: "assistant", content: "partial", status: "error" },
    { role: "user", content: "u1" }, { role: "assistant", content: "  ", status: "done" },
    { role: "user", content: "u2" }, { role: "assistant", content: "kept", status: "stopped" },
    { role: "user", content: "current" },
  ];
  const request = buildRequest(messages, "", 1e9);
  assert.deepEqual(request.messages.map((message) => message.content), ["u2", "kept", "current"]);
  assert.equal(request.droppedPairs, 0);
});

test("a cut answer with text is history, whatever cut it (compaction included)", async () => {
  const cut = (n, error, content = `phần ${n}`) => [{ id: `u${n}`, role: "user", content: `hỏi ${n}` }, { id: `a${n}`, role: "assistant", content, status: "error", error }];
  const messages = [
    ...cut(1, "incomplete_completion"), ...cut(2, "stream_timeout"), ...cut(3, "stream_limit"),
    ...cut(4, "incomplete_completion", " \n"), ...cut(5, "approval_required"), ...cut(6, undefined), ...cut(7, "inference_unavailable"), ...cut(9, "network_unavailable"),
    { id: "u8", role: "user", content: "Viết tiếp" },
  ];
  const kept = ["hỏi 1", "phần 1", "hỏi 2", "phần 2", "hỏi 3", "phần 3", "hỏi 7", "phần 7", "hỏi 9", "phần 9"];
  assert.deepEqual(buildRequest(messages, "", 1e9).messages.map((message) => message.content), [...kept, "Viết tiếp"]);
  assert.deepEqual(compactRequest(messages, null).body.messages.map((message) => message.content), kept);
  assert.deepEqual(messages.filter(cutAnswer).map((message) => message.id), ["a1", "a2", "a3", "a7", "a9"]);
  assert.equal(cutAnswer({ role: "assistant", status: "stopped", content: "x" }), false);
  assert.equal(cutAnswer(null), false);
  // A record of an older page over a path with such an answer still matches: digests ignore the status.
  const digests = await compactDigests(messages.slice(0, 2));
  assert.deepEqual(await compactDigests([messages[0], { ...messages[1], status: "done", error: undefined }]), digests);
});

test("buildRequest puts the system message first and leaves room for it in the count", () => {
  const request = buildRequest(path(200), "rules", 1e9);
  assert.equal(request.messages[0].role, "system");
  assert.equal(request.messages.length, MAX_MESSAGES);
  assert.equal(request.messages.at(-1).content, "current");
  assert.equal(request.messages[1].role, "user");
});

test("conversation search ignores diacritics and Unicode normalization (audit finding 38)", async () => {
  const { searchKey, titleMatches } = await import("../apps/harness/static/aevra/history.js");
  const nfd = "Hội thoại về hợp đồng".normalize("NFD");
  assert.ok(titleMatches(nfd, "hợp đồng".normalize("NFC")));
  assert.ok(titleMatches(nfd, "hop dong"));
  assert.ok(titleMatches("Hóa đơn tháng 3", "hoa don"));
  assert.ok(titleMatches("Hóa đơn tháng 3", "HÓA  ĐƠN"));
  assert.ok(titleMatches("Bất kỳ", ""));
  assert.ok(!titleMatches("Hóa đơn tháng 3", "hợp đồng"));
  assert.equal(searchKey("  Đà   Lạt "), "da lat");
});

// ADR-208 §5.4: the compact path, host stubs and the /context/compact body.
const {
  MAX_TURN_TOOL_CALLS,
  MAX_TURN_TOOLS_BYTES,
  SEND_COMPACT_TOOLS,
  SEND_TURN_TOOLS,
  compactDigests,
  compactRequest,
  sendablePairs,
  turnToolCalls,
} = await import("../apps/harness/static/aevra/history.js");

/** buildRequest as shipped before ADR-208, kept verbatim to prove the legacy path is unchanged. */
function legacyBuildRequest(path, system, maxBytes) {
  const turns = [];
  path.forEach((message, index) => {
    if (message.role !== "user") return;
    if (index === path.length - 1) {
      turns.push({ role: "user", content: message.content });
      return;
    }
    const answer = path[index + 1];
    if (answer?.role === "assistant" && answer.content?.trim() && (answer.status === "done" || answer.status === "stopped")) {
      turns.push({ role: "user", content: message.content }, { role: "assistant", content: answer.content });
    }
  });
  const bounded = boundedHistory(turns, { maxMessages: system ? MAX_MESSAGES - 1 : MAX_MESSAGES, maxBytes });
  if (!bounded.length || bounded[bounded.length - 1] !== turns[turns.length - 1]) return null;
  return {
    messages: system ? [{ role: "system", content: system }, ...bounded] : bounded,
    droppedPairs: Math.ceil((turns.length - bounded.length) / 2),
  };
}

function node(id, role, content, extra = {}) {
  return { id, role, content, ...(role === "assistant" ? { status: "done" } : {}), ...extra };
}

/** A path of `pairs` question/answer pairs with ids u0/a0 …, ending with the current question. */
function idPath(pairs, extra = () => ({})) {
  const messages = [];
  for (let index = 0; index < pairs; index += 1) {
    messages.push(node(`u${index}`, "user", `question ${index}`), node(`a${index}`, "assistant", `answer ${index}`, extra(index)));
  }
  messages.push(node("cur", "user", "current"));
  return messages;
}

const ART = "1b4e28ba-2fa1-41d2-883f-0016d3cca427";
const ART2 = "2c5f39cb-3fb2-42e3-994f-1127e4ddb538";

function summary(coveredPairs = 2) {
  return { version: 3, prompt_sha256: "a".repeat(64), model_id: "core", covered_pairs: coveredPairs, items: [], artifacts: [], pinned: [] };
}

test("legacy buildRequest output is byte-identical to the pre-ADR-208 builder", () => {
  const fixtures = [
    [path(0), "", 1e9],
    [path(3), "", 1e9],
    [path(3), "rules", 1e9],
    [path(200), "rules", 1e9],
    [path(200), "", 1e9],
    [path(3), "", byteSize({ role: "user", content: "u2" }) + byteSize({ role: "assistant", content: "a2" }) + byteSize({ role: "user", content: "current" })],
    [path(1, "x".repeat(500)), "", 100],
    [[...path(2).slice(0, 2), { role: "user", content: "u1" }, { role: "assistant", content: "x", status: "error" }, { role: "user", content: "current" }], "sys", 1e9],
    [idPath(12), "system text", 4000],
  ];
  for (const [messages, system, maxBytes] of fixtures) {
    const expected = legacyBuildRequest(messages, system, maxBytes);
    const actual = buildRequest(messages, system, maxBytes);
    if (expected === null) {
      assert.equal(actual, null);
      continue;
    }
    assert.equal(JSON.stringify(actual.messages), JSON.stringify(expected.messages));
    assert.equal(actual.droppedPairs, expected.droppedPairs);
    assert.equal(actual.compact, null);
    assert.deepEqual(actual.turnTools, []);
  }
});

test("compact path without a record sends every pair and a null summary", () => {
  const request = buildRequest(idPath(14), "", 1e9, { compactPath: true });
  assert.equal(request.messages.length, 29);
  assert.deepEqual(request.compact, { summary: null, covered_pairs: 0 });
  // The legacy messages are the same; only the compact field is added.
  assert.equal(JSON.stringify(request.messages), JSON.stringify(legacyBuildRequest(idPath(14), "", 1e9).messages));
});

test("compact record sends only pairs after its boundary, with its summary", () => {
  const record = { boundaryId: "a3", summary: summary(4) };
  const request = buildRequest(idPath(6), "sys", 1e9, { compact: record });
  assert.deepEqual(request.messages.map((message) => message.content), ["sys", "question 4", "answer 4", "question 5", "answer 5", "current"]);
  assert.deepEqual(request.compact, { summary: record.summary, covered_pairs: 4 });
  assert.equal(request.droppedPairs, 0);
  // A boundary right before the current question leaves only the current question.
  const last = buildRequest(idPath(6), "", 1e9, { compact: { boundaryId: "a5", summary: summary(6) } });
  assert.deepEqual(last.messages.map((message) => message.content), ["current"]);
  // A boundary that is not on the path falls back to every pair with no summary.
  const missing = buildRequest(idPath(3), "", 1e9, { compact: { boundaryId: "elsewhere", summary: summary(1) } });
  assert.equal(missing.messages.length, 7);
  assert.deepEqual(missing.compact, { summary: null, covered_pairs: 0 });
});

test("the summary and the stubs take their bytes from the history budget", () => {
  const big = { boundaryId: "a0", summary: { ...summary(1), items: [{ id: "s1", section: "fact", pair: 1, source: "user", text: "x".repeat(200), quotes: ["y".repeat(160)] }] } };
  const messages = idPath(6).map((message) => (message.id === "cur" ? message : { ...message, content: `${message.content} ${"z".repeat(300)}` }));
  const pair = byteSize({ role: "user", content: messages[2].content }) + byteSize({ role: "assistant", content: messages[3].content });
  // Room for four pairs and the null-summary field, not for a real summary.
  const tight = byteSize({ role: "user", content: "current" }) + 4 * pair + 60;
  const plain = buildRequest(messages, "", tight, { compactPath: true });
  assert.equal(plain.droppedPairs, 2);
  const withSummary = buildRequest(messages, "", tight, { compact: big });
  // Five pairs after the boundary; the summary's bytes push one more pair out.
  assert.equal(withSummary.droppedPairs, 2);
  assert.equal(withSummary.messages.length, 7);
  assert.equal(buildRequest(messages, "", tight, { compact: { ...big, boundaryId: "a1" } }).droppedPairs, 1);
});

test("turnTools map explicit tools, agent steps and artifacts onto the user rows of sent pairs", () => {
  const extra = (index) => (index === 0
    ? { tools: [{ id: ART, name: "docx", state: "done", code: null }], artifacts: [{ id: ART, tool: "docx" }] }
    : index === 2
      ? { agentSteps: [
        { call_id: "0", tool: "web.search", state: "completed", code: null },
        { call_id: "1", tool: "web.fetch", state: "failed", code: "web_fetch_timeout" },
        { call_id: "2", tool: "doc.create_docx", state: "completed" },
        { call_id: "3", tool: "memory.remember", state: "rejected", code: "approval_required" },
      ], artifacts: [{ id: ART2.toUpperCase(), tool: "doc.create_docx" }, { id: "not-a-uuid", tool: "x" }] }
      : {});
  const request = buildRequest(idPath(3, extra), "sys", 1e9, { tools: true });
  assert.deepEqual(request.turnTools, [
    { message: 1, calls: [{ tool: "docx", state: "done", artifacts: [ART] }] },
    { message: 5, calls: [
      { tool: "web.search", state: "done" },
      { tool: "web.fetch", state: "failed", code: "web_fetch_timeout" },
      { tool: "doc.create_docx", state: "done", artifacts: [ART2] },
      { tool: "memory.remember", state: "rejected", code: "approval_required" },
    ] },
  ]);
  request.turnTools.forEach((row) => {
    assert.equal(request.messages[row.message].role, "user");
    assert.equal(request.messages[row.message + 1].role, "assistant");
  });
  // Without the system message the indices move down by one.
  assert.deepEqual(buildRequest(idPath(3, extra), "", 1e9, { tools: true }).turnTools.map((row) => row.message), [0, 4]);
  // The lever sends no stubs and leaves the messages unchanged.
  const off = buildRequest(idPath(3, extra), "sys", 1e9, { tools: false });
  assert.deepEqual(off.turnTools, []);
  assert.equal(JSON.stringify(off.messages), JSON.stringify(request.messages));
  // Change 1 ships off until the TPE-2 supplement passes and the owner approves (ADR-208 §7, §13).
  assert.equal(SEND_TURN_TOOLS, false);
  assert.deepEqual(buildRequest(idPath(3, extra), "sys", 1e9).turnTools, []);
  // Compaction keeps its host artifact rows by default.
  assert.equal(SEND_COMPACT_TOOLS, true);
});

test("turnToolCalls skips running records and names outside the schema, and caps calls and artifacts", () => {
  assert.deepEqual(turnToolCalls({ tools: [{ name: "search", state: "running" }], agentSteps: [{ tool: "calc", state: "awaiting" }, { tool: "mcp:files:read", state: "completed" }, { tool: "Web.Search", state: "completed" }, { tool: "calc", state: "completed", code: "Bad Code" }] }), [{ tool: "calc", state: "done" }]);
  const steps = Array.from({ length: 12 }, (_, index) => ({ call_id: String(index), tool: "calc", state: index === 11 ? "cancelled" : "completed" }));
  const calls = turnToolCalls({ agentSteps: steps });
  assert.equal(calls.length, MAX_TURN_TOOL_CALLS);
  assert.equal(calls.at(-1).state, "cancelled");
  const ids = ["0", "1", "2", "3", "4", "5"].map((digit) => `${digit.repeat(8)}-1111-4111-8111-111111111111`);
  const many = turnToolCalls({ agentSteps: [{ tool: "image.generate", state: "completed" }], artifacts: ids.map((id) => ({ id, tool: "image.generate" })) });
  assert.equal(many[0].artifacts.length, 4);
  // Artifacts without any call are dropped; a stale answer object gives no calls.
  assert.deepEqual(turnToolCalls({ artifacts: [{ id: ART, tool: "docx" }] }), []);
  assert.deepEqual(turnToolCalls(null), []);
  // An artifact whose tool matches no call joins the last call.
  assert.deepEqual(turnToolCalls({ agentSteps: [{ tool: "web.search", state: "completed" }, { tool: "calc", state: "completed" }], artifacts: [{ id: ART, tool: "file.convert" }] })[1].artifacts, [ART]);
  // A picture edited later through "Sửa ảnh" is not the output of any call of the turn.
  assert.deepEqual(turnToolCalls({ agentSteps: [{ tool: "image.generate", state: "completed" }, { tool: "search", state: "failed" }], artifacts: [{ id: ART, tool: "image.edit" }] }).map((call) => call.artifacts), [undefined, undefined]);
});

test("stub rows of trimmed pairs are left out and the newest rows win the stub budget", () => {
  const extra = () => ({ agentSteps: [{ tool: "web.search", state: "completed" }] });
  const messages = idPath(4, extra);
  // The stub reserve is taken for every candidate row, so the budget leaves room for all four.
  const keep = byteSize({ role: "user", content: "current" }) + byteSize({ role: "user", content: "question 3" }) + byteSize({ role: "assistant", content: "answer 3" }) + 4 * byteSize({ message: 0, calls: [{ tool: "web.search", state: "done" }] }) + 10;
  const request = buildRequest(messages, "", keep, { tools: true });
  assert.equal(request.droppedPairs, 3);
  assert.deepEqual(request.turnTools, [{ message: 0, calls: [{ tool: "web.search", state: "done" }] }]);
  // 200 answers with 8 long-named calls each exceed the stub budget; only the newest rows stay.
  const name = `t${"x".repeat(60)}`;
  const heavy = idPath(120, () => ({ agentSteps: Array.from({ length: 8 }, (_, index) => ({ call_id: String(index), tool: name, state: "completed" })) }));
  const big = buildRequest(heavy, "", 1e9, { tools: true });
  assert.ok(big.turnTools.length < 120);
  assert.ok(byteSize(big.turnTools) <= MAX_TURN_TOOLS_BYTES + big.turnTools.length * 4);
  assert.equal(big.turnTools.at(-1).message, big.messages.length - 3);
});

test("sendablePairs and compactRequest cover complete pairs after the boundary, oldest first", () => {
  const messages = idPath(5, (index) => (index === 1 ? { status: "error" } : index === 3 ? { agentSteps: [{ tool: "calc", state: "completed" }] } : {}));
  assert.deepEqual(sendablePairs(messages).map((pair) => pair.assistant.id), ["a0", "a2", "a3", "a4"]);
  assert.deepEqual(sendablePairs(messages, { after: "a2" }).map((pair) => pair.assistant.id), ["a3", "a4"]);
  const record = { id: "r1", boundaryId: "a0", summary: summary(1) };
  const { body, pairs } = compactRequest(messages, record, { keepRecent: 1, mode: "manual", preset: "fast", conversationId: "123e4567-e89b-12d3-a456-426614174000" });
  assert.deepEqual(pairs.map((pair) => pair.assistant.id), ["a2", "a3", "a4"]);
  assert.deepEqual(body.messages.map((message) => message.role), ["user", "assistant", "user", "assistant", "user", "assistant"]);
  assert.deepEqual(body.turn_tools, [{ message: 2, calls: [{ tool: "calc", state: "done" }] }]);
  assert.equal(body.previous, record.summary);
  assert.equal(body.keep_recent, 1);
  assert.equal(body.mode, "manual");
  assert.equal(body.preset, "fast");
  assert.equal(body.conversation_id, "123e4567-e89b-12d3-a456-426614174000");
  assert.equal("conversation_id" in compactRequest(messages, null, { conversationId: "c1" }).body, false);
  // Nothing after the boundary: no request.
  assert.equal(compactRequest(messages, { boundaryId: "a4", summary: summary(4) }), null);
  assert.equal(compactRequest([node("cur", "user", "x")], null), null);
});

test("compactRequest cuts oldest-first at the byte bound and the pair cap", () => {
  const messages = idPath(4);
  const pair = byteSize([{ role: "user", content: "question 0" }, { role: "assistant", content: "answer 0" }]);
  const cut = compactRequest(messages, null, { maxBytes: pair * 2 + 1 });
  assert.deepEqual(cut.pairs.map((item) => item.assistant.id), ["a0", "a1"]);
  assert.equal(compactRequest(messages, null, { maxBytes: 10 }), null);
  const long = compactRequest(idPath(140), null);
  assert.equal(long.pairs.length, 127);
  assert.equal(long.body.messages.length, 254);
});

test("compact digests pin ids, roles and text, and change when any of them changes", async () => {
  const base = idPath(2).slice(0, 4);
  const one = await compactDigests(base);
  assert.match(one.pathSha256, /^[0-9a-f]{64}$/);
  assert.match(one.sourceSha256, /^[0-9a-f]{64}$/);
  assert.deepEqual(await compactDigests(structuredClone(base)), one);
  const edited = structuredClone(base);
  edited[1].content = "answer 0 edited";
  const changed = await compactDigests(edited);
  assert.equal(changed.pathSha256, one.pathSha256);
  assert.notEqual(changed.sourceSha256, one.sourceSha256);
  const renamed = structuredClone(base);
  renamed[0].id = "other";
  assert.notEqual((await compactDigests(renamed)).pathSha256, one.pathSha256);
});
