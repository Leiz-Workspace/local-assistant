/**
 * The Context panel (ADR-208 §6.1): per-conversation token usage by category, a stacked bar of the
 * 32K window, the auto-compact threshold, the category table and the Compact session controls.
 * It draws only from the context controller's snapshot and is built with h(), so it stays
 * strict-CSP compatible (no inline style; bar widths are SVG attributes, colours are classes).
 */
import { describe } from "../api.js";
import { contextController, withTools } from "../context.js";
import { AUTO_COMPACT } from "../preferences.js";
import { announce, confirmDialog, h, icon } from "./dom.js";
import { summaryView } from "./summary_view.js";

const SVG_NS = "http://www.w3.org/2000/svg";
const BAR_WIDTH = 1000;
const BAR_HEIGHT = 14;

/** Table rows in display order (§6.1 item 5). */
export const CATEGORY_ROWS = Object.freeze([
  ["messages", "Tin nhắn (Messages)"],
  ["system", "System prompt"],
  ["instructions", "Hướng dẫn tùy chỉnh (AEVRA.md)"],
  ["memory", "Bộ nhớ (Memory)"],
  ["skills", "Skills"],
  ["tools", "Công cụ của Aevra"],
  ["summary", "Bản tóm tắt (Compact summary)"],
  ["evidence", "Bằng chứng và tệp đính kèm"],
  ["output_reserve", "Dành cho output"],
  ["autocompact_buffer", "Vùng đệm auto-compact"],
  ["free", "Còn trống"],
  ["tools_more", "Công cụ khác của Aevra"],
  ["mcp", "Công cụ MCP"],
  ["google", "Công cụ Google"],
]);
export const CATEGORY_LABELS = Object.freeze(Object.fromEntries([...CATEGORY_ROWS, ["input", "Input"]]));
// Tools that go along only when a question needs them, and their group in the server's catalog.
const DEFERRED = Object.freeze({ mcp: "mcp", tools_more: "aevra", google: "google" });
const EXPANDABLE = new Set(["messages", "instructions", "evidence"]);
const EVIDENCE_KINDS = { attachment: "Tệp đính kèm", tool_result: "Kết quả công cụ", source: "Nguồn" };
export const COMPACT_BLOCKED_TEXT = Object.freeze({
  no_conversation: "Mở một hội thoại để tóm tắt.",
  busy: "Đợi câu trả lời hiện tại xong rồi tóm tắt.",
  read_only: "Hội thoại thuộc stack khác nên chỉ xem được.",
  nothing: "Chưa có cặp hỏi/đáp nào mới để tóm tắt.",
  profile: "Chỉ tóm tắt được khi stack CORE đang chạy.",
});
const CANCEL_CODES = new Set(["cancelled", "aborted", "stopped", "compact_cancelled"]);

/** Token count in the vi-VN compact form of the panel: 950, 1,2K, 23,8K. */
export function formatTokens(value) {
  const number = Math.max(0, Math.round(Number(value) || 0));
  if (number < 1000) return String(number);
  return `${(number / 1000).toLocaleString("vi-VN", { minimumFractionDigits: 1, maximumFractionDigits: 1 })}K`;
}

function fullNumber(value) {
  return Math.max(0, Math.round(Number(value) || 0)).toLocaleString("vi-VN");
}

/** Share of the whole window, one decimal; a non-zero share under 0,1% reads "<0,1%". */
export function percentOfWindow(tokens, contextSize) {
  const size = Number(contextSize) || 0;
  const value = tokens === null || tokens === undefined ? NaN : Number(tokens);
  if (!size || !Number.isFinite(value)) return "—";
  const share = (100 * value) / size;
  if (share > 0 && share < 0.1) return "<0,1%";
  return `${share.toLocaleString("vi-VN", { maximumFractionDigits: 1 })}%`;
}

function category(usage, id) {
  return Array.isArray(usage?.categories) ? usage.categories.find((row) => row?.id === id) || null : null;
}

function reserveTokens(usage) {
  return (Number(usage?.output_reserve) || 0) + (Number(usage?.context_reserve) || 0);
}

