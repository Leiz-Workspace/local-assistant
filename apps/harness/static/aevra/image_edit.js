/**
 * Image edit (ADR-227 WP14): the "Sửa ảnh" action on an image artifact. No DOM access, so Node
 * tests can import it.
 *
 * /status carries an image_edit block only while the server wires an edit backend
 * (ASSISTANT_IMAGE_EDIT=1 with a FLUX image model); without it the page offers nothing. An edit
 * is one POST /generations of kind image_edit with the artifact as the first reference, the
 * owner's consent card (required for every edit: the picture may show a real person) and a size
 * derived from the picture. The job is then followed through GET /generations/{id}; the edited
 * PNG is kept as a new artifact; its AI label follows the host setting ASSISTANT_MEDIA_AI_LABEL
 * (off by default, owner decision O5), so the UI promises no label.
 */

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const CODE = /^[a-z][a-z0-9_]{0,63}$/;
// Same as the port v2 prompt cap (src/application/ports/media_generation.py PROMPT_CHARS).
export const PROMPT_CHARS = 6000;
export const MAX_REFERENCES = 10;
export const EDIT_MEDIA = Object.freeze(["image/png", "image/jpeg", "image/webp"]);
export const SIZE_STEP = 64;
export const MIN_SIDE = 256;
export const MAX_SIDE = 1024;
export const POLL_MS = 2000;
const TERMINAL = new Set(["succeeded", "failed", "cancelled"]);

export const CONSENT_TEXT = "Tôi có quyền dùng ảnh này và mọi khuôn mặt trong ảnh.";

export const STATE_TEXT = Object.freeze({
  created: "Đã nhận yêu cầu sửa ảnh",
  preparing: "Đang kiểm tra mô tả và ảnh đầu vào",
  running: "Đang sửa ảnh",
  reviewing: "Đang kiểm tra an toàn kết quả",
  publishing: "Đang lưu ảnh đã sửa",
  succeeded: "Đã sửa xong",
  failed: "Sửa ảnh không thành công",
  cancelled: "Đã hủy sửa ảnh",
});

/** Vietnamese text for the codes only the edit path reports; the rest come from api.js ERRORS. */
export const EDIT_ERRORS = Object.freeze({
  edit_reference_limit: "Mô hình ảnh hiện tại không nhận nhiều ảnh tham chiếu đến vậy.",
  edit_mask_invalid: "Mặt nạ phải là PNG cùng kích thước với ảnh gốc và có vùng trắng để sửa.",
  edit_capability_missing: "Máy chủ chưa bật sửa ảnh (cần ASSISTANT_IMAGE_EDIT=1 và mô hình FLUX).",
  edit_prompt_required: "Hãy mô tả cần sửa gì trong ảnh.",
  edit_prompt_too_long: `Mô tả dài quá ${PROMPT_CHARS} ký tự.`,
  edit_consent_required: "Cần xác nhận quyền dùng ảnh trước khi sửa.",
  edit_size_unknown: "Không đọc được ảnh gốc để sửa; hãy thử lại sau ít giây.",
  edit_artifact_invalid: "Ảnh này không sửa được (chỉ PNG, JPEG hoặc WEBP đã lưu).",
});

/** The /status image_edit block as {available, maxReferences, model}, or null when absent or malformed. */
export function editCapability(status) {
  const block = status && typeof status === "object" ? status.image_edit : null;
  if (!block || typeof block !== "object" || block.available !== true) return null;
  const limit = Number.isInteger(block.max_references) ? block.max_references : 1;
  return {
    available: true,
    maxReferences: Math.max(1, Math.min(MAX_REFERENCES, limit)),
    model: typeof block.model === "string" ? block.model.slice(0, 64) : "",
  };
}

/** Whether the artifact can be the first reference of an edit under this capability. */
export function canEdit(artifact, capability) {
  return Boolean(capability?.available)
    && Boolean(artifact) && typeof artifact === "object"
    && typeof artifact.id === "string" && UUID.test(artifact.id)
    && EDIT_MEDIA.includes(artifact.media_type);
}

