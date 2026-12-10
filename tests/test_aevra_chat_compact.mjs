import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

import { byClass, find } from "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const { createChatView } = await import(`${AEVRA}/ui/chat.js`);
const { COMPACT_WAITING } = await import(`${AEVRA}/context.js`);

const SUMMARY = { version: 3, prompt_sha256: "a".repeat(64), model_id: "core", covered_pairs: 2, items: [{ id: "s1", section: "goal", pair: 1, source: "user", text: "<b>Viết</b> báo cáo", quotes: ["viết báo cáo"] }], artifacts: [], pinned: [] };

// Three pairs u1/a1, u2/a2, u3/a3 on one path.
function conversation(contexts = {}) {
  const nodes = new Map();
  const path = [];
  let parent = null;
  for (let n = 1; n <= 3; n += 1) {
    const user = { id: `u${n}`, role: "user", content: `Câu hỏi ${n}`, parent, children: [`a${n}`] };
    const assistant = { id: `a${n}`, role: "assistant", content: `Trả lời ${n}`, reasoning: "", status: "done", parent: `u${n}`, children: n < 3 ? [`u${n + 1}`] : [], context: contexts[`a${n}`] || null };
    nodes.set(user.id, user);
    nodes.set(assistant.id, assistant);
    path.push(user, assistant);
    parent = assistant.id;
  }
  return { nodes, path };
}

function render({ compact = null, contexts = {}, busy = false, handlers = {} } = {}) {
  const view = createChatView({ onRerender() {}, onCopy() {}, ...handlers });
  const { nodes, path } = conversation(contexts);
  view.render({ conversation: { id: "c", title: "t" }, nodes, path, streamingId: null, busy, compact });
  return view;
}

const list = (view) => view.node.children[0].children[0];
const order = (view) => list(view).children.map((node) => (node.classes().includes("compact-divider") ? "|" : node.dataset.id));
const compactedIds = (view) => list(view).children.filter((node) => node.classes().includes("compacted")).map((node) => node.dataset.id);

test("the divider follows the boundary message and earlier messages are muted, not hidden", () => {
  const view = render({ compact: { boundaryId: "a2", coveredMessages: 4, createdAt: 1, mode: "manual", summary: SUMMARY } });
  assert.deepEqual(order(view), ["u1", "a1", "u2", "a2", "|", "u3", "a3"]);
  assert.deepEqual(compactedIds(view), ["u1", "a1", "u2", "a2"]);
  const divider = byClass(view.node, "compact-divider")[0];
  assert.match(divider.textContent, /Đã tóm tắt 4 tin nhắn trước/);
  const separator = find(divider, (node) => node.attrs.role === "separator")[0];
  assert.equal(separator.attrs["aria-label"], "Ranh giới tóm tắt");
  // The separator has no children, so the button next to it stays reachable for assistive technology.
  assert.equal(separator.children.length, 0);
  // Messages before the boundary keep their text.
  assert.match(list(view).children[0].textContent, /Câu hỏi 1/);
});

test("Xem bản tóm tắt toggles the summary in place, as text", () => {
  let rerenders = 0;
  const view = render({ compact: { boundaryId: "a1", coveredMessages: 2, createdAt: 1, mode: "auto", summary: SUMMARY }, handlers: { onRerender: () => { rerenders += 1; } } });
  const divider = byClass(view.node, "compact-divider")[0];
  assert.match(divider.textContent, /tự động/);
  const button = find(divider, (node) => node.dataset.act === "compact-summary")[0];
  const region = byClass(divider, "compact-summary")[0];
  assert.equal(button.attrs["aria-expanded"], "false");
  assert.equal(button.attrs["aria-controls"], region.id);
  assert.equal(region.hidden, true);
  button.click();
  assert.equal(button.attrs["aria-expanded"], "true");
  assert.equal(region.hidden, false);
  assert.match(region.textContent, /\[cặp 1\] <b>Viết<\/b> báo cáo/);
  assert.equal(find(region, (node) => node.tagName === "B").length, 0);
  assert.match(button.textContent, /Ẩn bản tóm tắt/);
  assert.equal(rerenders, 0);
  button.click();
  assert.equal(region.hidden, true);
  assert.equal(region.children.length, 0);
});

test("the open state survives a re-render", () => {
  const compact = { boundaryId: "a1", coveredMessages: 2, createdAt: 1, mode: "manual", summary: SUMMARY };
  const view = createChatView({ onRerender() {}, onCopy() {} });
  const { nodes, path } = conversation();
  view.render({ conversation: { id: "c", title: "t" }, nodes, path, streamingId: null, busy: false, compact });
  find(view.node, (node) => node.dataset.act === "compact-summary")[0].click();
  view.render({ conversation: { id: "c", title: "t" }, nodes, path, streamingId: null, busy: false, compact });
  assert.equal(find(view.node, (node) => node.dataset.act === "compact-summary")[0].attrs["aria-expanded"], "true");
});

