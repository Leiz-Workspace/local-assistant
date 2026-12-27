import assert from "node:assert/strict";
import test from "node:test";

import { find } from "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const edit = await import(`${AEVRA}/image_edit.js`);
const { createChatView } = await import(`${AEVRA}/ui/chat.js`);
const { ERRORS } = await import(`${AEVRA}/api.js`);

const ID = "0b7c6a8e-3f2d-4c1b-9a7e-1d2c3b4a5f60";
const OTHER = "1b7c6a8e-3f2d-4c1b-9a7e-1d2c3b4a5f61";
const MASK = "2b7c6a8e-3f2d-4c1b-9a7e-1d2c3b4a5f62";
const JOB = "3b7c6a8e-3f2d-4c1b-9a7e-1d2c3b4a5f63";
const CAPABILITY = { available: true, maxReferences: 10, model: "flux3-klein" };

test("the edit capability exists only when /status reports an available edit backend", () => {
  for (const status of [null, {}, { image_edit: null }, { image_edit: { available: false, max_references: 10 } }, { image_edit: { available: "true" } }]) {
    assert.equal(edit.editCapability(status), null);
  }
  assert.deepEqual(edit.editCapability({ image_edit: { available: true, max_references: 10, model: "flux3-klein" } }), CAPABILITY);
  assert.equal(edit.editCapability({ image_edit: { available: true, max_references: 99 } }).maxReferences, 10);
  assert.equal(edit.editCapability({ image_edit: { available: true, max_references: "4" } }).maxReferences, 1);
});

test("only stored PNG, JPEG or WEBP artifacts with a canonical id can be edited", () => {
  assert.equal(edit.canEdit({ id: ID, media_type: "image/png" }, CAPABILITY), true);
  assert.equal(edit.canEdit({ id: ID, media_type: "image/webp" }, CAPABILITY), true);
  assert.equal(edit.canEdit({ id: ID, media_type: "image/gif" }, CAPABILITY), false);
  assert.equal(edit.canEdit({ id: "../x", media_type: "image/png" }, CAPABILITY), false);
  assert.equal(edit.canEdit({ id: ID, media_type: "image/png" }, null), false);
});

test("the edit size keeps the aspect ratio inside 256..1024 in steps of 64", () => {
  assert.deepEqual(edit.editSize(4000, 3000), { width: 1024, height: 768 });
  assert.deepEqual(edit.editSize(640, 480), { width: 640, height: 448 });
  assert.deepEqual(edit.editSize(100, 2000), { width: 256, height: 1024 });
  assert.deepEqual(edit.editSize(0, 10), { width: 512, height: 512 });
  assert.deepEqual(edit.editSize(Number.NaN, 10), { width: 512, height: 512 });
});

test("an edit request needs words, the consent card and canonical artifact ids", () => {
  const base = { prompt: " đổi nền thành bãi biển ", references: [ID], width: 1200, height: 900, consent: true, capability: CAPABILITY };
  const { body } = edit.editRequest(base);
  assert.deepEqual(body, { kind: "image_edit", prompt: "đổi nền thành bãi biển", width: 1024, height: 768, inputs: [{ artifact_id: ID, role: "reference" }], consent: true });
  const masked = edit.editRequest({ ...base, references: [ID, OTHER], mask: MASK }).body;
  assert.deepEqual(masked.inputs.map((item) => item.role), ["reference", "reference", "mask"]);
  assert.equal(edit.editRequest({ ...base, capability: null }).error, "edit_capability_missing");
  assert.equal(edit.editRequest({ ...base, prompt: "   " }).error, "edit_prompt_required");
  assert.equal(edit.editRequest({ ...base, prompt: "x".repeat(edit.PROMPT_CHARS + 1) }).error, "edit_prompt_too_long");
  assert.equal(edit.editRequest({ ...base, consent: false }).error, "edit_consent_required");
  assert.equal(edit.editRequest({ ...base, consent: "yes" }).error, "edit_consent_required");
  assert.equal(edit.editRequest({ ...base, references: [] }).error, "edit_artifact_invalid");
  assert.equal(edit.editRequest({ ...base, references: [ID, ID] }).error, "edit_artifact_invalid");
  assert.equal(edit.editRequest({ ...base, references: [ID], mask: ID }).error, "edit_artifact_invalid");
  assert.equal(edit.editRequest({ ...base, references: [ID, OTHER], capability: { ...CAPABILITY, maxReferences: 1 } }).error, "edit_reference_limit");
});