/**
 * Bar segments left to right: each in-request category with tokens (one "input" block when the
 * count is not exact), then free space up to the trigger, the auto-compact buffer and the output
 * reserve, so the free/buffer edge marks where auto-compact starts and the window ends with output.
 */
export function barSegments(usage) {
  if (!usage) return [];
  const inputs = usage.exact && Array.isArray(usage.categories)
    ? usage.categories.filter((row) => row?.in_request && Number(row.tokens) > 0).map((row) => ({ id: row.id, tokens: Number(row.tokens) }))
    : Number(usage.input_tokens) > 0 ? [{ id: "input", tokens: Number(usage.input_tokens) }] : [];
  const tail = [["free", Number(usage.free) || 0], ["autocompact_buffer", Number(usage.autocompact_buffer) || 0], ["output_reserve", reserveTokens(usage)]]
    .filter(([, tokens]) => tokens > 0).map(([id, tokens]) => ({ id, tokens }));
  return [...inputs, ...tail];
}

/** The tools that are sent only when a question needs them, by row: how many and their tokens (null: not counted). */
export function deferredTools(catalog) {
  return Object.entries(DEFERRED).map(([id, name]) => {
    const group = catalog?.tools?.[name];
    const always = group?.always;
    const tokens = Number.isFinite(group?.tokens) ? group.tokens - (Number(always?.tokens) || 0) : null;
    return { id, count: (Number(group?.count) || 0) - (Number(always?.count) || 0), tokens };
  }).filter((row) => row.count > 0);
}

/** The row of the tools that go along with every question, or of those that wait until they are needed. */
function toolValues(id, usage, decision, catalog) {
  const row = (tokens, percent, note) => ({ tokens, cell: tokens === null ? "—" : formatTokens(tokens), percent, note });
  if (id !== "tools") {
    const group = deferredTools(catalog).find((item) => item.id === id);
    if (group) return row(group.tokens, "—", `${group.count} công cụ, chỉ gửi khi câu hỏi cần tới; không cộng vào tổng`);
    return row(null, "—", catalog ? "không có công cụ nào" : "chưa đo");
  }
  const counted = category(usage, "tools");
  const count = Number(catalog?.tools?.aevra?.always?.count) || 0;
  if (counted?.in_request) return row(Number(counted.tokens) || 0, percentOfWindow(counted.tokens, usage.input_limit), `${count} công cụ, gửi kèm mỗi câu hỏi; không tính vào ngưỡng tóm tắt`);
  if (Number.isFinite(decision?.tools_tokens)) return row(decision.tools_tokens, "—", "chỉ gửi ở bước chọn công cụ, không cộng vào tổng");
  return row(null, "—", count ? `${count} công cụ, chưa đếm được token` : catalog ? "không có công cụ nào" : "chưa đo");
}

/** Value, token cell, percent cell and note of one table row; the shares are of the input limit, as in the popover. */
export function rowValues(id, usage, decision, catalog = null) {
  if (id === "tools" || DEFERRED[id]) return toolValues(id, usage, decision, catalog);
  let tokens;
  let note = "";
  if (id === "output_reserve") {
    tokens = reserveTokens(usage);
    return { tokens, cell: formatTokens(tokens), percent: "—", note: "nằm ngoài giới hạn input" };
  }
  else if (id === "autocompact_buffer") {
    tokens = Number(usage?.autocompact_buffer) || 0;
    note = usage?.auto_compact?.ratio ? "cũng còn trống, nhưng Aevra tóm tắt trước khi dùng tới" : "tự động tóm tắt đang tắt";
  } else if (id === "free") {
    tokens = Number(usage?.free) || 0;
    if (usage?.auto_compact?.ratio) note = "tính tới ngưỡng tóm tắt";
  }
  else tokens = Number(category(usage, id)?.tokens) || 0;
  return { tokens, cell: formatTokens(tokens), percent: percentOfWindow(tokens, usage?.input_limit), note };
}

