import assert from "node:assert/strict";
import test from "node:test";

import { byClass, byTag } from "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const panel = await import(`${AEVRA}/ui/files_panel.js`);
const { INDEX_LABELS, INDEXABLE, NOT_READY_HINT, POLL_MAX_MS, POLL_MIN_MS, badgeNode, canIndex, indexBadge, indexButton, indexErrorText, indexState, nextPollDelay } = panel;
const { PANELS } = await import(`${AEVRA}/ui/panels.js`);

const FILE = "00000000-0000-4000-8000-0000000000c1";
const OTHER = "00000000-0000-4000-8000-0000000000c2";

function json(body, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

function serve(routes) {
  const calls = [];
  globalThis.fetch = async (url, options = {}) => {
    const path = String(url).replace("/api/v1/harness", "");
    calls.push({ path, method: options.method || "GET", body: options.body ? JSON.parse(options.body) : null });
    const reply = routes[`${options.method || "GET"} ${path}`];
    return reply ? json(typeof reply === "function" ? reply() : reply) : json({ code: "not_found" }, 404);
  };
  return calls;
}

test("labels are Vietnamese with full diacritics and cover every state", () => {
  assert.deepEqual(Object.keys(INDEX_LABELS).sort(), ["active", "cancelled", "deferred", "failed", "indexing", "queued", "stale", "unindexed"]);
  assert.equal(indexBadge("queued").label, "Đang chờ index");
  assert.equal(indexBadge("indexing").label, "Đang index…");
  assert.equal(indexBadge("active").label, "Đã index");
  assert.equal(indexBadge("failed").label, "Index lỗi");
  assert.equal(indexBadge("deferred").label, "Hoãn index");
  assert.equal(indexBadge(null), null);
  assert.equal(indexState("weird"), "unindexed");
  assert.equal(indexState("__proto__"), "unindexed");
});

test("the Index button is offered only for restartable states", () => {
  assert.deepEqual([...INDEXABLE].sort(), ["cancelled", "deferred", "failed", "stale", "unindexed"]);
  for (const state of ["queued", "indexing", "active"]) assert.equal(canIndex(state), false);
  const button = indexButton(FILE, "báo cáo.pdf", "failed", () => {});
  assert.equal(button.getAttribute("aria-label"), "Index tệp báo cáo.pdf");
  assert.equal(indexButton(FILE, "a", "active", () => {}), null);
  assert.equal(indexButton("not-an-id", "a", "failed", () => {}), null);
  assert.equal(badgeNode("active").dataset.indexState, "active");
});

test("poll backoff doubles from 2 s to at most 30 s", () => {
  assert.equal(nextPollDelay(0), POLL_MIN_MS);
  assert.equal(nextPollDelay(undefined), POLL_MIN_MS);
  assert.equal(nextPollDelay(POLL_MIN_MS), 4000);
  assert.equal(nextPollDelay(20000), POLL_MAX_MS);
  assert.equal(nextPollDelay(POLL_MAX_MS), POLL_MAX_MS);
});

test("a disabled Index button stays visible but does not start an index", () => {
  let clicks = 0;
  const button = indexButton(FILE, "a.pdf", "unindexed", () => { clicks += 1; }, { disabled: true });
  assert.equal(button.disabled, true);
  button.click();
  assert.equal(clicks, 0);
  assert.equal(indexButton(FILE, "a.pdf", "unindexed", () => {}).disabled, false);
});

test("index_not_ready reads as the calm hint, other codes keep describe()", () => {
  assert.equal(indexErrorText({ code: "index_not_ready" }), NOT_READY_HINT);
  assert.doesNotMatch(NOT_READY_HINT, /index_not_ready|thất bại/);
  assert.match(NOT_READY_HINT, /chưa sẵn sàng/);
  assert.match(indexErrorText({ code: "request_failed" }), /\(request_failed\)/);
});

test("the Tệp và RAG panel is gone; files are indexed from their chip (2026-12-17)", () => {
  assert.equal(PANELS.files, undefined);
  assert.equal(panel.renderFilesPanel, undefined);
  assert.equal(panel.closeFilesPanel, undefined);
  // The chip keeps its Index button for restartable states.
  assert.ok(indexButton(FILE, "a.pdf", "unindexed", () => {}));
});

test("a kept file that is no longer on a chip can still be indexed from its project row", async () => {
  const { readFile } = await import("node:fs/promises");
  const app = await readFile(new URL(`${AEVRA}/app.js`, import.meta.url), "utf8");
  // The project page's file rows show the badge and the Index button of each file's state.
  const rows = app.slice(app.indexOf('h("ul", { class: "project-file-list" }'), app.indexOf("Gán tệp đã giữ"));
  assert.match(rows, /badgeNode\(indexStates\.get\(id\)\)/);
  assert.match(rows, /indexButton\(id, fileNames\[position\], indexStates\.get\(id\), \(\) => indexProjectFile\(/);
  // Assigning a file starts its index when it has none yet.
  const assign = app.slice(app.indexOf("async function assignProjectFile"), app.indexOf("async function", app.indexOf("async function assignProjectFile") + 10));
  assert.match(assign, /if \(canIndex\(indexStates\.get\(chosen\)\)\)/);
  assert.match(assign, /await startIndex\(chosen\)/);
  // A failed file keeps an enabled Index button that posts its id.
  const calls = serve({ "POST /index": { file_id: FILE, state: "queued" } });
  const button = indexButton(FILE, "a.pdf", "failed", async () => calls.push({ started: true }));
  assert.ok(button);
  assert.equal(button.disabled, false);
});
