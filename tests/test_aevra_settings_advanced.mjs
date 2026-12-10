import assert from "node:assert/strict";
import test from "node:test";

import { byTag, find } from "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const { SETTINGS_SECTIONS, ADVANCED_HINT, AUTO_COMPACT_PENDING, openSettings, settings, updateSettings } = await import(`${AEVRA}/settings.js`);
const { AUTO_COMPACT, DEFAULTS, HISTORY, STRATEGIES } = await import(`${AEVRA}/preferences.js`);

/** Open the dialog (it never resolves here) and return a function that shows one section. */
function openDialog(section = "general") {
  document.body.children = [];
  openSettings({ onDataChanged() {}, section });
  const overlay = document.body.children.at(-1);
  const nav = byTag(overlay, "nav")[0];
  const content = find(overlay, (node) => node.classes().includes("settings-content"))[0];
  return {
    content,
    show(name) {
      find(nav, (node) => node.dataset.section === name)[0].click();
      return content;
    },
  };
}

const fieldFor = (root, label) => find(root, (node) => node.tagName === "LABEL" && node.children[0]?.textContent === label)[0];
const selectIn = (field) => byTag(field, "select")[0];
const options = (select) => byTag(select, "option").map((option) => option.value);

test("Nâng cao is a settings section, last, with a unique name", () => {
  assert.deepEqual(SETTINGS_SECTIONS.at(-1), ["advanced", "Nâng cao"]);
  const names = SETTINGS_SECTIONS.map(([name]) => name);
  assert.equal(new Set(names).size, names.length);
  assert.equal(names.indexOf("server"), names.indexOf("model") + 1);
});

test("Nâng cao holds the two HAR-009 selects with their hint; Model và context no longer does", () => {
  updateSettings({ ...DEFAULTS });
  const dialog = openDialog("model");
  assert.equal(fieldFor(dialog.content, "Chiến lược context"), undefined);
  assert.equal(fieldFor(dialog.content, "Chính sách lịch sử"), undefined);
  const advanced = dialog.show("advanced");
  assert.equal(advanced.children[0].textContent, ADVANCED_HINT);
  assert.match(ADVANCED_HINT, /Tùy chọn thí nghiệm HAR-009\. Chỉ dùng khi hội thoại chưa có bản tóm tắt và tự động tóm tắt đang Off\./);
  const strategy = selectIn(fieldFor(advanced, "Chiến lược context"));
  const history = selectIn(fieldFor(advanced, "Chính sách lịch sử"));
  assert.deepEqual(options(strategy), STRATEGIES.map(([value]) => value));
  assert.deepEqual(options(history), HISTORY.map(([value]) => value));
  strategy.value = "strict";
  strategy.dispatch("change");
  history.value = "token-budget";
  history.dispatch("change");
  assert.equal(settings.strategy, "strict");
  assert.equal(settings.history, "token-budget");
  updateSettings({ strategy: DEFAULTS.strategy, history: DEFAULTS.history });
});

test("Model và context has the global auto-compact select, which records the owner's choice", () => {
  updateSettings({ ...DEFAULTS });
  const dialog = openDialog("model");
  const field = fieldFor(dialog.content, "Tự động tóm tắt khi đạt");
  assert.ok(field);
  const select = selectIn(field);
  assert.deepEqual(options(select), AUTO_COMPACT.map(([value]) => value));
  assert.equal(byTag(select, "option").find((option) => option.selected).value, settings.autoCompact);
  assert.match(field.textContent, /Ngưỡng thấp hơn tốn ít context hơn; Aevra tóm tắt tin nhắn cũ sớm hơn/);
  // Until the owner picks, the shipped default (auto) applies; no "pending measurement" note.
  assert.equal(settings.autoCompactChosen, false);
  assert.equal(settings.autoCompact, "auto");
  assert.equal(byTag(select, "option").find((option) => option.selected).value, "auto");
  assert.ok(!field.textContent.includes(AUTO_COMPACT_PENDING));
  assert.match(field.textContent, /Mỗi hội thoại có thể đặt riêng trong mục Context/);
  select.value = "75";
  select.dispatch("change");
  assert.equal(settings.autoCompact, "75");
  assert.equal(settings.autoCompactChosen, true);
  const again = fieldFor(openDialog("model").content, "Tự động tóm tắt khi đạt");
  assert.ok(!again.textContent.includes(AUTO_COMPACT_PENDING));
  assert.match(again.textContent, /Mỗi hội thoại có thể đặt riêng trong mục Context/);
  updateSettings({ ...DEFAULTS });
});

test("an unknown section still opens Chung", () => {
  const dialog = openDialog("nope");
  assert.ok(fieldFor(dialog.content, "Giao diện"));
});