function childRows(id, usage) {
  const row = category(usage, id);
  const children = Array.isArray(row?.children) ? row.children.filter(Boolean) : [];
  if (id === "messages") {
    return children.map((child) => {
      if (child.id === "history") return [`Lịch sử (${Number(child.pairs) || 0} cặp)`, child.tokens];
      if (child.id === "tool_stubs") return ["Ghi chú công cụ của host", child.tokens];
      return [usage.probe ? "Tin nhắn tiếp theo (giả định)" : "Tin nhắn hiện tại", child.tokens];
    });
  }
  if (id === "instructions") return children.map((child) => [child.id === "aevra_md" ? "AEVRA.md" : "System message của hội thoại", child.tokens]);
  return children.map((child) => [`${EVIDENCE_KINDS[child.kind] || "Nguồn"} #${(Number(child.index) || 0) + 1}`, child.tokens]);
}

/** Per-pair groups of a detail count: "Cặp 3" or "Cặp 1–20" for the folded oldest group. */
export function pairRows(usage) {
  const pairs = category(usage, "messages")?.pairs;
  if (!Array.isArray(pairs)) return null;
  return pairs.filter(Boolean).map((pair) => {
    const first = Number(pair.index) || 1;
    const count = Math.max(1, Number(pair.count) || 1);
    return [count === 1 ? `Cặp ${first}` : `Cặp ${first}–${first + count - 1}`, pair.tokens];
  });
}

/** Local time as "14:02 09/12"; browsers disagree on the vi-VN day-month separator, so it is built here. */
export function timeText(ms) {
  if (!Number.isFinite(ms)) return "";
  const date = new Date(ms);
  const two = (value) => String(value).padStart(2, "0");
  return `${two(date.getHours())}:${two(date.getMinutes())} ${two(date.getDate())}/${two(date.getMonth() + 1)}`;
}

/** One line about the stored summary: "Đã tóm tắt 24 tin nhắn · thủ công · 14:02 09/12 · 1,9K token". */
export function compactLine(compact) {
  const parts = [`Đã tóm tắt ${Number(compact.coveredMessages) || 0} tin nhắn`, compact.mode === "auto" ? "tự động" : "thủ công"];
  const time = timeText(compact.createdAt);
  if (time) parts.push(time);
  if (Number(compact.summaryTokens) > 0) parts.push(`${formatTokens(compact.summaryTokens)} token`);
  if (compact.status === "partial") parts.push("một phần (đoạn quá dài nên tóm tắt dần)");
  return parts.join(" · ");
}

// One open panel at a time; its local state (open groups, the summary disclosure) survives redraws.
let panel = null;

/**
 * Render the panel into `root`; it subscribes to the controller and redraws in place, keeping focus.
 * `experiment` is a node kept below the panel across redraws; `confirm` is injectable for tests.
 */
export function renderContextPanel(root, current, controller = contextController, { experiment = null, confirm = confirmDialog } = {}) {
  const previous = panel?.root === root ? panel : null;
  closeContextPanel();
  const mine = {
    root,
    current,
    controller,
    experiment,
    confirm,
    expanded: previous?.expanded || new Set(),
    showSummary: previous?.showSummary || false,
    wantPairs: false,
    message: "",
    tone: "muted",
    unsubscribe: null,
  };
  panel = mine;
  mine.unsubscribe = controller.subscribe(() => {
    if (panel !== mine) return;
    if (!mine.current()) {
      closeContextPanel();
      return;
    }
    draw();
  });
  // The controller counts on open (app.js setPanelOpen), so drawing is all that is needed here.
  draw();
}

/** Redraw the open panel from the current snapshot (a settings change elsewhere). */
export function contextPanelChanged() {
  if (panel?.current()) draw();
}

export function closeContextPanel() {
  const old = panel;
  panel = null;
  old?.unsubscribe?.();
}

function refresh(options = {}) {
  const mine = panel;
  Promise.resolve(mine?.controller.refreshUsage(options)).catch(() => {
    // The controller records the failure in its snapshot (usageState "error").
  });
}

function say(text, tone = "muted") {
  if (!panel) return;
  panel.message = text;
  panel.tone = tone;
  if (text) announce(text);
}