test("job rows map to bounded views; a stored result keeps its id and name", () => {
  const done = edit.editJobView({ id: JOB, state: "succeeded", artifact_id: ID, name: "anh-sua-bai-bien.png", bytes: 1234 });
  assert.deepEqual(done, { state: "succeeded", text: "Đã sửa xong", done: true, artifactId: ID, name: "anh-sua-bai-bien.png", size: 1234, code: null });
  assert.equal(edit.editJobView({ state: "succeeded", artifact_id: "x" }).artifactId, null);
  assert.equal(edit.editJobView({ state: "succeeded", artifact_id: ID, name: "evil.html" }).name, "anh-sua.png");
  assert.equal(edit.editJobView({ state: "failed", error: { code: "media_consent_required" } }).code, "media_consent_required");
  assert.equal(edit.editJobView({ state: "failed", error: { code: "Bad Code" } }).code, "generation_failed");
  assert.equal(edit.editJobView({ state: "running" }).done, false);
  assert.equal(edit.editJobView({ state: "weird" }).done, true);
});

test("every edit code has Vietnamese text, here or in the shared table", () => {
  for (const code of ["edit_reference_limit", "edit_mask_invalid", "media_consent_required", "media_input_refused", "media_prompt_refused", "image_exclusive_required"]) {
    const text = edit.editErrorText(code, ERRORS);
    assert.match(text, /[À-ỹ]/u, code);
  }
  for (const text of Object.values(edit.EDIT_ERRORS)) assert.match(text, /[À-ỹ]/u);
  assert.equal(ERRORS.edit_mask_invalid, edit.EDIT_ERRORS.edit_mask_invalid);
  assert.match(edit.editErrorText("unknown_code", ERRORS), /không thành công/);
});

function client(rows, calls = []) {
  return {
    post: async (path, body) => { calls.push(["post", path, body]); return path === "/generations" ? rows.shift() : {}; },
    get: async (path) => { calls.push(["get", path]); return rows.shift(); },
  };
}

test("runEdit follows the job to its stored result", async () => {
  const calls = [];
  const seen = [];
  const view = await edit.runEdit(client([{ id: JOB, state: "created" }, { state: "running" }, { state: "succeeded", artifact_id: ID, name: "anh-sua.png", bytes: 9 }], calls), { kind: "image_edit" }, { sleep: async () => {}, onState: (step) => seen.push(step.state) });
  assert.equal(view.artifactId, ID);
  assert.deepEqual(seen, ["created", "running", "succeeded"]);
  assert.deepEqual(calls.map((call) => call[1]), ["/generations", `/generations/${JOB}`, `/generations/${JOB}`]);
});

test("runEdit cancels on abort, stops on a bounded poll count and refuses a bad start", async () => {
  const controller = new AbortController();
  controller.abort();
  const calls = [];
  const cancelled = await edit.runEdit(client([{ id: JOB, state: "running" }], calls), {}, { sleep: async () => {}, signal: controller.signal });
  assert.equal(cancelled.state, "cancelled");
  assert.deepEqual(calls.at(-1), ["post", `/generations/${JOB}/cancel`, {}]);
  const forever = { post: async () => ({ id: JOB, state: "running" }), get: async () => ({ state: "running" }) };
  const stuck = await edit.runEdit(forever, {}, { sleep: async () => {}, maxPolls: 3 });
  assert.equal(stuck.code, "generation_timeout");
  const bad = await edit.runEdit({ post: async () => ({ id: "x" }), get: async () => null }, {}, { sleep: async () => {} });
  assert.equal(bad.code, "generation_failed");
});

function render(handlers) {
  const view = createChatView({ onRerender() {}, onCopy() {}, ...handlers });
  const user = { id: "u1", role: "user", content: "/image con mèo", parent: null, children: ["a1"] };
  const artifact = { id: ID, name: "anh-con-meo.png", media_type: "image/png", size: 2048 };
  const assistant = { id: "a1", role: "assistant", content: "Xong", reasoning: "", status: "done", parent: "u1", children: [], artifacts: [artifact] };
  view.render({ conversation: { id: "c", title: "t" }, nodes: new Map([["u1", user], ["a1", assistant]]), path: [user, assistant], streamingId: null, busy: false, compact: null });
  return { view, artifact };
}

