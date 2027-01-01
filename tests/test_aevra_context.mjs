import assert from "node:assert/strict";
import test from "node:test";

// api.js expects a browser; store.js falls back to memory without IndexedDB.
globalThis.window = { addEventListener() {} };
globalThis.indexedDB = { open() { throw new Error("indexeddb_unavailable"); } };
let nextResponse = () => new Response("", { status: 200 });
const fetched = [];
globalThis.fetch = async (url, options) => {
  fetched.push({ url: String(url), options });
  return nextResponse(url, options);
};

const context = await import("../apps/harness/static/aevra/context.js");
const { buildRequest, compactDigests } = await import("../apps/harness/static/aevra/history.js");
const api = await import("../apps/harness/static/aevra/api.js");
const { DEFAULT_AUTO_COMPACT, sanitize } = await import("../apps/harness/static/aevra/preferences.js");

const {
  COMPACT_WAITING,
  MAX_COMPACT_ROUNDS,
  SEND_SKILL_SELECTION,
  STALE_TOAST,
  activeCompact,
  autoCompactBeforeSend,
  chatBody,
  compactFailureText,
  createContextController,
  droppedPairs,
  effectiveThreshold,
  fallbackText,
  usageFailureText,
  recordFrom,
  requestFor,
  skillBody,
  withTools,
} = context;

const START = Date.UTC(2026, 0, 1);
const CONV = "123e4567-e89b-12d3-a456-426614174000";
const SUMMARY = Object.freeze({ version: 3, prompt_sha256: "d".repeat(64), model_id: "core-model", covered_pairs: 1, items: [], artifacts: [], pinned: [] });

function summary(coveredPairs) {
  return { ...structuredClone(SUMMARY), covered_pairs: coveredPairs };
}

function message(id, role, content, extra = {}) {
  return { id, role, content, convId: CONV, createdAt: START, ...(role === "assistant" ? { status: "done" } : {}), ...extra };
}

/** Pairs u0/a0 … u{n-1}/a{n-1}, optionally ending with the current question "cur". */
function pathOf(pairs, { current = true, extra = () => ({}) } = {}) {
  const path = [];
  for (let index = 0; index < pairs; index += 1) path.push(message(`u${index}`, "user", `question ${index}`), message(`a${index}`, "assistant", `answer ${index}`, extra(index)));
  if (current) path.push(message("cur", "user", "current question"));
  return path;
}

let counter = 0;
const newId = () => `rec-${++counter}`;

async function recordAt(path, boundaryId, over = {}) {
  const index = path.findIndex((item) => item.id === boundaryId);
  const prefix = path.slice(0, index + 1);
  const pairs = prefix.filter((item) => item.role === "assistant").length;
  return { id: newId(), convId: CONV, boundaryId, previousId: null, coveredMessages: prefix.length, coveredPairs: pairs, ...(await compactDigests(prefix)), summary: summary(pairs), summaryTokens: 100, status: "applied", mode: "auto", modelId: "core-model", createdAt: START + counter, ...over };
}

// --- activeCompact: which record applies to a path (ADR-208 §5.3) ---

test("the deepest matching record on the path applies", async () => {
  const path = pathOf(6);
  const early = await recordAt(path, "a1");
  const late = await recordAt(path, "a4", { previousId: early.id });
  const result = await activeCompact(path, [late, early]);
  assert.equal(result.record, late);
  assert.deepEqual(result.stale, []);
  assert.deepEqual(await activeCompact(path, []), { record: null, stale: [] });
  assert.deepEqual(await activeCompact(path, null), { record: null, stale: [] });
});

test("an edit before the boundary branches away from it; the original branch keeps its record", async () => {
  const main = pathOf(6);
  const early = await recordAt(main, "a1");
  const late = await recordAt(main, "a4");
  // Editing question 3 makes a sibling u3' whose new branch has no a4.
  const edited = [...main.slice(0, 6), message("u3e", "user", "question 3 edited"), message("a3e", "assistant", "new answer"), message("cur2", "user", "next")];
  const branch = await activeCompact(edited, [early, late]);
  assert.equal(branch.record, early);
  assert.deepEqual(branch.stale, []);
  // An edit of the very first question leaves no record at all on the new branch.
  assert.equal((await activeCompact([message("u0e", "user", "other"), message("a0e", "assistant", "x"), message("c", "user", "y")], [early, late])).record, null);
  assert.equal((await activeCompact(main, [early, late])).record, late);
});

test("regenerating the boundary answer falls back to the previous record", async () => {
  const path = pathOf(6);
  const previous = await recordAt(path, "a2");
  const boundary = await recordAt(path, "a4", { previousId: previous.id });
  const regenerated = [...path.slice(0, 9), message("a4r", "assistant", "regenerated"), message("cur", "user", "current question")];
  assert.equal((await activeCompact(regenerated, [previous, boundary])).record, previous);
});

test("a record whose digests no longer match is reported stale and the next one applies", async () => {
  const path = pathOf(6);
  const early = await recordAt(path, "a1");
  const late = await recordAt(path, "a4");
  const changed = structuredClone(path);
  changed[5].content = "answer 2 edited in place";
  const result = await activeCompact(changed, [early, late]);
  assert.equal(result.record.id, early.id);
  assert.deepEqual(result.stale, [late.id]);
  // A corrupt record (wrong digest, a user boundary or an invalid summary) is never used.
  const corrupt = { ...(await recordAt(path, "a3")), pathSha256: "f".repeat(64) };
  const userBoundary = await recordAt(path, "u3");
  const badSummary = { ...(await recordAt(path, "a5")), summary: { ...SUMMARY, version: 2 } };
  const all = await activeCompact(path, [corrupt, userBoundary, badSummary]);
  assert.equal(all.record, null);
  assert.deepEqual(all.stale.sort(), [corrupt.id, userBoundary.id, badSummary.id].sort());
});

test("a deleted boundary leaves no record for the path", async () => {
  const path = pathOf(4);
  const record = await recordAt(path, "a2");
  const trimmed = path.slice(0, 4);
  assert.deepEqual(await activeCompact(trimmed, [record]), { record: null, stale: [] });
});

// --- thresholds, bodies and notices ---

test("the effective threshold is the conversation override, else the global preference", () => {
  assert.deepEqual(effectiveThreshold({}, { autoCompact: "off", autoCompactChosen: false }), { value: "off", scope: "global", ratio: null, isDefault: true });
  assert.deepEqual(effectiveThreshold({}, { autoCompact: "60", autoCompactChosen: true }), { value: "60", scope: "global", ratio: 0.6, isDefault: false });
  assert.deepEqual(effectiveThreshold({ autoCompact: "auto" }, { autoCompact: "off" }), { value: "auto", scope: "conversation", ratio: 0.85, isDefault: false });
  assert.equal(effectiveThreshold({ autoCompact: null }, { autoCompact: "75", autoCompactChosen: true }).value, "75");
  // Without a valid choice the shipped default applies (auto since ADR-208 Amendment 1).
  assert.equal(effectiveThreshold({ autoCompact: "bogus" }, {}).value, "auto");
  assert.deepEqual(effectiveThreshold(null, null), { value: "auto", scope: "global", ratio: 0.85, isDefault: true });
  assert.deepEqual(effectiveThreshold({}, sanitize({})), { value: "auto", scope: "global", ratio: 0.85, isDefault: true });
  // An owner who explicitly chose Off keeps Off.
  assert.deepEqual(effectiveThreshold({}, sanitize({ autoCompact: "off", autoCompactChosen: true })), { value: "off", scope: "global", ratio: null, isDefault: false });
});

