/**
 * Right-side preview panel for stored artifacts (ADR-202 D11): one page image at a time for PDF, DOCX,
 * PPTX and images, the first rows of a workbook or CSV as an escaped table, escaped Markdown, plain text,
 * and allowlisted SVG shown as an image so it cannot run anything. The server builds every preview.
 */
import { describe, previewItem } from "../api.js";
import { renderMarkdown } from "../markdown.js";
import { normalizePreview } from "../tools.js";
import { formatBytes, h, icon } from "./dom.js";

const NOTES = {
  docx: "Bản xem trước được LibreOffice chuyển sang PDF; bố cục có thể khác Word.",
  pptx: "Bản xem trước được LibreOffice chuyển sang PDF; bố cục có thể khác PowerPoint.",
};

function suffixOf(name) {
  const dot = name.lastIndexOf(".");
  return dot > 0 ? name.slice(dot + 1).toLowerCase() : "";
}

/**
 * Validate a preview body into the view the panel renders. normalizePreview keeps a fixed set of sheet
 * fields, so the CSV `rows_partial` flag (a row count taken from the read prefix) is carried over here.
 */
export function previewView(body) {
  const view = normalizePreview(body);
  if (view?.kind === "table") view.sheets.forEach((sheet, index) => { sheet.rowsPartial = body.sheets[index]?.rows_partial === true; });
  return view;
}

/**
 * The cells of one row as the table draws them. A title is the only text of its row and runs over
 * the empty cells to its right, as in Excel; it must not widen the narrow column it stands in.
 */
export function rowCells(cells) {
  const filled = cells.findIndex((cell) => cell !== "");
  const alone = filled >= 0 && cells.slice(filled + 1).every((cell) => cell === "");
  if (!alone || filled === cells.length - 1) return cells.map((text) => ({ text, span: 1 }));
  return [...cells.slice(0, filled).map((text) => ({ text, span: 1 })), { text: cells[filled], span: cells.length - filled }];
}

