import assert from "node:assert/strict";
import test from "node:test";

import "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const { MAX_RAG_FILES, chatBody, ragFileIds } = await import(`${AEVRA}/context.js`);
const api = await import(`${AEVRA}/api.js`);

const A = "00000000-0000-4000-8000-0000000000a1";
const B = "00000000-0000-4000-8000-0000000000b1";
const C = "00000000-0000-4000-8000-0000000000c1";

const user = (attachments) => ({ role: "user", content: "x", attachments });
const states = { [A]: "active", [B]: "queued" };
const stateOf = (id) => states[id] || null;

test("earlier active attachments and this turn's cut ones form the scope", () => {
  const path = [user([{ name: "a", fileId: A }, { name: "b", fileId: B }]), { role: "assistant", content: "y" }, user([{ name: "c", fileId: C }])];
  assert.deepEqual(ragFileIds(path, [{ fileId: C, truncated: true }], stateOf), [C, A]);
  // This turn's attachment that was not cut is already in the request as text.
  assert.deepEqual(ragFileIds(path, [{ fileId: C }], stateOf), [A]);
});

test("a file whose scans were read after it was indexed is still searched", () => {
  const files = [A, B, C].map((fileId) => ({ fileId }));
  const known = { [A]: "stale", [B]: "failed", [C]: "active" };
  assert.deepEqual(ragFileIds([user(files), user([])], [], (id) => known[id]), [C, A]);
});

test("the current turn's own attachments never count as earlier", () => {
  const path = [user([{ fileId: A }])];
  assert.deepEqual(ragFileIds(path, [], stateOf), []);
});

test("ids are deduplicated, lowercased, validated and capped", () => {
  const many = Array.from({ length: 20 }, (_, i) => `00000000-0000-4000-8000-${String(i).padStart(12, "0")}`);
  const path = [user(many.map((fileId) => ({ fileId }))), user([])];
  const ids = ragFileIds(path, [{ fileId: A.toUpperCase(), truncated: true }], () => "active");
  assert.equal(ids.length, MAX_RAG_FILES);
  // This turn's cut attachment comes first, then the newest earlier files; the oldest are dropped.
  assert.deepEqual(ids, [A, ...many.slice(-(MAX_RAG_FILES - 1)).reverse()]);
  const turns = [user([{ fileId: many[0] }]), user([{ fileId: many[1] }, { fileId: many[2] }]), user([])];
  assert.deepEqual(ragFileIds(turns, [], () => "active"), [many[2], many[1], many[0]]);
  assert.deepEqual(ragFileIds([user([{ fileId: "x" }, { fileId: A }, { fileId: A }]), user([])], [], stateOf), [A]);
  assert.deepEqual(ragFileIds(null, null), []);
});

test("chatBody sends rag_file_ids only when non-empty", () => {
  const request = { messages: [{ role: "user", content: "x" }] };
  const plain = chatBody(request, { preset: "balanced", strategy: "evidence-first" });
  assert.equal("rag_file_ids" in plain, false);
  assert.deepEqual(chatBody(request, { preset: "balanced", strategy: "evidence-first", ragFileIds: [] }), plain);
  assert.deepEqual(chatBody(request, { preset: "balanced", strategy: "evidence-first", ragFileIds: [A] }).rag_file_ids, [A]);
  // The project's files ride along under their own field (P6.4), also only when non-empty.
  assert.equal("project_file_ids" in plain, false);
  const withProject = chatBody(request, { preset: "balanced", strategy: "evidence-first", projectFileIds: [A] });
  assert.deepEqual(withProject.project_file_ids, [A]);
  assert.equal("project_file_ids" in chatBody(request, { preset: "balanced", strategy: "evidence-first", projectFileIds: [] }), false);
});

test("index api functions call the index routes", async () => {
  const calls = [];
  globalThis.fetch = async (url, options = {}) => {
    calls.push([String(url), options.method || "GET", options.body || null]);
    return new Response(JSON.stringify({ state: "queued" }), { status: 200, headers: { "Content-Type": "application/json" } });
  };
  await api.indexFile(A);
  await api.indexStatus();
  await api.indexFiles();
  await api.fileIndexStatus(A);
  assert.deepEqual(calls.map(([url, method]) => [url, method]), [
    ["/api/v1/harness/index", "POST"],
    ["/api/v1/harness/index/status", "GET"],
    ["/api/v1/harness/index/files", "GET"],
    [`/api/v1/harness/index/status/${A}`, "GET"],
  ]);
  assert.deepEqual(JSON.parse(calls[0][2]), { file_id: A, wait: false });
  await assert.rejects(api.fileIndexStatus("../x"), (error) => error.code === "index_input_invalid");
});