test("the chat body carries a summary or a history policy, never both", () => {
  const path = pathOf(3);
  const legacy = requestFor(path, { threshold: { value: "off" }, system: "", maxBytes: 1e9 });
  assert.equal(legacy.compact, null);
  const body = chatBody(legacy, { preset: "auto", strategy: "evidence-first", history: "sliding-window", threshold: { value: "off" }, conversationId: CONV, turnId: "x", isUuid: (value) => value === CONV });
  assert.deepEqual(Object.keys(body), ["messages", "preset", "context_strategy", "history_policy", "auto_compact", "conversation_id"]);
  assert.deepEqual(body.history_policy, { mode: "sliding-window" });
  const compactPath = requestFor(path, { threshold: { value: "auto" }, system: "", maxBytes: 1e9 });
  const onPath = chatBody(compactPath, { preset: "auto", strategy: "evidence-first", history: "sliding-window", threshold: { value: "auto" } });
  assert.deepEqual(onPath.compact, { summary: null, covered_pairs: 0 });
  assert.equal("history_policy" in onPath, false);
  assert.equal(onPath.auto_compact, "auto");
  const toolPath = pathOf(2, { extra: () => ({ agentSteps: [{ tool: "calc", state: "completed" }] }) });
  // SEND_TURN_TOOLS ships off (ADR-208 §7 change 1), so requestFor sends no stubs.
  assert.deepEqual(requestFor(toolPath, { threshold: { value: "off" }, system: "", maxBytes: 1e9 }).turnTools, []);
  assert.deepEqual(requestFor(toolPath, { threshold: { value: "auto" }, system: "", maxBytes: 1e9 }).turnTools, []);
  const withTools = buildRequest(toolPath, "", 1e9, { tools: true });
  const full = chatBody(withTools, { preset: "fast", strategy: "strict", history: "", threshold: { value: "off" }, attachments: [{ name: "a", content: "b" }], skill: { scope: "workspace", name: "viet-email", label: "/viet-email" }, workspace: "ws" });
  assert.deepEqual(full.turn_tools, [{ message: 0, calls: [{ tool: "calc", state: "done" }] }, { message: 2, calls: [{ tool: "calc", state: "done" }] }]);
  // ADR-210 §5.8: the selection is {scope, name}; the label stays in the browser.
  assert.deepEqual(full.skill, { scope: "workspace", name: "viet-email" });
  assert.equal(full.workspace_id, "ws");
  assert.equal(full.attachments.length, 1);
});

test("a skill selection is sent as {scope, name}; the pre-ADR-210 shape is never re-sent", () => {
  assert.equal(SEND_SKILL_SELECTION, true);
  const request = { messages: [{ role: "user", content: "hi" }] };
  const body = (skill) => chatBody(request, { preset: "fast", strategy: "strict", history: "", threshold: null, skill });
  assert.deepEqual(body({ scope: "user", name: "a", label: "/a" }).skill, { scope: "user", name: "a" });
  assert.deepEqual(skillBody({ scope: "workspace", name: "x-1" }), { scope: "workspace", name: "x-1" });
  for (const skill of [
    null,
    undefined,
    { installation_id: "123e4567-e89b-12d3-a456-426614174000", workspace_id: "123e4567-e89b-12d3-a456-426614174000", label: "old@1" },
    { scope: "system", name: "a" },
    // A conversation kept from the time of the ~/.claude/skills root is shown, never re-sent.
    { scope: "claude", name: "a" },
    { scope: "user", name: "Bad" },
    { scope: "user" },
    "user:a",
  ]) {
    assert.equal("skill" in body(skill), false, JSON.stringify(skill));
    assert.equal(skillBody(skill), null);
  }
});

test("dropped pairs come only from the compact fallback, never from the legacy 11-pair window", () => {
  assert.equal(droppedPairs({ compact: { applied: true }, fallback_dropped_pairs: 2, trimmed_messages: 6 }), 2);
  assert.equal(droppedPairs({ compact: { applied: false }, fallback_dropped_pairs: 0, trimmed_messages: 4 }), 0);
  // The legacy path (and answers stored before P3) report the fixed window as trimmed_messages.
  assert.equal(droppedPairs({ compact: null, trimmed_messages: 8 }), 0);
  assert.equal(droppedPairs({ trimmed_messages: 8, fallback_dropped_pairs: 1 }), 1);
  assert.equal(droppedPairs({ trimmed_messages: 3, fallback_dropped_pairs: 0 }), 0);
  assert.equal(droppedPairs({ trimmed_messages: 0, fallback_dropped_pairs: 0 }), 0);
  assert.equal(droppedPairs({ compact: { applied: true }, fallback_dropped_pairs: -1 }), 0);
  assert.equal(droppedPairs(null), 0);
  assert.equal(fallbackText(3), "Đã bỏ 3 cặp hỏi/đáp cũ nhất khỏi ngữ cảnh vì vượt giới hạn.");
  assert.equal(compactFailureText("Lỗi (x)"), "Không tóm tắt được (Lỗi (x)). Aevra sẽ bỏ các cặp cũ nhất nếu vẫn vượt giới hạn.");
});

test("a compact result becomes a record at the answer ending its last covered pair", async () => {
  const path = pathOf(4);
  const pairs = [0, 1, 2].map((index) => ({ user: path[2 * index], assistant: path[2 * index + 1], index: 2 * index }));
  const previous = { id: "prev" };
  const record = await recordFrom({ summary: summary(3), covered_messages: 4, summary_tokens: 210, status: "partial" }, pairs, path, previous, { convId: CONV, mode: "manual", newId: () => "new", now: () => START + 50 });
  assert.equal(record.boundaryId, "a1");
  assert.equal(record.coveredMessages, 4);
  assert.equal(record.coveredPairs, 3);
  assert.equal(record.previousId, "prev");
  assert.equal(record.status, "partial");
  assert.equal(record.mode, "manual");
  assert.equal(record.modelId, "core-model");
  assert.deepEqual({ pathSha256: record.pathSha256, sourceSha256: record.sourceSha256 }, await compactDigests(path.slice(0, 4)));
  for (const covered of [0, 3, 8, "4", null]) {
    await assert.rejects(recordFrom({ summary: summary(1), covered_messages: covered }, pairs, path, null, { convId: CONV, mode: "auto", newId, now: Date.now }), /compact_invalid_output/);
  }
  await assert.rejects(recordFrom({ summary: { version: 2 }, covered_messages: 2 }, pairs, path, null, { convId: CONV, mode: "auto", newId, now: Date.now }), /compact_invalid_output/);
});

// --- auto-compact before sending (ADR-208 §5.5) ---

const AUTO = { value: "auto", scope: "global", ratio: 0.85, isDefault: false };

function usage(over = {}) {
  return { input_tokens: 1000, untrimmed_tokens: 1000, input_limit: 20000, trimmed_pairs: 0, auto_compact: { value: "auto", ratio: 0.85, trigger_tokens: 17000 }, ...over };
}

function fakePorts({ usages = [], compacts = [], abortOn = null } = {}) {
  const calls = { usage: [], compact: [], saved: [], waiting: [], records: [] };
  const controller = new AbortController();
  return {
    calls,
    controller,
    args: (path, over = {}) => ({
      path,
      record: null,
      threshold: AUTO,
      build: (record) => requestFor(path, { record, threshold: AUTO, system: "", maxBytes: 1e9 }),
      body: (request) => ({ messages: request.messages, compact: request.compact }),
      preset: "auto",
      conversationId: CONV,
      convId: CONV,
      signal: controller.signal,
      usage: async (body, { signal }) => {
        calls.usage.push(body);
        if (abortOn === "usage") controller.abort();
        if (signal?.aborted) throw new DOMException("Aborted", "AbortError");
        const next = usages.length > 1 ? usages.shift() : usages[0];
        if (next instanceof Error) throw next;
        return next;
      },
      compact: async (body, { signal }) => {
        calls.compact.push(body);
        if (abortOn === "compact") controller.abort();
        const next = compacts.length > 1 ? compacts.shift() : compacts[0];
        if (next instanceof Error) throw next;
        if (signal?.aborted && abortOn === "compact-throws") throw new DOMException("Aborted", "AbortError");
        return typeof next === "function" ? next(body) : next;
      },
      save: async (record) => { calls.saved.push(record); },
      newId,
      now: () => START + 99,
      sleep: async () => {},
      onWaiting: (text) => calls.waiting.push(text),
      onRecord: (record) => calls.records.push(record),
      ...over,
    }),
  };
}

