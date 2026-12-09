import assert from "node:assert/strict";
import test from "node:test";

/*
 * A small IndexedDB stand-in with transaction semantics: writes are buffered and applied only when the
 * transaction completes, and a failed write aborts the whole transaction.
 */
const committed = { conversations: new Map(), messages: new Map(), compact: new Map() };
const created = new Set();
const transactions = [];
const failure = { afterPuts: Infinity, puts: 0 };

function request(value) {
  const req = { result: undefined, error: null, onsuccess: null, onerror: null };
  setTimeout(() => {
    req.result = value;
    req.onsuccess?.();
  }, 0);
  return req;
}

function database() {
  return {
    objectStoreNames: { contains: (name) => created.has(name) },
    createObjectStore(name) {
      created.add(name);
      return { createIndex() {} };
    },
    transaction(names, mode = "readonly") {
      const stores = Array.isArray(names) ? names : [names];
      const pending = [];
      let error = null;
      let finished = false;
      const tx = {
        mode,
        stores,
        error: null,
        oncomplete: null,
        onerror: null,
        onabort: null,
        abort() {
          if (finished) throw new Error("InvalidStateError");
          finished = true;
          tx.error = new Error("AbortError");
          setTimeout(() => tx.onabort?.(), 0);
        },
        objectStore(name) {
          if (!stores.includes(name)) throw new Error("NotFoundError");
          const data = committed[name];
          return {
            put(value) {
              if (mode !== "readwrite") throw new Error("ReadOnlyError");
              failure.puts += 1;
              if (failure.puts > failure.afterPuts && !error) error = Object.assign(new Error("QuotaExceededError"), { name: "QuotaExceededError" });
              const copy = structuredClone(value);
              pending.push(() => data.set(copy.id, copy));
              return request(copy.id);
            },
            delete(id) {
              pending.push(() => data.delete(id));
              return request(undefined);
            },
            clear() {
              pending.push(() => data.clear());
              return request(undefined);
            },
            get: (id) => request(structuredClone(data.get(id))),
            getAll: () => request([...data.values()].map((value) => structuredClone(value))),
            index: () => ({ getAll: (key) => request([...data.values()].filter((value) => value.convId === key).map((value) => structuredClone(value))) }),
          };
        },
      };
      transactions.push(tx);
      setTimeout(() => {
        if (finished) return;
        finished = true;
        if (error) {
          tx.error = error;
          tx.onerror?.();
          tx.onabort?.();
          return;
        }
        pending.forEach((apply) => apply());
        tx.oncomplete?.();
      }, 5);
      return tx;
    },
  };
}

const opened = [];
globalThis.indexedDB = {
  open(name, version) {
    const req = { result: null, onupgradeneeded: null, onsuccess: null, onerror: null };
    opened.push({ name, version, req });
    setTimeout(() => {
      req.result = database();
      req.onupgradeneeded?.({ oldVersion: 1 });
      req.onsuccess?.();
    }, 0);
    return req;
  },
};

const store = await import("../apps/harness/static/aevra/store.js");
const START = Date.UTC(2026, 0, 1);

function conversation(id) {
  return {
    id,
    title: `t-${id}`,
    messages: [
      { id: "m1", convId: id, role: "user", content: "hi", parent: null, children: ["m2"], createdAt: START },
      { id: "m2", convId: id, role: "assistant", content: "ok", parent: "m1", children: [], createdAt: START + 1, status: "done" },
    ],
  };
}

function file(...ids) {
  return { format: "aevra-conversations", version: 1, conversations: ids.map(conversation) };
}

function snapshot() {
  return { conversations: committed.conversations.size, messages: committed.messages.size, writes: transactions.filter((tx) => tx.mode === "readwrite").length };
}

test("imports every conversation in one transaction over both stores", async () => {
  const before = snapshot();
  assert.equal(await store.importConversations(file("a", "b")), 2);
  const after = snapshot();
  assert.equal(after.writes - before.writes, 1);
  const tx = transactions.filter((item) => item.mode === "readwrite").at(-1);
  assert.deepEqual([...tx.stores].sort(), ["conversations", "messages"]);
  assert.equal(after.conversations - before.conversations, 2);
  assert.equal(after.messages - before.messages, 4);
  assert.equal((await store.listConversations()).length, after.conversations);
});

