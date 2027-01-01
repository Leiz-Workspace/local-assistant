// A used command or skill is shown by its name, and nothing but the display changes.
// Run: node --test tests/test_aevra_command_name.mjs
import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

import { byClass, byTag } from "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const { bubbleContent, createDraftLayer, leadingCommand, withoutCommand } = await import(`${AEVRA}/ui/command_name.js`);
const { createComposer } = await import(`${AEVRA}/ui/composer.js`);
const { createChatView } = await import(`${AEVRA}/ui/chat.js`);
const { h } = await import(`${AEVRA}/ui/dom.js`);

const bubble = (message) => h("div", { class: "bubble" }, bubbleContent(message));
const names = (node) => byClass(node, "command-name").map((item) => item.textContent);

test("only a known command at the very start is a command", () => {
  for (const [text, name] of [["/docx báo cáo", "docx"], ["/edit-docx", "edit-docx"], ["/xlsx\nbảng", "xlsx"], ["/video một con mèo", "video"]]) assert.equal(leadingCommand(text), name, text);
  for (const text of ["/home/user", "/unknown x", "/docxx", "/docx/a", " /docx a", "a /docx b", "/", "", null, undefined, "/plan tuần này", "/videos"]) assert.equal(leadingCommand(text), null, String(text));
  // /plan is a command of the composer; no stored message starts with it.
  assert.equal(leadingCommand("/plan tuần này", { draft: true }), "plan");
});

test("the bubble shows the name without the slash and the rest as it was typed", () => {
  const used = bubble({ content: "/docx báo cáo\n  dòng hai" });
  assert.deepEqual(names(used), ["docx"]);
  assert.equal(used.textContent, "docx báo cáo\n  dòng hai");
  assert.deepEqual(names(bubble({ content: "/home/user là gì" })), []);
  assert.equal(bubble({ content: "/home/user là gì" }).textContent, "/home/user là gì");
  assert.equal(bubble({ content: "/edit-docx" }).textContent, "edit-docx");
  assert.equal(bubble({ content: "" }).textContent, "");
});

test("a SKILL.md skill is named at the start of its message, without a chip", () => {
  const message = { id: "m", role: "user", content: "viết cho tuần 52", status: "done", createdAt: 1, skill: { scope: "user", name: "viet-email", label: "/viet-email" } };
  assert.equal(bubble(message).textContent, "viet-email viết cho tuần 52");
  assert.deepEqual(names(bubble({ ...message, skill: { name: "viet-email" } })), ["viet-email"]);
  assert.deepEqual(names(bubble({ ...message, content: "/docx thư mời" })), ["viet-email", "docx"]);
  const view = createChatView({ onRerender() {}, onCopy() {} });
  view.render({ conversation: { id: "c", title: "T" }, nodes: new Map([[message.id, message]]), path: [message], busy: false });
  assert.equal(byClass(view.node, "chip-skill").length, 0);
  assert.deepEqual(names(view.node), ["viet-email"]);
  assert.equal(message.content, "viết cho tuần 52");
});

test("a title leaves the command out, unless it is all there is", () => {
  assert.equal(withoutCommand("/docx báo cáo tháng"), "báo cáo tháng");
  assert.equal(withoutCommand("/docx"), "/docx");
  assert.equal(withoutCommand("/home/user là gì"), "/home/user là gì");
});

test("the draft layer holds exactly the text of the textarea, and only while a command is typed", () => {
  const textarea = h("textarea", {});
  const { node, sync } = createDraftLayer(textarea);
  const layer = byClass(node, "draft-layer")[0];
  const type = (value) => { textarea.value = value; sync(); };
  type("/doc");
  assert.equal(layer.hidden, true);
  assert.equal(node.classes().includes("has-command"), false);
  type("/docx báo cáo\n\n");
  assert.equal(layer.hidden, false);
  assert.equal(layer.attrs["aria-hidden"], "true");
  assert.ok(node.classes().includes("has-command"));
  // The zero-width end keeps the last empty line; the letters are those of the draft.
  assert.equal(layer.textContent, "/docx báo cáo\n\n\u200b");
  assert.equal(byClass(layer, "draft-command")[0].dataset.name, "docx");
  textarea.scrollTop = 44;
  textarea.dispatch("scroll");
  assert.equal(layer.scrollTop, 44);
  type("/home/user");
  assert.equal(layer.hidden, true);
  assert.equal(layer.textContent, "");
  assert.equal(node.classes().includes("has-command"), false);
});

test("the slash of a command is not drawn, and both first lines start its width further left", () => {
  const textarea = h("textarea", {});
  const { node, sync } = createDraftLayer(textarea);
  const set = {};
  node.style.setProperty = (name, value) => { set[name] = value; };
  const proto = Object.getPrototypeOf(node);
  const rect = proto.getBoundingClientRect;
  proto.getBoundingClientRect = function width() { return { width: this.classes().includes("draft-slash") ? 5.5 : 99 }; };
  textarea.value = "/image một con mèo";
  sync();
  proto.getBoundingClientRect = rect;
  assert.equal(set["--slash"], "5.5px");
  const css = fs.readFileSync(new URL(`${AEVRA}/app.css`, import.meta.url), "utf8");
  assert.match(css, /\.draft-slash \{ visibility: hidden; \}/);
  assert.match(css, /\.has-command textarea, \.draft-text \{ text-indent: calc\(-1 \* var\(--slash, 0px\)\); \}/);
  // The styled name is a block of its own, which would take the indent a second time.
  assert.match(css, /\.draft-command::before \{[^}]*text-indent: 0;/);
  // The draft itself keeps the slash.
  assert.equal(textarea.value, "/image một con mèo");
});

test("sending a command sends the text with its slash and takes the layer away", () => {
  const sent = [];
  const composer = createComposer({ getPreset: () => "auto", getSystemPrompt: () => "", onSend: (draft) => { sent.push(draft.text); return true; } });
  const textarea = byTag(composer.node, "textarea")[0];
  const field = byClass(composer.node, "draft-field")[0];
  textarea.value = "/docx báo cáo";
  textarea.dispatch("input");
  assert.ok(field.classes().includes("has-command"));
  composer.node.dispatch("submit");
  assert.deepEqual(sent, ["/docx báo cáo"]);
  assert.equal(field.classes().includes("has-command"), false);
});

test("the card of a used command shows the same name, without the slash and the mono font", () => {
  const message = { id: "a", role: "assistant", content: "Xong.", status: "done", createdAt: 1, tools: [{ id: "t", name: "docx", state: "done", arguments: "báo cáo", effect: "A", result: { name: "bao-cao.docx" } }] };
  const view = createChatView({ onRerender() {}, onCopy() {} });
  view.render({ conversation: { id: "c", title: "T" }, nodes: new Map([[message.id, message]]), path: [message], busy: false });
  const card = byClass(view.node, "tool-card")[0];
  assert.deepEqual(names(card), ["docx"]);
  assert.doesNotMatch(card.textContent, /\/docx/);
});