export function createPreviewPanel({ onDownload }) {
  const title = h("h2", { class: "preview-title", id: "preview-title" });
  const meta = h("p", { class: "preview-meta" });
  const closeButton = h("button", { type: "button", class: "icon-button", title: "Đóng xem trước (Esc)", "aria-label": "Đóng xem trước" }, icon("close"));
  const downloadButton = h("button", { type: "button", class: "chip-action" }, icon("download"), h("span", { text: "Tải về" }));
  const body = h("div", { class: "preview-body", tabindex: "-1" });
  const status = h("p", { class: "visually-hidden", role: "status", "aria-live": "polite" });
  const node = h("aside", { class: "preview-panel", id: "preview-panel", "aria-labelledby": "preview-title", hidden: true },
    h("header", { class: "preview-head" }, h("div", { class: "preview-heading" }, title, meta), h("div", { class: "preview-actions" }, downloadButton, closeButton)),
    status,
    body);
  // The open item: its artifact row, the page shown, the request in flight, the chip that opened it,
  // the SVG object URL to revoke and the selected worksheet.
  let current = null;

  function revoke() {
    if (current?.objectUrl) URL.revokeObjectURL(current.objectUrl);
    if (current) current.objectUrl = null;
  }

  function show(...children) {
    body.replaceChildren(...children.flat(Infinity).filter(Boolean));
  }

  function pageNav(view) {
    if (view.pageCount < 2) return null;
    return h("div", { class: "preview-pager", role: "group", "aria-label": "Trang" },
      h("button", { type: "button", class: "icon-button small", title: "Trang trước", "aria-label": "Trang trước", dataset: { pager: "previous" }, disabled: view.page <= 1, on: { click: () => load(view.page - 1) } }, icon("chevronLeft")),
      h("span", { text: `Trang ${view.page} / ${view.pageCount}` }),
      h("button", { type: "button", class: "icon-button small", title: "Trang sau", "aria-label": "Trang sau", dataset: { pager: "next" }, disabled: view.page >= view.pageCount, on: { click: () => load(view.page + 1) } }, icon("chevronRight")));
  }

  function tableView(view) {
    const index = Math.min(current.sheet || 0, view.sheets.length - 1);
    const sheet = view.sheets[index];
    const tabs = view.sheets.length > 1 ? h("div", { class: "preview-tabs", role: "group", "aria-label": "Trang tính" }, view.sheets.map((item, position) => h("button", {
      type: "button",
      class: `preview-tab${position === index ? " active" : ""}`,
      "aria-pressed": String(position === index),
      text: item.name || `Trang tính ${position + 1}`,
      on: { click: () => { current.sheet = position; render(view); body.querySelector(".preview-tab.active")?.focus(); } },
    }))) : null;
    const table = h("table", {},
      h("thead", {}, h("tr", {}, h("th", { scope: "col", class: "row-number", text: "" }), sheet.columns.map((column) => h("th", { scope: "col", text: column })))),
      h("tbody", {}, sheet.rows.map((row) => h("tr", {}, h("th", { scope: "row", class: "row-number", text: String(row.number) }), rowCells(row.cells).map(({ text, span }) => h("td", { text, colspan: span > 1 ? String(span) : null }))))));
    const notes = [];
    if (!sheet.rows.length) notes.push("Trang tính trống.");
    // A CSV cut at its read prefix only knows a lower bound for its row count.
    const total = sheet.rowsPartial === true ? `ít nhất ${sheet.totalRows} dòng` : `tổng ${sheet.totalRows} dòng`;
    if (sheet.truncated) notes.push(`Chỉ hiện ${sheet.rows.length} dòng đầu và tối đa ${sheet.columns.length} cột có dữ liệu (${total}).`);
    if (view.totalSheets > view.sheets.length) notes.push(`Chỉ hiện ${view.sheets.length}/${view.totalSheets} trang tính đầu.`);
    if (suffixOf(view.name) === "xlsx") notes.push("Công thức hiển thị dạng chữ kèm giá trị đã lưu; không tính lại.");
    return [tabs, h("div", { class: "table-wrap preview-table" }, table), notes.map((text) => h("p", { class: "note muted", text }))];
  }

  function render(view) {
    revoke();
    const suffix = suffixOf(view.name);
    if (view.kind === "pages" || view.kind === "image") {
      show(
        NOTES[suffix] ? h("p", { class: "note muted", text: NOTES[suffix] }) : null,
        pageNav(view),
        h("img", { class: "preview-image", src: `data:image/png;base64,${view.image}`, alt: view.kind === "image" ? view.name : `Trang ${view.page}/${view.pageCount} của ${view.name}`, width: view.width || null, height: view.height || null }));
    } else if (view.kind === "table") {
      show(...tableView(view));
    } else if (view.kind === "markdown") {
      show(h("div", { class: "md preview-text", html: renderMarkdown(view.text) }), view.truncated ? h("p", { class: "note muted", text: "Chỉ hiện phần đầu tệp." }) : null);
    } else if (view.kind === "text") {
      show(h("pre", { class: "raw preview-text", text: view.text }), view.truncated ? h("p", { class: "note muted", text: "Chỉ hiện phần đầu tệp." }) : null);
    } else if (view.kind === "svg") {
      // An SVG loaded as an image runs no script and loads nothing else.
      current.objectUrl = URL.createObjectURL(new Blob([view.svg], { type: "image/svg+xml" }));
      show(h("img", { class: "preview-image", src: current.objectUrl, alt: view.name }));
    }
    status.textContent = `Đã tải bản xem trước ${view.name}.`;
  }

  async function load(page = 1) {
    if (!current) return;
    current.controller?.abort();
    const controller = new AbortController();
    current.controller = controller;
    current.page = page;
    const item = current.artifact;
    // A page button that had focus is replaced by the new page; focus returns to the same button.
    const pager = node.contains(document.activeElement) ? document.activeElement.dataset?.pager || null : null;
    body.setAttribute("aria-busy", "true");
    show(h("p", { class: "pending", text: "Đang tạo bản xem trước…" }));
    try {
      const view = previewView(await previewItem(item.id, { kind: current.kind, page, signal: controller.signal }));
      if (current?.controller !== controller) return;
      if (!view) throw Object.assign(new Error("preview_failed"), { code: "preview_failed" });
      render(view);
      if (pager) (body.querySelector(`[data-pager="${pager}"]:not([disabled])`) || body.querySelector("[data-pager]:not([disabled])") || body).focus();
    } catch (error) {
      if (error?.name === "AbortError" || current?.controller !== controller) return;
      show(h("div", { class: "message-error" },
        h("p", { text: describe(error) }),
        h("div", { class: "button-row" },
          h("button", { type: "button", class: "secondary", text: "Thử lại", on: { click: () => load(page) } }),
          h("button", { type: "button", class: "secondary", text: "Tải về", on: { click: () => onDownload(item, current?.kind || "artifacts") } }))));
      status.textContent = describe(error);
    } finally {
      if (current?.controller === controller) {
        current.controller = null;
        body.removeAttribute("aria-busy");
      }
    }
  }

  /** Open one artifact (or kept upload with kind "files"); the trigger gets focus back on close. */
  function open(artifact, trigger = null, kind = "artifacts") {
    if (current?.artifact.id === artifact.id && !node.hidden) {
      closeButton.focus();
      return;
    }
    close({ restoreFocus: false });
    current = { artifact, kind, page: 1, controller: null, trigger, objectUrl: null, sheet: 0 };
    title.textContent = artifact.name;
    title.title = artifact.name;
    meta.textContent = formatBytes(artifact.size);
    node.hidden = false;
    document.body.classList.add("preview-open");
    closeButton.focus();
    load(1);
  }

  function close({ restoreFocus = true } = {}) {
    if (!current) return;
    current.controller?.abort();
    revoke();
    const trigger = current.trigger;
    current = null;
    node.hidden = true;
    document.body.classList.remove("preview-open");
    body.replaceChildren();
    status.textContent = "";
    if (restoreFocus && trigger?.isConnected) trigger.focus();
  }

  closeButton.addEventListener("click", () => close());
  downloadButton.addEventListener("click", () => { if (current) onDownload(current.artifact, current.kind); });
  node.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !event.defaultPrevented) {
      event.preventDefault();
      event.stopPropagation();
      close();
    }
  });

  return { node, open, close, isOpen: () => !node.hidden, currentId: () => current?.artifact.id || null };
}
