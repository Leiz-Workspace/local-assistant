/**
 * The popover of the ring button: how full the context is, what fills it, when older messages are
 * summarized, and the tools, files and skills by name. It shows what is known at once, asks the
 * context controller to measure the next request, and updates in place: the select, the open
 * groups and the focus stay. Every number comes from the server or is marked as an estimate.
 */
import { describe } from "../api.js";
import { CONNECTOR_APPROVAL_LABELS, CONNECTOR_READ_LABELS } from "../connector_tools.js";
import { contextController, withTools } from "../context.js";
import { AUTO_COMPACT, AUTO_COMPACT_RATIO } from "../preferences.js";
import { AGENT_TOOLS } from "../tool_capabilities.js";
import { CATEGORY_LABELS, barSegments, deferredTools, formatTokens, percentOfWindow, svg, timeText } from "./context_panel.js";
import { h, icon, popover } from "./dom.js";

const LABELS = Object.freeze({
  messages: "Tin nhắn",
  system: "System prompt",
  instructions: "Hướng dẫn (AEVRA.md)",
  memory: "Bộ nhớ",
  skills: "Skills",
  tools: "Công cụ của Aevra",
  tools_more: "Công cụ khác",
  summary: "Bản tóm tắt",
  evidence: "Tệp và nguồn đính kèm",
  input: "Nội dung hội thoại",
  draft: "Bản nháp và tệp (ước tính)",
});
/** The tool groups of the server's catalog, in the order they are listed. */
const TOOL_GROUPS = Object.freeze([["mcp", "Công cụ MCP"], ["aevra", "Công cụ của Aevra"], ["google", "Công cụ Google"]]);
const TOOL_TITLES = { ...CONNECTOR_READ_LABELS, ...CONNECTOR_APPROVAL_LABELS };
const THRESHOLD_NAMES = { auto: "Auto", off: "Tắt" };
const DEFERRED_TITLE = "Chỉ gửi khi câu hỏi cần tới, và mỗi lần chỉ gửi một phần; không tính vào số đã dùng.";
const PART_TITLES = { tools: "Gửi kèm mỗi câu hỏi, kể cả khi không dùng tới. Ngưỡng tóm tắt không tính phần này." };
const FREE_TITLE = "Gồm cả phần sau ngưỡng tóm tắt.";
const BAR_WIDTH = 1000;
// A part that holds tokens stays visible however small it is, with a gap to the next one.
const MIN_PART = 13;
const GAP = 4;
// Room below which the popover leaves the ring and takes the height of the window.
const MIN_ROOM = 320;

/**
 * The numbers of the popover. `usage` is the server's accounting of one request, `answer` and `draft`
 * the tokens the next request adds to it, `tokens` the estimate when there is no accounting. All
 * shares are of the input limit, so the parts and the free space add up to 100%.
 */
export function contextParts({ usage = null, answer = 0, tokens = 0, limit = 0, draft = 0 } = {}) {
  const rows = new Map();
  const add = (id, value) => { if (value > 0) rows.set(id, (rows.get(id) || 0) + value); };
  if (usage) {
    barSegments(usage).filter((part) => !["free", "autocompact_buffer", "output_reserve"].includes(part.id)).forEach((part) => add(part.id, part.tokens));
    add(rows.has("input") ? "input" : "messages", Number(answer) || 0);
  } else add("input", Number(tokens) || 0);
  add("draft", Number(draft) || 0);
  const parts = [...rows].map(([id, value]) => ({ id, label: LABELS[id] || id, tokens: value })).sort((a, b) => b.tokens - a.tokens);
  const total = Number(usage?.input_limit) || Number(limit) || 0;
  const used = parts.reduce((sum, part) => sum + part.tokens, 0);
  return { parts, used, limit: total, free: Math.max(0, total - used), percent: total ? Math.round((100 * used) / total) : 0 };
}

/** The choices of the threshold, with the tokens each one means for the current limit. */
export function thresholdOptions(limit) {
  return AUTO_COMPACT.map(([value]) => {
    const name = THRESHOLD_NAMES[value] || `${value}%`;
    const ratio = AUTO_COMPACT_RATIO[value];
    return [value, ratio && limit ? `${name} (${formatTokens(Math.floor(ratio * limit))})` : name];
  });
}

/** The first sentence of an error text, without the code and the advice for other places. */
function shortReason(code) {
  return describe({ code }).replace(/\s*\([^()]*\)$/, "").split(/(?<=[.!?])\s/)[0];
}

