import assert from "node:assert/strict";
import test from "node:test";

// Force the in-memory fallback; Node has no IndexedDB.
globalThis.indexedDB = { open() { throw new Error("indexeddb_unavailable"); } };
const store = await import("../apps/harness/static/aevra/store.js");

const CONVERSATION = "c1";
const UUID = "123e4567-e89b-12d3-a456-426614174000";
const START = Date.UTC(2026, 0, 1);

function user(over = {}) {
  return { id: "m1", convId: CONVERSATION, role: "user", content: "hi", parent: null, children: ["m2"], createdAt: START, ...over };
}

function assistant(over = {}) {
  return { id: "m2", convId: CONVERSATION, role: "assistant", content: "ok", parent: "m1", children: [], createdAt: START + 1, status: "done", ...over };
}

function wrap(messages, extra = {}) {
  return { format: "aevra-conversations", version: 1, conversations: [{ id: CONVERSATION, title: "t", messages, ...extra }] };
}

async function rejects(messages, extra) {
  await assert.rejects(store.importConversations(wrap(messages, extra)), /invalid_import/);
}

test("rejects an empty user message", () => rejects([user({ content: "   " }), assistant()]));

test("rejects a skill reference that is not a UUID pair", () => rejects([user({ skill: { installation_id: "x", workspace_id: UUID } }), assistant()]));

test("rejects an ADR-210 skill selection with an unknown scope or a bad name", async () => {
  await rejects([user({ skill: { scope: "system", name: "a" } }), assistant()]);
  await rejects([user({ skill: { scope: "user", name: "Bad Name" } }), assistant()]);
  await rejects([user({ skill: { scope: "user" } }), assistant()]);
  await rejects([user({ skill: { scope: "user", name: "a", label: 3 } }), assistant()]);
});

test("imports both skill shapes; the {scope, name} one keeps its label", async () => {
  await store.importConversations({ format: "aevra-conversations", version: 1, conversations: [{ id: "c2", title: "skills", messages: [
    { ...user({ convId: "c2", skill: { scope: "workspace", name: "viet-email" } }) },
    { ...assistant({ convId: "c2" }) },
  ] }] });
  const list = await store.listConversations();
  const loaded = await store.loadConversation(list.find((item) => item.title === "skills").id);
  const question = loaded.messages.find((message) => message.role === "user");
  assert.deepEqual(question.skill, { scope: "workspace", name: "viet-email", label: "/viet-email" });
});

test("rejects timestamps outside the supported range", async () => {
  await rejects([user({ createdAt: 1 }), assistant()]);
  await rejects([user(), assistant()], { updatedAt: Date.now() + 10 * 86400000 });
});

test("rejects parent cycles and duplicate message ids", async () => {
  await rejects([user({ parent: "m2" }), assistant()]);
  await rejects([user(), assistant({ id: "m1" })]);
});

test("rejects an error field that is not an error code", () => rejects([user(), assistant({ error: "<img src=x>" })]));

test("rejects a duplicate count outside 0..10", () => rejects([user(), assistant({ duplicates: 11 })]));

test("rejects names of shortened files that are not a short list of names", async () => {
  for (const shortened of ["a.pdf", [5], Array(11).fill("a.pdf"), ["x".repeat(257)]]) await rejects([user(), assistant({ shortened })]);
});

test("a chat with ten files in a message is imported whole", async () => {
  const attachments = Array.from({ length: 10 }, (_, index) => ({ name: `${index}.txt`, content: "x" }));
  await rejects([user({ attachments: [...attachments, attachments[0]] })]);
  assert.equal(await store.importConversations(wrap([user({ attachments }), assistant({ omitted: 10, shortened: ["0.txt", "1.txt"] })])), 1);
  const { id } = (await store.listConversations()).find((item) => item.title === "t");
  const { messages } = await store.loadConversation(id);
  assert.equal(messages.find((message) => message.role === "user").attachments.length, 10);
  assert.deepEqual(messages.find((message) => message.role === "assistant").shortened, ["0.txt", "1.txt"]);
  await store.deleteConversation(id);
});

test("the earlier files an answer did not read are imported, and nothing else is taken for them", async () => {
  const row = { name: "a.pdf", shown: "none" };
  for (const earlierUnread of ["a.pdf", ["a.pdf"], [null], [{ name: "a.pdf", shown: "all" }], [{ name: "x".repeat(257), shown: "none" }], Array(31).fill(row)]) await rejects([user(), assistant({ earlierUnread })]);
  assert.equal(await store.importConversations(wrap([user(), assistant({ earlierUnread: [{ ...row, extra: "x" }, { name: "b.txt", shown: "part" }] })])), 1);
  const { id } = (await store.listConversations()).find((item) => item.title === "t");
  const { messages } = await store.loadConversation(id);
  assert.deepEqual(messages.find((message) => message.role === "assistant").earlierUnread, [row, { name: "b.txt", shown: "part" }]);
  await store.deleteConversation(id);
});