test("a storage failure part-way leaves nothing behind", async () => {
  const before = snapshot();
  // Fail on the fourth of six writes (four messages, then two conversations).
  failure.afterPuts = failure.puts + 3;
  try {
    await assert.rejects(store.importConversations(file("c", "d")), /import_storage_failed/);
  } finally {
    failure.afterPuts = Infinity;
  }
  const after = snapshot();
  assert.equal(after.conversations, before.conversations);
  assert.equal(after.messages, before.messages);
});

test("an invalid file is rejected before anything is written", async () => {
  const before = snapshot();
  const bad = file("e");
  bad.conversations[0].messages[1].parent = "m2";
  await assert.rejects(store.importConversations(bad), /invalid_import/);
  assert.deepEqual(snapshot(), before);
});

test("imported agent steps keep only closed fields and a running step comes back cancelled", async () => {
  const data = file("steps");
  data.conversations[0].messages[1].agentSteps = [
    { call_id: "0", tool: "web.search", state: "completed", effect: "R", code: null, text: "observation" },
    { call_id: "1", tool: "image.generate", state: "running", effect: "A" },
    { call_id: "2", tool: "<b>", state: "completed" },
  ];
  // A user message never keeps agent steps.
  data.conversations[0].messages[0].agentSteps = [{ call_id: "0", tool: "calc", state: "completed" }];
  assert.equal(await store.importConversations(data), 1);
  const stored = [...committed.messages.values()].filter((message) => message.content === "ok" && message.agentSteps);
  const steps = stored.at(-1).agentSteps;
  assert.deepEqual(steps, [
    { call_id: "0", tool: "web.search", state: "completed", code: null, truncated: false, effect: "R" },
    { call_id: "1", tool: "image.generate", effect: "A", state: "cancelled", code: "tool_cancelled" },
  ]);
  const user = [...committed.messages.values()].filter((message) => message.role === "user" && message.content === "hi").at(-1);
  assert.equal(user.agentSteps, undefined);
});

test("an import with too many agent steps on one message is rejected", async () => {
  const data = file("many");
  data.conversations[0].messages[1].agentSteps = Array.from({ length: 13 }, (_, index) => ({ call_id: String(index), tool: "calc", state: "completed" }));
  await assert.rejects(store.importConversations(data), /invalid_import/);
});

// ADR-208 §5.2: version 2 with the compact store, written in the same import transaction.
const { compactDigests } = await import("../apps/harness/static/aevra/history.js");
const SUMMARY = { version: 3, prompt_sha256: "c".repeat(64), model_id: "core-model", covered_pairs: 1, items: [], artifacts: [], pinned: [] };

async function withCompact(id) {
  const data = file(id);
  const source = data.conversations[0];
  source.compacts = [{ id: "r1", boundaryId: "m2", previousId: null, coveredMessages: 2, coveredPairs: 1, pathSha256: "0".repeat(64), sourceSha256: "0".repeat(64), summary: SUMMARY, summaryTokens: 12, status: "applied", mode: "auto", modelId: "core-model", createdAt: START + 3 }];
  return data;
}

test("the database opens at version 2 and the upgrade creates the compact store", async () => {
  await store.listConversations();
  assert.equal(opened[0].name, "aevra");
  assert.equal(opened[0].version, 2);
  assert.ok(created.has("compact"));
});

test("compact records are imported in the same transaction as their conversation", async () => {
  const before = snapshot();
  const compacts = committed.compact.size;
  assert.equal(await store.importConversations(await withCompact("k")), 1);
  const tx = transactions.filter((item) => item.mode === "readwrite").at(-1);
  assert.equal(snapshot().writes - before.writes, 1);
  assert.deepEqual([...tx.stores].sort(), ["compact", "conversations", "messages"]);
  assert.equal(committed.compact.size, compacts + 1);
  const record = [...committed.compact.values()].at(-1);
  const messages = [...committed.messages.values()].filter((message) => message.convId === record.convId);
  const prefix = [messages.find((message) => message.role === "user"), messages.find((message) => message.role === "assistant")];
  assert.equal(record.boundaryId, prefix[1].id);
  assert.deepEqual({ pathSha256: record.pathSha256, sourceSha256: record.sourceSha256 }, await compactDigests(prefix));
});

test("a storage failure while writing compact records leaves nothing behind", async () => {
  const before = { ...snapshot(), compacts: committed.compact.size };
  // Two messages, then the compact record fails.
  failure.afterPuts = failure.puts + 2;
  try {
    await assert.rejects(store.importConversations(await withCompact("l")), /import_storage_failed/);
  } finally {
    failure.afterPuts = Infinity;
  }
  assert.equal(committed.compact.size, before.compacts);
  assert.equal(committed.messages.size, before.messages);
  assert.equal(committed.conversations.size, before.conversations);
});

