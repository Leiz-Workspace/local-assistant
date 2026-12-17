/**
 * Vietnamese labels of the Google connector tools (ADR-213 §17, §18), shared by the chat's approval
 * card and the read-only tool list of the Kết nối panel. Names are the host's closed manifest
 * (src/infrastructure/google_connectors/runtime.py TOOL_DEFS); anything else has no label.
 */

export const CONNECTOR_READ_LABELS = Object.freeze({
  "google.drive.read_export": "Đọc tệp Google Drive",
  "google.drive.search": "Tìm trên Google Drive",
  "google.docs.read": "Đọc Google Docs",
  "google.sheets.read_range": "Đọc vùng Google Sheets",
  "google.slides.read": "Đọc Google Slides",
  "google.gmail.search": "Tìm thư Gmail",
  "google.gmail.read": "Đọc thư Gmail",
  "google.calendar.list": "Xem lịch Google",
  "google.calendar.freebusy": "Xem giờ bận/rảnh trên lịch Google",
});

/** The create (A) tools: each call waits for the owner's approval card in the chat. */
export const CONNECTOR_ACTION_LABELS = Object.freeze({
  "google.docs.create": "Tạo tài liệu Google Docs",
  "google.sheets.create": "Tạo bảng tính Google Sheets",
  "google.slides.create": "Tạo bản trình bày Google Slides",
  "google.gmail.create_draft": "Tạo thư nháp Gmail (không gửi)",
  "google.calendar.create_event": "Tạo sự kiện trên lịch Google",
});

/** True when `tool` is a known connector create tool. */
export function isConnectorAction(tool) {
  return typeof tool === "string" && Object.hasOwn(CONNECTOR_ACTION_LABELS, tool);
}

/**
 * The panel's groups of GET /connectors/google/status `tools`: known names only, with labels, in the
 * host's order. Unknown names and malformed values are dropped.
 */
export function connectorToolGroups(tools) {
  const names = (value) => (Array.isArray(value) ? value.filter((name) => typeof name === "string") : []);
  const pick = (list, labels) => [...new Set(names(list))].filter((name) => Object.hasOwn(labels, name)).map((name) => ({ name, label: labels[name] }));
  const source = tools && typeof tools === "object" && !Array.isArray(tools) ? tools : {};
  return {
    read: pick(source.read, CONNECTOR_READ_LABELS),
    create: pick(source.create, CONNECTOR_ACTION_LABELS),
  };
}
