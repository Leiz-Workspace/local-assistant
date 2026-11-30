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

test("rejects timestamps outside the supported range", async () => {
  await rejects([user({ createdAt: 1 }), assistant()]);
  await rejects([user(), assistant()], { updatedAt: Date.now() + 10 * 86400000 });
});

test("rejects parent cycles and duplicate message ids", async () => {
  await rejects([user({ parent: "m2" }), assistant()]);
  await rejects([user(), assistant({ id: "m1" })]);
});

test("rejects an error field that is not an error code", () => rejects([user(), assistant({ error: "<img src=x>" })]));

test("rejects a duplicate count outside 0..4", () => rejects([user(), assistant({ duplicates: 9 })]));

test("carries known metadata and drops unknown fields", async () => {
  const before = (await store.listConversations()).length;
  const count = await store.importConversations(wrap([
    user({ skill: { installation_id: UUID, workspace_id: UUID, label: "Review" }, extra: "dropped" }),
    assistant({ usage: { prompt_tokens: 3, completion_tokens: 2 }, timing: { totalMs: 12.5, firstTokenMs: null }, context: { input_tokens: 10, preset_selected: "fast" }, omitted: 1, duplicates: 2, edited: true, error: "stream_timeout" }),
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
  assert.equal(answer.duplicates, 2);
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

test("a conversation from another profile is locked; the same profile or an unknown stack is not", () => {
  const core = { id: "a", profile: "core" };
  const unrestricted = { id: "b", profile: "unrestricted" };
  const legacy = { id: "c" };
  assert.equal(store.profileLock(core, "core"), null);
  assert.equal(store.profileLock(legacy, "core"), null);
  assert.deepEqual(store.profileLock(unrestricted, "core"), { owner: "unrestricted", active: "core" });
  assert.deepEqual(store.profileLock(core, "unrestricted"), { owner: "core", active: "unrestricted" });
  assert.deepEqual(store.profileLock(legacy, "unrestricted"), { owner: "core", active: "unrestricted" });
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

test("import keeps a valid preset, gives a missing one the balanced default, and rejects an unknown one", async () => {
  await store.importConversations(wrap([user(), assistant()], { title: "preset-fast", preset: "fast" }));
  await store.importConversations(wrap([user(), assistant()], { title: "preset-missing" }));
  const list = await store.listConversations();
  assert.equal(list.find((item) => item.title === "preset-fast").preset, "fast");
  assert.equal(list.find((item) => item.title === "preset-missing").preset, "balanced");
  for (const preset of ["FAST", "slow", 3]) await rejects([user(), assistant()], { preset });
});
