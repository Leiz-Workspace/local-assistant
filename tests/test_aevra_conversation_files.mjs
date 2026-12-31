import assert from "node:assert/strict";
import test from "node:test";

import "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const { MAX_CONVERSATION_FILES, chatBody, conversationArtifactIds, conversationFileIds } = await import(`${AEVRA}/context.js`);

const A = "00000000-0000-4000-8000-0000000000a1";
const B = "00000000-0000-4000-8000-0000000000b1";
const C = "00000000-0000-4000-8000-0000000000c1";
const user = (attachments) => ({ role: "user", content: "x", attachments });
const assistant = { role: "assistant", content: "y" };

test("earlier uploads on the path are sent newest first; the current turn's are not", () => {
  const path = [user([{ name: "a.docx", fileId: A }, { name: "b.xlsx", fileId: B }]), assistant, user([{ name: "c.pptx", fileId: C }])];
  // C belongs to the current turn and travels in `attachments`.
  assert.deepEqual(conversationFileIds(path), [B, A]);
  assert.deepEqual(conversationFileIds([...path, assistant, user([])]), [C, B, A]);
});

test("inline attachments, bad ids and duplicates are left out; the list is capped", () => {
  const path = [user([{ name: "x.md" }, { name: "y.txt", fileId: "nope" }, { name: "a.docx", fileId: A.toUpperCase() }, { name: "a.docx", fileId: A }]), user([])];
  assert.deepEqual(conversationFileIds(path), [A]);
  const many = Array.from({ length: 12 }, (_, i) => `00000000-0000-4000-8000-${String(i).padStart(12, "0")}`);
  const turns = [...many.map((fileId) => user([{ name: "n.csv", fileId }])), user([])];
  const ids = conversationFileIds(turns);
  assert.equal(ids.length, MAX_CONVERSATION_FILES);
  assert.deepEqual(ids, many.slice(-MAX_CONVERSATION_FILES).reverse());
  assert.deepEqual(conversationFileIds(null), []);
  assert.deepEqual(conversationFileIds([user([{ name: "a.docx", fileId: A }])]), []);
});

test("only the active branch path counts: the caller passes that path", () => {
  // A sibling branch's upload is not on the path, so it is never sent.
  const path = [user([{ name: "a.docx", fileId: A }]), assistant, user([])];
  assert.deepEqual(conversationFileIds(path), [A]);
});

test("only names code.run can mount take the eight places: screenshots never push a docx out", () => {
  const shots = Array.from({ length: 8 }, (_, i) => ({ name: `shot-${i}.PNG`, fileId: `00000000-0000-4000-8000-${String(i).padStart(12, "0")}` }));
  const path = [user([{ name: "members.docx", fileId: A }]), assistant, user(shots), assistant, user([])];
  assert.deepEqual(conversationFileIds(path), [A]);
  // Unnamed, suffix-less and unsupported names are left out; supported suffixes in any case count.
  const mixed = [user([{ fileId: B }, { name: "README", fileId: C }, { name: "x.exe", fileId: C }, { name: "Report.XLSX", fileId: B }]), user([])];
  assert.deepEqual(conversationFileIds(mixed), [B]);
});

test("chatBody sends conversation_file_ids only when non-empty", () => {
  const request = { messages: [{ role: "user", content: "x" }] };
  const plain = chatBody(request, { preset: "balanced", strategy: "evidence-first" });
  assert.equal("conversation_file_ids" in plain, false);
  assert.deepEqual(chatBody(request, { preset: "balanced", strategy: "evidence-first", conversationFileIds: [] }), plain);
  assert.deepEqual(chatBody(request, { preset: "balanced", strategy: "evidence-first", conversationFileIds: [A, B] }).conversation_file_ids, [A, B]);
});

test("files earlier answers created are sent newest first, only when there are any", () => {
  const made = (artifacts) => ({ role: "assistant", content: "y", artifacts });
  const path = [user([]), made([{ name: "a.docx", id: A }, { name: "anh.png", id: C }]), user([]), made([{ name: "b.XLSX", id: B.toUpperCase() }, { name: "a.docx", id: A }, { name: "x.docx", id: "nope" }]), user([])];
  assert.deepEqual(conversationArtifactIds(path), [A, B]);
  assert.deepEqual(conversationArtifactIds([user([]), assistant, user([])]), []);
  assert.deepEqual(conversationArtifactIds(null), []);
  const request = { messages: [{ role: "user", content: "x" }] };
  const plain = chatBody(request, { preset: "balanced", strategy: "evidence-first" });
  assert.equal("conversation_artifact_ids" in plain, false);
  assert.deepEqual(chatBody(request, { preset: "balanced", strategy: "evidence-first", conversationArtifactIds: [A] }).conversation_artifact_ids, [A]);
});

test("text and code files only take the places the other files leave", () => {
  const files = Array.from({ length: MAX_CONVERSATION_FILES - 1 }, (_, i) => ({ name: `f${i}.docx`, fileId: `00000000-0000-4000-8000-${String(i).padStart(12, "0")}` }));
  const code = [{ name: "a.py", fileId: A }, { name: "b.py", fileId: B }];
  const ids = conversationFileIds([user(files), assistant, user(code), assistant, user([])]);
  assert.equal(ids.length, MAX_CONVERSATION_FILES);
  assert.equal(ids.at(-1), B);
  assert.equal(ids.includes(A), false);
});
