// A new chat shows the icon and the name alone; the model button is the one place that shows the connection.
// Run: node --test tests/test_aevra_quiet_chat.mjs
import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

import { byClass, byTag } from "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const { createChatView } = await import(`${AEVRA}/ui/chat.js`);
const { createComposer } = await import(`${AEVRA}/ui/composer.js`);
const read = (file) => fs.readFileSync(new URL(`${AEVRA}/${file}`, import.meta.url), "utf8");

test("a new chat shows the icon and the name, and no other text", () => {
  const view = createChatView({ onRerender() {}, onCopy() {} });
  view.render({ conversation: null, nodes: new Map(), path: [], busy: false });
  const empty = byClass(view.node, "empty-chat")[0];
  assert.equal(empty.textContent, "Aevra");
  assert.equal(byTag(empty, "img")[0].attrs.src, "/aevra/brand/icon.png");
});

test("the model button turns until the model is ready, and the circle is not started again by the same state", () => {
  const composer = createComposer({ getPreset: () => "auto", getSystemPrompt: () => "", onSend: () => true });
  const button = byTag(composer.node, "button").find((item) => byClass(item, "model-name").length);
  const first = button.children[0];
  assert.ok(first.classes().includes("spinner"));
  assert.equal(composer.modelReady(), false);
  composer.setStatus({ text: "Đang kết nối…", tone: "warn", label: null });
  assert.equal(button.children[0], first);
  composer.setStatus({ text: "Đang chuyển sang CORE…", tone: "warn", label: "Đang nạp CORE…" });
  assert.match(button.textContent, /Đang nạp CORE…/);
  assert.ok(button.children[0].classes().includes("spinner"));
});

test("neither the bar nor the sidebar writes the connection on the screen", () => {
  assert.doesNotMatch(read("ui/sidebar.js"), /setStatus|status-line/);
  assert.match(read("app.css"), /\.topbar\.bare \.heading, \.status-chip \{ position: absolute; width: 1px; height: 1px;/);
});
