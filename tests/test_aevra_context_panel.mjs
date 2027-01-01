import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

import { FakeEl, byClass, byTag, find } from "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const panelModule = await import(`${AEVRA}/ui/context_panel.js`);
const { CATEGORY_ROWS, COMPACT_BLOCKED_TEXT, barSegments, closeContextPanel, compactLine, formatTokens, pairRows, percentOfWindow, renderContextPanel, rowValues } = panelModule;
const { contextParts } = await import(`${AEVRA}/ui/context_popover.js`);
const { withTools } = await import(`${AEVRA}/context.js`);
const { AUTO_COMPACT } = await import(`${AEVRA}/preferences.js`);

const CONV = "00000000-0000-4000-8000-000000000900";

// Consistent with ADR-208 §4.1.4: categories sum to input_tokens; input + free + buffer == input_limit.
function usage(over = {}) {
  return {
    schema_version: 1, method: "prefix-marginal-v2", exact: true, reason: null, request: "draft", probe: false,
    preset: "deep", preset_assumed: false, context_size: 32768, input_limit: 23808, input_tokens: 12345, untrimmed_tokens: 12345,
    percent_used: 52, output_reserve: 8704, output_max: 16384, context_reserve: 256,
    auto_compact: { value: "auto", ratio: 0.85, trigger_tokens: 20236 }, autocompact_buffer: 3572, free: 7891, trimmed_pairs: 0, fallback: false,
    categories: [
      { id: "system", tokens: 1830, in_request: true },
      { id: "instructions", tokens: 210, in_request: true, children: [{ id: "aevra_md", tokens: 180 }, { id: "conversation_system", tokens: 30 }] },
      { id: "memory", tokens: 640, in_request: true },
      { id: "skills", tokens: 0, in_request: true },
      { id: "tools", tokens: null, in_request: false },
      { id: "summary", tokens: 1900, in_request: true },
      { id: "messages", tokens: 7600, in_request: true, children: [{ id: "history", tokens: 7300, pairs: 9 }, { id: "tool_stubs", tokens: 60 }, { id: "current", tokens: 240 }], pairs: null },
      { id: "evidence", tokens: 165, in_request: true, children: [{ id: "evidence", index: 0, kind: "attachment", tokens: 165 }] },
      { id: "mcp", tokens: null, in_request: false, available: false },
    ],
    decision: null,
    ...over,
  };
}

const SUMMARY = { version: 3, prompt_sha256: "a".repeat(64), model_id: "core", covered_pairs: 4, items: [{ id: "s1", section: "fact", pair: 2, source: "user", text: "Tên dự án là Juniper", quotes: ["dự án Juniper"] }], artifacts: [], pinned: [] };

function snapshot(over = {}) {
  return {
    conversationId: CONV, title: "Kế hoạch quý", readOnly: false, busy: false, profileCore: true,
    usage: usage(), usageState: "idle", usageError: null, decision: null,
    // The shipped default since ADR-208 Amendment 1: auto (about 85%), no pending reason.
    threshold: { value: "auto", scope: "global", ratio: 0.85, isDefault: true }, defaultReason: null,
    compact: null, compacting: null, canCompact: true, compactBlockedReason: null, lastFallback: null,
    ...over,
  };
}

function fakeController(over = {}) {
  let state = snapshot(over);
  const listeners = new Set();
  const calls = [];
  return {
    calls,
    listeners,
    result: Promise.resolve({ ok: true }),
    set(patch) {
      state = { ...state, ...patch };
      listeners.forEach((listener) => listener(state));
    },
    snapshot: () => state,
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    refreshUsage(options = {}) { calls.push(["refreshUsage", options]); return Promise.resolve(); },
    setThreshold(value, options = {}) { calls.push(["setThreshold", value, options]); },
    compactNow() { calls.push(["compactNow"]); return this.result; },
    cancelCompact() { calls.push(["cancelCompact"]); },
    clearCompact() { calls.push(["clearCompact"]); return Promise.resolve(); },
  };
}

function mount(over = {}, options = {}) {
  const root = new FakeEl("section");
  const controller = fakeController(over);
  let live = true;
  renderContextPanel(root, () => live, controller, { confirm: async () => options.confirm ?? true, experiment: options.experiment ?? null });
  return { root, controller, stop: () => { live = false; } };
}

