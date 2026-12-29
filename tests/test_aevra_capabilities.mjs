import assert from "node:assert/strict";
import test from "node:test";
import { SERVICES, serviceReason, serviceRows } from "../apps/harness/static/aevra/capabilities.js";

const NAMES = ["web_search", "retrieval", "ingestion", "files", "memory", "memory_service", "mcp"];

test("every service /status reports has one row, in display order", () => {
  assert.deepEqual(SERVICES.map(([name]) => name), NAMES);
  const rows = serviceRows({});
  assert.deepEqual(rows.map((row) => row.name), NAMES);
  assert.ok(rows.every((row) => row.label && row.tone === "off" && row.text === "máy chủ không báo trạng thái"));
});

test("a running service that chat does not call is partial, never on", () => {
  const reason = serviceReason("web_search", { enabled: true, chat: false, reason: "not_wired" });
  assert.deepEqual(reason, { tone: "partial", text: "dịch vụ đang chạy · chat chưa được nối tới" });
  assert.equal(serviceReason("web_search", { enabled: false, chat: false, reason: "not_wired" }).tone, "off");
});

test("not_configured names the setting each service needs", () => {
  for (const [name, , setting] of SERVICES.filter(([, , setting]) => setting)) {
    const reason = serviceReason(name, { enabled: false, chat: false, reason: "not_configured" });
    assert.equal(reason.tone, "off");
    assert.equal(reason.text, `tắt · chưa cấu hình (cần ${setting})`);
  }
  assert.equal(serviceReason("mcp", { reason: "not_configured" }).text, "tắt · chưa cấu hình");
});

test("missing_service names a known dependency and falls back for anything else", () => {
  assert.equal(serviceReason("files", { enabled: false, chat: false, reason: "missing_service", missing: "database" }).text,
    "tắt · đã cấu hình nhưng thiếu Postgres (DATABASE_URL)");
  assert.equal(serviceReason("retrieval", { reason: "missing_service", missing: "startup" }).text,
    "tắt · đã cấu hình nhưng máy chủ khởi động không kèm dịch vụ này");
  for (const missing of [undefined, null, "", "qdrant", "toString", "__proto__", 1, {}]) {
    assert.equal(serviceReason("memory_service", { reason: "missing_service", missing }).text, "tắt · đã cấu hình nhưng thiếu dịch vụ phụ thuộc");
  }
  // The harness memory store has no setting: a server without a state dir starts without it.
  assert.equal(serviceReason("memory", { enabled: false, chat: false, reason: "missing_service", missing: "startup" }).text,
    "tắt · máy chủ khởi động không kèm bộ nhớ (thiếu thư mục trạng thái)");
});

test("web search has no setting: the owner's internet switch, or a missing service, is the reason", () => {
  assert.equal(SERVICES.find(([name]) => name === "web_search")[2], null);
  assert.deepEqual(serviceReason("web_search", { enabled: true, chat: false, reason: "internet_off" }),
    { tone: "partial", text: "tắt · chủ máy đã tắt Cho Aevra ra mạng trong Cài đặt" });
});

test("adr_pending explains the MCP policy and stays generic elsewhere", () => {
  assert.deepEqual(serviceReason("mcp", { enabled: false, chat: false, reason: "adr_pending" }),
    { tone: "off", text: "tắt · chờ ADR riêng (ADR-200 xếp MCP vào lớp X)" });
  assert.equal(serviceReason("memory", { reason: "adr_pending" }).text, "tắt · chờ ADR");
});

test("unknown reasons and malformed entries never echo server text", () => {
  for (const entry of [{ reason: "<b>bad</b>" }, { reason: null }, { reason: "constructor" }, {}, { enabled: true }]) {
    const reason = serviceReason("web_search", entry);
    assert.deepEqual(reason, { tone: "off", text: "tắt · lý do không rõ" });
  }
  for (const entry of [undefined, null, "not_wired", 1, true]) {
    assert.deepEqual(serviceReason("files", entry), { tone: "off", text: "máy chủ không báo trạng thái" });
  }
});

test("only an explicit chat true is shown as on", () => {
  assert.deepEqual(serviceReason("web_search", { enabled: true, chat: true, reason: "not_wired" }), { tone: "on", text: "bật, chat dùng được" });
  assert.equal(serviceReason("web_search", { enabled: true, chat: "true", reason: "not_wired" }).tone, "partial");
});

test("serviceRows reads each entry from a full /status body", () => {
  const status = {
    web_search: { enabled: true, chat: false, reason: "not_wired" },
    retrieval: { enabled: false, chat: false, reason: "not_configured" },
    ingestion: { enabled: false, chat: false, reason: "not_configured" },
    files: { enabled: false, chat: false, reason: "missing_service", missing: "database" },
    memory: { enabled: true, chat: false, reason: "memory_off", store: "harness", entries: 2 },
    memory_service: { enabled: false, chat: false, reason: "not_configured" },
    mcp: { enabled: false, chat: false, reason: "adr_pending" },
  };
  assert.deepEqual(serviceRows(status).map((row) => row.tone), ["partial", "off", "off", "off", "partial", "off", "off"]);
  assert.deepEqual(serviceRows(null).map((row) => row.name), NAMES);
});

test("the harness memory row explains the store reasons of ADR-207 §6.5 and counts entries only when on", () => {
  assert.deepEqual(serviceReason("memory", { enabled: true, chat: true, reason: "harness_store", entries: 3 }), { tone: "on", text: "bật, chat dùng được · 3 ghi nhớ" });
  // Boundaries: zero entries is still a count; a malformed count is left out instead of echoed.
  assert.equal(serviceReason("memory", { enabled: true, chat: true, reason: "harness_store", entries: 0 }).text, "bật, chat dùng được · 0 ghi nhớ");
  for (const entries of [-1, 1.5, "3", null, undefined]) {
    assert.equal(serviceReason("memory", { enabled: true, chat: true, reason: "harness_store", entries }).text, "bật, chat dùng được");
  }
  assert.deepEqual(serviceReason("memory", { enabled: true, chat: false, reason: "memory_off" }), { tone: "partial", text: "bạn đã tắt Dùng bộ nhớ · chat không đọc ghi nhớ" });
  assert.deepEqual(serviceReason("memory", { enabled: true, chat: false, reason: "store_error" }), { tone: "off", text: "lỗi · tệp bộ nhớ hỏng hoặc không đọc được" });
  // Only the memory row counts entries; another service's count is never shown.
  assert.equal(serviceReason("web_search", { enabled: true, chat: true, entries: 3 }).text, "bật, chat dùng được");
  // The PostgreSQL service is API/CLI only: a running one is partial and says chat uses the harness store.
  assert.deepEqual(serviceReason("memory_service", { enabled: true, chat: false, reason: "not_wired" }),
    { tone: "partial", text: "dịch vụ đang chạy · chỉ dùng qua API/CLI, chat dùng Bộ nhớ của Aevra" });
  assert.equal(serviceReason("memory_service", { enabled: false, chat: false, reason: "not_configured" }).text, "tắt · chưa cấu hình (cần DATABASE_URL)");
});