const covering = (pairs, status = "applied") => (body) => ({ summary: summary(pairs), covered_messages: 2 * pairs, summary_tokens: 300, status, report: { status }, body });

test("auto-compact does nothing when the threshold is off", async () => {
  const ports = fakePorts({ usages: [usage({ untrimmed_tokens: 99999 })] });
  const off = { value: "off", scope: "global", ratio: null, isDefault: true };
  const path = pathOf(4);
  const result = await autoCompactBeforeSend(ports.args(path, { threshold: off, build: (record) => requestFor(path, { record, threshold: off, system: "", maxBytes: 1e9 }) }));
  assert.equal(result.rounds, 0);
  assert.equal(ports.calls.usage.length, 0);
  assert.equal(result.request.compact, null);
});

test("every turn is measured: a small count on the last answer does not hide a long chat", async () => {
  // Only the first answer carries a context frame, as agent turns send none; 45 long pairs follow.
  const path = pathOf(46, { extra: (index) => (index === 0 ? { context: { input_tokens: 2000, input_limit: 20000, trimmed_messages: 0 }, usage: { completion_tokens: 100 } } : { content: "dài ".repeat(400) }) });
  const ports = fakePorts({ usages: [usage({ untrimmed_tokens: 60000 })], compacts: [covering(10)] });
  const result = await autoCompactBeforeSend(ports.args(path));
  assert.equal(ports.calls.usage.length, 1);
  assert.equal(ports.calls.compact.length, 1);
  assert.equal(result.rounds, 1);
  // Below the trigger the measurement is all that happens; without a pair there is nothing to measure.
  const short = fakePorts({ usages: [usage()] });
  assert.equal((await autoCompactBeforeSend(short.args(pathOf(3)))).rounds, 0);
  assert.deepEqual([short.calls.usage.length, short.calls.compact.length], [1, 0]);
  const first = fakePorts({ usages: [usage()] });
  await autoCompactBeforeSend(first.args(pathOf(0)));
  assert.equal(first.calls.usage.length, 0);
});

test("a turn whose length could not be measured is sent, and a toast says so", async () => {
  const on = { autoCompact: "auto", autoCompactChosen: true, strategy: "evidence-first", history: "", preset: "auto" };
  const send = (reply, signal = new AbortController().signal) => {
    const page = harness({ path: pathOf(4), settings: { ...on }, usageReply: reply });
    return [page, page.controller.prepareSend({ conversation: { id: CONV, preset: "auto" }, path: pathOf(4), system: "", maxBytes: 1e9, signal })];
  };
  const [failing, sent] = send(new api.ApiError("inference_unavailable", 503));
  assert.equal((await sent).request.compact.covered_pairs, 0);
  assert.deepEqual(failing.log.toasts, [[usageFailureText("mô tả inference_unavailable"), "error"]]);
  // A stop is not a failure.
  const [stopped, cut] = send(new DOMException("Aborted", "AbortError"));
  await assert.rejects(cut, { name: "AbortError" });
  assert.deepEqual(stopped.log.toasts, []);
});

test("untrimmed tokens at the trigger start a compaction and the request is rebuilt after its boundary", async () => {
  const path = pathOf(6, { extra: (index) => (index === 1 ? { agentSteps: [{ tool: "web.search", state: "completed" }] } : {}) });
  const ports = fakePorts({ usages: [usage({ untrimmed_tokens: 17000 })], compacts: [covering(4)] });
  const result = await autoCompactBeforeSend(ports.args(path));
  assert.equal(result.rounds, 1);
  assert.equal(result.failed, null);
  assert.deepEqual(ports.calls.waiting, [COMPACT_WAITING]);
  const body = ports.calls.compact[0];
  assert.equal(body.keep_recent, "auto");
  assert.equal(body.mode, "auto");
  assert.equal(body.previous, null);
  assert.equal(body.conversation_id, CONV);
  assert.equal(body.messages.length, 12);
  assert.deepEqual(body.turn_tools, [{ message: 2, calls: [{ tool: "web.search", state: "done" }] }]);
  assert.equal(ports.calls.saved.length, 1);
  const saved = ports.calls.saved[0];
  assert.equal(saved.boundaryId, "a3");
  assert.equal(saved.coveredMessages, 8);
  assert.equal(saved.mode, "auto");
  assert.equal(result.record, saved);
  assert.deepEqual(ports.calls.records, [saved]);
  assert.deepEqual(result.request.messages.map((item) => item.content), ["question 4", "answer 4", "question 5", "answer 5", "current question"]);
  assert.equal(result.request.compact.summary.covered_pairs, 4);
  // One under the trigger: no compaction.
  const under = fakePorts({ usages: [usage({ untrimmed_tokens: 16999 })], compacts: [covering(4)] });
  assert.equal((await autoCompactBeforeSend(under.args(path))).rounds, 0);
  assert.equal(under.calls.compact.length, 0);
});

test("trimmed pairs or a byte drop also trigger a compaction", async () => {
  const path = pathOf(4);
  const trimmed = fakePorts({ usages: [usage({ trimmed_pairs: 1 })], compacts: [covering(2)] });
  assert.equal((await autoCompactBeforeSend(trimmed.args(path))).rounds, 1);
  const bytes = fakePorts({ usages: [usage()], compacts: [covering(2)] });
  let first = true;
  const result = await autoCompactBeforeSend(bytes.args(path, {
    build: (record) => {
      const request = requestFor(path, { record, threshold: AUTO, system: "", maxBytes: 1e9 });
      if (first) {
        first = false;
        return { ...request, droppedPairs: 1 };
      }
      return request;
    },
  }));
  assert.equal(result.rounds, 1);
});

test("a partial result compacts again while still over, at most three times per send", async () => {
  const path = pathOf(10);
  let covered = 0;
  const ports = fakePorts({ usages: [usage({ untrimmed_tokens: 30000 })], compacts: [() => {
    covered += 1;
    return { summary: summary(covered), covered_messages: 2, summary_tokens: 50, status: "partial" };
  }] });
  const result = await autoCompactBeforeSend(ports.args(path));
  assert.equal(result.rounds, MAX_COMPACT_ROUNDS);
  assert.equal(ports.calls.compact.length, 3);
  assert.equal(ports.calls.saved.length, 3);
  // Each round starts after the previous boundary and links to the previous record.
  assert.deepEqual(ports.calls.saved.map((record) => record.boundaryId), ["a0", "a1", "a2"]);
  assert.equal(ports.calls.saved[1].previousId, ports.calls.saved[0].id);
  assert.equal(ports.calls.compact[1].previous.covered_pairs, 1);
  // A partial result that leaves the request under the trigger stops after one round.
  const enough = fakePorts({ usages: [usage({ untrimmed_tokens: 30000 }), usage({ untrimmed_tokens: 100 })], compacts: [covering(1, "partial")] });
  assert.equal((await autoCompactBeforeSend(enough.args(path))).rounds, 1);
  // An applied result stops at once.
  const applied = fakePorts({ usages: [usage({ untrimmed_tokens: 30000 })], compacts: [covering(2)] });
  assert.equal((await autoCompactBeforeSend(applied.args(path))).rounds, 1);
  assert.equal(applied.calls.usage.length, 1);
});

test("a failed compaction continues the turn without a new boundary", async () => {
  const path = pathOf(4);
  for (const code of ["compact_timeout", "compact_none_verified", "inference_busy", "compact_unavailable_for_profile"]) {
    const ports = fakePorts({ usages: [usage({ untrimmed_tokens: 20000 })], compacts: [new api.ApiError(code, 200)] });
    const result = await autoCompactBeforeSend(ports.args(path));
    assert.equal(result.failed, code);
    assert.equal(result.record, null);
    assert.equal(ports.calls.saved.length, 0);
    assert.equal(result.request.compact.summary, null);
  }
  // An unusable result is a failure too.
  const broken = fakePorts({ usages: [usage({ untrimmed_tokens: 20000 })], compacts: [{ summary: summary(1), covered_messages: 99 }] });
  assert.equal((await autoCompactBeforeSend(broken.args(path))).failed, "compact_invalid_output");
  // A lost session is not swallowed.
  const lost = fakePorts({ usages: [usage({ untrimmed_tokens: 20000 })], compacts: [new api.ApiError("session_required", 401)] });
  await assert.rejects(autoCompactBeforeSend(lost.args(path)), /session_required/);
});