export function svg(tag, attrs = {}) {
  const node = document.createElementNS(SVG_NS, tag);
  Object.entries(attrs).forEach(([key, value]) => node.setAttribute(key, String(value)));
  return node;
}

function bar(usage) {
  const segments = barSegments(usage);
  const total = segments.reduce((sum, segment) => sum + segment.tokens, 0) || 1;
  const largest = segments.filter((segment) => !["free", "autocompact_buffer", "output_reserve"].includes(segment.id))
    .slice().sort((a, b) => b.tokens - a.tokens).slice(0, 3)
    .map((segment) => `${CATEGORY_LABELS[segment.id] || segment.id} ${formatTokens(segment.tokens)}`);
  const label = `Context đã dùng ${Number(usage.percent_used) || 0}% của input. ${largest.length ? `Lớn nhất: ${largest.join(", ")}.` : ""}`.trim();
  const node = svg("svg", { class: "ctx-bar", viewBox: `0 0 ${BAR_WIDTH} ${BAR_HEIGHT}`, preserveAspectRatio: "none", role: "img", "aria-label": label });
  let x = 0;
  for (const segment of segments) {
    const width = (BAR_WIDTH * segment.tokens) / total;
    const rect = svg("rect", { class: `ctx-seg ctx-${segment.id}`, x: x.toFixed(2), y: 0, width: width.toFixed(2), height: BAR_HEIGHT, "data-category": segment.id });
    const title = svg("title");
    title.textContent = `${CATEGORY_LABELS[segment.id] || segment.id}: ${fullNumber(segment.tokens)} token`;
    rect.append(title);
    node.append(rect);
    x += width;
  }
  return node;
}

function totals(snapshot) {
  const usage = snapshot.usage;
  const loading = snapshot.usageState === "loading";
  if (!usage) {
    if (snapshot.usageState === "error") {
      return h("div", { class: "ctx-totals-block" },
        h("p", { class: "error", role: "alert", text: `Không đo được context: ${describe({ code: snapshot.usageError || "request_failed" })}` }),
        h("button", { type: "button", class: "secondary", dataset: { focus: "usage-retry" }, text: "Thử lại", on: { click: () => refresh() } }));
    }
    return h("div", { class: "ctx-totals-block" }, h("p", { class: "muted", role: "status", text: loading ? "Đang đo context…" : "Chưa có số liệu context. Số liệu có sau khi đo bản nháp hoặc sau lần gửi tiếp theo." }));
  }
  const window = `Cửa sổ ${fullNumber(usage.context_size)} token · dành ${fullNumber(usage.output_reserve)} cho output${usage.preset_assumed ? " (ước tính theo Deep)" : ""}`;
  return h("div", { class: "ctx-totals-block" },
    h("p", { class: "ctx-totals" },
      h("strong", { class: "ctx-percent", text: `Đã dùng ${Number(usage.percent_used) || 0}%` }),
      h("span", { class: "ctx-amount", text: `${formatTokens(usage.input_tokens)} / ${formatTokens(usage.input_limit)} token` }),
      loading ? h("span", { class: "ctx-loading muted", role: "status" }, h("span", { class: "spinner", "aria-hidden": "true" }), h("span", { text: "Đang đo lại…" })) : null),
    h("p", { class: "muted ctx-window", text: window }),
    snapshot.usageState === "error" ? h("p", { class: "error", role: "alert", text: `Lần đo mới nhất thất bại: ${describe({ code: snapshot.usageError || "request_failed" })}` }) : null,
    bar(usage));
}