const rows = (root) => find(root, (node) => node.tagName === "TR" && node.classes().includes("ctx-row"));
const rowFor = (root, id) => rows(root).find((node) => node.dataset.category === id);
const cells = (row) => row.children.map((cell) => cell.textContent);
const focusKey = (root, key) => find(root, (node) => node.dataset.focus === key)[0];
const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

test.afterEach(() => closeContextPanel());

test("number helpers format the vi-VN compact form and the window share", () => {
  assert.equal(formatTokens(950), "950");
  assert.equal(formatTokens(12345), "12,3K");
  assert.equal(formatTokens(23808), "23,8K");
  assert.equal(formatTokens(-5), "0");
  assert.equal(percentOfWindow(7600, 32768), "23,2%");
  assert.equal(percentOfWindow(0, 32768), "0%");
  assert.equal(percentOfWindow(3, 32768), "<0,1%");
  assert.equal(percentOfWindow(null, 32768), "—");
  assert.equal(percentOfWindow(5, 0), "—");
});

test("the header and totals read Context, Đã dùng NN% and input / input_limit", () => {
  const { root, controller } = mount();
  const text = root.textContent;
  assert.equal(byTag(root, "h2")[0].textContent, "Context");
  assert.match(text, /Kế hoạch quý/);
  assert.match(text, /Đã dùng 52%/);
  assert.match(text, /12,3K \/ 23,8K token/);
  assert.match(text, /Cửa sổ 32\.768 token · dành 8\.704 cho output/);
  assert.doesNotMatch(text, /ước tính theo Deep/);
  // The controller counts when the panel opens (app.js); drawing asks for nothing.
  assert.deepEqual(controller.calls, []);
  controller.set({ usage: usage({ preset_assumed: true }) });
  assert.match(root.textContent, /\(ước tính theo Deep\)/);
});

test("the stacked bar has one segment per non-empty category, then free, buffer and output reserve", () => {
  assert.deepEqual(barSegments(usage()).map((segment) => segment.id), ["system", "instructions", "memory", "summary", "messages", "evidence", "free", "autocompact_buffer", "output_reserve"]);
  const total = barSegments(usage()).reduce((sum, segment) => sum + segment.tokens, 0);
  assert.equal(total, 32768);
  const { root } = mount();
  const svg = byClass(root, "ctx-bar")[0];
  assert.equal(svg.attrs.role, "img");
  assert.match(svg.attrs["aria-label"], /Context đã dùng 52%/);
  assert.match(svg.attrs["aria-label"], /Lớn nhất: Tin nhắn \(Messages\) 7,6K, Bản tóm tắt \(Compact summary\) 1,9K, System prompt 1,8K/);
  const rects = byTag(svg, "rect");
  assert.deepEqual(rects.map((rect) => rect.attrs["data-category"]), barSegments(usage()).map((segment) => segment.id));
  // Widths are SVG attributes (no inline style) and fill the bar; colours come from ctx-* classes.
  const width = rects.reduce((sum, rect) => sum + Number(rect.attrs.width), 0);
  assert.ok(Math.abs(width - 1000) < 0.1, String(width));
  assert.equal(rects.every((rect) => /^ctx-seg ctx-[a-z_]+$/.test(rect.attrs.class) && !rect.attrs.style), true);
  assert.match(byTag(rects[4], "title")[0].textContent, /Tin nhắn \(Messages\): 7\.600 token/);
  // Off: no buffer, free runs to the input limit.
  const off = usage({ auto_compact: { value: "off", ratio: null, trigger_tokens: null }, autocompact_buffer: 0, free: 11463 });
  assert.deepEqual(barSegments(off).slice(-2).map((segment) => segment.id), ["free", "output_reserve"]);
  // Inexact: a single input block.
  assert.deepEqual(barSegments(usage({ exact: false, categories: null })).map((segment) => segment.id), ["input", "free", "autocompact_buffer", "output_reserve"]);
});