test("a usage failure sends the turn as built; a busy usage call is retried", async () => {
  const path = pathOf(4);
  const failed = fakePorts({ usages: [new api.ApiError("inference_unavailable", 503)] });
  const result = await autoCompactBeforeSend(failed.args(path));
  assert.equal(result.usageFailed, "inference_unavailable");
  assert.equal(result.rounds, 0);
  const busy = fakePorts({ usages: [new api.ApiError("context_usage_busy", 429), usage({ untrimmed_tokens: 18000 })], compacts: [covering(2)] });
  assert.equal((await autoCompactBeforeSend(busy.args(path))).rounds, 1);
  assert.equal(busy.calls.usage.length, 2);
  const stuck = fakePorts({ usages: [new api.ApiError("context_usage_busy", 429)] });
  assert.equal((await autoCompactBeforeSend(stuck.args(path))).usageFailed, "context_usage_busy");
  assert.equal(stuck.calls.usage.length, 3);
  // A call replaced by a newer one of the same owner (another tab) is retried the same way.
  const replaced = fakePorts({ usages: [new api.ApiError("context_usage_superseded", 409), usage({ untrimmed_tokens: 18000 })], compacts: [covering(2)] });
  assert.equal((await autoCompactBeforeSend(replaced.args(path))).rounds, 1);
  assert.equal(replaced.calls.usage.length, 2);
});

test("a stop during compaction aborts the turn and writes nothing", async () => {
  const path = pathOf(4);
  // The result arrives after the stop: it is discarded.
  const late = fakePorts({ usages: [usage({ untrimmed_tokens: 20000 })], compacts: [covering(2)], abortOn: "compact" });
  await assert.rejects(autoCompactBeforeSend(late.args(path)), { name: "AbortError" });
  assert.equal(late.calls.saved.length, 0);
  // The stream rejects with an AbortError.
  const thrown = fakePorts({ usages: [usage({ untrimmed_tokens: 20000 })], compacts: [new DOMException("Aborted", "AbortError")] });
  await assert.rejects(autoCompactBeforeSend(thrown.args(path)), { name: "AbortError" });
  assert.equal(thrown.calls.saved.length, 0);
  // A stop during the usage check never reaches the compaction.
  const early = fakePorts({ usages: [usage({ untrimmed_tokens: 20000 })], compacts: [covering(2)], abortOn: "usage" });
  await assert.rejects(autoCompactBeforeSend(early.args(path)), { name: "AbortError" });
  assert.equal(early.calls.compact.length, 0);
});

test("nothing left to summarize sends the turn as it is", async () => {
  const ports = fakePorts({ usages: [usage({ untrimmed_tokens: 20000 })], compacts: [covering(1)] });
  const result = await autoCompactBeforeSend(ports.args([message("only", "user", "x".repeat(10))]));
  assert.equal(result.rounds, 0);
  assert.equal(ports.calls.compact.length, 0);
  // A first message is not even measured; neither is a turn right after the boundary.
  assert.equal(ports.calls.usage.length, 0);
  const path = pathOf(3);
  const record = await recordAt(path, "a2");
  await autoCompactBeforeSend(ports.args(path, { record }));
  assert.equal(ports.calls.usage.length, 0);
});

// --- the controller the Context panel codes against (ADR-208 §5.8) ---

function harness({ path = pathOf(3, { current: false }), conversation = { id: CONV, title: "Hội thoại", preset: "auto" }, settings = { autoCompact: "off", autoCompactChosen: true, strategy: "evidence-first", history: "", preset: "auto" }, records = [], profileCore = true, readOnly = false, busy = false, usageReply = usage(), compactReply = covering(1), saveError = null, newConversation = undefined } = {}) {
  const log = { reserved: [], usage: [], compact: [], saved: [], deleted: [], toasts: [], settings: [], conversations: [], busy: [], changes: 0 };
  const stored = [...records];
  const view = { conversation, path, busy, readOnly };
  const controller = createContextController();
  controller.bind({
    getState: () => (view.conversation ? view : null),
    profileCore: () => profileCore,
    settings,
    updateSettings: (patch) => {
      log.settings.push(patch);
      Object.assign(settings, patch);
    },
    updateConversation: (id, patch) => {
      log.conversations.push([id, patch]);
      Object.assign(view.conversation, patch);
    },
    listCompacts: async (id) => stored.filter((record) => record.convId === id),
    saveCompact: async (record) => {
      if (saveError) throw saveError;
      log.saved.push(record);
      stored.push(record);
    },
    deleteCompacts: async (ids) => {
      log.deleted.push(...ids);
      for (const id of ids) stored.splice(stored.findIndex((record) => record.id === id), 1);
    },
    usage: async (body, { signal }) => {
      log.usage.push(body);
      const reply = typeof usageReply === "function" ? await usageReply(body, signal) : usageReply;
      if (reply instanceof Error) throw reply;
      return reply;
    },
    compactStream: async (body, { signal }) => {
      log.compact.push(body);
      const reply = typeof compactReply === "function" ? await compactReply(body, signal) : compactReply;
      if (reply instanceof Error) throw reply;
      return reply;
    },
    system: () => "",
    maxBytes: (system, attachments) => {
      log.reserved.push(attachments.map((item) => item.name));
      return 1e9;
    },
    getDraft: () => view.draft || null,
    newConversation,
    isUuid: (value) => value === CONV,
    toast: (text, tone) => log.toasts.push([text, tone || "info"]),
    announce: () => {},
    describe: (error) => `mô tả ${error?.code}`,
    markBusy: (id, value) => log.busy.push([id, value]),
    onChange: () => { log.changes += 1; },
    newId,
    now: () => START + 7,
    sleep: async () => {},
    setTimer: (callback) => setTimeout(callback, 0),
    clearTimer: (timer) => clearTimeout(timer),
  });
  return { controller, log, view, stored, settings };
}

const settle = () => new Promise((resolve) => setTimeout(resolve, 5));

// Wait for asynchronous controller work (hashing, storage) without assuming it fits a fixed timer.
async function until(predicate, timeoutMs = 2000) {
  const deadline = Date.now() + timeoutMs;
  while (!predicate()) {
    if (Date.now() > deadline) throw new Error("condition not reached in time");
    await settle();
  }
}

test("without a conversation nothing can be compacted; the shipped default is auto with no pending reason", async () => {
  assert.equal(DEFAULT_AUTO_COMPACT, "auto");
  const { controller } = harness({ conversation: null, settings: { ...sanitize({}) } });
  const snapshot = controller.snapshot();
  assert.equal(snapshot.conversationId, null);
  assert.equal(snapshot.canCompact, false);
  assert.equal(snapshot.compactBlockedReason, "no_conversation");
  assert.equal(snapshot.defaultReason, null);
  assert.deepEqual(snapshot.threshold, { value: "auto", scope: "global", ratio: 0.85, isDefault: true });
  assert.deepEqual(await controller.compactNow(), { ok: false, code: "no_conversation" });
  assert.equal(controller.compactView(), null);
});

test("compactNow blocks with a reason: read only, profile, busy, nothing", async () => {
  assert.equal(harness({ readOnly: true }).controller.snapshot().compactBlockedReason, "read_only");
  assert.equal(harness({ profileCore: false }).controller.snapshot().compactBlockedReason, "profile");
  assert.equal(harness({ busy: true }).controller.snapshot().compactBlockedReason, "busy");
  const empty = harness({ path: [message("u0", "user", "x"), message("a0", "assistant", "", { status: "error" })] });
  assert.equal(empty.controller.snapshot().compactBlockedReason, "nothing");
  assert.deepEqual(await empty.controller.compactNow(), { ok: false, code: "nothing" });
  const ready = harness();
  assert.equal(ready.controller.snapshot().canCompact, true);
  assert.equal(ready.controller.snapshot().compactBlockedReason, null);
});

