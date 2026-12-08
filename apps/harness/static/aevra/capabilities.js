/** Explain the server's /status service capabilities (QW4) as one finite row per service. */

/** Services /status reports with a reason, in display order. */
export const SERVICES = [
  ["web_search", "Tìm kiếm web", "ASSISTANT_WEB_SEARCH_ENABLED"],
  ["retrieval", "Truy xuất tài liệu (RAG)", "ASSISTANT_RETRIEVAL_ENABLED"],
  ["ingestion", "Nạp tài liệu vào chỉ mục", "ASSISTANT_INGESTION_ENABLED"],
  ["files", "Kho file", "ASSISTANT_FILES_ENABLED"],
  // The harness memory store chat reads and Aevra saves into (ADR-207 §6.5).
  ["memory", "Bộ nhớ của Aevra", null],
  // The PostgreSQL memory service: API/CLI only, shown as a diagnostic.
  ["memory_service", "Dịch vụ memory PostgreSQL (API/CLI)", "ASSISTANT_MEMORY_ENABLED"],
  ["mcp", "MCP", null],
];

const MISSING = {
  database: "thiếu Postgres (DATABASE_URL)",
  startup: "máy chủ khởi động không kèm dịch vụ này",
};

/**
 * Describe one service entry from /status as { tone, text }.
 * tone is "on" (chat uses it), "partial" (the service runs but chat does not call it) or "off".
 * Anything outside the finite reason set is shown as unknown instead of echoing server text.
 */
export function serviceReason(name, entry) {
  const spec = SERVICES.find(([key]) => key === name);
  const flag = spec?.[2];
  if (!entry || typeof entry !== "object") return { tone: "off", text: "máy chủ không báo trạng thái" };
  if (entry.chat === true) {
    const entries = name === "memory" && Number.isInteger(entry.entries) && entry.entries >= 0 ? ` · ${entry.entries} ghi nhớ` : "";
    return { tone: "on", text: `bật, chat dùng được${entries}` };
  }
  switch (entry.reason) {
    case "memory_off":
      return { tone: "partial", text: "bạn đã tắt Dùng bộ nhớ · chat không đọc ghi nhớ" };
    case "store_error":
      return { tone: "off", text: "lỗi · tệp bộ nhớ hỏng hoặc không đọc được" };
    case "not_wired":
      if (name === "memory_service") {
        return entry.enabled === true
          ? { tone: "partial", text: "dịch vụ đang chạy · chỉ dùng qua API/CLI, chat dùng Bộ nhớ của Aevra" }
          : { tone: "off", text: "tắt · chỉ dùng qua API/CLI, chat dùng Bộ nhớ của Aevra" };
      }
      return entry.enabled === true
        ? { tone: "partial", text: "dịch vụ đang chạy · chat chưa được nối tới" }
        : { tone: "off", text: "tắt · chat chưa được nối tới" };
    case "not_configured":
      return { tone: "off", text: flag ? `tắt · chưa cấu hình (cần ${flag}=1)` : "tắt · chưa cấu hình" };
    case "disabled":
      return { tone: "off", text: "tắt · MCP registry chưa được bật" };
    case "missing_service": {
      if (name === "memory") return { tone: "off", text: "tắt · máy chủ khởi động không kèm bộ nhớ (thiếu thư mục trạng thái)" };
      const missing = Object.hasOwn(MISSING, entry.missing) ? MISSING[entry.missing] : "thiếu dịch vụ phụ thuộc";
      return { tone: "off", text: `tắt · đã bật cờ nhưng ${missing}` };
    }
    case "adr_pending":
      return { tone: "off", text: name === "mcp" ? "tắt · chờ ADR riêng (ADR-200 xếp MCP vào lớp X)" : "tắt · chờ ADR" };
    default:
      return { tone: "off", text: "tắt · lý do không rõ" };
  }
}

/** List every known service with its label and explained reason, in display order. */
export function serviceRows(status) {
  return SERVICES.map(([name, label]) => ({ name, label, ...serviceReason(name, status?.[name]) }));
}