function thresholdBlock(snapshot) {
  const threshold = snapshot.threshold || { value: "off", scope: "global", ratio: null, isDefault: true };
  const noConversation = !snapshot.conversationId;
  const conversationScope = threshold.scope === "conversation";
  const select = h("select", { id: "ctx-threshold", dataset: { focus: "threshold" }, "aria-describedby": "ctx-threshold-hint", on: { change: () => {
    panel?.controller.setThreshold(select.value, { scope: conversationScope ? "conversation" : "global" });
  } } }, AUTO_COMPACT.map(([value, label]) => h("option", { value, text: label, selected: value === threshold.value })));
  const scope = h("input", { type: "checkbox", checked: conversationScope, disabled: noConversation || snapshot.readOnly, dataset: { focus: "threshold-scope" }, on: { change: () => {
    // Checking copies the shown value into this conversation; unchecking returns it to the global value.
    panel?.controller.setThreshold(scope.checked ? select.value : null, { scope: "conversation" });
  } } });
  const trigger = threshold.ratio && snapshot.usage?.input_limit ? Math.floor(threshold.ratio * snapshot.usage.input_limit) : null;
  return h("div", { class: "ctx-threshold" },
    h("label", { class: "field" },
      h("span", { text: "Tự động tóm tắt khi đạt" }),
      select,
      h("small", { id: "ctx-threshold-hint", class: "muted", text: "Ngưỡng thấp hơn tốn ít context hơn; Aevra tóm tắt tin nhắn cũ sớm hơn" })),
    h("label", { class: "toggle" }, scope, h("span", {}, h("span", { text: "Chỉ áp dụng cho hội thoại này" }), h("small", { text: conversationScope ? "Hội thoại này dùng ngưỡng riêng." : "Đang dùng ngưỡng chung trong Cài đặt." }))),
    trigger ? h("p", { class: "muted", text: `Aevra tóm tắt trước khi gửi khi input đạt khoảng ${fullNumber(trigger)} token.` }) : null,
    threshold.value === "off" ? h("p", { class: "muted", text: "Tự động tóm tắt đang tắt: khi vượt giới hạn, Aevra bỏ các cặp hỏi/đáp cũ nhất và báo dưới câu trả lời." }) : null,
    snapshot.defaultReason === "measurement_pending" && threshold.isDefault ? h("p", { class: "muted ctx-default-note", text: "Mặc định đang Off cho tới khi đo xong độ giữ thông tin (HAR-009)." }) : null);
}

function expandButton(id, label, childIds) {
  const open = panel.expanded.has(id);
  return h("button", { type: "button", class: "ctx-expand", "aria-expanded": String(open), "aria-controls": childIds.join(" "), dataset: { focus: `expand-${id}` }, on: { click: () => {
    if (panel.expanded.has(id)) panel.expanded.delete(id);
    else panel.expanded.add(id);
    draw();
  } } }, icon(open ? "chevronDown" : "chevronRight"), h("span", { text: label }));
}

function childRow(rowId, label, tokens, size, open) {
  return h("tr", { class: "ctx-child", id: rowId, hidden: !open },
    h("td", { class: "ctx-swatch-cell" }),
    h("th", { scope: "row", text: label }),
    h("td", { class: "num", text: formatTokens(tokens) }),
    h("td", { class: "num", text: percentOfWindow(tokens, size) }));
}