test("manual compaction keeps the newest pair, saves the record and shows the divider", async () => {
  const { controller, log } = harness({ compactReply: covering(2) });
  const seen = [];
  const stop = controller.subscribe((snapshot) => seen.push(snapshot.compacting?.mode || null));
  const outcome = await controller.compactNow();
  stop();
  assert.deepEqual(outcome, { ok: true });
  assert.equal(log.compact[0].keep_recent, 1);
  assert.equal(log.compact[0].mode, "manual");
  assert.equal(log.compact[0].messages.length, 6);
  assert.ok(seen.includes("manual"));
  assert.deepEqual(log.busy, [[CONV, true], [CONV, false]]);
  assert.equal(log.saved.length, 1);
  assert.equal(log.saved[0].boundaryId, "a1");
  assert.equal(log.saved[0].mode, "manual");
  await settle();
  const snapshot = controller.snapshot();
  assert.equal(snapshot.compact.id, log.saved[0].id);
  assert.equal(snapshot.compact.coveredMessages, 4);
  assert.equal(snapshot.compacting, null);
  assert.deepEqual(controller.compactView(), { boundaryId: "a1", coveredMessages: 4, createdAt: START + 7, mode: "manual", summary: log.saved[0].summary });
  assert.ok(log.toasts.some(([text]) => text === "Đã tóm tắt 4 tin nhắn trước."));
  // One pair left after the boundary: nothing is kept back.
  const single = harness({ path: pathOf(1, { current: false }), compactReply: covering(1) });
  await single.controller.compactNow();
  assert.equal(single.log.compact[0].keep_recent, 0);
});

test("a failed manual compaction reports its code and writes nothing", async () => {
  const { controller, log } = harness({ compactReply: new api.ApiError("compact_none_verified", 200) });
  assert.deepEqual(await controller.compactNow(), { ok: false, code: "compact_none_verified" });
  assert.equal(log.saved.length, 0);
  assert.deepEqual(log.toasts.at(-1), ["Không tóm tắt được hội thoại: mô tả compact_none_verified", "error"]);
  assert.equal(controller.snapshot().compacting, null);
  assert.deepEqual(log.busy.at(-1), [CONV, false]);
  // With the Context panel open the panel reports the outcome, so no toast is added.
  const open = harness({ compactReply: new api.ApiError("compact_timeout", 200) });
  open.controller.setPanelOpen(true);
  assert.deepEqual(await open.controller.compactNow(), { ok: false, code: "compact_timeout" });
  assert.equal(open.log.toasts.length, 0);
  open.controller.setPanelOpen(false);
});

test("cancelling a manual compaction aborts it and writes nothing", async () => {
  let release;
  const { controller, log } = harness({ compactReply: (body, signal) => new Promise((resolve, reject) => {
    release = () => resolve(covering(1)(body));
    signal.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")));
  }) });
  const running = controller.compactNow();
  await settle();
  assert.equal(controller.snapshot().compacting.mode, "manual");
  assert.equal(controller.snapshot().compactBlockedReason, "busy");
  controller.cancelCompact();
  assert.deepEqual(await running, { ok: false, code: "cancelled" });
  release();
  assert.equal(log.saved.length, 0);
  assert.equal(controller.snapshot().compacting, null);
});

test("the threshold is written globally or for this conversation only", async () => {
  const { controller, log, view } = harness();
  controller.setThreshold("60");
  assert.deepEqual(log.settings, [{ autoCompact: "60", autoCompactChosen: true }]);
  assert.deepEqual(controller.snapshot().threshold, { value: "60", scope: "global", ratio: 0.6, isDefault: false });
  controller.setThreshold("auto", { scope: "conversation" });
  assert.deepEqual(log.conversations, [[CONV, { autoCompact: "auto" }]]);
  assert.equal(controller.snapshot().threshold.scope, "conversation");
  controller.setThreshold(null, { scope: "conversation" });
  assert.equal(view.conversation.autoCompact, null);
  assert.equal(controller.snapshot().threshold.value, "60");
  // Invalid values change nothing.
  controller.setThreshold("33");
  controller.setThreshold(null);
  controller.setThreshold("85", { scope: "conversation" });
  assert.equal(log.settings.length, 1);
  assert.equal(log.conversations.length, 2);
});

test("usage refreshes are debounced, probe the last answer and report errors", async () => {
  const { controller, log } = harness();
  await Promise.all([controller.refreshUsage(), controller.refreshUsage({ detail: true })]);
  assert.equal(log.usage.length, 1);
  const body = log.usage[0];
  // No draft: the body ends with the last answer and the server adds its probe.
  assert.equal(body.messages.at(-1).role, "assistant");
  assert.equal(body.messages.length, 6);
  assert.equal(body.detail, true);
  assert.equal(body.auto_compact, "off");
  assert.equal(body.conversation_id, CONV);
  assert.equal(controller.snapshot().usage.input_tokens, 1000);
  assert.equal(controller.snapshot().usageState, "idle");
  const failing = harness({ usageReply: new api.ApiError("inference_unavailable", 503) });
  await failing.controller.refreshUsage();
  assert.equal(failing.controller.snapshot().usageState, "error");
  assert.equal(failing.controller.snapshot().usageError, "inference_unavailable");
});

test("a draft is measured as the current message", async () => {
  const { controller, log, view } = harness();
  view.draft = { text: "bản nháp" };
  await controller.refreshUsage();
  assert.deepEqual(log.usage[0].messages.at(-1), { role: "user", content: "bản nháp" });
  assert.equal("probe" in log.usage[0], false);
  assert.equal("catalog" in log.usage[0], false);
});

test("an empty conversation is measured with a stand-in message the server is told about", async () => {
  const { controller, log } = harness({ path: [] });
  await controller.refreshUsage();
  assert.equal(log.usage[0].probe, true);
  assert.deepEqual(log.usage[0].messages, [{ role: "user", content: "…" }]);
  assert.equal(controller.snapshot().usage.input_tokens, 1000);
});

test("a chat not stored yet is measured with the settings it would start with", async () => {
  const fresh = harness({ conversation: null, path: [] });
  // Without those settings nothing can be measured, and nothing is left loading.
  await fresh.controller.refreshUsage();
  assert.equal(fresh.log.usage.length, 0);
  assert.equal(fresh.controller.snapshot().usageState, "idle");
  const { controller, log, view } = harness({ conversation: null, path: [], newConversation: () => ({ preset: "deep", systemPrompt: "" }) });
  await controller.refreshUsage();
  assert.equal(log.usage[0].preset, "deep");
  assert.equal(log.usage[0].probe, true);
  assert.equal(controller.snapshot().usage.input_tokens, 1000);
  // The numbers belong to that empty chat only.
  view.conversation = { id: CONV, title: "Hội thoại", preset: "auto" };
  assert.equal(controller.snapshot().usage, null);
});

test("the popover asks for the catalog, keeps it between chats and measures after a turn", async () => {
  const catalog = { tools: {}, skills: [], files: [] };
  const { controller, log, view } = harness({ usageReply: (body) => usage(body.catalog ? { catalog } : {}) });
  await controller.setPopoverOpen(true);
  assert.equal(log.usage[0].catalog, true);
  assert.equal(controller.snapshot().catalog, catalog);
  controller.turnEnded();
  await until(() => log.usage.length === 2);
  assert.equal("catalog" in log.usage[1], false);
  await until(() => controller.snapshot().usage && controller.snapshot().usageState === "idle");
  controller.setPopoverOpen(false);
  // Closed: a turn measures nothing more, and the older measurement gives way to the answer's numbers.
  controller.turnEnded();
  await settle();
  assert.equal(log.usage.length, 2);
  assert.equal(controller.snapshot().usage, null);
  view.conversation = { id: "khac", title: "Khác", preset: "auto" };
  assert.equal(controller.snapshot().catalog, catalog);
});

