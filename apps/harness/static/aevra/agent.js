/** Live O2 agent steps in the web UI: event validation, step merging, Vietnamese labels and image thumbnails (no DOM, unit-tested in Node). */
import { agentStepMessage } from "./codes.js";

// Same prefix as API in api.js; kept here so this module loads without the browser session client.
export const API_ROOT = "/api/v1/harness";
// The loop's absolute step ceiling (ADR-203 §6), plus room for rejected repeats.
export const MAX_AGENT_STEPS = 12;
export const THUMBNAIL_MEDIA = Object.freeze(["image/png", "image/jpeg", "image/webp"]);
// Larger images keep their card only; a thumbnail never downloads more than this.
export const MAX_THUMBNAIL_BYTES = 16 * 1024 * 1024;

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const CALL_ID = /^[0-9]{1,3}$/;
const TOOL = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/;
const CODE = /^[a-z][a-z0-9_]{0,63}$/;
const RESULT_STATES = new Set(["completed", "failed", "rejected", "cancelled"]);
const APPROVALS = new Set(["none", "needed", "granted", "denied"]);
const EFFECTS = new Set(["R", "A", "W", "X"]);

/** Host tool name -> icon, short title and the running label shown while the step runs. */
export const AGENT_TOOLS = Object.freeze({
  "web.search": { icon: "search", title: "Tìm trên web", running: "Đang tìm trên web…" },
  "web.fetch": { icon: "globe", title: "Mở trang web", running: "Đang mở trang…" },
  "time.now": { icon: "clock", title: "Xem giờ máy chủ", running: "Đang xem giờ máy chủ…" },
  calc: { icon: "calc", title: "Tính toán", running: "Đang tính toán…" },
  "knowledge.search": { icon: "search", title: "Tra tài liệu đã index", running: "Đang tra tài liệu đã index…" },
  "file.search": { icon: "search", title: "Tìm trong tệp", running: "Đang tìm trong tệp…" },
  "file.outline": { icon: "file", title: "Xem cấu trúc tệp", running: "Đang xem cấu trúc tệp…" },
  "file.read_range": { icon: "file", title: "Đọc tệp", running: "Đang đọc tệp…" },
  "file.grep": { icon: "search", title: "Tìm chữ trong tệp", running: "Đang tìm chữ trong tệp…" },
  "memory.remember": { icon: "memory", title: "Ghi nhớ", running: "Đang ghi nhớ…" },
  "skill.load": { icon: "skills", title: "Nạp skill", running: "Đang nạp skill…" },
  "doc.create_docx": { icon: "file", title: "Tạo tệp Word", running: "Đang tạo tệp Word…" },
  "sheet.create_xlsx": { icon: "table", title: "Tạo bảng tính Excel", running: "Đang tạo bảng tính Excel…" },
  "file.create_md": { icon: "file", title: "Tạo tệp Markdown", running: "Đang tạo tệp Markdown…" },
  "file.create_csv": { icon: "table", title: "Tạo tệp CSV", running: "Đang tạo tệp CSV…" },
  "image.generate": { icon: "image", title: "Vẽ ảnh", running: "Đang vẽ ảnh…" },
});

