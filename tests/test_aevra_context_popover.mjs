// The popover of the ring: real numbers each time, marked estimates, groups that stay open.
// Run: node --test tests/test_aevra_context_popover.mjs
import assert from "node:assert/strict";
import test from "node:test";

import { FakeEl, byClass, byTag, byText } from "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
Object.defineProperty(FakeEl.prototype, "parentElement", { get() { return this.parent; }, configurable: true });
const { catalogGroups, contextParts, openContextPopover, thresholdOptions } = await import(`${AEVRA}/ui/context_popover.js`);

const USAGE = {
  exact: true, input_tokens: 12000, input_limit: 24000, context_size: 32768,
  auto_compact: { value: "auto", ratio: 0.85, trigger_tokens: 20400 },
  categories: [
    { id: "system", tokens: 2000, in_request: true },
    { id: "memory", tokens: 0, in_request: true },
    { id: "tools", tokens: null, in_request: false },
    { id: "messages", tokens: 10000, in_request: true },
  ],
};
const CATALOG = {
  tools: { aevra: { count: 3, tokens: 1900, names: ["web.search", "khong.biet", "doc.create_pdf"], always: { count: 2, tokens: 480 } }, mcp: { count: 1, tokens: null, names: ["mcp__git__status"] } },
  skills: [{ name: "viet-email", scope: "user" }],
  files: [{ kind: "instructions", scope: "user" }, { kind: "memory", entries: 3 }],
};
const settle = () => new Promise((resolve) => setTimeout(resolve, 2));

/** An open popover over a scripted controller; each measurement waits for finish(). */
async function open({ known = {}, snapshot = {} } = {}) {
  const page = { levels: [], measured: [], opened: 0, closed: 0, state: { conversationId: "c", usage: null, usageState: "idle", usageError: null, catalog: null, compact: null, readOnly: false, threshold: { value: "auto", scope: "global" }, ...snapshot } };
  let pending = null;
  const listeners = [];
  const wait = () => new Promise((resolve) => { pending = resolve; });
  const controller = {
    snapshot: () => ({ ...page.state, measured: page.state.usage }),
    subscribe: (listener) => { listeners.push(listener); return () => listeners.splice(listeners.indexOf(listener), 1); },
    setPopoverOpen: (value) => { if (!value) page.closed += 1; return value ? wait() : Promise.resolve(); },
    refreshUsage: wait,
    setThreshold: (value, options) => { page.levels.push([value, options.scope]); page.state = { ...page.state, threshold: { ...page.state.threshold, value } }; },
  };
  document.body.children = [];
  const ring = new FakeEl("button");
  const show = () => openContextPopover(ring, { known: () => ({ usage: null, answer: 0, tokens: 0, limit: 24000, draft: 0, ...known }), onMeasured: (usage) => page.measured.push(usage), onOpenContext: () => { page.opened += 1; }, controller });
  show();
  const node = document.body.children.at(-1);
  return Object.assign(page, {
    node,
    ring,
    show,
    text: () => node.textContent,
    rows: () => byClass(node, "ctx-pop-row").map((row) => row.children.slice(1).map((cell) => cell.textContent)),
    notify: () => listeners.slice().forEach((listener) => listener(controller.snapshot())),
    finish: async (patch) => { page.state = { ...page.state, ...patch }; pending(); await settle(); },
  });
}

test("parts are sorted, zero parts are left out and everything adds up to the limit", () => {
  const view = contextParts({ usage: USAGE, answer: 500, draft: 100 });
  assert.deepEqual(view.parts.map((part) => [part.label, part.tokens]), [["Tin nhắn", 10500], ["System prompt", 2000], ["Bản nháp và tệp (ước tính)", 100]]);
  assert.equal(view.used + view.free, 24000);
  assert.equal(view.percent, 53);
  // Over the limit nothing is free, and no limit never divides by zero.
  assert.equal(contextParts({ tokens: 30000, limit: 24000 }).free, 0);
  assert.equal(contextParts({ tokens: 5 }).percent, 0);
});

test("the threshold names the tokens it means, and groups list names only when there are some", () => {
  assert.deepEqual(thresholdOptions(24000).slice(0, 2), [["auto", "Auto (20,4K)"], ["75", "75% (18,0K)"]]);
  assert.deepEqual(thresholdOptions(0)[0], ["auto", "Auto"]);
  assert.deepEqual(thresholdOptions(24000).at(-1), ["off", "Tắt"]);
  assert.deepEqual(catalogGroups(null), []);
  const groups = catalogGroups(CATALOG);
  assert.deepEqual(groups.map((group) => [group.id, group.count]), [["mcp", 1], ["aevra", 3], ["files", 2], ["skills", 1]]);
  assert.deepEqual(groups[1].items, [["Tìm trên web", "web.search"], ["khong.biet", ""], ["Tạo tệp PDF", "doc.create_pdf"]]);
  assert.deepEqual(groups[2].items.map(([name]) => name), ["AEVRA.md của bạn", "Bộ nhớ (3 mục)"]);
});

