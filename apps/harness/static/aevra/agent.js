/** Live O2 agent steps in the web UI: event validation, step merging, Vietnamese labels and image thumbnails (no DOM, unit-tested in Node). */
import { agentStepMessage } from "./codes.js";
import { storableMemory } from "./memory.js";
import { AGENT_TOOLS } from "./tool_capabilities.js";

// Same prefix as API in api.js; kept here so this module loads without the browser session client.
export const API_ROOT = "/api/v1/harness";
// The loop's absolute step ceiling: 20 for the O3 engine (ADR-212 §4), which also bounds O2's
// six steps plus its rejected repeats. Rejected repeats of O3 still count, so the cap stays.
export const MAX_AGENT_STEPS = 20;
export const THUMBNAIL_MEDIA = Object.freeze(["image/png", "image/jpeg", "image/webp"]);
// Larger images keep their card only; a thumbnail never downloads more than this.
export const MAX_THUMBNAIL_BYTES = 16 * 1024 * 1024;

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
// O2 ids are integers; O3 ids are "<step>.<position>" with the same bounds (ADR-212 §3.2).
const CALL_ID = /^(?:[0-9]{1,3}|[0-9]{1,4}\.[0-9]{1,3})$/;
const TOOL = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/;
const CODE = /^[a-z][a-z0-9_]{0,63}$/;
const RESULT_STATES = new Set(["completed", "failed", "rejected", "cancelled"]);
const APPROVALS = new Set(["none", "needed", "granted", "denied"]);
// M: memory.remember's host effect (ADR-207 §7.3): applied at once, journaled and undoable.
// C: code.run, a program run in the networkless code sandbox (ADR-209 §2).
const EFFECTS = new Set(["R", "A", "W", "X", "M", "C"]);
// An upper bound for a proposed memory text; the store itself keeps entries to 500 characters.
export const MAX_MEMORY_BYTES = 32 * 1024;
// What happened to a memory approval card; only these outcomes are ever stored (never the request).
export const MEMORY_OUTCOMES = Object.freeze(["saved", "skipped"]);
const CARD_STATES = new Set(["pending", "busy", "saved", "skipped", "error"]);

// Host tool name -> icon, short title and running label, generated from the capability registry.
export { AGENT_TOOLS };

// Bounds of the code.run display record (ADR-209 §7.6), checked again in the browser.
export const CODE_RUN_LIMITS = Object.freeze({
  code: 12000,
  // 6144 head + 2048 tail characters plus the host's "… (n characters omitted) …" marker.
  stdout: 8320,
  stderr: 4096,
  files: 8,
  name: 128,
  elapsedMs: 24 * 3600 * 1000,
});
export const CODE_RUN_STATUSES = Object.freeze(["completed", "error", "timeout", "cpu_limit", "memory_limit", "output_limit", "cancelled"]);
const FILE_STATES = new Set(["stored", "rejected"]);
const MEDIA_TYPE = /^[a-z]+\/[a-z0-9][a-z0-9.+-]{0,99}$/;

// The server bounds these strings in code points, so count code points, not UTF-16 units.
function boundedString(value, max) {
  if (typeof value !== "string") return false;
  if (value.length <= max) return true;
  if (value.length > 2 * max) return false;
  let count = 0;
  for (const _ of value) if (++count > max) return false;
  return true;
}

function codeRunFile(file) {
  if (!plainObject(file) || !boundedString(file.name, CODE_RUN_LIMITS.name) || !FILE_STATES.has(file.state)) return null;
  const id = file.artifact_id ?? null;
  const media = file.media_type ?? null;
  const size = file.size ?? null;
  const code = file.code ?? null;
  if (id !== null && (typeof id !== "string" || !UUID.test(id))) return null;
  if (media !== null && (typeof media !== "string" || !MEDIA_TYPE.test(media))) return null;
  if (size !== null && !(Number.isInteger(size) && size >= 0 && size <= 1024 ** 3)) return null;
  if (code !== null && (typeof code !== "string" || !CODE.test(code))) return null;
  // A stored file always names its artifact; a refused one never does and carries its code.
  if (file.state === "stored" ? id === null : id !== null || code === null) return null;
  return { name: file.name, state: file.state, artifact_id: id, media_type: media, size, code };
}

/**
 * Validate the owner-only display record of a code.run step (ADR-209 §7.6) into a bounded copy, or null.
 * Any field outside its type, bound or closed set drops the whole record; the step itself stays.
 */