function fileName(row) {
  if (row.kind === "memory") return `Bộ nhớ (${Number(row.entries) || 0} mục)`;
  return row.scope === "workspace" ? "AEVRA.md của workspace" : "AEVRA.md của bạn";
}

/** The groups that open: id, label, how many, and [name, note] of each entry. */
export function catalogGroups(catalog) {
  const groups = TOOL_GROUPS.map(([id, label]) => {
    const group = catalog?.tools?.[id];
    const items = (group?.names || []).map((name) => {
      const title = AGENT_TOOLS[name]?.title || TOOL_TITLES[name];
      return title ? [title, name] : [name, ""];
    });
    return { id, label, count: Number(group?.count) || 0, items };
  });
  const files = catalog?.files || [];
  const skills = catalog?.skills || [];
  return [
    ...groups,
    { id: "files", label: "Tệp hướng dẫn và bộ nhớ", count: files.length, items: files.map((row) => [fileName(row), ""]) },
    { id: "skills", label: "Skills", count: skills.length, items: skills.map((row) => [row.name, row.scope === "workspace" ? "workspace" : ""]) },
  ].filter((group) => group.count > 0);
}

function bar({ parts, used, limit, percent }) {
  const largest = parts.slice(0, 3).map((part) => `${part.label} ${formatTokens(part.tokens)}`);
  const node = svg("svg", { class: "ctx-pop-bar", viewBox: `0 0 ${BAR_WIDTH} 6`, preserveAspectRatio: "none", role: "img", "aria-label": `Context đã dùng ${percent}%.${largest.length ? ` Lớn nhất: ${largest.join(", ")}.` : ""}` });
  const whole = Math.max(limit, used) || 1;
  const widths = parts.map((part) => Math.max(MIN_PART, (BAR_WIDTH * part.tokens) / whole));
  const scale = Math.min(1, BAR_WIDTH / (widths.reduce((sum, width) => sum + width, 0) || 1));
  let x = 0;
  parts.forEach((part, index) => {
    const width = widths[index] * scale;
    node.append(svg("rect", { class: `ctx-seg ctx-${part.id}`, x: x.toFixed(2), y: 0, width: Math.max(1, width - GAP).toFixed(2), height: 6, "data-category": part.id }));
    x += width;
  });
  return node;
}

function row({ id, label, tokens, percent, kind = "", title = null }) {
  return h("li", { class: `ctx-pop-row ${kind}`.trim(), dataset: { category: id }, title },
    h("span", { class: `ctx-swatch ctx-${id}`, "aria-hidden": "true" }),
    h("span", { class: "ctx-pop-name", text: label }),
    h("span", { class: "ctx-pop-tokens", text: tokens }),
    h("span", { class: "ctx-pop-share", text: percent }));
}

/** Put the popover above the ring and let it grow upwards, so new numbers never push it over the composer. */
function place(node, anchor) {
  const box = anchor.getBoundingClientRect();
  const room = box.top - 16;
  const over = room < MIN_ROOM;
  node.style.top = "auto";
  node.style.bottom = `${over ? 8 : Math.round(window.innerHeight - box.top + 8)}px`;
  node.style.maxHeight = `${Math.round(over ? window.innerHeight - 16 : Math.min(room, Math.max(560, window.innerHeight * 0.8)))}px`;
  node.style.left = `${Math.round(Math.max(8, Math.min(box.right - node.offsetWidth, window.innerWidth - node.offsetWidth - 8)))}px`;
}

/**
 * Open the popover of the ring, or close it when it is open. `known()` gives what the composer knows
 * ({usage, answer, tokens, limit, draft}), `onMeasured(usage)` gets a new measurement.
 */