test("closing the popover while it measures leaves nothing loading", async () => {
  const { controller } = harness({ usageReply: (_, signal) => new Promise((resolve, reject) => signal.addEventListener("abort", () => reject(new DOMException("stop", "AbortError")))) });
  const measuring = controller.setPopoverOpen(true);
  await until(() => controller.snapshot().usageState === "loading");
  controller.setPopoverOpen(false);
  await measuring;
  assert.equal(controller.snapshot().usageState, "idle");
});

test("who waits for a replaced measurement gets the newer one, with the catalog that was asked for", async () => {
  const catalog = { tools: {}, skills: [], files: [] };
  let calls = 0;
  const { controller, log } = harness({ usageReply: (body, signal) => new Promise((resolve, reject) => {
    calls += 1;
    if (calls === 1) signal.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")));
    else setTimeout(() => resolve(usage({ input_tokens: 2000, ...(body.catalog ? { catalog } : {}) })), 5);
  }) });
  const seen = controller.setPopoverOpen(true).then(() => controller.snapshot().measured?.input_tokens);
  await until(() => log.usage.length === 1);
  // The answer ends while the popover still measures.
  controller.turnEnded();
  assert.equal(await seen, 2000);
  assert.equal(log.usage[1].catalog, true);
  assert.equal(controller.snapshot().catalog, catalog);
});

test("closing the popover before its measurement started sends nothing, and the caller is not left waiting", async () => {
  const { controller, log } = harness();
  const waiting = controller.setPopoverOpen(true);
  controller.setPopoverOpen(false);
  await waiting;
  await settle();
  assert.equal(log.usage.length, 0);
  // An open Context page keeps its own measurement when the popover closes.
  controller.setPanelOpen(true);
  controller.setPopoverOpen(false);
  await until(() => log.usage.length === 1);
  assert.equal(log.usage[0].catalog, true);
});

test("a measurement stays the newest number until the chat changes", async () => {
  const fresh = harness({ conversation: null, path: [], newConversation: () => ({ preset: "deep", systemPrompt: "" }) });
  assert.equal(fresh.controller.freshUsage(), null);
  await fresh.controller.setPopoverOpen(true);
  fresh.controller.setPopoverOpen(false);
  assert.equal(fresh.controller.freshUsage().input_tokens, 1000);
  for (const change of [
    (page) => { page.view.conversation.preset = "fast"; },
    (page) => { page.settings.autoCompact = "60"; },
    (page) => { page.view.path = [...page.view.path, { id: "moi", role: "user", content: "x" }]; page.controller.sync(); },
    (page) => { page.view.path = page.view.path.map((message, index, all) => (index === all.length - 1 ? { ...message, content: `${message.content} thêm` } : message)); },
    (page) => page.controller.turnEnded(),
  ]) {
    const page = harness();
    await page.controller.refreshUsage();
    assert.equal(page.controller.freshUsage().input_tokens, 1000);
    change(page);
    assert.equal(page.controller.freshUsage(), null, String(change));
  }
});

test("the tools of every question take their place in the input", () => {
  const plain = { input_tokens: 1000, input_limit: 24000, free: 300, autocompact_buffer: 3600, percent_used: 4, categories: [{ id: "messages", tokens: 1000, in_request: true }, { id: "tools", tokens: null, in_request: false }] };
  const catalog = { tools: { aevra: { count: 16, tokens: 1900, always: { count: 8, tokens: 500 } } } };
  const whole = withTools(plain, catalog);
  assert.deepEqual([whole.input_tokens, whole.percent_used, whole.free, whole.autocompact_buffer], [1500, 6, 0, 3400]);
  assert.deepEqual(whole.categories.at(-1), { id: "tools", tokens: 500, in_request: true });
  assert.equal(whole.categories.length, 2);
  assert.equal(withTools(plain, null), plain);
  assert.equal(withTools(plain, { tools: { aevra: { count: 16, tokens: null, always: { count: 8, tokens: null } } } }), plain);
  assert.equal(withTools(null, catalog), null);
});

test("an older usage call is aborted by a newer one and never overwrites it", async () => {
  let calls = 0;
  const { controller } = harness({ usageReply: (body, signal) => new Promise((resolve, reject) => {
    calls += 1;
    const value = usage({ input_tokens: calls });
    if (calls === 1) signal.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")));
    else resolve(value);
  }) });
  const first = controller.refreshUsage();
  await settle();
  const second = controller.refreshUsage();
  await Promise.all([first, second]);
  assert.equal(controller.snapshot().usage.input_tokens, 2);
});

test("the panel snapshot falls back to the last answer's usage, decision and fallback", () => {
  const path = pathOf(2, { current: false, extra: (index) => (index === 1 ? { context: { input_tokens: 5, compact: { applied: true }, fallback_dropped_pairs: 2, trimmed_messages: 4, usage: usage({ decision: { input_tokens: 900, tools_tokens: 300 } }) } } : {}) });
  const { controller } = harness({ path });
  const snapshot = controller.snapshot();
  assert.equal(snapshot.usage.input_tokens, 1000);
  assert.deepEqual(snapshot.decision, { input_tokens: 900, tools_tokens: 300 });
  assert.deepEqual(snapshot.lastFallback, { droppedPairs: 2, messageId: "a1" });
  // The legacy window is not a fallback, so the panel shows no notice for it.
  const legacy = pathOf(2, { current: false, extra: (index) => (index === 1 ? { context: { input_tokens: 5, compact: null, trimmed_messages: 16 } } : {}) });
  assert.equal(harness({ path: legacy }).controller.snapshot().lastFallback, null);
});

test("a stored record that no longer matches is deleted once with a notice", async () => {
  const path = pathOf(3, { current: false });
  const record = await recordAt(path, "a1");
  const changed = structuredClone(path);
  changed[1].content = "edited";
  const { controller, log } = harness({ path: changed, records: [record] });
  await until(() => log.deleted.length > 0 && log.toasts.length > 0);
  await settle();
  assert.deepEqual(log.deleted, [record.id]);
  assert.deepEqual(log.toasts, [[STALE_TOAST, "info"]]);
  assert.equal(controller.snapshot().compact, null);
});

test("clearing removes every record on the path and the divider", async () => {
  const path = pathOf(4, { current: false });
  const early = await recordAt(path, "a0");
  const late = await recordAt(path, "a2", { previousId: early.id });
  const other = { ...(await recordAt(path, "a3")), boundaryId: "elsewhere" };
  const { controller, log, stored } = harness({ path, records: [early, late, other] });
  // Each record is hashed before it is used; on a busy computer that takes more than one tick.
  for (let turn = 0; turn < 200 && !controller.snapshot().compact; turn += 1) await settle();
  assert.equal(controller.snapshot().compact.id, late.id);
  await controller.clearCompact();
  await settle();
  assert.deepEqual(log.deleted.sort(), [early.id, late.id].sort());
  assert.deepEqual(stored.map((record) => record.id), [other.id]);
  assert.equal(controller.snapshot().compact, null);
  assert.equal(controller.compactView(), null);
});

test("prepareSend applies the stored record and leaves the legacy path alone when off", async () => {
  const path = pathOf(4);
  const record = await recordAt(path, "a1");
  const { controller, log } = harness({ path, records: [record] });
  const sent = await controller.prepareSend({ conversation: { id: CONV, preset: "auto" }, path, system: "", maxBytes: 1e9, signal: new AbortController().signal });
  assert.equal(sent.record.id, record.id);
  assert.equal(sent.request.compact.summary.covered_pairs, 2);
  assert.equal(log.usage.length, 0);
  const plain = harness({ path });
  const legacy = await plain.controller.prepareSend({ conversation: { id: CONV, preset: "auto" }, path, system: "", maxBytes: 1e9, signal: new AbortController().signal });
  assert.equal(legacy.request.compact, null);
  assert.equal(legacy.threshold.value, "off");
});