test("delete everything clears the compact store too", async () => {
  await store.importConversations(await withCompact("m"));
  assert.ok(committed.compact.size > 0);
  await store.deleteAll();
  assert.equal(committed.compact.size, 0);
  assert.equal(committed.messages.size, 0);
  const tx = transactions.filter((item) => item.mode === "readwrite").at(-1);
  assert.deepEqual([...tx.stores].sort(), ["compact", "conversations", "messages"]);
});

test("another tab learns about saved, deleted and imported conversations", async () => {
  // A second module instance is a second tab: same IndexedDB, its own conversation list.
  const other = await import("../apps/harness/static/aevra/store.js?other-tab");
  let seen = 0;
  const unwatch = other.watchConversations(() => { seen += 1; });
  const wait = () => new Promise((resolve) => setTimeout(resolve, 20));
  try {
    const now = Date.now();
    // A chat that produced an xlsx artifact is saved here and must reach the other tab's "Gần đây".
    await store.saveConversation({ id: "xlsx-chat", title: "Tạo bảng tính", createdAt: now, updatedAt: now, currNode: null, pinned: false, preset: "balanced", systemPrompt: "" });
    await wait();
    assert.equal(seen, 1);
    assert.ok((await other.listConversations()).some((item) => item.id === "xlsx-chat"));
    await store.importConversations(file("sync"));
    await wait();
    assert.equal(seen, 2);
    await store.deleteConversation("xlsx-chat");
    await wait();
    assert.equal(seen, 3);
    // A tab never hears its own changes, and a failed write announces nothing.
    let own = 0;
    const unwatchOwn = store.watchConversations(() => { own += 1; });
    failure.afterPuts = failure.puts;
    await assert.rejects(store.importConversations(file("broken")), /import_storage_failed/);
    failure.afterPuts = Infinity;
    await wait();
    unwatchOwn();
    assert.equal(own, 0);
    assert.equal(seen, 3);
  } finally {
    unwatch();
  }
  await store.saveConversation({ id: "after", title: "t", createdAt: 1, updatedAt: 1, currNode: null, pinned: false, preset: "balanced", systemPrompt: "" });
  await wait();
  assert.equal(seen, 3);
  assert.equal(typeof store.watchConversations(null), "function");
});

test("a blocked upgrade is reported, and a newer page closes this connection", async () => {
  // A second module instance opens its own connection.
  const second = await import("../apps/harness/static/aevra/store.js?blocked");
  const events = [];
  second.storage.onBlocked = () => events.push("blocked");
  second.storage.onVersionChange = () => events.push("versionchange");
  const realOpen = globalThis.indexedDB.open;
  let closed = false;
  let db;
  globalThis.indexedDB.open = () => {
    const req = { result: null, onupgradeneeded: null, onsuccess: null, onerror: null, onblocked: null };
    setTimeout(() => {
      req.onblocked?.();
      assert.equal(second.storage.blocked, true);
      db = { ...database(), close() { closed = true; } };
      req.result = db;
      req.onsuccess?.();
    }, 0);
    return req;
  };
  try {
    await second.listConversations();
  } finally {
    globalThis.indexedDB.open = realOpen;
  }
  assert.equal(second.storage.blocked, false);
  assert.deepEqual(events, ["blocked"]);
  db.onversionchange();
  assert.equal(closed, true);
  assert.deepEqual(events, ["blocked", "versionchange"]);
});

test("an older version error falls back to memory storage", async () => {
  const third = await import("../apps/harness/static/aevra/store.js?version-error");
  const realOpen = globalThis.indexedDB.open;
  globalThis.indexedDB.open = () => {
    const req = { onsuccess: null, onerror: null };
    setTimeout(() => req.onerror?.(), 0);
    return req;
  };
  try {
    assert.deepEqual(await third.listCompacts("x"), []);
    await third.saveCompact({ id: "mem", convId: "x", boundaryId: "b", createdAt: 1 });
    assert.deepEqual((await third.listCompacts("x")).map((item) => item.id), ["mem"]);
  } finally {
    globalThis.indexedDB.open = realOpen;
  }
  assert.equal(third.storage.persistent, false);
});