test("a new chat shows no invented number while it is measured, then the real ones", async () => {
  const page = await open({ snapshot: { conversationId: null } });
  assert.match(page.text(), /Đang đo…— \/ 24,0K/);
  assert.deepEqual(page.rows(), []);
  await page.finish({ usage: USAGE, catalog: CATALOG });
  assert.match(page.text(), /52% đã dùng12,5K \/ 24,0K/);
  assert.deepEqual(page.rows(), [
    ["Tin nhắn", "10,0K", "41,7%"],
    ["System prompt", "2,0K", "8,3%"],
    // Every question sends these, so they are used; the others wait until they are needed.
    ["Công cụ của Aevra", "480", "2%"],
    ["Còn trống", "11,5K", "48%"],
    // A size that could not be counted is a dash.
    ["Công cụ MCP (khi cần)", "—", "—"],
    ["Công cụ khác (khi cần)", "1,4K", "—"],
  ]);
  assert.deepEqual(page.measured, [USAGE]);
  // A chat that is not stored has no Context page to open.
  assert.equal(byText(page.node, "button", /Xem chi tiết/)[0].hidden, true);
});

test("a failed measurement keeps the estimate, says so and can be tried again", async () => {
  const page = await open({ known: { tokens: 6000 } });
  assert.match(page.text(), /25% đã dùng~6,0K \/ 24,0K/);
  await page.finish({ usageState: "error", usageError: "inference_unavailable" });
  assert.match(page.text(), /~6,0K \/ 24,0K \(ước tính\)/);
  assert.match(page.text(), /Chưa đo được\. Model chưa phản hồi\. Số đang hiện là ước tính\./);
  assert.deepEqual(page.measured, []);
  byText(page.node, "button", /Thử lại/)[0].click();
  await page.finish({ usage: { ...USAGE }, usageState: "idle", usageError: null });
  assert.equal(byClass(page.node, "ctx-pop-note")[0].hidden, true);
  assert.match(page.text(), /50% đã dùng12,0K/);
});

test("a new chat that cannot be measured shows a dash, never zero", async () => {
  const page = await open({ snapshot: { conversationId: null } });
  await page.finish({ usageState: "error", usageError: "inference_unavailable" });
  assert.match(page.text(), /Chưa có số đo— \/ 24,0K/);
  assert.doesNotMatch(page.text(), /0% đã dùng|ước tính/);
});

test("new numbers keep the open group, the focus and the select", async () => {
  const page = await open();
  await page.finish({ usage: USAGE, catalog: CATALOG });
  const button = byClass(page.node, "ctx-pop-group")[1];
  button.focus();
  button.click();
  const list = byClass(page.node, "ctx-pop-items")[1];
  assert.equal(list.hidden, false);
  const select = byTag(page.node, "select")[0];
  page.state = { ...page.state, usage: { ...USAGE, input_tokens: 13000 }, catalog: { ...CATALOG, skills: [] } };
  page.notify();
  assert.equal(byClass(page.node, "ctx-pop-group")[1], button);
  assert.equal(button.attrs["aria-expanded"], "true");
  assert.equal(list.hidden, false);
  assert.equal(byTag(page.node, "select")[0], select);
});

test("the select writes the threshold that is in force and measures again", async () => {
  for (const scope of ["global", "conversation"]) {
    const page = await open({ snapshot: { threshold: { value: "auto", scope } } });
    await page.finish({ usage: USAGE });
    const select = byTag(page.node, "select")[0];
    assert.equal(select.value, "auto");
    assert.equal(/Hội thoại này dùng ngưỡng riêng/.test(page.text()), scope === "conversation");
    select.value = "off";
    select.dispatch("change");
    assert.deepEqual(page.levels, [["off", scope]]);
    assert.match(page.text(), /Đang tắt/);
    await page.finish({ usage: { ...USAGE } });
    assert.equal(page.measured.length, 2);
  }
});

test("a measurement given up is no success; the one made when the turn ends reaches the ring too", async () => {
  const old = { ...USAGE, input_tokens: 3000, categories: [{ id: "messages", tokens: 3000, in_request: true }] };
  const page = await open({ known: { usage: old, answer: 600 } });
  // The turn is being sent: nothing was measured, so the numbers of the last answer stay with its tokens.
  await page.finish({});
  assert.deepEqual(page.measured, []);
  assert.match(page.text(), /15% đã dùng3,6K/);
  page.state = { ...page.state, usageState: "loading" };
  page.notify();
  assert.equal(byClass(page.node, "spinner")[0].hidden, false);
  page.state = { ...page.state, usageState: "idle", usage: USAGE };
  page.notify();
  page.notify();
  assert.deepEqual(page.measured, [USAGE]);
  assert.match(page.text(), /50% đã dùng12,0K/);
  assert.equal(byClass(page.node, "spinner")[0].hidden, true);
});

test("the footer tells when the chat was summarized", async () => {
  const page = await open({ snapshot: { compact: { createdAt: Date.UTC(2026, 11, 22, 5, 30) } } });
  assert.match(byClass(page.node, "ctx-pop-summary")[0].textContent, /^Đã tóm tắt lúc .*22/);
});

test("the ring closes its popover, and so does leaving the chat", async () => {
  const page = await open();
  page.show();
  assert.equal(page.closed, 1);
  assert.equal(page.ring.attrs["aria-expanded"], "false");
  const other = await open();
  other.state = { ...other.state, conversationId: "khac" };
  other.notify();
  assert.equal(other.closed, 1);
  assert.equal(other.ring.attrs["aria-expanded"], "false");
});
