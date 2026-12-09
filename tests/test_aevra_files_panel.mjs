import assert from "node:assert/strict";
import test from "node:test";

import { byClass, byTag } from "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const panel = await import(`${AEVRA}/ui/files_panel.js`);
const { INDEX_LABELS, INDEXABLE, NOT_READY_HINT, POLL_MAX_MS, POLL_MIN_MS, badgeNode, canIndex, closeFilesPanel, indexBadge, indexButton, indexErrorText, indexReady, indexState, nextPollDelay, renderFilesPanel, summaryText } = panel;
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

test("summary reflects readiness, counts and switches", () => {
  assert.match(summaryText(null), /Chưa đọc được/);
  assert.match(summaryText({ ready: false }), /chưa sẵn sàng/);
  const text = summaryText({ ready: true, active: 2, pending: 1, deferred: 1, failed: 0, auto_index: true, passive: false });
  assert.match(text, /2 tệp đã index, 1 đang chờ hoặc đang index, 1 hoãn\./);
  assert.match(text, /Tự index tệp tải lên: bật\. Tự tra cứu khi trả lời: tắt\./);
});

test("the panel is registered", () => {
  assert.deepEqual(PANELS.files, ["Tệp và RAG", "Tệp đã giữ và trạng thái index để tra cứu"]);
});

test("the panel lists files and starts an index from its button", async () => {
  const states = [];
  const calls = serve({
    "GET /index/files": { ready: true, files: [
      { file_id: FILE, name: "hợp đồng.pdf", size: 2048, media_type: "application/pdf", state: "failed", updated_at: null, text_truncated: true },
      { file_id: OTHER, name: "ghi chú.txt", size: 10, media_type: "text/plain", state: "active", updated_at: null, text_truncated: false },
    ] },
    "GET /index/status": { ready: true, active: 1, failed: 1, auto_index: true, passive: false },
    "POST /index": { state: "queued" },
  });
  const root = document.createElement("div");
  await renderFilesPanel(root, () => true, { onState: (id, state) => states.push([id, state]) });
  const rows = byClass(root, "rag-file");
  assert.equal(rows.length, 2);
  assert.match(rows[0].textContent, /hợp đồng\.pdf.*Index lỗi.*Chỉ index phần đầu/);
  assert.equal(byClass(rows[1], "rag-index").length, 0);
  const [button] = byClass(rows[0], "rag-index");
  button.click();
  await new Promise((resolve) => setTimeout(resolve, 0));
  await new Promise((resolve) => setTimeout(resolve, 0));
  const post = calls.find((call) => call.method === "POST");
  assert.deepEqual(post.body, { file_id: FILE, wait: false });
  assert.deepEqual(states.at(-1), [FILE, "queued"]);
  assert.match(byClass(root, "rag-file")[0].textContent, /Đang chờ index/);
  assert.equal(byTag(root, "h2").length, 2);
  closeFilesPanel();
});

test("an empty listing explains where files come from", async () => {
  serve({ "GET /index/files": { ready: false, files: [] }, "GET /index/status": { ready: false } });
  const root = document.createElement("div");
  await renderFilesPanel(root, () => true);
  assert.match(root.textContent, /Chưa có tệp nào được giữ/);
  assert.match(root.textContent, /RAG chưa sẵn sàng/);
  closeFilesPanel();
});

test("readiness follows /index/status, else the listing flag", () => {
  assert.equal(indexReady({ ready: true }), true);
  assert.equal(indexReady({ ready: false }, { ready: true }), false);
  assert.equal(indexReady({}, { ready: true }), false);
  assert.equal(indexReady(null, { ready: true }), true);
  assert.equal(indexReady(null, { ready: false }), false);
  assert.equal(indexReady(null, null), false);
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

test("when RAG is not ready the Index buttons are disabled and a hint replaces the error", async () => {
  const calls = serve({
    "GET /index/files": { ready: false, files: [
      { file_id: FILE, name: "bảng.xlsx", size: 100, media_type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", state: "unindexed", updated_at: null, text_truncated: false },
    ] },
    "GET /index/status": { ready: false, state: "not_ready", auto_index: false, passive: false },
  });
  const root = document.createElement("div");
  await renderFilesPanel(root, () => true);
  const [button] = byClass(root, "rag-index");
  assert.equal(button.disabled, true);
  assert.equal(byClass(root, "rag-hint").length, 1);
  assert.equal(byClass(root, "rag-hint")[0].textContent, NOT_READY_HINT);
  button.click();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(calls.filter((call) => call.method === "POST").length, 0);
  assert.equal(byClass(root, "error").length, 0);
  assert.doesNotMatch(root.textContent, /index_not_ready|Yêu cầu thất bại/);
  closeFilesPanel();
});

test("an index_not_ready reply after load disables the buttons instead of showing an error", async () => {
  globalThis.fetch = async (url, options = {}) => {
    const path = String(url).replace("/api/v1/harness", "");
    if (path === "/index/files") return json({ ready: true, files: [{ file_id: FILE, name: "a.pdf", size: 1, media_type: "application/pdf", state: "failed", updated_at: null, text_truncated: false }] });
    if (path === "/index/status") return json({ ready: true, active: 0, failed: 1 });
    if (options.method === "POST" && path === "/index") return json({ detail: { code: "index_not_ready" } }, 503);
    return json({ code: "not_found" }, 404);
  };
  const root = document.createElement("div");
  await renderFilesPanel(root, () => true);
  const [button] = byClass(root, "rag-index");
  assert.equal(button.disabled, false);
  button.click();
  for (let step = 0; step < 4; step += 1) await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(byClass(root, "error").length, 0);
  assert.equal(byClass(root, "rag-index")[0].disabled, true);
  assert.equal(byClass(root, "rag-hint").length, 1);
  assert.doesNotMatch(root.textContent, /index_not_ready|Yêu cầu thất bại/);
  closeFilesPanel();
});

test("a replaced panel does not draw", async () => {
  serve({ "GET /index/files": { files: [] }, "GET /index/status": {} });
  const root = document.createElement("div");
  await renderFilesPanel(root, () => false);
  assert.equal(root.children.length, 0);
});