const editButtons = (node) => find(node, (item) => item.tagName === "BUTTON" && item.dataset?.act === "edit-image");

test("the chip offers Sửa ảnh only while the page has an edit capability", () => {
  const off = render({});
  assert.equal(editButtons(off.view.node).length, 0);
  const picked = [];
  const on = render({ canEdit: (artifact) => edit.canEdit(artifact, CAPABILITY), onEditImage: (artifact) => picked.push(artifact.id) });
  const buttons = editButtons(on.view.node);
  assert.equal(buttons.length, 1);
  assert.match(buttons[0].textContent, /Sửa ảnh/);
  buttons[0].click();
  assert.deepEqual(picked, [ID]);
});

test("a kept PNG, JPEG or WEBP upload is editable; anything else is not", () => {
  assert.deepEqual(edit.uploadPicture({ name: "Ảnh.nhà.JPG", fileId: ID.toUpperCase(), size: 9 }), { id: ID, name: "Ảnh.nhà.JPG", media_type: "image/jpeg", size: 9, kind: "files" });
  assert.equal(edit.canEdit(edit.uploadPicture({ name: "a.webp", fileId: ID }), CAPABILITY), true);
  for (const file of [null, {}, { name: "a.png" }, { name: "a.png", fileId: "../x" }, { name: "a.pdf", fileId: ID }, { name: "png", fileId: null }]) assert.equal(edit.uploadPicture(file), null);
});

test("an edited picture goes under the answer that holds or follows its source", () => {
  const path = [{ id: "u1", role: "user" }, { id: "a1", role: "assistant" }, { id: "u2", role: "user" }, { id: "a2", role: "assistant" }, { id: "u3", role: "user" }];
  assert.equal(edit.editTarget(path, "a1"), "a1");
  assert.equal(edit.editTarget(path, "u2"), "a2");
  assert.equal(edit.editTarget(path, "u3"), null);
  assert.equal(edit.editTarget(path, "gone"), null);
  assert.equal(edit.editTarget(null, "a1"), null);
});

test("an attached picture offers Sửa ảnh, names its message and says while an edit runs", () => {
  const picked = [];
  const draw = (running) => {
    const view = createChatView({ onRerender() {}, onCopy() {}, canEdit: (item) => edit.canEdit(item, CAPABILITY), isEditingImage: () => running, onEditImage: (item, _trigger, messageId) => picked.push([item.id, item.kind, messageId]) });
    const user = { id: "u1", role: "user", content: "xem ảnh", parent: null, children: [], attachments: [{ name: "nha.jpg", content: "x", size: 1, fileId: ID }, { name: "a.pdf", content: "x", size: 1, fileId: JOB }] };
    view.render({ conversation: { id: "c", title: "t" }, nodes: new Map([["u1", user]]), path: [user], streamingId: null, busy: false, compact: null });
    return editButtons(view.node);
  };
  const idle = draw(false);
  assert.equal(idle.length, 1);
  idle[0].click();
  assert.deepEqual(picked, [[ID, "files", "u1"]]);
  const busy = draw(true);
  assert.match(busy[0].textContent, /Đang sửa/);
  assert.equal(Boolean(busy[0].disabled), true);
});

test("the size of an attached picture waits for a busy preview and is never guessed", async () => {
  const busy = Object.assign(new Error("busy"), { code: "preview_busy" });
  const waits = [];
  const sleep = async (ms) => { waits.push(ms); };
  let calls = 0;
  const size = await edit.previewSize(async () => { calls += 1; if (calls < 3) throw busy; return { width: 1600, height: 1200, kind: "image" }; }, sleep);
  assert.deepEqual(size, { width: 1600, height: 1200 });
  assert.equal(waits.length, 2);
  assert.equal(await edit.previewSize(async () => { throw busy; }, sleep, 3), null);
  assert.equal(await edit.previewSize(async () => { throw new Error("gone"); }, sleep), null);
  assert.equal(await edit.previewSize(async () => ({ width: 0, height: 5 }), sleep), null);
});