function plainObject(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

/**
 * Validate one O2 frame (`tool_call` or `tool_result`) into a step record, or null when it is malformed.
 * Only closed fields are kept; anything else in the frame is dropped.
 */
export function normalizeAgentEvent(event, payload) {
  if (!plainObject(payload)) return null;
  const callId = payload.call_id;
  if (typeof callId !== "string" || !CALL_ID.test(callId)) return null;
  if (typeof payload.tool !== "string" || !TOOL.test(payload.tool)) return null;
  if (event === "tool_call") {
    const approval = APPROVALS.has(payload.approval) ? payload.approval : "none";
    return {
      call_id: callId,
      tool: payload.tool,
      effect: EFFECTS.has(payload.effect) ? payload.effect : "R",
      state: approval === "needed" ? "awaiting" : "running",
      code: null,
    };
  }
  if (event === "tool_result") {
    if (!RESULT_STATES.has(payload.state)) return null;
    return {
      call_id: callId,
      tool: payload.tool,
      state: payload.state,
      code: typeof payload.code === "string" && CODE.test(payload.code) ? payload.code : null,
      truncated: payload.truncated === true,
    };
  }
  return null;
}

/** Put a step into a message's list: a result updates its call, a call without one is appended. */
export function mergeAgentStep(list, record) {
  const current = Array.isArray(list) ? list.filter(Boolean) : [];
  if (!record) return current;
  const index = current.findIndex((item) => item.call_id === record.call_id && item.tool === record.tool);
  if (index >= 0) return current.map((item, position) => (position === index ? { ...item, ...record, effect: item.effect || record.effect } : item));
  return [...current, record].slice(-MAX_AGENT_STEPS);
}

/** A stopped or failed stream leaves no step running: stopped ones are cancelled, the rest failed with the stream's code. */
export function settleAgentSteps(list, { stopped = false, code = null } = {}) {
  if (!Array.isArray(list)) return list;
  return list.filter(Boolean).map((step) => {
    if (step.state !== "running" && step.state !== "awaiting") return step;
    if (stopped) return { ...step, state: "cancelled", code: "tool_cancelled" };
    return { ...step, state: "failed", code: typeof code === "string" && CODE.test(code) ? code : "tool_failed" };
  });
}

/** Re-validate a stored step (IndexedDB or an imported file), or null. */
export function normalizeStoredStep(step) {
  if (!plainObject(step)) return null;
  const base = normalizeAgentEvent(step.state === "running" || step.state === "awaiting" ? "tool_call" : "tool_result", step);
  if (!base) return null;
  if (base.state === "running" || base.state === "awaiting") return { ...base, state: "cancelled", code: "tool_cancelled" };
  return { ...base, effect: EFFECTS.has(step.effect) ? step.effect : "R" };
}

/**
 * What a step chip shows: icon, one line of plain text (for textContent), tone and whether it is still running.
 * `messageFor(code)` gives the Vietnamese text of a finite failure code (api.js ERRORS); codes it does not know
 * use codes.js (file, memory and knowledge tools), and the code itself is the last fallback.
 */
export function agentStepView(step, messageFor = () => "") {
  const spec = AGENT_TOOLS[step?.tool];
  const name = typeof step?.tool === "string" ? step.tool : "";
  const title = spec?.title || `Công cụ ${name}`.trim();
  const reason = (code) => agentStepMessage(code, messageFor) || code || "";
  const view = { icon: spec?.icon || "tool", title, running: false, tone: "ok", text: "" };
  switch (step?.state) {
    case "running":
      return { ...view, running: true, tone: "running", text: spec?.running || `Đang chạy công cụ ${name}…` };
    case "awaiting":
      return { ...view, tone: "running", text: `${title}: cần bạn duyệt trước khi chạy` };
    case "completed":
      return { ...view, text: `${title}: Đã xong` };
    case "rejected":
      return { ...view, tone: "error", text: `${title}: Không chạy — ${reason(step.code || "agent_policy_denied")}` };
    case "cancelled":
      return { ...view, tone: "error", text: `${title}: Đã dừng` };
    default:
      return { ...view, tone: "error", text: `${title}: Lỗi: ${reason(step?.code || "tool_failed")}` };
  }
}

/** Whether a stored artifact gets an inline thumbnail: a raster image of an allowed type, valid id and bounded size. */
export function hasThumbnail(artifact) {
  return plainObject(artifact)
    && typeof artifact.id === "string" && UUID.test(artifact.id)
    && THUMBNAIL_MEDIA.includes(artifact.media_type)
    && Number.isInteger(artifact.size) && artifact.size > 0 && artifact.size <= MAX_THUMBNAIL_BYTES;
}

/** The same-origin, session-authenticated content URL of an owned artifact, or null for anything but a valid id. */
export function artifactContentUrl(id) {
  if (typeof id !== "string" || !UUID.test(id)) return null;
  return `${API_ROOT}/artifacts/${id}/content`;
}

/** The thumbnails a message shows, in artifact order. */
export function thumbnailArtifacts(artifacts) {
  return (Array.isArray(artifacts) ? artifacts : []).filter(hasThumbnail);
}