test("the earlier chats an answer rests on are imported, and nothing else is taken for them", async () => {
  const row = { id: UUID, title: "Báo giá thuê kho", at: START };
  for (const earlierChats of ["x", {}, [null], [{ ...row, id: "c1" }], [{ ...row, title: 5 }], [{ ...row, at: "hôm qua" }], Array(9).fill(row)]) await rejects([user(), assistant({ earlierChats })]);
  assert.equal(await store.importConversations(wrap([user(), assistant({ earlierChats: [{ ...row, extra: "x" }] })])), 1);
  const { id } = (await store.listConversations()).find((item) => item.title === "t");
  assert.deepEqual((await store.loadConversation(id)).messages.find((message) => message.role === "assistant").earlierChats, [row]);
  await store.deleteConversation(id);
});

test("a stamp is a whole number the server takes, whatever an old row holds", () => {
  assert.deepEqual([{ savedAt: 5, createdAt: 3 }, { createdAt: 3 }, { savedAt: 1.5, createdAt: 3 }, { createdAt: -1 }, { createdAt: "3" }, {}].map(store.stampOf), [5, 3, 3, 0, 0, 0]);
});

test("rejects names of left-out files that are not at most ten short texts", async () => {
  for (const omittedNames of ["a.txt", [1], Array(11).fill("a.txt"), ["x".repeat(257)]]) await rejects([user(), assistant({ omitted: 1, omittedNames })]);
});

test("rejects an undecided marker that is not a boolean", () => rejects([user(), assistant({ undecided: "yes" })]));

test("rejects the notice markers of an answer that are not booleans", async () => {
  await rejects([user(), assistant({ unthought: "yes" })]);
  await rejects([user(), assistant({ historyLeftOut: 1 })]);
});

test("carries known metadata and drops unknown fields", async () => {
  const before = (await store.listConversations()).length;
  const count = await store.importConversations(wrap([
    user({ skill: { installation_id: UUID, workspace_id: UUID, label: "Review" }, extra: "dropped" }),
    assistant({ usage: { prompt_tokens: 3, completion_tokens: 2 }, timing: { totalMs: 12.5, firstTokenMs: null }, context: { input_tokens: 10, preset_selected: "fast" }, omitted: 1, omittedNames: ["a.pdf"], duplicates: 2, undecided: true, unthought: true, historyLeftOut: true, hostNotice: "file_claim_unverified", edited: true, error: "stream_timeout" }),
  ]));
  assert.equal(count, 1);
  const list = await store.listConversations();
  assert.equal(list.length, before + 1);
  const loaded = await store.loadConversation(list.find((item) => item.title === "t").id);
  const answer = loaded.messages.find((message) => message.role === "assistant");
  const question = loaded.messages.find((message) => message.role === "user");
  assert.deepEqual(answer.usage, { prompt_tokens: 3, completion_tokens: 2 });
  assert.deepEqual(answer.timing, { totalMs: 12.5 });
  assert.deepEqual(answer.context, { input_tokens: 10 });
  assert.equal(answer.omitted, 1);
  assert.deepEqual(answer.omittedNames, ["a.pdf"]);
  assert.equal(answer.duplicates, 2);
  assert.equal(answer.undecided, true);
  assert.deepEqual([answer.unthought, answer.historyLeftOut, answer.hostNotice], [true, true, "file_claim_unverified"]);
  assert.equal(answer.edited, true);
  assert.equal(answer.error, "stream_timeout");
  assert.equal(question.skill.label, "Review");
  assert.equal("extra" in question, false);
  assert.notEqual(question.id, "m1");
  assert.equal(answer.parent, question.id);
});

test("validates a long linear chain quickly", async () => {
  const chain = Array.from({ length: 10000 }, (_, index) => ({
    id: `n${index}`,
    convId: CONVERSATION,
    role: index % 2 ? "assistant" : "user",
    content: "x",
    parent: index ? `n${index - 1}` : null,
    children: index < 9999 ? [`n${index + 1}`] : [],
    createdAt: START + index,
    status: index % 2 ? "done" : undefined,
  }));
  const started = performance.now();
  assert.equal(await store.importConversations(wrap(chain)), 1);
  assert.ok(performance.now() - started < 5000);
});