const UPLOAD_MEDIA = Object.freeze({ png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg", webp: "image/webp" });

/**
 * A kept upload of a user message as an editable picture, or null when it was not kept or is not one.
 * `kind` "files" says which store holds it: the edit job accepts both, the preview route needs to know.
 */
export function uploadPicture(file) {
  const name = typeof file?.name === "string" ? file.name : "";
  const media = UPLOAD_MEDIA[name.slice(name.lastIndexOf(".") + 1).toLowerCase()];
  const id = typeof file?.fileId === "string" ? file.fileId.toLowerCase() : "";
  if (!media || !UUID.test(id)) return null;
  return { id, name, media_type: media, size: Number.isInteger(file.size) ? file.size : 0, kind: "files" };
}

/**
 * The answer that shows an edited picture: the message that holds the source, or for a picture the
 * owner attached, the answer after it on the visible path. Null when there is no answer yet.
 */
export function editTarget(path, messageId) {
  const index = (path || []).findIndex((message) => message.id === messageId);
  if (index < 0) return null;
  return path.slice(index).find((message) => message.role === "assistant")?.id || null;
}

/**
 * The preview's {width, height}, waiting while the server previews another file (preview_busy).
 * Null when the picture cannot be read: a guessed size would give an edit of the wrong shape.
 */
export async function previewSize(load, sleep, tries = 8) {
  for (let left = tries; left > 0; left -= 1) {
    try {
      const view = await load();
      return view?.width > 0 && view?.height > 0 ? { width: view.width, height: view.height } : null;
    } catch (error) {
      if (error?.code !== "preview_busy" || left === 1) return null;
      await sleep(POLL_MS);
    }
  }
  return null;
}

/** Fit the picture into 256..1024 per side, keeping the aspect ratio, in multiples of 64. */
export function editSize(width, height) {
  if (!Number.isFinite(width) || !Number.isFinite(height) || width <= 0 || height <= 0) return { width: 512, height: 512 };
  const scale = Math.min(1, MAX_SIDE / Math.max(width, height));
  const fit = (value) => Math.max(MIN_SIDE, Math.min(MAX_SIDE, Math.floor((value * scale) / SIZE_STEP) * SIZE_STEP));
  return { width: fit(width), height: fit(height) };
}

/**
 * The POST /generations body of one edit, or {error} with an EDIT_ERRORS code.
 * `references` are artifact ids, the edited picture first; `mask` is an optional PNG artifact id.
 */
export function editRequest({ prompt, references, mask = null, width, height, consent, capability }) {
  if (!capability?.available) return { error: "edit_capability_missing" };
  const text = typeof prompt === "string" ? prompt.trim() : "";
  if (!text) return { error: "edit_prompt_required" };
  if (text.length > PROMPT_CHARS) return { error: "edit_prompt_too_long" };
  if (consent !== true) return { error: "edit_consent_required" };
  const ids = Array.isArray(references) ? references : [];
  if (!ids.length || ids.some((id) => typeof id !== "string" || !UUID.test(id)) || new Set(ids).size !== ids.length) return { error: "edit_artifact_invalid" };
  if (ids.length > capability.maxReferences) return { error: "edit_reference_limit" };
  if (mask !== null && (typeof mask !== "string" || !UUID.test(mask) || ids.includes(mask))) return { error: "edit_artifact_invalid" };
  const size = editSize(width, height);
  const inputs = ids.map((id) => ({ artifact_id: id, role: "reference" }));
  if (mask) inputs.push({ artifact_id: mask, role: "mask" });
  return { body: { kind: "image_edit", prompt: text, width: size.width, height: size.height, inputs, consent: true } };
}

/** A bounded view of one edit job row: {state, text, done, artifactId, name, size, code}. */
export function editJobView(row) {
  const state = row && typeof row === "object" && Object.hasOwn(STATE_TEXT, row.state) ? row.state : null;
  if (!state) return { state: null, text: "Không đọc được trạng thái sửa ảnh", done: true, artifactId: null, name: null, size: 0, code: "generation_failed" };
  const code = state === "failed" && typeof row.error?.code === "string" && CODE.test(row.error.code) ? row.error.code : (state === "failed" ? "generation_failed" : null);
  const artifactId = state === "succeeded" && typeof row.artifact_id === "string" && UUID.test(row.artifact_id) ? row.artifact_id : null;
  const name = artifactId && typeof row.name === "string" && row.name.length <= 200 && row.name.toLowerCase().endsWith(".png") ? row.name : (artifactId ? "anh-sua.png" : null);
  const size = artifactId && Number.isInteger(row.bytes) && row.bytes > 0 ? row.bytes : 0;
  return { state, text: STATE_TEXT[state], done: TERMINAL.has(state), artifactId, name, size, code };
}

/** Text for an edit failure code: the edit table first, then the shared table, then a generic line. */
export function editErrorText(code, shared = {}) {
  if (typeof code !== "string") return EDIT_ERRORS.edit_artifact_invalid;
  return EDIT_ERRORS[code] || shared[code] || "Sửa ảnh không thành công.";
}

/**
 * Start one edit and follow it until a terminal state; resolves the final view.
 * `client` is {post(path, body), get(path)}; `sleep(ms)` waits; `onState(view)` sees each step.
 * `signal` (AbortSignal) cancels the job on the server and stops following it.
 */
export async function runEdit(client, body, { sleep, onState, signal, maxPolls = 600 } = {}) {
  const started = await client.post("/generations", body);
  const id = typeof started?.id === "string" && UUID.test(started.id) ? started.id : null;
  if (!id) return { state: "failed", text: STATE_TEXT.failed, done: true, artifactId: null, name: null, size: 0, code: "generation_failed" };
  let view = editJobView(started);
  onState?.(view);
  for (let poll = 0; !view.done && poll < maxPolls; poll += 1) {
    if (signal?.aborted) {
      await client.post(`/generations/${id}/cancel`, {}).catch(() => null);
      return { state: "cancelled", text: STATE_TEXT.cancelled, done: true, artifactId: null, name: null, size: 0, code: null };
    }
    await sleep(POLL_MS);
    view = editJobView(await client.get(`/generations/${id}`));
    onState?.(view);
  }
  if (!view.done) return { state: "failed", text: STATE_TEXT.failed, done: true, artifactId: null, name: null, size: 0, code: "generation_timeout" };
  return view;
}
