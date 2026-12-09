import assert from "node:assert/strict";
import test from "node:test";

import { byClass, byTag, find } from "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const { SUMMARY_SECTIONS, sectionRows, summaryView } = await import(`${AEVRA}/ui/summary_view.js`);

const SHA = "b".repeat(64);
const ART = "11111111-2222-4333-8444-555555555555";

function summary(over = {}) {
  return {
    version: 3,
    prompt_sha256: SHA,
    model_id: "core-9b",
    covered_pairs: 6,
    items: [
      { id: "s3", section: "fact", pair: 4, source: "user", text: "Máy build là gpu-04", quotes: ["build chạy trên gpu-04"] },
      { id: "s1", section: "fact", pair: 2, source: "user", text: "Dự án tên Juniper", quotes: ["dự án Juniper", "tên là Juniper"] },
      { id: "s2", section: "goal", pair: 1, source: "user", text: "Viết báo cáo quý", quotes: ["viết báo cáo quý"] },
      { id: "s4", section: "assistant_note", pair: 3, source: "assistant", text: "Đã gợi ý ba mục", quotes: ["ba mục"] },
      { id: "s5", section: "constraint", pair: 5, source: "user", text: "Không dùng tiếng Anh", quotes: ["không dùng tiếng Anh"] },
      { id: "s6", section: "correction", pair: 6, source: "user", text: "Hạn là thứ Sáu", quotes: ["hạn là thứ Sáu"] },
      { id: "s7", section: "decision", pair: 3, source: "user", text: "Chọn bản A", quotes: ["chọn bản A"] },
      { id: "s8", section: "open_task", pair: 6, source: "user", text: "Gửi bản nháp", quotes: ["gửi bản nháp"] },
    ],
    artifacts: [{ pair: 5, tool: "document.create", state: "done", code: null, artifacts: [ART] }, { pair: 2, tool: "web.search", state: "failed", code: "search_timeout", artifacts: [] }],
    pinned: [{ pair: 3, marker: "Quan trọng:", text: "Quan trọng: luôn ký tên Minh", clipped: false }],
    ...over,
  };
}

test("sections follow the carrier order with Vietnamese headings, empty ones omitted", () => {
  assert.deepEqual(SUMMARY_SECTIONS.map(([key]) => key), ["pinned", "constraint", "correction", "goal", "decision", "fact", "open_task", "artifacts", "assistant_note"]);
  const view = summaryView(summary());
  const headings = byTag(view, "h4").map((node) => node.textContent);
  assert.deepEqual(headings, ["Dòng bạn đánh dấu", "Ràng buộc", "Sửa đổi của bạn", "Mục tiêu", "Quyết định", "Sự kiện", "Việc còn mở", "Tệp và công cụ", "Ghi chú của trợ lý (chưa kiểm chứng)"]);
  // Boundary: only one section present.
  const facts = summaryView(summary({ items: [summary().items[0]], artifacts: [], pinned: [] }));
  assert.deepEqual(byTag(facts, "h4").map((node) => node.textContent), ["Sự kiện"]);
  assert.match(facts.textContent, /Tóm tắt 6 cặp hỏi\/đáp đầu tiên/);
});

test("rows are sorted by pair then item number and read [cặp N] text", () => {
  assert.deepEqual(sectionRows(summary(), "fact").map((item) => item.id), ["s1", "s3"]);
  assert.deepEqual(sectionRows(summary(), "artifacts").map((row) => row.pair), [2, 5]);
  const view = summaryView(summary());
  const items = byClass(view, "summary-item").map((node) => node.children[0].textContent);
  assert.ok(items.includes("[cặp 2] Dự án tên Juniper"));
  assert.ok(items.includes("[cặp 3] Quan trọng: luôn ký tên Minh"));
  assert.ok(items.includes("[cặp 2] web.search lỗi (search_timeout)"));
  assert.ok(items.some((text) => text.startsWith("[cặp 5] document.create xong · tệp 11111111")));
});

test("quotes sit behind a per-item disclosure", () => {
  const view = summaryView(summary());
  const disclosures = byClass(view, "summary-quotes");
  assert.equal(disclosures.length, 8);
  assert.equal(disclosures.every((node) => node.tagName === "DETAILS" && !node.open), true);
  const two = disclosures.find((node) => /2 trích dẫn gốc/.test(node.textContent));
  assert.deepEqual(byTag(two, "blockquote").map((node) => node.textContent), ["dự án Juniper", "tên là Juniper"]);
});

test("summary text stays text: markup and scripts are never parsed", () => {
  const hostile = "<script>alert(1)</script><img src=x onerror=alert(2)>";
  const view = summaryView(summary({ items: [{ id: "s1", section: "fact", pair: 1, source: "user", text: hostile, quotes: [hostile] }], artifacts: [], pinned: [{ pair: 1, marker: "!", text: `! ${hostile}`, clipped: true }] }));
  assert.equal(byTag(view, "script").length, 0);
  assert.equal(byTag(view, "img").length, 0);
  assert.equal(find(view, (node) => node.rawHtml !== undefined).length, 0);
  assert.match(view.textContent, /<script>alert\(1\)<\/script>/);
  assert.match(view.textContent, /\(đã cắt bớt\)/);
});

test("a missing or empty summary renders a note instead of failing", () => {
  assert.match(summaryView(null).textContent, /Không đọc được bản tóm tắt/);
  assert.match(summaryView(summary({ items: [], artifacts: [], pinned: [] })).textContent, /Bản tóm tắt không giữ ghi chú nào/);
  // Malformed rows (from a damaged import) are skipped, not thrown on.
  const odd = summaryView(summary({ items: [null, "x", { id: "s1", section: "fact", pair: "?", text: 3, quotes: "nope" }], artifacts: "x", pinned: [null] }));
  assert.match(odd.textContent, /\[cặp \?\] 3/);
});