function table(snapshot) {
  const usage = snapshot.usage;
  const size = usage.input_limit;
  const waiting = new Set(deferredTools(snapshot.catalog).map((row) => row.id));
  const body = h("tbody");
  for (const [id, label] of CATEGORY_ROWS) {
    if ((id === "tools_more" || id === "google") && !waiting.has(id)) continue;
    const values = rowValues(id, usage, snapshot.decision, snapshot.catalog);
    const children = EXPANDABLE.has(id) ? childRows(id, usage) : [];
    const pairs = id === "messages" ? pairRows(usage) : null;
    const open = panel.expanded.has(id);
    const childIds = children.map((_, index) => `ctx-${id}-${index}`);
    if (id === "messages") childIds.push("ctx-messages-pairs", ...(pairs || []).map((_, index) => `ctx-messages-pair-${index}`));
    const name = children.length ? expandButton(id, label, childIds) : h("span", { text: label });
    body.append(h("tr", { class: "ctx-row", dataset: { category: id } },
      h("td", { class: "ctx-swatch-cell" }, h("span", { class: `ctx-swatch ctx-${id}`, "aria-hidden": "true" })),
      h("th", { scope: "row" }, name, values.note ? h("small", { class: "muted ctx-note", text: values.note }) : null),
      h("td", { class: "num", text: values.cell }),
      h("td", { class: "num", text: values.percent })));
    children.forEach(([childLabel, tokens], index) => body.append(childRow(childIds[index], childLabel, tokens, size, open)));
    if (id === "messages" && children.length) {
      const loadingPairs = panel.wantPairs && !pairs && snapshot.usageState === "loading";
      body.append(h("tr", { class: "ctx-child", id: "ctx-messages-pairs", hidden: !open },
        h("td", { class: "ctx-swatch-cell" }),
        h("td", { colspan: "3" }, pairs
          ? h("span", { class: "muted", text: "Từng cặp hỏi/đáp đang gửi, đánh số từ cặp cũ nhất:" })
          : h("button", { type: "button", class: "chip-action", dataset: { focus: "pairs" }, disabled: loadingPairs || !snapshot.conversationId, on: { click: () => {
            panel.wantPairs = true;
            refresh({ detail: true });
          } } }, loadingPairs ? "Đang đo từng cặp…" : "Xem từng cặp"))));
      (pairs || []).forEach(([pairLabel, tokens], index) => body.append(childRow(`ctx-messages-pair-${index}`, pairLabel, tokens, size, open)));
    }
  }
  return h("table", { class: "ctx-table" },
    h("caption", { text: `Token theo từng loại, phần trăm của giới hạn input ${fullNumber(size)} token` }),
    h("thead", {}, h("tr", {},
      h("th", { scope: "col" }, h("span", { class: "visually-hidden", text: "Màu" })),
      h("th", { scope: "col", text: "Loại" }),
      h("th", { scope: "col", class: "num", text: "Token" }),
      h("th", { scope: "col", class: "num", text: "%" }))),
    body);
}

async function compactNow() {
  const mine = panel;
  if (!mine) return;
  say("");
  let result;
  try {
    result = await mine.controller.compactNow();
  } catch (error) {
    result = { ok: false, code: error?.code || "request_failed" };
  }
  if (panel !== mine) return;
  if (result?.ok) say("Đã tóm tắt hội thoại.");
  else if (CANCEL_CODES.has(result?.code)) say("Đã hủy tóm tắt.");
  else if (COMPACT_BLOCKED_TEXT[result?.code]) say(COMPACT_BLOCKED_TEXT[result.code], "error");
  else if (result?.code !== "session_required") say(`Không tóm tắt được: ${describe({ code: result?.code || "request_failed" })}`, "error");
  draw();
}

async function clearCompact() {
  const mine = panel;
  if (!mine) return;
  const yes = await mine.confirm({ title: "Bỏ bản tóm tắt", message: "Bỏ bản tóm tắt của hội thoại này? Các tin nhắn cũ vẫn còn trong lịch sử và sẽ được gửi lại (hoặc bị bỏ bớt nếu vượt giới hạn).", confirmLabel: "Bỏ bản tóm tắt", danger: true });
  if (!yes || panel !== mine) return;
  try {
    await mine.controller.clearCompact();
    mine.showSummary = false;
    say("Đã bỏ bản tóm tắt.");
  } catch (error) {
    say(`Không bỏ được bản tóm tắt: ${describe(error)}`, "error");
  }
  if (panel === mine) draw();
}

