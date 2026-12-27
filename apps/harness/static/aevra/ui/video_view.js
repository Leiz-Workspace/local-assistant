/** The video form and the live line of a video message (ADR-227 §17); texts and rules live in video_job.js. */
import { ERRORS, describe, uploadAttachment } from "../api.js";
import { CONSENT_TEXT, EDIT_MEDIA, PROMPT_CHARS } from "../image_edit.js";
import { safeUploadName } from "../limits.js";
import { HOST_ONLY_TEXT, MAX_PICTURE_BYTES, VIDEO_ERRORS, VIDEO_TOOL, firstFramePictures, sizeLabel, videoLine } from "../video_job.js";
import { h, icon } from "./dom.js";

const NO_PICTURE = "";
const PICTURE_ACCEPT = ".png,.jpg,.jpeg,.webp,image/png,image/jpeg,image/webp";

function option(value, text, selected) {
  return h("option", { value, text, selected });
}

/** Keep one picture file on the server for the first frame: a {id, name, file} row, or Error(text). */
export async function uploadFirstFrame(file, signal, send = uploadAttachment) {
  if (!EDIT_MEDIA.includes(file.type) || file.size > MAX_PICTURE_BYTES) throw new Error(VIDEO_ERRORS.video_picture_invalid);
  const name = safeUploadName(file.name, file.type);
  let result;
  try {
    result = await send(file, name, { signal });
  } catch (error) {
    throw new Error(describe(error));
  }
  const [picture] = firstFramePictures([], [{ name: result.name || name, content: result.content, size: result.size, fileId: result.file_id }]);
  if (!picture) throw new Error("Máy chủ không giữ lại được ảnh này nên không dùng làm ảnh mở đầu được.");
  return picture;
}

/**
 * The form of one clip: {node, read}. `values` prefills it ({prompt, seconds, portrait, width, height,
 * pictureId}), `pictures` are {id, name} rows and `upload(file)` resolves one more or throws Error(text).
 * The consent box exists only while a picture is chosen, and another picture needs a new tick.
 */
