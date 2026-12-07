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
// Same bound as harness_memory.MAX_MEMORY_BYTES and the approval store's artifact limit.
export const MAX_MEMORY_BYTES = 32 * 1024;
// What happened to a memory approval card; only these outcomes are ever stored (never the request).
export const MEMORY_OUTCOMES = Object.freeze(["saved", "skipped"]);
const CARD_STATES = new Set(["pending", "busy", "saved", "skipped", "error"]);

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

function memoryText(value) {
  return typeof value === "string" && value.trim().length > 0 && new TextEncoder().encode(value).length <= MAX_MEMORY_BYTES;
}

/**
 * The host field of a memory.remember step stopped for approval (ADR-203 §16): the pending request the
 * server created, the proposed fact (`text`) and the whole memory saving writes (`content`: the current
 * memory, then the fact), or null. Only a live stream frame carries it; it is never stored.
 */
export function normalizeMemoryApproval(payload) {
  if (!plainObject(payload) || payload.tool !== "memory.remember" || payload.state !== "rejected" || payload.code !== "approval_required") return null;
  const approval = payload.approval;
  if (!plainObject(approval) || approval.kind !== "memory_remember") return null;
  if (typeof approval.request_id !== "string" || !UUID.test(approval.request_id) || !memoryText(approval.text)) return null;
  if (!memoryText(approval.content) || !approval.content.endsWith(approval.text)) return null;
  return { request_id: approval.request_id, text: approval.text, content: approval.content, status: "pending" };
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
    const approval = normalizeMemoryApproval(payload);
    return {
      call_id: callId,
      tool: payload.tool,
      state: payload.state,
      code: typeof payload.code === "string" && CODE.test(payload.code) ? payload.code : null,
      truncated: payload.truncated === true,
      ...(approval ? { approval } : {}),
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

/** Re-validate a stored step (IndexedDB or an imported file), or null. A stored step never carries a live approval. */
export function normalizeStoredStep(step) {
  if (!plainObject(step)) return null;
  const { approval: _approval, ...rest } = step;
  const base = normalizeAgentEvent(rest.state === "running" || rest.state === "awaiting" ? "tool_call" : "tool_result", rest);
  if (!base) return null;
  if (base.state === "running" || base.state === "awaiting") return { ...base, state: "cancelled", code: "tool_cancelled" };
  const outcome = memoryOutcome(step);
  return { ...base, effect: EFFECTS.has(step.effect) ? step.effect : "R", ...(outcome ? { approval_outcome: outcome } : {}) };
}

/** The final outcome of a step's memory approval card ("saved" or "skipped"), or null. */
export function memoryOutcome(step) {
  if (!plainObject(step) || step.tool !== "memory.remember") return null;
  const value = plainObject(step.approval) ? step.approval.status : step.approval_outcome;
  return MEMORY_OUTCOMES.includes(value) ? value : null;
}

/**
 * The copy of a step that may be persisted: the pending request id and the proposed text are dropped, so a
 * reloaded or imported conversation can never replay an approval; only a final outcome is kept.
 */
export function storableStep(step) {
  if (!plainObject(step)) return step;
  if (!("approval" in step)) return step;
  const { approval: _approval, ...rest } = step;
  const outcome = memoryOutcome(step);
  return outcome ? { ...rest, approval_outcome: outcome } : rest;
}

/** The copy of a message that may be persisted (see storableStep). */
export function storableMessage(message) {
  if (!plainObject(message) || !Array.isArray(message.agentSteps)) return message;
  if (!message.agentSteps.some((step) => plainObject(step) && "approval" in step)) return message;
  return { ...message, agentSteps: message.agentSteps.map(storableStep) };
}

// Codes after which the same request can never be saved: the card offers no buttons any more.
const FINAL_APPROVAL_CODES = new Set(["approval_not_found", "approval_state_conflict", "approval_scope_changed", "approval_review_mismatch", "memory_changed"]);

function reviewPath(id) {
  return `/approvals/${encodeURIComponent(id)}`;
}

/** The exact memory content a card or panel row was shown: the whole memory to write (`content`), else `text`. */
function shownContent(approval) {
  return typeof approval.content === "string" ? approval.content : approval.text;
}

/** Fetch the owner's review of the card's request and check it is the same memory content the card shows. */
async function freshReview(client, approval) {
  if (!plainObject(approval) || typeof approval.request_id !== "string" || !UUID.test(approval.request_id) || !memoryText(shownContent(approval))) {
    throw Object.assign(new Error("approval_review_mismatch"), { code: "approval_review_mismatch" });
  }
  const review = await client.get(reviewPath(approval.request_id));
  if (!plainObject(review) || review.request_id !== approval.request_id || review.kind !== "memory_remember"
    || review.artifact !== shownContent(approval) || typeof review.workspace_id !== "string" || !UUID.test(review.workspace_id)) {
    throw Object.assign(new Error("approval_review_mismatch"), { code: "approval_review_mismatch" });
  }
  return review;
}

/**
 * Xem và lưu: review the request (GET /approvals/{id}), approve it with that review's scope digest and
 * one-time nonce, then consume it with POST /memory/remember for exactly the reviewed content and workspace.
 * That route replaces the owner's whole memory; a chat proposal's content is the current memory plus the
 * new fact, and the server refuses it with memory_changed once memory changed after the proposal.
 * A request the owner already approved in the Approvals panel goes straight to the save. Resolves "saved".
 * `client` is { get(path), post(path, body) } over the session API.
 */
export async function saveMemoryApproval(client, approval) {
  const review = await freshReview(client, approval);
  if (review.state === "pending") {
    await client.post(`${reviewPath(approval.request_id)}/decision`, { decision: "approve", scope_digest: review.scope_digest, review_nonce: review.review_nonce });
  } else if (review.state !== "approved") {
    throw Object.assign(new Error("approval_state_conflict"), { code: "approval_state_conflict" });
  }
  await client.post("/memory/remember", { approval_id: approval.request_id, text: review.artifact, workspace_id: review.workspace_id });
  return "saved";
}

/** Bỏ qua: reject a still-pending request with its fresh review; one already decided elsewhere is left as is. Resolves "skipped". */
export async function skipMemoryApproval(client, approval) {
  const review = await freshReview(client, approval);
  if (review.state === "pending") {
    await client.post(`${reviewPath(approval.request_id)}/decision`, { decision: "reject", scope_digest: review.scope_digest, review_nonce: review.review_nonce });
  }
  return "skipped";
}

/** The card state after a failed save or skip: the Vietnamese error, and buttons only while a retry can still work. */
export function failedApproval(approval, error, describeError) {
  const code = typeof error?.code === "string" && CODE.test(error.code) ? error.code : "approval_unavailable";
  return { ...approval, status: "error", code, message: describeError(error), final: FINAL_APPROVAL_CODES.has(code) };
}

/**
 * What a memory approval card shows: the exact proposed fact (`text`), the whole memory saving writes when
 * it already holds other content (`content`, else ""), a status line and whether its two buttons (Xem và
 * lưu, Bỏ qua) are offered. Null for a step that has neither a live card nor a stored outcome.
 */
export function memoryApprovalView(step) {
  if (!plainObject(step) || step.tool !== "memory.remember") return null;
  const approval = plainObject(step.approval) && CARD_STATES.has(step.approval.status) ? step.approval : null;
  const status = approval ? approval.status : memoryOutcome(step);
  if (!status) return null;
  const text = approval && typeof approval.text === "string" ? approval.text : "";
  const content = approval && typeof approval.content === "string" && approval.content !== text ? approval.content : "";
  const base = { text, content, contentLabel: "Toàn bộ memory sau khi lưu (thay cho bản hiện tại)" };
  switch (status) {
    case "pending":
      return { ...base, title: "Aevra đề xuất thêm vào memory", line: "Nội dung chỉ được lưu sau khi bạn xem và đồng ý.", tone: "running", buttons: true, busy: false };
    case "busy":
      return { ...base, title: "Aevra đề xuất thêm vào memory", line: "Đang xử lý…", tone: "running", buttons: true, busy: true };
    case "saved":
      return { ...base, title: "Ghi nhớ", line: "Đã lưu vào memory.", tone: "ok", buttons: false, busy: false };
    case "skipped":
      return { ...base, title: "Ghi nhớ", line: "Đã bỏ qua, không lưu vào memory.", tone: "muted", buttons: false, busy: false };
    default:
      return { ...base, title: "Aevra đề xuất thêm vào memory", line: approval?.message || "Không lưu được vào memory.", tone: "error", buttons: approval?.final !== true, busy: false };
  }
}

const MEMORY_NOTES = Object.freeze({
  pending: "Aevra chưa lưu gì vào memory: hãy xem nội dung bên trên rồi chọn Xem và lưu hoặc Bỏ qua.",
  saved: "Lượt trả lời dừng ở đề xuất ghi nhớ; nội dung đã được lưu vào memory.",
  skipped: "Lượt trả lời dừng ở đề xuất ghi nhớ; bạn đã bỏ qua nên không có gì được lưu vào memory.",
  final: "Lượt trả lời dừng ở đề xuất ghi nhớ và yêu cầu duyệt này không còn dùng được, nên không có gì được lưu. Thử lại để Aevra đề xuất lần nữa.",
  unknown: "Lượt trả lời dừng ở đề xuất ghi nhớ; chưa có gì được lưu vào memory. Nếu yêu cầu còn hạn, bạn có thể duyệt nó trong bảng Phê duyệt.",
});

/**
 * The note under an answer whose turn stopped at a memory.remember proposal (approval_required), or null
 * for any other message (which keeps the generic error and its Retry button). `retry` says whether Retry is
 * offered: never while the card can still be decided or after it was saved or skipped, since a retry makes
 * the model propose again and the host would create a second request for the same fact.
 */
export function memoryApprovalNotice(message) {
  if (!plainObject(message) || message.status !== "error" || message.error !== "approval_required") return null;
  const steps = (Array.isArray(message.agentSteps) ? message.agentSteps : [])
    .filter((step) => plainObject(step) && step.tool === "memory.remember");
  if (!steps.length) return null;
  const views = steps.map(memoryApprovalView).filter(Boolean);
  if (views.some((view) => view.buttons)) return { kind: "pending", text: MEMORY_NOTES.pending, retry: false };
  const outcomes = steps.map(memoryOutcome);
  if (outcomes.includes("saved")) return { kind: "saved", text: MEMORY_NOTES.saved, retry: false };
  if (outcomes.includes("skipped")) return { kind: "skipped", text: MEMORY_NOTES.skipped, retry: false };
  if (views.length) return { kind: "final", text: MEMORY_NOTES.final, retry: true };
  // A reloaded or imported step: the live card is gone, the request may still be pending in the panel.
  const stopped = steps.some((step) => step.state === "rejected" && step.code === "approval_required");
  return stopped ? { kind: "unknown", text: MEMORY_NOTES.unknown, retry: true } : null;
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