function compactBlock(snapshot) {
  const children = [h("h3", { id: "ctx-compact-title", text: "Tóm tắt hội thoại" })];
  if (snapshot.compacting) {
    children.push(h("div", { class: "ctx-compacting" },
      h("p", { role: "status" }, h("span", { class: "spinner", "aria-hidden": "true" }), h("span", { text: snapshot.compacting.mode === "auto" ? "Đang tự động tóm tắt trước khi gửi…" : "Đang tóm tắt…" })),
      h("button", { type: "button", class: "secondary", dataset: { focus: "compact-cancel" }, text: "Hủy", on: { click: () => panel?.controller.cancelCompact() } })));
  } else {
    const reason = snapshot.canCompact ? null : COMPACT_BLOCKED_TEXT[snapshot.compactBlockedReason] || COMPACT_BLOCKED_TEXT.nothing;
    children.push(h("div", { class: "button-row" },
      h("button", { type: "button", class: "primary", dataset: { focus: "compact-now" }, disabled: !snapshot.canCompact, "aria-describedby": reason ? "ctx-compact-reason" : null, on: { click: compactNow } }, icon("refresh"), h("span", { text: "Tóm tắt hội thoại ngay" }))),
    reason ? h("p", { id: "ctx-compact-reason", class: "muted", text: reason }) : h("p", { class: "muted", text: "Aevra dùng CORE tóm tắt các cặp hỏi/đáp cũ, giữ nguyên cặp gần nhất. Bản tóm tắt chỉ lưu trên thiết bị này." }));
  }
  children.push(h("p", { class: panel.tone === "error" ? "error" : "muted", role: "status", text: panel.message }));
  const compact = snapshot.compact;
  if (compact) {
    const open = panel.showSummary;
    children.push(h("div", { class: "ctx-compact-current" },
      h("p", { text: compactLine(compact) }),
      h("div", { class: "button-row" },
        h("button", { type: "button", class: "secondary", "aria-expanded": String(open), "aria-controls": "ctx-summary", dataset: { focus: "summary-toggle" }, on: { click: () => {
          panel.showSummary = !panel.showSummary;
          draw();
        } } }, icon(open ? "chevronDown" : "chevronRight"), h("span", { text: open ? "Ẩn bản tóm tắt" : "Xem bản tóm tắt" })),
        h("button", { type: "button", class: "danger", dataset: { focus: "compact-clear" }, disabled: Boolean(snapshot.compacting) || snapshot.busy || snapshot.readOnly, text: "Bỏ bản tóm tắt", on: { click: clearCompact } })),
      h("div", { id: "ctx-summary", class: "ctx-summary", hidden: !open }, open ? summaryView(compact.summary) : null)));
  }
  if (snapshot.lastFallback?.droppedPairs > 0) {
    children.push(h("p", { class: "note ctx-fallback", text: `Lượt gần nhất đã bỏ ${snapshot.lastFallback.droppedPairs} cặp cũ nhất vì vượt giới hạn.` }));
  }
  return h("section", { class: "ctx-compact", "aria-labelledby": "ctx-compact-title" }, children);
}

function body(snapshot) {
  if (!snapshot.conversationId) return [h("p", { class: "muted", text: "Mở một hội thoại để xem context." })];
  const parts = [totals(snapshot), thresholdBlock(snapshot)];
  if (snapshot.usage && snapshot.usage.exact === false) parts.push(h("p", { class: "note", text: "Không đo chính xác được lần này nên chỉ có tổng số." }));
  else if (snapshot.usage) parts.push(table(snapshot));
  parts.push(compactBlock(snapshot));
  return parts;
}

function draw() {
  const mine = panel;
  if (!mine || !mine.current()) return;
  const { root } = mine;
  const known = mine.controller.snapshot();
  const snapshot = { ...known, usage: withTools(known.usage, known.catalog) };
  const active = document.activeElement;
  const focusKey = active && root.contains?.(active) ? active.dataset?.focus || null : null;
  const card = h("article", { class: "card context-panel", "aria-labelledby": "ctx-title", "aria-busy": snapshot.usageState === "loading" ? "true" : null },
    h("header", { class: "ctx-head" },
      h("h2", { id: "ctx-title", tabindex: "-1", text: "Context" }),
      snapshot.conversationId ? h("p", { class: "muted ctx-conversation", text: snapshot.title || "Hội thoại chưa đặt tên" }) : null),
    body(snapshot));
  root.replaceChildren(card, ...(mine.experiment ? [mine.experiment] : []));
  if (focusKey) {
    // A control that disappeared (Tóm tắt ngay while compacting) hands focus to its counterpart.
    const alias = { "compact-now": "compact-cancel", "compact-cancel": "compact-now", pairs: "expand-messages" }[focusKey];
    const target = root.querySelector(`[data-focus="${focusKey}"]:not([disabled])`) || (alias ? root.querySelector(`[data-focus="${alias}"]:not([disabled])`) : null);
    (target || root.querySelector("#ctx-title"))?.focus?.();
  }
}