test("prepareSend auto-compacts over the threshold and toasts a failure", async () => {
  const path = pathOf(4);
  const on = { autoCompact: "auto", autoCompactChosen: true, strategy: "evidence-first", history: "", preset: "auto" };
  const ok = harness({ path, settings: { ...on }, usageReply: usage({ untrimmed_tokens: 18000 }), compactReply: covering(2) });
  const waiting = [];
  const sent = await ok.controller.prepareSend({ conversation: { id: CONV, preset: "auto" }, path, system: "", maxBytes: 1e9, signal: new AbortController().signal, onWaiting: (text) => waiting.push(text) });
  assert.equal(sent.request.compact.summary.covered_pairs, 2);
  assert.equal(ok.log.saved.length, 1);
  assert.deepEqual(waiting, [COMPACT_WAITING]);
  assert.equal(ok.controller.snapshot().compacting, null);
  const failing = harness({ path, settings: { ...on }, usageReply: usage({ untrimmed_tokens: 18000 }), compactReply: new api.ApiError("compact_timeout", 200) });
  const fallback = await failing.controller.prepareSend({ conversation: { id: CONV, preset: "auto" }, path, system: "", maxBytes: 1e9, signal: new AbortController().signal });
  assert.equal(fallback.failed, "compact_timeout");
  assert.deepEqual(fallback.request.compact, { summary: null, covered_pairs: 0 });
  assert.deepEqual(failing.log.toasts.at(-1), [compactFailureText("mô tả compact_timeout"), "error"]);
  // Off the core profile no compaction runs.
  const other = harness({ path, settings: { ...on }, profileCore: false, usageReply: usage({ untrimmed_tokens: 18000 }) });
  await other.controller.prepareSend({ conversation: { id: CONV, preset: "auto" }, path, system: "", maxBytes: 1e9, signal: new AbortController().signal });
  assert.equal(other.log.usage.length, 0);
});

test("prepareSend auto-compacts for an owner who never chose a threshold (shipped default)", async () => {
  const path = pathOf(4);
  const fresh = harness({ path, settings: { ...sanitize({ autoCompact: "off" }) }, usageReply: usage({ untrimmed_tokens: 18000 }), compactReply: covering(2) });
  const seen = [];
  const stop = fresh.controller.subscribe((snapshot) => seen.push(snapshot.compacting?.mode || null));
  const sent = await fresh.controller.prepareSend({ conversation: { id: CONV, preset: "auto" }, path, system: "", maxBytes: 1e9, signal: new AbortController().signal });
  stop();
  assert.equal(sent.threshold.value, "auto");
  assert.equal(sent.threshold.isDefault, true);
  assert.equal(sent.request.compact.summary.covered_pairs, 2);
  assert.equal(fresh.log.saved.length, 1);
  // The Context panel sees the auto-compaction while it runs, and its end.
  assert.ok(seen.includes("auto"));
  assert.equal(fresh.controller.snapshot().compacting, null);
  // An explicit Off stays on the legacy path: no usage call, no compaction.
  const off = harness({ path, settings: { ...sanitize({ autoCompact: "off", autoCompactChosen: true }) }, usageReply: usage({ untrimmed_tokens: 18000 }) });
  const legacy = await off.controller.prepareSend({ conversation: { id: CONV, preset: "auto" }, path, system: "", maxBytes: 1e9, signal: new AbortController().signal });
  assert.equal(legacy.request.compact, null);
  assert.equal(off.log.usage.length, 0);
});

test("a CORE wait during compaction shows its own status, then the compaction status returns", async () => {
  const path = pathOf(4);
  const ports = fakePorts({ usages: [usage({ untrimmed_tokens: 20000 })] });
  const statuses = [];
  const result = await autoCompactBeforeSend(ports.args(path, {
    compact: async (body, { onStatus }) => {
      onStatus({ state: "waiting", holder: "inference" });
      onStatus({ state: "queued", ahead: 1 });
      onStatus({ state: "running" });
      return covering(2)(body);
    },
    onStatus: (frame) => statuses.push(frame.state),
  }));
  assert.equal(result.rounds, 1);
  assert.deepEqual(statuses, ["waiting", "queued"]);
  assert.deepEqual(ports.calls.waiting, [COMPACT_WAITING, COMPACT_WAITING]);
  // The controller marks one auto-compaction, not one per status frame.
  const on = { autoCompact: "auto", autoCompactChosen: true, strategy: "evidence-first", history: "", preset: "auto" };
  const busy = harness({ path, settings: on, usageReply: usage({ untrimmed_tokens: 18000 }), compactReply: covering(2) });
  let started = 0;
  busy.controller.subscribe((snapshot) => { if (snapshot.compacting) started = snapshot.compacting.startedAt; });
  const waiting = [];
  await busy.controller.prepareSend({ conversation: { id: CONV, preset: "auto" }, path, system: "", maxBytes: 1e9, signal: new AbortController().signal, onWaiting: (text) => waiting.push(text) });
  assert.equal(started, START + 7);
  assert.deepEqual(waiting, [COMPACT_WAITING]);
});

test("a record the browser cannot save is never used: the turn goes as built", async () => {
  const path = pathOf(4);
  const ports = fakePorts({ usages: [usage({ untrimmed_tokens: 20000 })], compacts: [covering(2)] });
  const result = await autoCompactBeforeSend(ports.args(path, { save: async () => { throw new Error("quota"); } }));
  assert.equal(result.failed, "compact_save_failed");
  assert.equal(result.record, null);
  assert.equal(result.rounds, 0);
  assert.deepEqual(ports.calls.records, []);
  assert.deepEqual(result.request.compact, { summary: null, covered_pairs: 0 });
  assert.match(api.ERRORS.compact_save_failed, /không lưu được bản tóm tắt/);
  // Through the controller the failure is a toast, never a broken turn.
  const on = { autoCompact: "auto", autoCompactChosen: true, strategy: "evidence-first", history: "", preset: "auto" };
  const broken = harness({ path, settings: on, usageReply: usage({ untrimmed_tokens: 18000 }), compactReply: covering(2), saveError: new Error("quota") });
  const sent = await broken.controller.prepareSend({ conversation: { id: CONV, preset: "auto" }, path, system: "", maxBytes: 1e9, signal: new AbortController().signal });
  assert.equal(sent.failed, "compact_save_failed");
  assert.deepEqual(sent.request.compact, { summary: null, covered_pairs: 0 });
  assert.deepEqual(broken.log.toasts.at(-1), [compactFailureText("mô tả compact_save_failed"), "error"]);
});

test("nothing left to summarize is not a failure: no toast, the turn goes as built", async () => {
  const path = pathOf(3);
  const ports = fakePorts({ usages: [usage({ untrimmed_tokens: 18000 })], compacts: [new api.ApiError("compact_nothing", 200)] });
  const result = await autoCompactBeforeSend(ports.args(path));
  assert.equal(result.failed, null);
  assert.equal(result.nothing, true);
  assert.equal(result.rounds, 0);
  assert.equal(ports.calls.saved.length, 0);
  assert.deepEqual(result.request.compact, { summary: null, covered_pairs: 0 });
  const on = { autoCompact: "60", autoCompactChosen: true, strategy: "evidence-first", history: "", preset: "auto" };
  const quiet = harness({ path, settings: on, usageReply: usage({ untrimmed_tokens: 18000 }), compactReply: new api.ApiError("compact_nothing", 200) });
  const sent = await quiet.controller.prepareSend({ conversation: { id: CONV, preset: "auto" }, path, system: "", maxBytes: 1e9, signal: new AbortController().signal });
  assert.equal(sent.failed, null);
  assert.deepEqual(quiet.log.toasts, []);
});