test("no divider without a compact view or when its boundary is off the path", () => {
  for (const compact of [null, { boundaryId: "elsewhere", coveredMessages: 2, createdAt: 1, mode: "manual", summary: SUMMARY }]) {
    const view = render({ compact });
    assert.deepEqual(order(view), ["u1", "a1", "u2", "a2", "u3", "a3"]);
    assert.deepEqual(compactedIds(view), []);
  }
  // Boundary on the last answer: the divider is the last row and every message is muted.
  const last = render({ compact: { boundaryId: "a3", coveredMessages: 6, createdAt: 1, mode: "manual", summary: SUMMARY } });
  assert.equal(order(last).at(-1), "|");
  assert.equal(compactedIds(last).length, 6);
});

test("an answer whose context dropped pairs shows the notice; only the latest offers Tóm tắt thay vì bỏ", () => {
  const asked = [];
  const view = render({ contexts: { a1: { fallback_dropped_pairs: 2, compact: { applied: false } }, a2: { trimmed_messages: 16, compact: null }, a3: { fallback_dropped_pairs: 3, compact: { applied: true } } }, handlers: { onCompact: () => asked.push("compact") } });
  const notes = byClass(view.node, "fallback-note");
  // The legacy 11-pair window (a2) is not a fallback and shows no notice.
  assert.deepEqual(notes.map((node) => node.dataset.fallback), ["2", "3"]);
  assert.match(notes[0].textContent, /Đã bỏ 2 cặp hỏi\/đáp cũ nhất khỏi ngữ cảnh vì vượt giới hạn\./);
  assert.match(notes[1].textContent, /Đã bỏ 3 cặp/);
  assert.equal(find(notes[0], (node) => node.dataset.act === "compact-instead").length, 0);
  const action = find(notes[1], (node) => node.dataset.act === "compact-instead")[0];
  assert.match(action.textContent, /Tóm tắt thay vì bỏ/);
  action.click();
  assert.deepEqual(asked, ["compact"]);
});

test("no notice without dropped pairs, and the action waits while busy", () => {
  const quiet = render({ contexts: { a3: { trimmed_messages: 0, fallback_dropped_pairs: 0 } }, handlers: { onCompact() {} } });
  assert.equal(byClass(quiet.node, "fallback-note").length, 0);
  // Answers stored before P3, or sent with auto-compact off, carry only the legacy window.
  const legacy = render({ contexts: { a1: { trimmed_messages: 8 }, a3: { trimmed_messages: 22, compact: null } }, handlers: { onCompact() {} } });
  assert.equal(byClass(legacy.node, "fallback-note").length, 0);
  // On the compact path the legacy trim count is not a fallback.
  const compactPath = render({ contexts: { a3: { trimmed_messages: 4, compact: { applied: true }, fallback_dropped_pairs: 0 } }, handlers: { onCompact() {} } });
  assert.equal(byClass(compactPath.node, "fallback-note").length, 0);
  const busy = render({ contexts: { a3: { fallback_dropped_pairs: 1, compact: { applied: false } } }, busy: true, handlers: { onCompact() {} } });
  assert.equal(find(busy.node, (node) => node.dataset.act === "compact-instead")[0].disabled, true);
  // Without an onCompact handler the notice has no action.
  const plain = render({ contexts: { a3: { fallback_dropped_pairs: 1, compact: { applied: false } } } });
  assert.equal(find(plain.node, (node) => node.dataset.act === "compact-instead").length, 0);
});

test("chat.js keeps summary text out of innerHTML", () => {
  const source = fs.readFileSync(new URL(`${AEVRA}/ui/chat.js`, import.meta.url), "utf8");
  const divider = source.slice(source.indexOf("function compactDivider"), source.indexOf("function assistantMessage"));
  assert.ok(divider.length > 100);
  assert.doesNotMatch(divider, /html:|innerHTML|renderMarkdown/);
});

test("the pending answer shows the auto-compact status while the summary runs", () => {
  const view = createChatView({ onRerender() {}, onCopy() {} });
  const { nodes, path } = conversation();
  const current = { id: "u4", role: "user", content: "Câu hỏi 4", parent: "a3", children: ["a4"] };
  const pending = { id: "a4", role: "assistant", content: "", reasoning: "", status: "streaming", parent: "u4", children: [], waiting: COMPACT_WAITING };
  nodes.get("a3").children = ["u4"];
  nodes.set("u4", current).set("a4", pending);
  view.render({ conversation: { id: "c", title: "t" }, nodes, path: [...path, current, pending], streamingId: "a4", busy: true, compact: null });
  const shown = byClass(view.node, "pending");
  assert.equal(shown.length, 1);
  assert.equal(shown[0].textContent, COMPACT_WAITING);
  assert.match(COMPACT_WAITING, /^Đang tóm tắt hội thoại cũ để giữ ngữ cảnh/);
  // Without a status the generic pending text stays.
  delete pending.waiting;
  view.render({ conversation: { id: "c", title: "t" }, nodes, path: [...path, current, pending], streamingId: "a4", busy: true, compact: null });
  assert.equal(byClass(view.node, "pending")[0].textContent, "Aevra đang xử lý…");
});