test("a conversation without a profile is legacy core; a stamped one keeps its profile", () => {
  assert.equal(store.conversationProfile({ id: "x" }), "core");
  assert.equal(store.conversationProfile({ id: "x", profile: "unrestricted" }), "unrestricted");
  // A malformed stamp is never trusted as a profile name.
  for (const profile of ["", "CORE", " core", "<b>", "a".repeat(40), 7, null]) {
    assert.equal(store.conversationProfile({ id: "x", profile }), "core");
  }
});

test("the main models share every conversation; one of any other profile is locked", () => {
  const core = { id: "a", profile: "core" };
  const unrestricted = { id: "b", profile: "unrestricted" };
  const legacy = { id: "c" };
  assert.equal(store.profileLock(core, "core"), null);
  assert.equal(store.profileLock(legacy, "core"), null);
  assert.equal(store.profileLock(unrestricted, "core"), null);
  assert.equal(store.profileLock(core, "unrestricted"), null);
  assert.equal(store.profileLock(legacy, "unrestricted"), null);
  assert.deepEqual(store.profileLock({ id: "d", profile: "other" }, "core"), { owner: "other", active: "core" });
  assert.deepEqual(store.profileLock(core, "other"), { owner: "core", active: "other" });
  assert.equal(store.profileLock(unrestricted, "unrestricted"), null);
  for (const active of [null, undefined, "", "CORE"]) assert.equal(store.profileLock(unrestricted, active), null);
  assert.equal(store.profileLock(null, "core"), null);
});

test("import keeps a valid profile stamp, leaves a missing one unset, and rejects a malformed one", async () => {
  await store.importConversations(wrap([user(), assistant()], { title: "stamped", profile: "unrestricted" }));
  await store.importConversations(wrap([user(), assistant()], { title: "legacy" }));
  const list = await store.listConversations();
  assert.equal(list.find((item) => item.title === "stamped").profile, "unrestricted");
  assert.equal("profile" in list.find((item) => item.title === "legacy"), false);
  for (const profile of ["", "UNRESTRICTED", "x y", 3, null, "a".repeat(33)]) await rejects([user(), assistant()], { profile });
});

test("export carries the profile stamp so a round trip keeps it", async () => {
  const id = "123e4567-e89b-12d3-a456-426614170001";
  await store.saveConversation({ id, title: "round", createdAt: START, updatedAt: START, currNode: "r2", pinned: false, preset: "fast", systemPrompt: "", profile: "unrestricted" });
  await store.saveMessages([user({ id: "r1", convId: id, children: ["r2"] }), assistant({ id: "r2", convId: id, parent: "r1" })]);
  const exported = await store.exportConversations([id]);
  assert.equal(exported.conversations[0].profile, "unrestricted");
  assert.equal(await store.importConversations(JSON.parse(JSON.stringify(exported))), 1);
  const copies = (await store.listConversations()).filter((item) => item.title === "round");
  assert.equal(copies.length, 2);
  assert.ok(copies.every((item) => item.profile === "unrestricted"));
});

test("import keeps a valid preset, gives a missing one the default (auto), and rejects an unknown one", async () => {
  await store.importConversations(wrap([user(), assistant()], { title: "preset-fast", preset: "fast" }));
  await store.importConversations(wrap([user(), assistant()], { title: "preset-missing" }));
  const list = await store.listConversations();
  assert.equal(list.find((item) => item.title === "preset-fast").preset, "fast");
  assert.equal(list.find((item) => item.title === "preset-missing").preset, "auto");
  for (const preset of ["FAST", "slow", 3]) await rejects([user(), assistant()], { preset });
});