export function normalizeCodeRun(value) {
  if (!plainObject(value) || value.language !== "python") return null;
  if (!boundedString(value.code, CODE_RUN_LIMITS.code) || !boundedString(value.stdout, CODE_RUN_LIMITS.stdout) || !boundedString(value.stderr, CODE_RUN_LIMITS.stderr)) return null;
  if (typeof value.stdout_truncated !== "boolean" || !CODE_RUN_STATUSES.includes(value.status)) return null;
  const exit = value.exit_code ?? null;
  if (exit !== null && !(Number.isInteger(exit) && exit >= -255 && exit <= 255)) return null;
  if (!Number.isInteger(value.elapsed_ms) || value.elapsed_ms < 0 || value.elapsed_ms > CODE_RUN_LIMITS.elapsedMs) return null;
  if (!Array.isArray(value.files) || value.files.length > CODE_RUN_LIMITS.files) return null;
  const files = value.files.map(codeRunFile);
  if (files.includes(null)) return null;
  return {
    language: "python",
    code: value.code,
    stdout: value.stdout,
    stdout_truncated: value.stdout_truncated,
    stderr: value.stderr,
    status: value.status,
    exit_code: exit,
    elapsed_ms: value.elapsed_ms,
    files,
  };
}

function plainObject(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function memoryText(value) {
  return typeof value === "string" && value.trim().length > 0 && new TextEncoder().encode(value).length <= MAX_MEMORY_BYTES;
}

/**
 * The host field of a memory.remember step stopped in propose mode (ADR-207 §8): the id of the memory
 * proposal the server created (`request_id`) and the proposed fact (`text`), or null. Only a live
 * stream frame carries it; it is never stored.
 */
export function normalizeMemoryApproval(payload) {
  if (!plainObject(payload) || payload.tool !== "memory.remember" || payload.state !== "rejected" || payload.code !== "approval_required") return null;
  const approval = payload.approval;
  if (!plainObject(approval) || approval.kind !== "memory_proposal") return null;
  if (typeof approval.request_id !== "string" || !UUID.test(approval.request_id) || !memoryText(approval.text)) return null;
  return { request_id: approval.request_id, text: approval.text, status: "pending" };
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
    const codeRun = payload.tool === "code.run" ? normalizeCodeRun(payload.code_run) : null;
    return {
      call_id: callId,
      tool: payload.tool,
      state: payload.state,
      code: typeof payload.code === "string" && CODE.test(payload.code) ? payload.code : null,
      truncated: payload.truncated === true,
      ...(approval ? { approval } : {}),
      ...(codeRun ? { code_run: codeRun } : {}),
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
  let copy = step;
  if ("code_run" in step) {
    // The display record is kept with the same bounds as a live frame, or dropped.
    const codeRun = step.tool === "code.run" ? normalizeCodeRun(step.code_run) : null;
    const { code_run: _codeRun, ...rest } = step;
    copy = codeRun ? { ...rest, code_run: codeRun } : rest;
  }
  if (!("approval" in copy)) return copy;
  const { approval: _approval, ...rest } = copy;
  const outcome = memoryOutcome(step);
  return outcome ? { ...rest, approval_outcome: outcome } : rest;
}

/**
 * The copy of a message that may be persisted (see storableStep); its memory record (chip and
 * proposal card state, ADR-207) is bounded by memory.js storableMemory or dropped.
 */
export function storableMessage(message) {
  if (!plainObject(message)) return message;
  let copy = message;
  if ("memory" in message) {
    const memory = storableMemory(message.memory);
    const { memory: _memory, ...rest } = message;
    copy = memory ? { ...rest, memory } : rest;
  }
  if (!Array.isArray(copy.agentSteps) || !copy.agentSteps.some((step) => plainObject(step) && ("approval" in step || "code_run" in step))) return copy;
  return { ...copy, agentSteps: copy.agentSteps.map(storableStep) };
}

// Codes after which the same proposal can never be saved: the card offers no buttons any more.
const FINAL_APPROVAL_CODES = new Set(["memory_proposal_not_found", "memory_proposal_expired", "memory_proposal_empty"]);

function proposalPath(approval, action) {
  if (!plainObject(approval) || typeof approval.request_id !== "string" || !UUID.test(approval.request_id)) {
    throw Object.assign(new Error("memory_proposal_not_found"), { code: "memory_proposal_not_found" });
  }
  return `/memory/proposals/${encodeURIComponent(approval.request_id)}/${action}`;
}

/**
 * Lưu: accept the memory proposal a propose-mode turn created (POST /memory/proposals/{id}/accept).
 * The server applies exactly the proposed operations and refuses an expired or emptied proposal.
 * Resolves "saved". `client` is { post(path, body) } over the session API.
 */
export async function saveMemoryApproval(client, approval) {
  await client.post(proposalPath(approval, "accept"), {});
  return "saved";
}

/** Bỏ qua: reject the proposal (POST /memory/proposals/{id}/reject); one already gone is left as is. Resolves "skipped". */
export async function skipMemoryApproval(client, approval) {
  try {
    await client.post(proposalPath(approval, "reject"), {});
  } catch (error) {
    if (error?.code !== "memory_proposal_not_found") throw error;
  }
  return "skipped";
}

/** The card state after a failed save or skip: the Vietnamese error, and buttons only while a retry can still work. */
export function failedApproval(approval, error, describeError) {
  const code = typeof error?.code === "string" && CODE.test(error.code) ? error.code : "approval_unavailable";
  return { ...approval, status: "error", code, message: describeError(error), final: FINAL_APPROVAL_CODES.has(code) };
}

/**
 * What a memory approval card shows: the exact proposed fact (`text`), a status line and whether its two
 * buttons (Lưu, Bỏ qua) are offered. Null for a step that has neither a live card nor a stored outcome.
 */
export function memoryApprovalView(step) {
  if (!plainObject(step) || step.tool !== "memory.remember") return null;
  const approval = plainObject(step.approval) && CARD_STATES.has(step.approval.status) ? step.approval : null;
  const status = approval ? approval.status : memoryOutcome(step);
  if (!status) return null;
  const text = approval && typeof approval.text === "string" ? approval.text : "";
  const base = { text };
  switch (status) {
    case "pending":
      return { ...base, title: "Aevra muốn ghi nhớ", line: "Chế độ đề xuất đang bật nên Aevra chỉ lưu sau khi bạn đồng ý.", tone: "running", buttons: true, busy: false };
    case "busy":
      return { ...base, title: "Aevra muốn ghi nhớ", line: "Đang xử lý…", tone: "running", buttons: true, busy: true };
    case "saved":
      return { ...base, title: "Ghi nhớ", line: "Đã lưu vào bộ nhớ.", tone: "ok", buttons: false, busy: false };
    case "skipped":
      return { ...base, title: "Ghi nhớ", line: "Đã bỏ qua, không lưu vào bộ nhớ.", tone: "muted", buttons: false, busy: false };
    default:
      return { ...base, title: "Aevra muốn ghi nhớ", line: approval?.message || "Không lưu được vào bộ nhớ.", tone: "error", buttons: approval?.final !== true, busy: false };
  }
}

const MEMORY_NOTES = Object.freeze({
  pending: "Aevra chưa lưu gì vào bộ nhớ: hãy xem nội dung bên trên rồi chọn Lưu hoặc Bỏ qua.",
  saved: "Lượt trả lời dừng ở đề xuất ghi nhớ; nội dung đã được lưu vào bộ nhớ.",
  skipped: "Lượt trả lời dừng ở đề xuất ghi nhớ; bạn đã bỏ qua nên không có gì được lưu vào bộ nhớ.",
  final: "Lượt trả lời dừng ở đề xuất ghi nhớ và đề xuất này không còn dùng được, nên không có gì được lưu. Thử lại để Aevra đề xuất lần nữa.",
  unknown: "Lượt trả lời dừng ở đề xuất ghi nhớ; chưa có gì được lưu vào bộ nhớ. Nếu đề xuất còn hạn (7 ngày), bạn có thể lưu nó trong mục Memory.",
});

/**
 * The note under an answer whose turn stopped at a memory.remember proposal (approval_required), or null
 * for any other message (which keeps the generic error and its Retry button). `retry` says whether Retry is
 * offered: never while the card can still be decided or after it was saved or skipped, since a retry makes
 * the model propose again and the host would create a second proposal for the same fact.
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

/** The closed plan-progress record of one `plan.update` frame (ADR-212 §6.1): ids and counters only. */
export function normalizePlanUpdate(payload) {
  if (!plainObject(payload)) return null;
  const state = PLAN_STATES.has(payload.state) ? payload.state : null;
  const step = Number.isInteger(payload.step) ? payload.step : null;
  const total = Number.isInteger(payload.total) ? payload.total : null;
  const completed = Number.isInteger(payload.completed) ? payload.completed : null;
  if (!state || step === null || total === null || completed === null) return null;
  if (step < 0 || step > MAX_AGENT_STEPS || total < 1 || total > MAX_AGENT_STEPS) return null;
  if (completed < 0 || completed > total) return null;
  return {
    run_id: typeof payload.run_id === "string" && UUID.test(payload.run_id) ? payload.run_id : null,
    state,
    step,
    total,
    completed,
  };
}

/** The one plan card of a message: the latest update wins; a finished state freezes the card. */
export function mergePlanUpdate(current, record) {
  if (!record) return current instanceof Object ? current : null;
  if (current instanceof Object && PLAN_DONE.has(current.state)) return current;
  return record;
}

/** The Vietnamese copy of the plan progress card, or null when there is nothing to show. */
export function planCardView(plan) {
  if (!(plan instanceof Object) || !PLAN_STATES.has(plan.state)) return null;
  const share = plan.total > 0 ? Math.min(plan.completed, plan.total) : 0;
  const text = plan.state === "running"
    ? `Đang thực hiện bước ${plan.step}/${plan.total}…`
    : `Đã hoàn thành ${share}/${plan.total} bước.`;
  return { running: plan.state === "running", text };
}

const PLAN_STATES = new Set(["running", "completed", "failed", "paused", "cancelled"]);
const PLAN_DONE = new Set(["completed", "failed", "cancelled"]);
