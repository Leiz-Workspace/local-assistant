/**
 * Vietnamese labels of the Google connector tools (ADR-213 §17, §18, §19), shared by the chat's approval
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

/** The write (W) tools (ADR-213 §19): change something that exists; the card shows a diff. */
export const CONNECTOR_WRITE_LABELS = Object.freeze({
  "google.docs.append_text": "Thêm chữ vào cuối Google Docs",
  "google.docs.replace_text": "Thay chữ trong Google Docs",
  "google.sheets.update_range": "Ghi đè vùng Google Sheets",
  "google.slides.append_slide": "Thêm trang chiếu vào Google Slides",
  "google.calendar.update_event": "Sửa sự kiện trên lịch Google",
});

/** The send/delete (X) tools (ADR-213 §19): they cannot be undone from Aevra. */
export const CONNECTOR_DESTRUCTIVE_LABELS = Object.freeze({
  "google.gmail.send_draft": "Gửi thư nháp Gmail",
  "google.gmail.send": "Gửi thư Gmail",
  "google.calendar.delete_event": "Xóa sự kiện trên lịch Google",
  "google.drive.trash": "Chuyển tệp Google Drive vào thùng rác",
});

/** Every tool that stops on an approval card, with its label. */
export const CONNECTOR_APPROVAL_LABELS = Object.freeze({ ...CONNECTOR_ACTION_LABELS, ...CONNECTOR_WRITE_LABELS, ...CONNECTOR_DESTRUCTIVE_LABELS });

/** The badge of each class on the card and in the panel. */
export const CONNECTOR_CLASS_LABELS = Object.freeze({ create: "Tạo", write: "Ghi", destructive: "Không hoàn tác được" });

/** A badge that replaces its class badge: a trashed Drive file can be restored, so it is not "Không hoàn tác được". */
export const CONNECTOR_TOOL_BADGES = Object.freeze({ "google.drive.trash": "Chuyển vào thùng rác" });

/**
 * The red warning of an X card: sending mail and deleting an event cannot be undone; a trashed file can be
 * restored from the Drive trash, which the card says instead.
 */
export const CONNECTOR_DANGER_TEXT = Object.freeze({
  "google.gmail.send_draft": "Không hoàn tác được: thư được gửi đi ngay khi bạn bấm Duyệt và không thu hồi được.",
  "google.gmail.send": "Không hoàn tác được: thư được gửi đi ngay khi bạn bấm Duyệt và không thu hồi được.",
  "google.calendar.delete_event": "Không hoàn tác được: sự kiện bị xóa khỏi lịch Google ngay khi bạn bấm Duyệt (không gửi thông báo cho khách mời).",
  "google.drive.trash": "Chuyển vào thùng rác: tệp (cả nội dung nếu là thư mục) vào thùng rác Google Drive; khôi phục được từ thùng rác trong 30 ngày, không xóa vĩnh viễn.",
});

/** True when `tool` is a known connector tool that needs an approval card (create, write or send/delete). */
export function isConnectorAction(tool) {
  return typeof tool === "string" && Object.hasOwn(CONNECTOR_APPROVAL_LABELS, tool);
}

/** "create", "write" or "destructive" for a known approval tool, else null. */
export function connectorActionClass(tool) {
  if (typeof tool !== "string") return null;
  if (Object.hasOwn(CONNECTOR_ACTION_LABELS, tool)) return "create";
  if (Object.hasOwn(CONNECTOR_WRITE_LABELS, tool)) return "write";
  if (Object.hasOwn(CONNECTOR_DESTRUCTIVE_LABELS, tool)) return "destructive";
  return null;
}

/**
 * The panel's groups of GET /connectors/google/status `tools`: known names only, with labels, in the
 * host's order. Unknown names, names filed in the wrong group and malformed values are dropped.
 */
export function connectorToolGroups(tools) {
  const names = (value) => (Array.isArray(value) ? value.filter((name) => typeof name === "string") : []);
  const pick = (list, labels) => [...new Set(names(list))].filter((name) => Object.hasOwn(labels, name)).map((name) => ({ name, label: labels[name] }));
  const source = tools && typeof tools === "object" && !Array.isArray(tools) ? tools : {};
  return {
    read: pick(source.read, CONNECTOR_READ_LABELS),
    create: pick(source.create, CONNECTOR_ACTION_LABELS),
    write: pick(source.write, CONNECTOR_WRITE_LABELS),
    destructive: pick(source.destructive, CONNECTOR_DESTRUCTIVE_LABELS),
  };
}
