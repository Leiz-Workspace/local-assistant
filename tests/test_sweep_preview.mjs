import assert from "node:assert/strict";
import test from "node:test";

// Minimal DOM so the preview panel can be created and rendered in Node.
class FakeEl {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.dataset = {};
    this.attrs = {};
    this.hidden = false;
    this.text = "";
    this.classList = { add() {}, remove() {}, toggle() {}, contains() { return false; } };
  }
  set textContent(value) { this.text = String(value); this.children = []; }
  get textContent() { return this.text; }
  set innerHTML(value) { this.text = String(value); this.children = []; }
  setAttribute(key, value) { this.attrs[key] = value; }
  getAttribute(key) { return this.attrs[key] ?? null; }
  removeAttribute(key) { delete this.attrs[key]; }
  append(...children) { this.children.push(...children); }
  appendChild(child) { this.children.push(child); return child; }
  replaceChildren(...children) { this.children = children; }
  addEventListener() {}
  contains() { return false; }
  querySelector() { return null; }
  focus() {}
  get isConnected() { return true; }
}
globalThis.window = globalThis;
globalThis.addEventListener = () => {};
globalThis.document = {
  body: new FakeEl("body"),
  createElement: (tag) => new FakeEl(tag),
  createElementNS: (_, tag) => new FakeEl(tag),
  createTextNode: (text) => ({ text }),
  addEventListener() {},
  activeElement: null,
};
globalThis.Node = FakeEl;

let previewBody = null;
globalThis.fetch = async () => new Response(JSON.stringify(previewBody), { status: 200, headers: { "Content-Type": "application/json" } });

const { createPreviewPanel, previewView } = await import("../apps/harness/static/aevra/ui/preview.js");
const ID = "0f8fad5b-d9cb-469f-a165-70867728950e";

function csvBody(rowsPartial, totalRows = 10670) {
  const rows = Array.from({ length: 50 }, (_, index) => ({ number: index + 2, cells: [String(index), "x"] }));
  const sheet = { name: null, columns: ["A", "B"], rows, total_rows: totalRows, truncated: true };
  if (rowsPartial !== undefined) sheet.rows_partial = rowsPartial;
  return { kind: "table", name: "big.csv", size: 2_700_000, sheets: [sheet], total_sheets: 1, truncated: false };
}

function notes(node) {
  const found = [];
  const walk = (item) => {
    if (!item || typeof item !== "object") return;
    if (item.tagName === "p" && item.className === "note muted") found.push(item.text);
    (item.children || []).forEach(walk);
  };
  walk(node);
  return found;
}

async function renderedNotes(body) {
  previewBody = body;
  const panel = createPreviewPanel({ onDownload() {} });
  panel.open({ id: ID, name: body.name, size: body.size });
  for (let tries = 0; tries < 50 && !notes(panel.node).length; tries += 1) await new Promise((resolve) => setTimeout(resolve, 1));
  return notes(panel.node);
}

test("a CSV cut at its read prefix shows its row count as a lower bound in the panel", async () => {
  const shown = await renderedNotes(csvBody(true));
  assert.ok(shown.some((text) => text.includes("(ít nhất 10670 dòng)")), JSON.stringify(shown));
  assert.ok(!shown.some((text) => text.includes("tổng 10670")));
});

test("a CSV read whole, or a body without the flag, still shows the exact total", async () => {
  for (const flag of [false, undefined, "true", 1]) {
    const shown = await renderedNotes(csvBody(flag, 5000));
    assert.ok(shown.some((text) => text.includes("(tổng 5000 dòng)")), JSON.stringify({ flag, shown }));
    assert.ok(!shown.some((text) => text.includes("ít nhất")));
  }
});

test("previewView carries the flag per sheet and keeps normalizePreview's validation", () => {
  const body = csvBody(true);
  body.sheets.push({ ...csvBody(false).sheets[0], name: "S2" });
  const view = previewView(body);
  assert.deepEqual(view.sheets.map((sheet) => sheet.rowsPartial), [true, false]);
  assert.equal(previewView({ kind: "table", sheets: [{ columns: ["A"], rows: [{ number: "1", cells: [] }], rows_partial: true }] }), null);
  assert.equal(previewView(null), null);
  assert.equal(previewView({ kind: "text", text: "a", rows_partial: true }).rowsPartial, undefined);
});

test("a title runs over the empty cells beside it and data cells stay as they are", async () => {
  const { rowCells } = await import("../apps/harness/static/aevra/ui/preview.js");
  assert.deepEqual(rowCells(["BẢNG LƯƠNG", "", ""]), [{ text: "BẢNG LƯƠNG", span: 3 }]);
  assert.deepEqual(rowCells(["", "Người lập", ""]), [{ text: "", span: 1 }, { text: "Người lập", span: 2 }]);
  assert.deepEqual(rowCells(["1", "Hùng", ""]).map((cell) => cell.span), [1, 1, 1]);
  assert.deepEqual(rowCells(["", ""]).map((cell) => cell.span), [1, 1]);
});