test("the table lists every category in order with tokens and percent of the input limit", () => {
  const { root } = mount();
  // Tools that wait until they are needed are listed only when there are some.
  assert.deepEqual(rows(root).map((row) => row.dataset.category), CATEGORY_ROWS.map(([id]) => id).filter((id) => !["tools_more", "google"].includes(id)));
  assert.deepEqual(cells(rowFor(root, "messages")).slice(1), ["Tin nhắn (Messages)", "7,6K", "31,9%"]);
  assert.deepEqual(cells(rowFor(root, "system")).slice(2), ["1,8K", "7,7%"]);
  assert.deepEqual(cells(rowFor(root, "skills")).slice(2), ["0", "0%"]);
  assert.deepEqual(cells(rowFor(root, "output_reserve")).slice(2), ["9,0K", "—"]);
  assert.deepEqual(cells(rowFor(root, "autocompact_buffer")).slice(2), ["3,6K", "15%"]);
  assert.deepEqual(cells(rowFor(root, "free")).slice(2), ["7,9K", "33,1%"]);
  assert.match(rowFor(root, "mcp").textContent, /chưa đo/);
  assert.deepEqual(cells(rowFor(root, "mcp")).slice(2), ["—", "—"]);
  assert.match(rowFor(root, "tools").textContent, /chưa đo/);
  // Each row has a colour square; the table is semantic with a caption and column headers.
  assert.equal(rows(root).every((row) => byClass(row, "ctx-swatch").length === 1), true);
  const table = byTag(root, "table")[0];
  assert.match(byTag(table, "caption")[0].textContent, /phần trăm của giới hạn input 23\.808 token/);
  assert.deepEqual(byTag(byTag(table, "thead")[0], "th").map((cell) => cell.attrs.scope), ["col", "col", "col", "col"]);
});

test("the table agrees with the popover about the tools, the shares and the free space", () => {
  const catalog = { tools: { aevra: { count: 16, tokens: 1900, names: [], always: { count: 8, tokens: 480 } }, mcp: { count: 2, tokens: 640, names: [] } } };
  const { root, controller } = mount({ catalog });
  assert.match(root.textContent, /Đã dùng 54%12,8K \/ 23,8K token/);
  const shown = Object.fromEntries(rows(root).map((row) => [row.dataset.category, cells(row).slice(2)]));
  assert.deepEqual(shown.tools, ["480", "2%"]);
  assert.match(rowFor(root, "tools").textContent, /8 công cụ, gửi kèm mỗi câu hỏi/);
  assert.deepEqual(shown.tools_more, ["1,4K", "—"]);
  assert.deepEqual(shown.mcp, ["640", "—"]);
  assert.match(rowFor(root, "mcp").textContent, /2 công cụ, chỉ gửi khi câu hỏi cần tới/);
  assert.equal("google" in shown, false);
  const popover = contextParts({ usage: withTools(usage(), catalog) });
  for (const part of popover.parts) assert.deepEqual(shown[part.id], [formatTokens(part.tokens), percentOfWindow(part.tokens, popover.limit)], part.id);
  const value = (id) => rowValues(id, withTools(usage(), catalog)).tokens;
  assert.equal(value("free") + value("autocompact_buffer"), popover.free);
  // The server listed no tools: the row says so instead of "chưa đo".
  controller.set({ catalog: { tools: {} } });
  assert.match(rowFor(root, "mcp").textContent, /không có công cụ nào/);
});

test("the tools row shows the decision step's catalog tokens outside the total", () => {
  const values = rowValues("tools", usage(), { input_tokens: 9000, tools_tokens: 2100 });
  assert.deepEqual([values.cell, values.percent], ["2,1K", "—"]);
  assert.match(values.note, /không cộng vào tổng/);
  const { root } = mount({ decision: { input_tokens: 9000, tools_tokens: 2100 } });
  assert.match(rowFor(root, "tools").textContent, /2,1K/);
  // Off: the buffer row says why it is empty.
  assert.match(rowValues("autocompact_buffer", usage({ auto_compact: { value: "off", ratio: null, trigger_tokens: null } })).note, /đang tắt/);
});