test("SEND_TURN_TOOLS is the lever of change 1 on every chat and usage body", async () => {
  const fs = await import("node:fs");
  const os = await import("node:os");
  const nodePath = await import("node:path");
  const { pathToFileURL } = await import("node:url");
  const source = new URL("../apps/harness/static/aevra/", import.meta.url);
  const cache = nodePath.join(os.homedir(), ".cache");
  fs.mkdirSync(cache, { recursive: true });
  const root = fs.mkdtempSync(nodePath.join(cache, "aevra-lever-"));
  try {
    const variant = async (name, { turnTools, compactEnabled }) => {
      const dir = nodePath.join(root, name);
      fs.cpSync(source, dir, { recursive: true });
      const history = nodePath.join(dir, "history.js");
      fs.writeFileSync(history, fs.readFileSync(history, "utf8").replace("export const SEND_TURN_TOOLS = false;", `export const SEND_TURN_TOOLS = ${turnTools};`));
      const contextFile = nodePath.join(dir, "context.js");
      fs.writeFileSync(contextFile, fs.readFileSync(contextFile, "utf8").replace("export const COMPACT_ENABLED = true;", `export const COMPACT_ENABLED = ${compactEnabled};`));
      return import(pathToFileURL(contextFile).href);
    };
    const toolPath = pathOf(2, { extra: () => ({ agentSteps: [{ tool: "web.search", state: "completed" }] }) });
    const off = { value: "off" };
    const stubs = [{ message: 0, calls: [{ tool: "web.search", state: "done" }] }, { message: 2, calls: [{ tool: "web.search", state: "done" }] }];
    const on = await variant("on", { turnTools: true, compactEnabled: true });
    const sent = on.requestFor(toolPath, { threshold: off, system: "", maxBytes: 1e9 });
    assert.deepEqual(sent.turnTools, stubs);
    assert.deepEqual(on.chatBody(sent, { preset: "auto", strategy: "evidence-first", history: "", threshold: off }).turn_tools, stubs);
    // The shipped module (false) and the global kill switch both keep stubs out.
    assert.equal("turn_tools" in chatBody(requestFor(toolPath, { threshold: off, system: "", maxBytes: 1e9 }), { preset: "auto", strategy: "evidence-first", history: "", threshold: off }), false);
    const killed = await variant("killed", { turnTools: true, compactEnabled: false });
    assert.deepEqual(killed.requestFor(toolPath, { threshold: off, system: "", maxBytes: 1e9 }).turnTools, []);
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test("prepareSend survives a store failure and sends without a summary", async () => {
  const path = pathOf(2);
  const { controller } = harness({ path });
  const broken = createContextController();
  broken.bind({ getState: () => null, profileCore: () => true, settings: { autoCompact: "off" }, listCompacts: async () => { throw new Error("broken"); }, deleteCompacts: async () => {}, toast: () => {} });
  const sent = await broken.prepareSend({ conversation: { id: CONV }, path, system: "", maxBytes: 1e9, signal: new AbortController().signal });
  assert.equal(sent.record, null);
  assert.equal(sent.request.compact, null);
  assert.ok(controller);
});

// --- api.js: /context/compact stream and the new codes ---

function sse(frames) {
  return () => new Response(frames.join(""), { status: 200, headers: { "Content-Type": "text/event-stream" } });
}

test("compactStream reports status frames and resolves with the compact payload", async () => {
  const result = { summary: summary(2), covered_messages: 4, summary_tokens: 120, status: "applied", report: { status: "applied" } };
  nextResponse = sse([`event: status\ndata: ${JSON.stringify({ state: "waiting", holder: "inference" })}\n\n`, `event: status\ndata: {"state":"running"}\n\n`, `event: compact\ndata: ${JSON.stringify(result)}\n\n`]);
  const statuses = [];
  const payload = await api.compactStream({ messages: [] }, { onStatus: (frame) => statuses.push(frame.state) });
  assert.deepEqual(payload, result);
  assert.deepEqual(statuses, ["waiting", "running"]);
  assert.equal(fetched.at(-1).url, "/api/v1/harness/context/compact");
  assert.equal(fetched.at(-1).options.method, "POST");
});

test("compactStream rejects with the error frame's code, an unfinished stream or an invalid result", async () => {
  nextResponse = sse([`event: status\ndata: {"state":"running"}\n\n`, `event: error\ndata: {"code":"compact_timeout","message":"x"}\n\n`]);
  await assert.rejects(api.compactStream({}), (error) => error.code === "compact_timeout");
  nextResponse = sse([`event: status\ndata: {"state":"running"}\n\n`]);
  await assert.rejects(api.compactStream({}), (error) => error.code === "compact_unfinished");
  nextResponse = sse([`event: compact\ndata: {"covered_messages":"2"}\n\n`]);
  await assert.rejects(api.compactStream({}), (error) => error.code === "compact_invalid_output");
  nextResponse = () => new Response(JSON.stringify({ detail: { code: "compact_invalid" } }), { status: 422 });
  await assert.rejects(api.compactStream({}), (error) => error.code === "compact_invalid" && error.status === 422);
});

test("contextUsage posts the draft body and maps a busy refusal", async () => {
  nextResponse = () => new Response(JSON.stringify(usage()), { status: 200, headers: { "Content-Type": "application/json" } });
  assert.equal((await api.contextUsage({ messages: [] })).input_tokens, 1000);
  assert.equal(fetched.at(-1).url, "/api/v1/harness/context/usage");
  nextResponse = () => new Response(JSON.stringify({ detail: { code: "context_usage_busy" } }), { status: 429 });
  await assert.rejects(api.contextUsage({}), (error) => error.code === "context_usage_busy" && error.status === 429);
});

test("streamChat passes a trailing context_usage frame to onContextUsage", async () => {
  nextResponse = sse([
    `event: context\ndata: ${JSON.stringify({ input_tokens: 5, usage: null, compact: null, fallback_dropped_pairs: 0 })}\n\n`,
    `data: ${JSON.stringify({ choices: [{ delta: { content: "hi" } }] })}\n\n`,
    `event: context_usage\ndata: ${JSON.stringify(usage())}\n\n`,
    "data: [DONE]\n\n",
  ]);
  const seen = [];
  await api.streamChat({}, { onContext: (frame) => seen.push(["context", frame.usage]), onContextUsage: (frame) => seen.push(["usage", frame.input_tokens]), onDelta: ({ content }) => seen.push(["delta", content]) });
  assert.deepEqual(seen, [["context", null], ["delta", "hi"], ["usage", 1000]]);
});

test("every new context code has Vietnamese text", () => {
  for (const code of ["compact_policy_conflict", "compact_invalid", "turn_tools_invalid", "compact_nothing", "compact_input_invalid", "compact_unfinished", "compact_invalid_output", "compact_none_verified", "compact_timeout", "compact_unavailable_for_profile", "context_usage_busy", "context_usage_superseded"]) {
    assert.equal(typeof api.ERRORS[code], "string", code);
    assert.ok(api.ERRORS[code].length > 10, code);
    assert.match(api.describe({ code }), new RegExp(`\\(${code}\\)$`));
  }
});

test("the usage request carries earlier pictures and reserves their bytes", async () => {
  const picture = { name: "a.jpg", content: "Một ngôi nhà." };
  const path = [
    { id: "u1", role: "user", content: "Mô tả ảnh", attachments: [picture] },
    { id: "a1", role: "assistant", content: "Một ngôi nhà.", status: "done" },
  ];
  const { controller, log } = harness({ path });
  await controller.refreshUsage();
  assert.deepEqual(log.usage[0].earlier_pictures, [picture]);
  assert.deepEqual(log.reserved.at(-1), ["a.jpg"]);
});

test("the size of the tools is learned once after the page loads, never in a busy chat or outside CORE", async () => {
  const catalog = { tools: { aevra: { count: 16, tokens: 2000, always: { count: 8, tokens: 1065 } } } };
  const { controller, log, view } = harness({ usageReply: () => ({ ...usage(), catalog }) });
  view.busy = true;
  assert.equal(await controller.learnTools(), false);
  assert.equal(log.usage.length, 0);
  view.busy = false;
  assert.equal(await controller.learnTools(), true);
  assert.equal(log.usage[0].catalog, true);
  assert.equal(controller.catalog().tools.aevra.always.tokens, 1065);
  assert.ok(controller.freshUsage());
  assert.equal(await controller.learnTools(), false);
  assert.equal(log.usage.length, 1);

  const other = harness({ profileCore: false });
  assert.equal(await other.controller.learnTools(), false);
  const failing = harness({ usageReply: new Error("x") });
  assert.equal(await failing.controller.learnTools(), false);
  assert.deepEqual([other.log.usage.length, failing.controller.catalog()], [0, null]);
});
