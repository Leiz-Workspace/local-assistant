import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

import { byTag, find } from "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const { SETTINGS_SECTIONS, openSettings } = await import(`${AEVRA}/settings.js`);
const { NOT_OWNER_TEXT, OWNER_SETTINGS, ownerSettingsView } = await import(`${AEVRA}/ui/owner_settings.js`);
const { ERRORS } = await import(`${AEVRA}/api.js`);

const reply = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

/** A server that keeps the two settings; `refuse` makes the next save fail with that code. */
function server({ internet = true, keep_uploads = true, editable = true } = {}) {
  const state = { stored: { internet, keep_uploads }, puts: [], refuse: null, hold: null };
  globalThis.fetch = async (url, options = {}) => {
    assert.equal(String(url), "/api/v1/harness/settings");
    if (options.method !== "PUT") return reply({ ...state.stored, editable });
    state.puts.push(JSON.parse(options.body));
    if (state.hold) await state.hold;
    if (state.refuse) return reply({ detail: { code: state.refuse } }, 403);
    state.stored = { ...state.stored, ...state.puts.at(-1) };
    return reply({ ...state.stored, editable });
  };
  return state;
}

async function open(options = {}) {
  const view = ownerSettingsView(options);
  await view.ready;
  return { view, inputs: byTag(view, "input") };
}

function choose(input, checked) {
  input.checked = checked;
  input.dispatch("change");
}

test("Internet và tệp is a section of Settings, before the data one, and opens the two rows", async () => {
  server();
  const names = SETTINGS_SECTIONS.map(([name]) => name);
  assert.deepEqual(SETTINGS_SECTIONS.find(([name]) => name === "privacy"), ["privacy", "Internet và tệp"]);
  assert.equal(names.indexOf("data"), names.indexOf("privacy") + 1);
  document.body.children = [];
  openSettings({ onDataChanged() {}, section: "privacy" });
  const content = find(document.body.children.at(-1), (node) => node.classes().includes("settings-content"))[0];
  await tick();
  await tick();
  assert.match(content.textContent, /Cho Aevra ra mạng/);
  assert.match(content.textContent, /Giữ tệp đã tải lên/);
});

test("each row has its label and one line saying what turning it off does", async () => {
  server({ internet: false });
  const { view, inputs } = await open();
  assert.deepEqual(OWNER_SETTINGS.map(([key, label]) => [key, label]), [["internet", "Cho Aevra ra mạng"], ["keep_uploads", "Giữ tệp đã tải lên"]]);
  assert.ok(OWNER_SETTINGS.every(([, , hint]) => hint.startsWith("Khi tắt, ")));
  assert.deepEqual(inputs.map((input) => input.checked), [false, true]);
  assert.ok(inputs.every((input) => !input.disabled));
  assert.doesNotMatch(view.textContent, /Chỉ chủ máy/);
});

test("a change is saved at once, alone, and the page reads the status again", async () => {
  const state = server();
  let told = 0;
  const { inputs } = await open({ onSaved: () => { told += 1; } });
  let release;
  state.hold = new Promise((resolve) => { release = resolve; });
  choose(inputs[0], false);
  // While the first change is on its way neither box takes another.
  assert.ok(inputs.every((input) => input.disabled));
  assert.equal(told, 0);
  release();
  await tick();
  await tick();
  assert.deepEqual(state.puts, [{ internet: false }]);
  assert.deepEqual(inputs.map((input) => [input.checked, Boolean(input.disabled)]), [[false, false], [true, false]]);
  assert.equal(told, 1);
  choose(inputs[1], false);
  await tick();
  await tick();
  assert.deepEqual(state.puts.at(-1), { keep_uploads: false });
  assert.deepEqual(state.stored, { internet: false, keep_uploads: false });
  assert.equal(told, 2);
});

test("a change in an older window leaves the other setting as another window saved it", async () => {
  const state = server();
  const older = await open();
  const newer = await open();
  choose(newer.inputs[0], false);
  await tick();
  await tick();
  choose(older.inputs[1], false);
  await tick();
  await tick();
  assert.deepEqual(state.stored, { internet: false, keep_uploads: false });
  // The older window then shows what the server holds.
  assert.deepEqual(older.inputs.map((input) => input.checked), [false, false]);
});

test("a refused change puts the box back and says why", async () => {
  const state = server();
  state.refuse = "settings_owner_only";
  let told = 0;
  const { inputs } = await open({ onSaved: () => { told += 1; } });
  choose(inputs[0], false);
  await tick();
  await tick();
  assert.deepEqual(inputs.map((input) => [input.checked, Boolean(input.disabled)]), [[true, false], [true, false]]);
  assert.equal(told, 0);
  for (const code of ["settings_owner_only", "settings_unavailable", "internet_off", "fetch_disabled"]) assert.ok(ERRORS[code], code);
  assert.doesNotMatch(ERRORS.fetch_disabled, /ASSISTANT_/);
});

test("someone who is not the owner sees the values but cannot change them", async () => {
  server({ keep_uploads: false, editable: false });
  const { view, inputs } = await open();
  assert.deepEqual(inputs.map((input) => [input.checked, input.disabled]), [[true, true], [false, true]]);
  assert.ok(view.textContent.includes(NOT_OWNER_TEXT));
});

test("restoring the browser's defaults leaves the server's settings alone", () => {
  const source = fs.readFileSync(new URL(`${AEVRA}/settings.js`, import.meta.url), "utf8");
  assert.doesNotMatch(source, /"\/settings"/);
  const app = fs.readFileSync(new URL(`${AEVRA}/app.js`, import.meta.url), "utf8");
  assert.match(app, /onServerSettings: \(\) => checkStatus\(\)/);
});