export function videoForm({ capability, values = {}, pictures = [], upload = null, local = true, error = null }) {
  const listed = [...pictures];
  const sizes = capability.sizes;
  const wanted = sizes.findIndex((size) => (values.width ? size.width === values.width && size.height === values.height
    : typeof values.portrait === "boolean" && (size.height > size.width) === values.portrait));
  const seconds = Math.min(capability.seconds, Math.max(1, values.seconds || capability.seconds));
  let uploading = false;

  const prompt = h("textarea", { rows: 4, maxlength: PROMPT_CHARS, autofocus: true, placeholder: "Ví dụ: con mèo vàng chạy trên bãi biển lúc hoàng hôn, máy quay đi theo", value: values.prompt || "" });
  const size = h("select", { name: "video-size", value: String(Math.max(0, wanted)) }, sizes.map((item, index) => option(String(index), sizeLabel(item), index === Math.max(0, wanted))));
  const length = h("select", { name: "video-seconds", value: String(seconds) }, Array.from({ length: capability.seconds }, (_, index) => option(String(index + 1), `${index + 1} giây`, index + 1 === seconds)));
  const picture = h("select", { name: "video-picture", on: { change: () => { consent.checked = false; showConsent(); } } });
  const consent = h("input", { type: "checkbox", name: "video-consent" });
  const consentRow = h("label", { class: "checkbox-row" }, consent, h("span", { text: CONSENT_TEXT }));
  const note = h("p", { class: "note", role: "status", text: error || "", hidden: !error });
  const fileInput = h("input", { type: "file", accept: PICTURE_ACCEPT, hidden: true });
  const uploadButton = h("button", { type: "button", class: "secondary", text: "Tải ảnh lên", on: { click: () => fileInput.click() } });

  function showConsent() {
    consentRow.hidden = picture.value === NO_PICTURE;
  }

  function showPictures(chosen) {
    picture.replaceChildren(option(NO_PICTURE, "Không dùng ảnh", chosen === NO_PICTURE), ...listed.map((item) => option(item.id, item.name, item.id === chosen)));
    picture.value = chosen;
    consent.checked = false;
    showConsent();
  }

  function say(text) {
    note.textContent = text;
    note.hidden = !text;
  }

  fileInput.addEventListener("change", async () => {
    const [file] = fileInput.files || [];
    fileInput.value = "";
    if (!file || uploading) return;
    uploading = true;
    uploadButton.disabled = true;
    say("Đang tải ảnh lên và đọc ảnh, có thể mất nửa phút…");
    try {
      const added = await upload(file);
      if (!listed.some((item) => item.id === added.id)) listed.unshift(added);
      showPictures(added.id);
      say("");
    } catch (failure) {
      say(failure.message);
    } finally {
      uploading = false;
      uploadButton.disabled = false;
    }
  });

  showPictures(listed.some((item) => item.id === values.pictureId) ? values.pictureId : NO_PICTURE);
  return {
    node: h("div", { class: "edit-image-form video-form" },
      note,
      h("label", { class: "field" }, h("span", { text: "Mô tả video (tiếng Việt hoặc tiếng Anh)" }), prompt),
      h("div", { class: "video-form-row" },
        h("label", { class: "field" }, h("span", { text: "Khung hình" }), size),
        h("label", { class: "field" }, h("span", { text: "Độ dài" }), length)),
      h("label", { class: "field" }, h("span", { text: "Ảnh mở đầu (không bắt buộc)" }), picture),
      upload ? h("div", { class: "button-row" }, uploadButton, fileInput) : null,
      consentRow,
      h("p", { class: "muted", text: `Video chỉ được tạo sau khi bạn duyệt thẻ của nó, và chat dừng tối đa ${capability.minutes} phút trong lúc tạo.` }),
      local ? null : h("p", { class: "note", text: HOST_ONLY_TEXT })),
    read() {
      const chosen = sizes[Number(size.value)] || {};
      return {
        prompt: prompt.value,
        width: chosen.width,
        height: chosen.height,
        seconds: Number(length.value),
        pictureId: picture.value === NO_PICTURE ? null : picture.value,
        picture: listed.find((item) => item.id === picture.value) || null,
        pictures: [...listed],
        consent: consent.checked,
        uploading,
      };
    },
  };
}

function button(act, text, onClick, extra = {}) {
  return h("button", { type: "button", class: "secondary", text, dataset: { act }, on: { click: onClick }, ...extra });
}

/** The live line of a video message, or null for other messages and once the clip is in the answer. */
export function videoCard(message, { local = true, blocked = false, onReview, onCancel, onRetry, onCheck }) {
  const record = message.video;
  if (!record) return null;
  const stored = Array.isArray(message.artifacts) && message.artifacts.some((item) => item?.tool === VIDEO_TOOL);
  const line = videoLine(record, { local, stored, shared: ERRORS });
  if (!line) return null;
  const about = [record.width && record.height ? sizeLabel(record) : null, record.seconds ? `${record.seconds} giây` : null, record.picture?.name ? `ảnh mở đầu ${record.picture.name}` : null].filter(Boolean).join(" · ");
  const actions = [
    line.review ? button("video-review", "Xem và duyệt", () => onReview(record.gpuJobId), { class: "primary" }) : null,
    line.check ? button("video-check", "Kiểm tra lại", () => onCheck()) : null,
    line.retry ? button("video-retry", "Tạo lại", () => onRetry(message.id), { disabled: blocked }) : null,
    line.cancel ? button("video-cancel", "Hủy", () => onCancel(message.id), { class: "danger" }) : null,
  ].filter(Boolean);
  return h("div", { class: `video-job${line.running ? " running" : ""}`, role: "group", "aria-label": "Video đang tạo", dataset: { tone: line.tone, state: record.state } },
    icon("runs"),
    h("div", { class: "video-job-text" },
      h("p", { text: line.text }),
      line.hostOnly ? h("p", { class: "note", text: HOST_ONLY_TEXT }) : null,
      about ? h("small", { class: "muted", text: about }) : null),
    actions.length ? h("div", { class: "video-job-actions" }, actions) : null);
}