test("tool cards and artifact chips survive an import, re-validated field by field", async () => {
  const ARTIFACT = "1b4e28ba-2fa1-41d2-883f-0016d3cca427";
  const tool = { id: UUID, name: "docx", effect: "A", state: "done", arguments: "báo cáo", code: null, bytes: 900, truncated: false, seconds: 3.5, result: { name: "Báo cáo.docx", blocks: 4 } };
  await store.importConversations({ format: "aevra-conversations", version: 1, conversations: [{ id: "tools", title: "tools", messages: [
    user({ convId: "tools" }),
    assistant({
      convId: "tools",
      tools: [tool, { ...tool, id: "123e4567-e89b-12d3-a456-426614174001", name: "fetch", state: "running" }, { ...tool, name: "shell" }],
      artifacts: [{ id: ARTIFACT, name: "Báo cáo.docx", media_type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document", size: 900, tool: "doc.create_docx", owner_id: UUID }, { id: "x", name: "y" }],
    }),
  ] }] });
  const list = await store.listConversations();
  const loaded = await store.loadConversation(list.find((item) => item.title === "tools").id);
  const answer = loaded.messages.find((message) => message.role === "assistant");
  assert.deepEqual(answer.tools.map((record) => [record.name, record.state, record.code]), [["docx", "done", null], ["fetch", "failed", "tool_cancelled"]]);
  assert.deepEqual(answer.tools[0].result, { name: "Báo cáo.docx", blocks: 4 });
  assert.deepEqual(answer.artifacts, [{ id: ARTIFACT, name: "Báo cáo.docx", media_type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document", size: 900, tool: "doc.create_docx", created_at: null }]);
});

test("rejects more tool records or artifacts than one message can hold", async () => {
  const many = Array.from({ length: 5 }, () => ({}));
  await rejects([user(), assistant({ tools: many })]);
  await rejects([user(), assistant({ artifacts: Array.from({ length: 33 }, () => ({})) })]);
  await rejects([user(), assistant({ tools: "x" })]);
});

test("a kept upload id survives an import; a malformed one is rejected", async () => {
  const id = "0b0f7a52-3c3e-4c1f-9a43-6f7c1d2e9a10";
  await rejects([user({ attachments: [{ name: "a.docx", content: "x", fileId: "../x" }] }), assistant()]);
  const before = (await store.listConversations()).length;
  await store.importConversations(wrap([user({ attachments: [{ name: "a.docx", content: "x", fileId: id }, { name: "b.txt", content: "y" }] }), assistant()], { title: "kept-id" }));
  const list = await store.listConversations();
  assert.equal(list.length, before + 1);
  const loaded = await store.loadConversation(list.find((item) => item.title === "kept-id").id);
  const question = loaded.messages.find((message) => message.role === "user");
  assert.deepEqual(question.attachments, [{ name: "a.docx", content: "x", size: 1, fileId: id }, { name: "b.txt", content: "y", size: 1 }]);
});

// ADR-208 §5.2: store version 2, the compact store and its records.
const { compactDigests } = await import("../apps/harness/static/aevra/history.js");

function fakeDb(existing) {
  const stores = new Map(existing.map((name) => [name, { indexes: [] }]));
  return {
    stores,
    objectStoreNames: { contains: (name) => stores.has(name) },
    createObjectStore(name, options) {
      if (stores.has(name)) throw new Error("ConstraintError");
      const store = { options, indexes: [] };
      stores.set(name, store);
      return { createIndex: (index, key) => store.indexes.push([index, key]) };
    },
  };
}

test("upgrade from version 1 adds the compact store and leaves the others untouched", () => {
  assert.equal(store.VERSION, 3);
  const db = fakeDb(["conversations", "messages"]);
  const before = { conversations: db.stores.get("conversations"), messages: db.stores.get("messages") };
  store.upgrade(db, 1);
  assert.deepEqual([...db.stores.keys()].sort(), ["compact", "conversations", "messages", "projects"]);
  assert.equal(db.stores.get("conversations"), before.conversations);
  assert.equal(db.stores.get("messages"), before.messages);
  assert.deepEqual(db.stores.get("compact").options, { keyPath: "id" });
  assert.deepEqual(db.stores.get("compact").indexes, [["conversation", "convId"]]);
  assert.deepEqual(db.stores.get("projects").options, { keyPath: "id" });
});

test("upgrade from nothing creates all four stores; a current database is left as it is", () => {
  const fresh = fakeDb([]);
  store.upgrade(fresh, 0);
  assert.deepEqual([...fresh.stores.keys()].sort(), ["compact", "conversations", "messages", "projects"]);
  assert.deepEqual(fresh.stores.get("messages").indexes, [["conversation", "convId"]]);
  const current = fakeDb(["conversations", "messages", "compact", "projects"]);
  store.upgrade(current, 3);
  assert.equal(current.stores.size, 4);
  // Called without an event (a test double), the upgrade still works.
  const bare = fakeDb(["conversations"]);
  store.upgrade(bare);
  assert.equal(bare.stores.size, 4);
});

const SUMMARY = Object.freeze({ version: 3, prompt_sha256: "b".repeat(64), model_id: "core-model", covered_pairs: 1, items: [], artifacts: [], pinned: [] });

function record(over = {}) {
  return { id: "k1", convId: "cc", boundaryId: "m2", previousId: null, coveredMessages: 2, coveredPairs: 1, pathSha256: "0".repeat(64), sourceSha256: "1".repeat(64), summary: structuredClone(SUMMARY), summaryTokens: 40, status: "applied", mode: "manual", modelId: "core-model", createdAt: START + 5, ...over };
}

test("compact records are saved, listed oldest first per conversation and deleted", async () => {
  await store.saveCompact(record({ id: "k2", createdAt: START + 9 }));
  await store.saveCompact(record());
  await store.saveCompact(record({ id: "k3", convId: "other" }));
  assert.deepEqual((await store.listCompacts("cc")).map((item) => item.id), ["k1", "k2"]);
  // Stored copies are clones; changing a listed record changes nothing stored.
  (await store.listCompacts("cc"))[0].status = "partial";
  assert.equal((await store.listCompacts("cc"))[0].status, "applied");
  await store.deleteCompacts(["k2"]);
  assert.deepEqual((await store.listCompacts("cc")).map((item) => item.id), ["k1"]);
  await store.deleteCompacts([]);
  await assert.rejects(store.saveCompact({ id: 3 }), /invalid_compact/);
  await store.deleteCompacts(["k1", "k3"]);
});

test("deleting messages deletes the records whose boundary went with them", async () => {
  await store.saveCompact(record({ id: "d1", boundaryId: "x2" }));
  await store.saveCompact(record({ id: "d2", boundaryId: "x4" }));
  await store.saveCompact(record({ id: "d3", convId: "dd", boundaryId: "x4" }));
  assert.deepEqual(await store.deleteCompactsForMessages(["x4", "x5"], "cc"), ["d2"]);
  assert.deepEqual((await store.listCompacts("dd")).map((item) => item.id), ["d3"]);
  // Without a conversation id every record is searched.
  assert.deepEqual(await store.deleteCompactsForMessages(["x2", "x4"]), ["d1", "d3"]);
  assert.deepEqual(await store.listCompacts("cc"), []);
});

test("deleting a conversation or everything also deletes its compact records", async () => {
  const id = "123e4567-e89b-12d3-a456-426614170009";
  await store.saveConversation({ id, title: "gone", createdAt: START, updatedAt: START, currNode: "g2", pinned: false, preset: "auto", systemPrompt: "" });
  await store.saveMessages([user({ id: "g1", convId: id, children: ["g2"] }), assistant({ id: "g2", convId: id, parent: "g1" })]);
  await store.saveCompact(record({ id: "g-k", convId: id, boundaryId: "g2" }));
  await store.saveCompact(record({ id: "keep", convId: "survivor" }));
  await store.deleteConversation(id);
  assert.deepEqual(await store.listCompacts(id), []);
  assert.deepEqual((await store.listCompacts("survivor")).map((item) => item.id), ["keep"]);
  await store.deleteAll();
  assert.deepEqual(await store.listCompacts("survivor"), []);
  assert.deepEqual(await store.listConversations(), []);
});

async function seedCompacted(id, title, extra = {}) {
  await store.saveConversation({ id, title, createdAt: START, updatedAt: START, currNode: "p4", pinned: false, preset: "auto", systemPrompt: "", ...extra });
  const messages = [
    user({ id: "p1", convId: id, children: ["p2"] }),
    assistant({ id: "p2", convId: id, parent: "p1", children: ["p3"], context: { input_tokens: 9, usage: { schema_version: 1, method: "prefix-marginal-v2", exact: true, reason: null, request: "answer", input_tokens: 9, input_limit: 100, auto_compact: { value: "auto", ratio: 0.85, trigger_tokens: 85 }, categories: [{ id: "messages", tokens: 9, in_request: true, children: [{ id: "history", tokens: 4, pairs: 1 }, { id: "<b>", tokens: 1 }], pairs: [{ index: 1, tokens: 4 }] }, { id: "skills", tokens: 0, in_request: true, children: [{ id: "skill_catalog", tokens: 6, in_request: false }] }, { id: "evil", tokens: 1, in_request: true }], decision: { input_tokens: 50, tools_tokens: 20, skill_catalog_tokens: 6 }, router: { prompt_n: 120, cache_n: 100, completion_n: 9, seconds: 0.4, text: "dropped" }, note: "dropped" }, compact: { applied: true, summary_tokens: 30, covered_pairs: 1 }, fallback_dropped_pairs: 2, trimmed_messages: 0 } }),
    user({ id: "p3", convId: id, parent: "p2", children: ["p4"], content: "next" }),
    assistant({ id: "p4", convId: id, parent: "p3", content: "later" }),
  ];
  await store.saveMessages(messages);
  const prefix = messages.slice(0, 2);
  const first = { id: "c-first", convId: id, boundaryId: "p2", previousId: null, coveredMessages: 2, coveredPairs: 1, ...(await compactDigests(prefix)), summary: structuredClone(SUMMARY), summaryTokens: 30, status: "applied", mode: "auto", modelId: "core-model", createdAt: START + 10 };
  await store.saveCompact(first);
  await store.saveCompact({ ...first, id: "c-second", boundaryId: "p4", previousId: "c-first", coveredMessages: 4, summary: { ...structuredClone(SUMMARY), covered_pairs: 2 }, coveredPairs: 2, ...(await compactDigests(messages)), createdAt: START + 20, status: "partial", mode: "manual" });
  return messages;
}

test("export carries compact records without their conversation id; import remaps and re-pins them", async () => {
  const id = "123e4567-e89b-12d3-a456-426614170010";
  await seedCompacted(id, "compacted", { autoCompact: "60" });
  const exported = JSON.parse(JSON.stringify(await store.exportConversations([id])));
  const source = exported.conversations[0];
  assert.deepEqual(source.compacts.map((item) => item.id), ["c-first", "c-second"]);
  assert.ok(source.compacts.every((item) => !("convId" in item)));
  assert.equal(source.autoCompact, "60");
  assert.equal(await store.importConversations(exported), 1);
  const copy = (await store.listConversations()).find((item) => item.title === "compacted" && item.id !== id);
  assert.equal(copy.autoCompact, "60");
  const loaded = await store.loadConversation(copy.id);
  const byOld = new Map(["p1", "p2", "p3", "p4"].map((old, index) => [old, loaded.messages.find((message) => message.content === ["hi", "ok", "next", "later"][index])]));
  const records = await store.listCompacts(copy.id);
  assert.equal(records.length, 2);
  const [first, second] = records;
  assert.ok(!["c-first", "c-second"].includes(first.id));
  assert.equal(first.boundaryId, byOld.get("p2").id);
  assert.equal(second.boundaryId, byOld.get("p4").id);
  assert.equal(second.previousId, first.id);
  assert.equal(first.previousId, null);
  assert.equal(second.coveredMessages, 4);
  assert.equal(second.coveredPairs, 2);
  assert.equal(second.status, "partial");
  assert.equal(second.mode, "manual");
  // The digests are recomputed for the new ids, so the records apply to the imported path.
  const path = ["p1", "p2", "p3", "p4"].map((old) => byOld.get(old));
  const fresh = await compactDigests(path);
  assert.equal(second.pathSha256, fresh.pathSha256);
  assert.equal(second.sourceSha256, fresh.sourceSha256);
  // The stored usage keeps numbers and closed ids only.
  const usage = byOld.get("p2").context.usage;
  assert.equal(usage.method, "prefix-marginal-v2");
  assert.deepEqual(usage.auto_compact, { value: "auto", ratio: 0.85, trigger_tokens: 85 });
  assert.deepEqual(usage.categories.map((item) => item.id), ["messages", "skills"]);
  assert.deepEqual(usage.categories[0].children, [{ id: "history", tokens: 4, pairs: 1 }]);
  assert.equal("pairs" in usage.categories[0], false);
  // Rows no turn measures any more (the skill catalog and the step-0 router) are dropped.
  assert.equal(JSON.stringify(usage).includes("skill_catalog"), false);
  assert.deepEqual(usage.decision, { input_tokens: 50, tools_tokens: 20 });
  assert.equal("router" in usage, false);
  assert.equal("note" in usage, false);
  assert.deepEqual(byOld.get("p2").context.compact, { applied: true, summary_tokens: 30, covered_pairs: 1 });
  assert.equal(byOld.get("p2").context.fallback_dropped_pairs, 2);
});

test("an invalid compact record is dropped and never fails the import", async () => {
  const id = "123e4567-e89b-12d3-a456-426614170011";
  await seedCompacted(id, "dropping");
  const exported = JSON.parse(JSON.stringify(await store.exportConversations([id])));
  const good = exported.conversations[0].compacts[1];
  exported.conversations[0].compacts = [
    good,
    { ...good, id: "user-boundary", boundaryId: "p3" },
    { ...good, id: "missing-boundary", boundaryId: "nowhere" },
    { ...good, id: "old-version", summary: { ...good.summary, version: 2 } },
    { ...good, id: "too-big", summary: { ...good.summary, items: [{ text: "x".repeat(25000) }] } },
    { ...good, id: "too-many", summary: { ...good.summary, items: Array.from({ length: 49 }, () => ({})) } },
    { ...good, id: "bad-status", status: "done" },
    { ...good, id: "bad-time", createdAt: 1 },
    "not a record",
  ];
  exported.conversations[0].title = "dropping-copy";
  exported.conversations[0].autoCompact = "33";
  assert.equal(await store.importConversations(exported), 1);
  const copy = (await store.listConversations()).find((item) => item.title === "dropping-copy");
  assert.equal("autoCompact" in copy, false);
  const records = await store.listCompacts(copy.id);
  assert.equal(records.length, 1);
  // Its previous record was not imported, so the link is cleared.
  assert.equal(records[0].previousId, null);
  // A compacts field that is not a list is ignored.
  exported.conversations[0].compacts = "x";
  exported.conversations[0].title = "no-list";
  assert.equal(await store.importConversations(exported), 1);
  const plain = (await store.listConversations()).find((item) => item.title === "no-list");
  assert.deepEqual(await store.listCompacts(plain.id), []);
});

test("an export without compact records keeps no compacts key (P6.1: the file is now version 2)", async () => {
  const id = "123e4567-e89b-12d3-a456-426614170012";
  await store.saveConversation({ id, title: "plain", createdAt: START, updatedAt: START, currNode: "q2", pinned: false, preset: "auto", systemPrompt: "" });
  await store.saveMessages([user({ id: "q1", convId: id, children: ["q2"] }), assistant({ id: "q2", convId: id, parent: "q1" })]);
  const exported = await store.exportConversations([id]);
  assert.equal(exported.version, 2);
  assert.equal("compacts" in exported.conversations[0], false);
});

test("projects round-trip through the file format v2, and a v1 file still imports (P6.1)", async () => {
  const project = { id: "p1", name: "Việc nhà", createdAt: START };
  await store.saveProject(project);
  assert.deepEqual(await store.listProjects(), [project]);
  const id = "123e4567-e89b-12d3-a456-426614170013";
  await store.saveConversation({ id, title: "in-project", createdAt: START, updatedAt: START, currNode: null, pinned: false, preset: "auto", systemPrompt: "", projectId: "p1" });
  // The export is a v2 file listing the project and the conversation keeps its reference.
  const exported = await store.exportConversations([id]);
  assert.equal(exported.version, 2);
  assert.deepEqual(exported.projects, [project]);
  assert.equal(exported.conversations[0].projectId, "p1");
  assert.equal(await store.importConversations(exported), 1);
  const copy = (await store.listConversations()).find((item) => item.title === "in-project" && item.id !== id);
  assert.equal(copy.projectId, "p1");
  // A v1 file (no projects) imports as before; its conversations have no project.
  const v1 = { format: "aevra-conversations", version: 1, exportedAt: new Date().toISOString(), conversations: exported.conversations.map(({ projectId: _projectId, ...rest }) => rest) };
  assert.equal(await store.importConversations(v1), 1);
  const fromV1 = (await store.listConversations()).find((item) => item.title === "in-project" && item.id !== id && item.id !== copy.id);
  assert.equal("projectId" in fromV1, false);
  // A projectId naming a project that is not in the file is dropped, never left dangling.
  const stray = structuredClone(exported);
  stray.projects = [];
  assert.equal(await store.importConversations(stray), 1);
  const orphan = (await store.listConversations()).find((item) => item.title === "in-project" && item.projectId === undefined);
  assert.ok(orphan);
  await store.deleteProject("p1");
  assert.deepEqual(await store.listProjects(), []);
});

test("import rejects malformed project lists before writing anything", async () => {
  const id = "123e4567-e89b-12d3-a456-426614170014";
  await store.saveConversation({ id, title: "proj-src", createdAt: START, updatedAt: START, currNode: null, pinned: false, preset: "auto", systemPrompt: "" });
  const exported = await store.exportConversations([id]);
  const before = (await store.listConversations()).length;
  for (const projects of [undefined, "x", [null], [{ id: "p", name: "", createdAt: START }], [{ id: "p", name: "n", createdAt: 1 }], Array(1001).fill({ id: "p", name: "n", createdAt: START })]) {
    await assert.rejects(store.importConversations({ ...exported, projects }), /invalid_import/);
  }
  assert.equal((await store.listConversations()).length, before);
  // A project row with extra fields survives only as its known fields.
  await store.importConversations({ ...exported, projects: [{ id: "p2", name: "n", createdAt: START, evil: "<b>" }] });
  const saved = (await store.listProjects()).find((item) => item.id === "p2");
  assert.deepEqual(saved, { id: "p2", name: "n", createdAt: START });
});

test("a project carries instructions up to 8 KiB; the export and import keep them (P6.3)", async () => {
  const instructions = "Trả lời theo mẫu báo cáo. ".repeat(10);
  await store.saveProject({ id: "p3", name: "Báo cáo", createdAt: START, instructions });
  let saved = (await store.listProjects()).find((item) => item.id === "p3");
  assert.equal(saved.instructions, instructions);
  // An over-bound text is refused by the import validator; the store itself drops empty text.
  const tooLong = "x".repeat(8193);
  const id = "123e4567-e89b-12d3-a456-426614170015";
  await store.saveConversation({ id, title: "proj-instr", createdAt: START, updatedAt: START, currNode: null, pinned: false, preset: "auto", systemPrompt: "" });
  const exported = await store.exportConversations([id]);
  await assert.rejects(store.importConversations({ ...exported, projects: [{ id: "p4", name: "n", createdAt: START, instructions: tooLong }] }), /invalid_import/);
  await store.importConversations({ ...exported, projects: [{ id: "p5", name: "n", createdAt: START, instructions }, { id: "p6", name: "m", createdAt: START, instructions: "   " }] });
  const kept = (await store.listProjects()).find((item) => item.id === "p5");
  const dropped = (await store.listProjects()).find((item) => item.id === "p6");
  assert.equal(kept.instructions, instructions);
  assert.equal("instructions" in dropped, false);
  await store.saveProject({ id: "p3", name: "Báo cáo", createdAt: START, instructions: "   " });
  saved = (await store.listProjects()).find((item) => item.id === "p3");
  assert.equal("instructions" in saved, false);
});

test("a project carries up to 32 normalized file ids; malformed lists are dropped (P6.4)", async () => {
  const uuid = "123E4567-E89B-12D3-A456-4266141700FF";
  const id = "123e4567-e89b-12d3-a456-426614170016";
  await store.saveConversation({ id, title: "proj-files", createdAt: START, updatedAt: START, currNode: null, pinned: false, preset: "auto", systemPrompt: "" });
  const exported = await store.exportConversations([id]);
  // Uppercase ids are normalized; the round-trip keeps them.
  await store.importConversations({ ...exported, projects: [{ id: "pf1", name: "Tệp", createdAt: START, fileIds: [uuid, "123e4567-e89b-12d3-a456-4266141700aa"] }] });
  const kept = (await store.listProjects()).find((item) => item.id === "pf1");
  assert.deepEqual(kept.fileIds, [uuid.toLowerCase(), "123e4567-e89b-12d3-a456-4266141700aa"]);
  // A duplicate collapses; a non-UUID, an over-cap list and a non-array are all invalid on import…
  await assert.rejects(store.importConversations({ ...exported, projects: [{ id: "pf2", name: "x", createdAt: START, fileIds: ["not-a-uuid"] }] }), /invalid_import/);
  await assert.rejects(store.importConversations({ ...exported, projects: [{ id: "pf2", name: "x", createdAt: START, fileIds: Array.from({ length: 33 }, (_, i) => `00000000-0000-4000-8000-${String(i).padStart(12, "0")}`) }] }), /invalid_import/);
  // …and saveProject through the app simply drops them instead of storing broken rows.
  await store.saveProject({ id: "pf3", name: "y", createdAt: START, fileIds: ["nope"] });
  assert.equal("fileIds" in (await store.listProjects()).find((item) => item.id === "pf3"), false);
  await store.saveProject({ id: "pf3", name: "y", createdAt: START, fileIds: [uuid] });
  assert.deepEqual((await store.listProjects()).find((item) => item.id === "pf3").fileIds, [uuid.toLowerCase()]);
});

test("validSummary checks version, caps, covered pairs, digest, model and size", () => {
  assert.equal(store.validSummary(SUMMARY), true);
  for (const bad of [null, [], { ...SUMMARY, version: 3.0 + 1 }, { ...SUMMARY, covered_pairs: 0 }, { ...SUMMARY, covered_pairs: 1.5 }, { ...SUMMARY, prompt_sha256: "B".repeat(64) }, { ...SUMMARY, model_id: "" }, { ...SUMMARY, artifacts: Array(17).fill({}) }, { ...SUMMARY, pinned: Array(17).fill({}) }, { ...SUMMARY, items: "x" }]) {
    assert.equal(store.validSummary(bad), false);
  }
  // Exactly at the byte bound passes; one byte more fails (multi-byte text counts in bytes).
  const padded = (bytes) => {
    const shell = { ...SUMMARY, items: [{ text: "" }] };
    const fill = bytes - new TextEncoder().encode(JSON.stringify(shell)).length;
    return { ...SUMMARY, items: [{ text: `${"ệ".repeat(Math.floor(fill / 3))}${"x".repeat(fill % 3)}` }] };
  };
  assert.equal(new TextEncoder().encode(JSON.stringify(padded(store.MAX_SUMMARY_BYTES))).length, 24576);
  assert.equal(store.validSummary(padded(24576)), true);
  assert.equal(store.validSummary(padded(24577)), false);
});