test("Messages, Instructions and Evidence expand to their children and collapse again", () => {
  const { root } = mount();
  const button = focusKey(root, "expand-messages");
  assert.equal(button.attrs["aria-expanded"], "false");
  const children = () => find(root, (node) => node.tagName === "TR" && node.classes().includes("ctx-child") && node.id.startsWith("ctx-messages"));
  assert.equal(children().every((row) => row.hidden), true);
  assert.equal(button.attrs["aria-controls"].split(" ").length, 4);
  button.click();
  const open = focusKey(root, "expand-messages");
  assert.equal(open.attrs["aria-expanded"], "true");
  assert.deepEqual(children().filter((row) => !row.hidden).map((row) => row.children[1].textContent).slice(0, 3), ["Lịch sử (9 cặp)", "Ghi chú công cụ của host", "Tin nhắn hiện tại"]);
  focusKey(root, "expand-instructions").click();
  assert.match(root.textContent, /AEVRA\.md/);
  assert.match(root.textContent, /System message của hội thoại/);
  focusKey(root, "expand-evidence").click();
  assert.match(root.textContent, /Tệp đính kèm #1/);
  focusKey(root, "expand-messages").click();
  assert.equal(children().every((row) => row.hidden), true);
  // Boundary: Evidence with no children is a plain label, not a button.
  const bare = mount({ usage: usage({ categories: usage().categories.map((row) => (row.id === "evidence" ? { ...row, tokens: 0, children: [] } : row)) }) });
  assert.equal(focusKey(bare.root, "expand-evidence"), undefined);
});

test("Xem từng cặp asks for a detail count and lists the pair groups", () => {
  const { root, controller } = mount();
  focusKey(root, "expand-messages").click();
  focusKey(root, "pairs").click();
  assert.deepEqual(controller.calls.at(-1), ["refreshUsage", { detail: true }]);
  controller.set({ usageState: "loading" });
  assert.match(focusKey(root, "pairs").textContent, /Đang đo từng cặp/);
  assert.equal(focusKey(root, "pairs").disabled, true);
  const detailed = usage();
  detailed.categories = detailed.categories.map((row) => (row.id === "messages" ? { ...row, pairs: [{ index: 1, count: 20, tokens: 5000 }, { index: 21, count: 1, tokens: 900 }] } : row));
  assert.deepEqual(pairRows(detailed).map(([label]) => label), ["Cặp 1–20", "Cặp 21"]);
  controller.set({ usage: detailed, usageState: "idle" });
  assert.match(root.textContent, /Cặp 1–20/);
  assert.match(root.textContent, /Cặp 21/);
  assert.equal(focusKey(root, "pairs"), undefined);
});

test("the auto-compact selector writes through setThreshold with its scope", () => {
  const { root, controller } = mount();
  const select = byTag(root, "select")[0];
  assert.deepEqual(byTag(select, "option").map((option) => option.value), AUTO_COMPACT.map(([value]) => value));
  assert.equal(byTag(select, "option").find((option) => option.selected).value, "auto");
  assert.match(root.textContent, /Tự động tóm tắt khi đạt/);
  assert.match(root.textContent, /Ngưỡng thấp hơn tốn ít context hơn; Aevra tóm tắt tin nhắn cũ sớm hơn/);
  assert.doesNotMatch(root.textContent, /Mặc định đang Off/);
  assert.doesNotMatch(root.textContent, /Tự động tóm tắt đang tắt/);
  // A rollback of the default to "off" brings the pending note back.
  controller.set({ threshold: { value: "off", scope: "global", ratio: null, isDefault: true }, defaultReason: "measurement_pending" });
  assert.match(root.textContent, /Mặc định đang Off cho tới khi đo xong độ giữ thông tin \(HAR-009\)\./);
  assert.match(root.textContent, /Tự động tóm tắt đang tắt/);
  const select1 = byTag(root, "select")[0];
  select1.value = "60";
  select1.dispatch("change");
  assert.deepEqual(controller.calls.at(-1), ["setThreshold", "60", { scope: "global" }]);
  const scope = focusKey(root, "threshold-scope");
  assert.match(scope.parent.textContent, /Chỉ áp dụng cho hội thoại này/);
  scope.checked = true;
  scope.dispatch("change");
  assert.deepEqual(controller.calls.at(-1), ["setThreshold", "60", { scope: "conversation" }]);
  controller.set({ threshold: { value: "50", scope: "conversation", ratio: 0.5, isDefault: false } });
  assert.doesNotMatch(root.textContent, /Mặc định đang Off/);
  assert.match(root.textContent, /khi input đạt khoảng 11\.904 token/);
  const select2 = byTag(root, "select")[0];
  select2.value = "75";
  select2.dispatch("change");
  assert.deepEqual(controller.calls.at(-1), ["setThreshold", "75", { scope: "conversation" }]);
  const scope2 = focusKey(root, "threshold-scope");
  assert.equal(scope2.checked, true);
  scope2.checked = false;
  scope2.dispatch("change");
  assert.deepEqual(controller.calls.at(-1), ["setThreshold", null, { scope: "conversation" }]);
});

test("redraws keep focus on the same control", () => {
  const { root, controller } = mount();
  focusKey(root, "threshold").focus();
  controller.set({ usageState: "loading" });
  assert.equal(document.activeElement.dataset.focus, "threshold");
  assert.equal(root.contains(document.activeElement), true);
  // Tóm tắt ngay disappears while compacting: focus moves to Hủy, then back.
  focusKey(root, "compact-now").focus();
  controller.set({ compacting: { mode: "manual", startedAt: 1 }, canCompact: false, compactBlockedReason: "busy" });
  assert.equal(document.activeElement.dataset.focus, "compact-cancel");
  controller.set({ compacting: null, canCompact: true, compactBlockedReason: null });
  assert.equal(document.activeElement.dataset.focus, "compact-now");
});

test("the compact button explains each blocked reason", () => {
  for (const [reason, text] of Object.entries(COMPACT_BLOCKED_TEXT)) {
    const { root } = mount({ canCompact: false, compactBlockedReason: reason });
    const button = focusKey(root, "compact-now");
    assert.equal(button.disabled, true, reason);
    assert.equal(button.attrs["aria-describedby"], "ctx-compact-reason");
    assert.equal(find(root, (node) => node.id === "ctx-compact-reason")[0].textContent, text);
    closeContextPanel();
  }
  const { root } = mount();
  assert.equal(focusKey(root, "compact-now").disabled, false);
  assert.match(focusKey(root, "compact-now").textContent, /Tóm tắt hội thoại ngay/);
});

test("Tóm tắt hội thoại ngay reports success, failure and cancellation", async () => {
  const { root, controller } = mount();
  focusKey(root, "compact-now").click();
  await flush();
  assert.deepEqual(controller.calls.at(-1), ["compactNow"]);
  assert.match(root.textContent, /Đã tóm tắt hội thoại\./);
  controller.result = Promise.resolve({ ok: false, code: "compact_timeout" });
  focusKey(root, "compact-now").click();
  await flush();
  assert.match(root.textContent, /Không tóm tắt được: .*\(compact_timeout\)/);
  controller.result = Promise.resolve({ ok: false, code: "cancelled" });
  focusKey(root, "compact-now").click();
  await flush();
  assert.match(root.textContent, /Đã hủy tóm tắt\./);
  controller.result = Promise.reject(Object.assign(new Error("x"), { code: "inference_busy" }));
  focusKey(root, "compact-now").click();
  await flush();
  assert.match(root.textContent, /\(inference_busy\)/);
  // A reason the button would have shown reads the same text.
  controller.result = Promise.resolve({ ok: false, code: "nothing" });
  focusKey(root, "compact-now").click();
  await flush();
  assert.match(root.textContent, /Chưa có cặp hỏi\/đáp nào mới để tóm tắt\./);
});

test("while compacting the panel shows a status and Hủy cancels", () => {
  const { root, controller } = mount({ compacting: { mode: "auto", startedAt: 1 }, canCompact: false, compactBlockedReason: "busy" });
  const status = find(root, (node) => node.attrs.role === "status" && /Đang tự động tóm tắt trước khi gửi/.test(node.textContent));
  assert.equal(status.length, 1);
  assert.equal(focusKey(root, "compact-now"), undefined);
  focusKey(root, "compact-cancel").click();
  assert.deepEqual(controller.calls.at(-1), ["cancelCompact"]);
  controller.set({ compacting: { mode: "manual", startedAt: 2 } });
  assert.match(root.textContent, /Đang tóm tắt…/);
});

test("a stored summary shows its line, a disclosure and Bỏ bản tóm tắt after confirmation", async () => {
  const compact = { id: "c1", coveredMessages: 8, coveredPairs: 4, createdAt: Date.UTC(2026, 11, 9, 7, 5), mode: "manual", status: "applied", summaryTokens: 1900, summary: SUMMARY };
  assert.match(compactLine(compact), /^Đã tóm tắt 8 tin nhắn · thủ công · \d\d:\d\d \d\d\/12 · 1,9K token$/);
  assert.doesNotMatch(compactLine({ ...compact, createdAt: null }), /:/);
  assert.match(compactLine({ ...compact, mode: "auto", status: "partial" }), /tự động.*một phần/);
  const declined = mount({ compact }, { confirm: false });
  focusKey(declined.root, "compact-clear").click();
  await flush();
  assert.equal(declined.controller.calls.some(([name]) => name === "clearCompact"), false);
  closeContextPanel();
  const { root, controller } = mount({ compact });
  const toggle = focusKey(root, "summary-toggle");
  assert.equal(toggle.attrs["aria-expanded"], "false");
  assert.equal(find(root, (node) => node.id === "ctx-summary")[0].hidden, true);
  toggle.click();
  assert.equal(focusKey(root, "summary-toggle").attrs["aria-expanded"], "true");
  assert.match(find(root, (node) => node.id === "ctx-summary")[0].textContent, /\[cặp 2\] Tên dự án là Juniper/);
  focusKey(root, "compact-clear").click();
  await flush();
  assert.deepEqual(controller.calls.at(-1), ["clearCompact"]);
  assert.match(root.textContent, /Đã bỏ bản tóm tắt\./);
  // Boundary: clearing is disabled while busy.
  controller.set({ busy: true });
  assert.equal(focusKey(root, "compact-clear").disabled, true);
});

test("the last fallback is reported under the compact controls", () => {
  const { root } = mount({ lastFallback: { droppedPairs: 3, messageId: "m" } });
  assert.match(root.textContent, /Lượt gần nhất đã bỏ 3 cặp cũ nhất vì vượt giới hạn\./);
  const none = mount({ lastFallback: { droppedPairs: 0, messageId: "m" } });
  assert.doesNotMatch(none.root.textContent, /Lượt gần nhất đã bỏ/);
});

test("an inexact count shows only the totals", () => {
  const { root } = mount({ usage: usage({ exact: false, reason: "unsupported_path", categories: null }) });
  assert.match(root.textContent, /Không đo chính xác được lần này/);
  assert.match(root.textContent, /Đã dùng 52%/);
  assert.equal(byTag(root, "table").length, 0);
});

test("loading, error and missing usage states", () => {
  const loading = mount({ usage: null, usageState: "loading" });
  assert.match(loading.root.textContent, /Đang đo context…/);
  closeContextPanel();
  const failed = mount({ usage: null, usageState: "error", usageError: "context_usage_busy" });
  assert.match(failed.root.textContent, /Không đo được context: .*\(context_usage_busy\)/);
  focusKey(failed.root, "usage-retry").click();
  assert.deepEqual(failed.controller.calls.at(-1), ["refreshUsage", {}]);
  closeContextPanel();
  const stale = mount({ usageState: "error", usageError: "inference_unavailable" });
  assert.match(stale.root.textContent, /Lần đo mới nhất thất bại/);
  assert.match(stale.root.textContent, /Đã dùng 52%/);
});

test("without a conversation the panel says so and asks for nothing", () => {
  const experiment = new FakeEl("details");
  const { root, controller } = mount({ conversationId: null, usage: null, canCompact: false, compactBlockedReason: "no_conversation" }, { experiment });
  assert.match(root.textContent, /Mở một hội thoại để xem context\./);
  assert.equal(byTag(root, "table").length, 0);
  assert.deepEqual(controller.calls, []);
  // The experiment group stays at the bottom across redraws, as the same node.
  assert.equal(root.children.at(-1), experiment);
  controller.set({ title: "x" });
  assert.equal(root.children.at(-1), experiment);
});

test("the panel stops listening once another panel took over", () => {
  const { root, controller, stop } = mount();
  assert.equal(controller.listeners.size, 1);
  const before = root.children[0];
  stop();
  controller.set({ title: "Khác" });
  assert.equal(controller.listeners.size, 0);
  assert.equal(root.children[0], before);
  // closeContextPanel also unsubscribes.
  const second = mount();
  closeContextPanel();
  assert.equal(second.controller.listeners.size, 0);
});

test("views stay strict-CSP: no inline style, script or innerHTML with model text", () => {
  for (const name of ["context_panel.js", "summary_view.js"]) {
    const source = fs.readFileSync(new URL(`${AEVRA}/ui/${name}`, import.meta.url), "utf8");
    assert.doesNotMatch(source, /\.style\b|style=|innerHTML|insertAdjacentHTML|html:/, name);
  }
  const panels = fs.readFileSync(new URL(`${AEVRA}/ui/panels.js`, import.meta.url), "utf8");
  assert.match(panels, /Context của hội thoại đang mở: token theo từng loại và tự động tóm tắt/);
  assert.doesNotMatch(panels, /data-strategy|Chiến lược hiện tại/);
  assert.match(panels, /Thí nghiệm HAR-009: archive và summary cache/);
});