export function openContextPopover(anchor, { known, onMeasured = null, onOpenContext = null, controller = contextController }) {
  const opened = controller.snapshot();
  // `seen` is the last measurement that was taken over, `usage` the one that is shown.
  const local = { measuring: true, usage: null, seen: opened.measured, failed: null, chat: opened.conversationId };
  const openGroups = new Set();
  const groupNodes = new Map();
  let close = () => {};
  let stop = null;

  const percent = h("strong", { class: "ctx-pop-percent" });
  const amount = h("span", { class: "ctx-pop-amount" });
  const spinner = h("span", { class: "spinner", "aria-hidden": "true" });
  const status = h("span", { class: "visually-hidden", role: "status" });
  const barHost = h("div", { class: "ctx-pop-track" });
  const note = h("div", { class: "ctx-pop-note", hidden: true });
  const options = AUTO_COMPACT.map(([value]) => h("option", { value }));
  const select = h("select", { class: "ctx-pop-select", "aria-describedby": "ctx-pop-hint", on: { change: () => {
    const { threshold } = controller.snapshot();
    controller.setThreshold(select.value, { scope: threshold?.scope === "conversation" ? "conversation" : "global" });
    measure();
  } } }, options);
  const hint = h("p", { class: "ctx-pop-hint", id: "ctx-pop-hint" });
  const used = h("ul", { class: "ctx-pop-rows", "aria-label": "Đang dùng" });
  const rest = h("ul", { class: "ctx-pop-rows ctx-pop-rest", "aria-label": "Còn lại và chỉ gửi khi cần" });
  const groups = h("div", { class: "ctx-pop-groups", hidden: true });
  const summary = h("span", { class: "ctx-pop-summary" });
  const more = onOpenContext ? h("button", { type: "button", class: "ctx-pop-link", text: "Xem chi tiết", title: "Mở trang Context của hội thoại này", on: { click: () => { close(); onOpenContext(); } } }) : null;
  const footer = h("footer", { class: "ctx-pop-foot" }, summary, more);
  const content = h("div", { class: "ctx-pop" },
    h("header", { class: "ctx-pop-head" }, h("h3", { text: "Context" }), spinner, status),
    h("p", { class: "ctx-pop-total" }, percent, amount),
    barHost,
    note,
    h("label", { class: "ctx-pop-threshold" }, h("span", { text: "Tự động tóm tắt khi đạt" }), h("span", { class: "ctx-pop-picker" }, select, icon("chevronDown"))),
    hint,
    used,
    rest,
    groups,
    footer);

  close = popover(anchor, content, { label: "Context", className: "ctx-pop-layer", focus: false, onClose: () => {
    stop?.();
    window.removeEventListener?.("resize", reposition);
    controller.setPopoverOpen(false);
  } });
  // The ring closed a popover that was open.
  if (!content.isConnected || anchor.getAttribute("aria-expanded") === "false") return;
  const layer = content.parentElement;
  // The focus goes to the popover itself: Escape works at once and no control looks chosen.
  layer?.focus();

  function reposition() {
    if (layer) place(layer, anchor);
  }

  /** Take over a new measurement, whoever asked for it, or its failure. */
  function take(snapshot) {
    if (snapshot.measured && snapshot.measured !== local.seen) {
      Object.assign(local, { usage: snapshot.measured, seen: snapshot.measured, failed: null });
      onMeasured?.(local.usage);
    }
    if (!local.measuring && snapshot.usageState === "error") Object.assign(local, { usage: null, failed: snapshot.usageError || "request_failed" });
  }

  /** Measure the next request; the shown numbers stay until the new ones are there. */
  async function measure(start = () => controller.refreshUsage({ catalog: true })) {
    const mine = (local.run = {});
    local.measuring = true;
    draw();
    await start();
    if (local.run !== mine || !content.isConnected) return;
    local.measuring = false;
    take(controller.snapshot());
    draw();
  }

  function drawNote(blank, measuring) {
    const failed = !measuring && Boolean(local.failed);
    const hadFocus = note.contains(document.activeElement);
    note.hidden = !failed;
    note.replaceChildren(...(failed ? [
      h("p", { role: "alert", text: `Chưa đo được. ${shortReason(local.failed)}${blank ? "" : " Số đang hiện là ước tính."}` }),
      h("button", { type: "button", class: "ctx-pop-link", text: "Thử lại", on: { click: () => measure() } }),
    ] : []));
    if (!failed && hadFocus) layer?.focus();
  }

  function groupNode(group) {
    let entry = groupNodes.get(group.id);
    if (!entry) {
      const list = h("ul", { class: "ctx-pop-items", id: `ctx-pop-${group.id}`, hidden: true });
      const count = h("span", { class: "ctx-pop-count" });
      const button = h("button", { type: "button", class: "ctx-pop-group", "aria-expanded": "false", "aria-controls": list.id, on: { click: () => {
        const open = !openGroups.has(group.id);
        if (open) openGroups.add(group.id);
        else openGroups.delete(group.id);
        button.setAttribute("aria-expanded", String(open));
        list.hidden = !open;
        reposition();
        if (!open) return;
        // A group at the lower edge would open out of sight; a long one shows from its start.
        const long = list.offsetHeight > (layer?.clientHeight || 0) - 60;
        (long ? button : list).scrollIntoView?.({ block: long ? "start" : "nearest" });
      } } }, icon("chevronRight"), h("span", { class: "ctx-pop-name", text: group.label }), count);
      entry = { node: h("section", { dataset: { group: group.id } }, button, list), list, count, key: "" };
      groupNodes.set(group.id, entry);
    }
    const key = JSON.stringify([group.count, group.items]);
    if (entry.key !== key) {
      entry.key = key;
      entry.count.textContent = String(group.count);
      entry.list.replaceChildren(...group.items.map(([name, detail]) => h("li", {}, h("span", { text: name }), detail ? h("small", { text: detail }) : null)));
    }
    return entry.node;
  }

  function draw() {
    const snapshot = controller.snapshot();
    const base = known();
    const measured = Boolean(local.usage);
    // A measurement that the chat itself asked for (a turn ended) counts as running too.
    const measuring = local.measuring || snapshot.usageState === "loading";
    const shownUsage = withTools(local.usage || base.usage, snapshot.catalog);
    const view = contextParts(measured ? { usage: shownUsage, draft: base.draft } : { ...base, usage: shownUsage });
    const estimate = !measured && !base.usage;
    // Without a first number there is nothing to show, not even a zero: no request is empty.
    const blank = !measured && !view.used;
    spinner.hidden = !measuring;
    status.textContent = measuring ? "Đang đo context" : blank ? "Chưa đo được context" : `Context đã dùng ${view.percent}%`;
    percent.textContent = blank ? (measuring ? "Đang đo…" : "Chưa có số đo") : `${view.used > 0 && !view.percent ? "<1" : view.percent}% đã dùng`;
    amount.textContent = `${blank ? "—" : `${estimate || local.failed ? "~" : ""}${formatTokens(view.used)}`} / ${formatTokens(view.limit)}${local.failed && !measuring && !blank ? " (ước tính)" : ""}`;
    amount.title = local.usage?.preset_assumed ? "Auto có thể chọn mức Deep, nên giới hạn được tính theo mức đó." : "";
    barHost.replaceChildren(bar(view));
    drawNote(blank, measuring);

    const level = snapshot.threshold || { value: "off", scope: "global" };
    thresholdOptions(view.limit).forEach(([, text], index) => { if (options[index].textContent !== text) options[index].textContent = text; });
    select.value = level.value;
    options.forEach((option, index) => { option.selected = AUTO_COMPACT[index][0] === level.value; });
    select.disabled = level.scope === "conversation" && snapshot.readOnly;
    hint.textContent = level.value === "off"
      ? "Đang tắt: khi vượt giới hạn, Aevra bỏ các cặp hỏi/đáp cũ nhất."
      : `Mức thấp hơn tốn ít context hơn. Aevra sẽ tóm tắt tin nhắn cũ sớm hơn.${level.scope === "conversation" ? " Hội thoại này dùng ngưỡng riêng." : ""}`;

    used.replaceChildren(...view.parts.map((part) => row({ id: part.id, label: part.label, tokens: formatTokens(part.tokens), percent: percentOfWindow(part.tokens, view.limit), title: PART_TITLES[part.id] || null })));
    const catalog = snapshot.catalog;
    const waiting = deferredTools(catalog).map(({ id, tokens }) => row({ id: "deferred", label: `${LABELS[id] || CATEGORY_LABELS[id]} (khi cần)`, tokens: tokens === null ? "—" : formatTokens(tokens), percent: "—", kind: "deferred", title: DEFERRED_TITLE }));
    rest.replaceChildren(...(blank ? [] : [row({ id: "free", label: "Còn trống", tokens: formatTokens(view.free), percent: percentOfWindow(view.free, view.limit), title: snapshot.threshold?.value === "off" ? null : FREE_TITLE })]), ...waiting);
    const shown = catalogGroups(catalog).map(groupNode);
    // Moving a node would drop its focus, so the list changes only when a group appears or goes.
    if (shown.length !== groups.children.length || shown.some((node, index) => groups.children[index] !== node)) groups.replaceChildren(...shown);
    groups.hidden = !shown.length;

    const time = snapshot.compact ? timeText(snapshot.compact.createdAt) : "";
    summary.textContent = snapshot.compact ? `Đã tóm tắt${time ? ` lúc ${time}` : ""}` : "";
    if (more) more.hidden = !snapshot.conversationId;
    footer.hidden = !snapshot.compact && (!more || more.hidden);
    reposition();
  }

  stop = controller.subscribe((snapshot) => {
    // The popover belongs to the chat it was opened in.
    if (snapshot.conversationId !== local.chat) {
      close();
      return;
    }
    take(snapshot);
    draw();
  });
  window.addEventListener?.("resize", reposition);
  measure(() => controller.setPopoverOpen(true));
}
