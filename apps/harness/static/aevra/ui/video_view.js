/** The video form and the live line of a video message (ADR-227 §17); texts and rules live in video_job.js. */
import { API, ERRORS, describe, uploadAttachment } from "../api.js";
import { CONSENT_TEXT, EDIT_MEDIA, PROMPT_CHARS } from "../image_edit.js";
import { safeUploadName } from "../limits.js";
import { HOST_ONLY_TEXT, MAX_PICTURE_BYTES, MUSIC_CHARS, VIDEO_ERRORS, VIDEO_TOOL, clipMinutes, clipShots, firstFramePictures, longestClip, sizeLabel, videoErrorText, videoLine } from "../video_job.js";
import { h, icon } from "./dom.js";

const NO_PICTURE = "";
const PLAIN_HINT = "Ví dụ: con mèo vàng chạy trên bãi biển lúc hoàng hôn, máy quay đi theo";
const TALK_HINT = "Ví dụ: gia đình 5 người gồm bố, mẹ, con trai, con gái và bà bàn chuyện đi chơi cuối tuần. Bạn cũng có thể tự viết lời, mỗi dòng một câu: Bố: Cuối tuần này mình đi đâu nhỉ?";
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
 * pictureId, lengthHint, soundHint}); a length the server cannot make is cut, and the form says so. `pictures` are
 * {id, name} rows and `upload(file)` resolves one more or throws Error(text).
 * The consent box exists only while a picture is chosen, and another picture needs a new tick.
 * `measure(picture)` resolves its {width, height} or null: the frame then stands like the picture, unless
 * the user chose one.
 */
export function videoForm({ capability, values = {}, pictures = [], upload = null, measure = null, local = true, error = null }) {
  const listed = [...pictures];
  const sizes = capability.sizes;
  const speaking = capability.talk;
  const wanted = sizes.findIndex((size) => (values.width ? size.width === values.width && size.height === values.height
    : typeof values.portrait === "boolean" && (size.height > size.width) === values.portrait));
  const longest = longestClip(capability);
  // The length asked for, kept while a picture or the maximum allows only a shorter one.
  let wished = Math.max(1, values.wished || values.seconds || capability.seconds);
  let hint = values.lengthHint || null;
  let uploading = false;
  let framed = values.framed ?? wanted >= 0;

  const prompt = h("textarea", { rows: 4, maxlength: PROMPT_CHARS, autofocus: true, placeholder: PLAIN_HINT, value: values.prompt || "" });
  const size = h("select", { name: "video-size", value: String(Math.max(0, wanted)), on: { change: () => { framed = true; } } }, sizes.map((item, index) => option(String(index), sizeLabel(item), index === Math.max(0, wanted))));
  const length = h("select", { name: "video-seconds", on: { change: () => { wished = Number(length.value); hint = null; showLength(); } } });
  const lengthNote = h("p", { class: "note", role: "status" });
  const picture = h("select", { name: "video-picture", on: { change: () => { consent.checked = false; showConsent(); fitLength(); frameLikePicture(); } } });
  const talk = h("input", { type: "checkbox", name: "video-talk", checked: Boolean(speaking?.available && values.talk), disabled: !speaking?.available, on: { change: () => showTalk() } });
  const talkNote = h("p", { class: "muted" });
  const music = h("input", { type: "checkbox", name: "video-music", checked: Boolean(capability.music && values.music), on: { change: () => { musicField.hidden = !music.checked; } } });
  const musicKind = h("input", { type: "text", name: "video-music-kind", maxlength: MUSIC_CHARS, placeholder: "Ví dụ: piano nhẹ nhàng. Để trống thì Aevra tự chọn cho hợp cảnh", value: values.musicKind || "" });
  const musicField = h("label", { class: "field", hidden: !music.checked }, h("span", { text: "Loại nhạc nền (không lời)" }), musicKind);
  const effects = h("input", { type: "checkbox", name: "video-effects", checked: Boolean(capability.effects && values.effects !== false), on: { change: () => { effectsField.hidden = !effects.checked; } } });
  const effectsKind = h("input", { type: "text", name: "video-effects-kind", maxlength: MUSIC_CHARS, placeholder: "Ví dụ: sóng vỗ rì rào. Để trống thì Aevra tự chọn cho hợp cảnh", value: values.effectsKind || "" });
  const effectsField = h("label", { class: "field", hidden: !effects.checked }, h("span", { text: "Loại tiếng động (khớp với hình trong video)" }), effectsKind);
  const waiting = h("p", { class: "muted" });
  const consent = h("input", { type: "checkbox", name: "video-consent" });
  const consentRow = h("label", { class: "checkbox-row" }, consent, h("span", { text: CONSENT_TEXT }));
  const note = h("p", { class: "note", role: "status", text: error || "", hidden: !error });
  const fileInput = h("input", { type: "file", accept: PICTURE_ACCEPT, hidden: true });
  const uploadButton = h("button", { type: "button", class: "secondary", text: "Tải ảnh lên", on: { click: () => fileInput.click() } });

  const lengthField = h("label", { class: "field" }, h("span", { text: "Độ dài" }), length);
  const pictureField = h("label", { class: "field" }, h("span", { text: "Ảnh mở đầu (không bắt buộc)" }), picture);
  const uploadRow = upload ? h("div", { class: "button-row" }, uploadButton, fileInput) : null;

  function showConsent() {
    consentRow.hidden = talk.checked || picture.value === NO_PICTURE;
  }

  /** Offer the lengths this clip can have; the wished one comes back when the picture is removed. */
  function fitLength() {
    const limit = longestClip(capability, picture.value !== NO_PICTURE);
    const seconds = Math.min(limit, wished);
    length.replaceChildren(...Array.from({ length: limit }, (_, index) => option(String(index + 1), `${index + 1} giây`, index + 1 === seconds)));
    length.value = String(seconds);
    showLength();
  }

  /** What the chosen length means: how it was limited, how it is filmed and how long chat stops. */
  function showLength() {
    const seconds = Number(length.value);
    const shots = clipShots(capability, seconds);
    const byPicture = picture.value !== NO_PICTURE && longest > capability.seconds;
    const lines = talk.checked ? [] : [
      hint,
      byPicture ? `Video bắt đầu từ ảnh của bạn dài tối đa ${capability.seconds} giây. Bỏ ảnh mở đầu thì được tới ${longest} giây.`
        : wished > longest ? `Độ dài bạn muốn vượt mức tối đa của video không lời là ${longest} giây, nên ở đây đang chọn ${longest} giây.` : null,
      shots > 1 ? `Video gồm ${shots} cảnh quay nối nhau: cùng một nơi, cùng ánh sáng, nhưng góc máy đổi sau mỗi cảnh, không phải một cảnh quay liền.` : null,
    ].filter(Boolean);
    lengthNote.textContent = lines.join(" ");
    lengthNote.hidden = lines.length === 0;
    waiting.textContent = talk.checked
      ? `Bạn được đọc lời thoại trước khi duyệt. Chat dừng tối đa ${speaking.minutes} phút trong lúc quay, đoạn ngắn thì ít hơn.`
      : shots > 1 ? `Aevra cần vài phút vẽ ảnh cho từng cảnh rồi mới hiện thẻ duyệt. Sau khi bạn duyệt, chat dừng tối đa ${clipMinutes(capability, seconds)} phút trong lúc tạo, đoạn ngắn thì ít hơn.`
        : `Video chỉ được tạo sau khi bạn duyệt thẻ của nó, và chat dừng tối đa ${clipMinutes(capability, seconds)} phút trong lúc tạo.`;
  }

  /** A spoken clip takes its length from its lines and draws its own people, so both fields go away. */
  function showTalk() {
    for (const field of [lengthField, pictureField, uploadRow]) if (field) field.hidden = talk.checked;
    prompt.placeholder = talk.checked ? TALK_HINT : PLAIN_HINT;
    talkNote.textContent = !speaking?.available ? videoErrorText(speaking?.reason ?? "video_unavailable")
      : talk.checked ? `Aevra viết lời, đọc bằng nhiều giọng nam và nữ, và thêm phụ đề; tối đa ${speaking.people} người, ${speaking.lines} câu. ${speaking.lips ? "Miệng nhân vật cử động theo lời nói, trừ đoạn thoại quá dài." : "Miệng nhân vật có cử động nhưng không khớp từng chữ."} Độ dài theo số câu, thường tối đa khoảng 40 giây.`
        : `Người trong video nói thành tiếng, mỗi người một giọng. Không chọn thì ${capability.music || capability.effects ? "không ai nói" : "video không có tiếng"}.`;
    showLength();
    showConsent();
    // The opening picture is not used by a spoken clip, so it does not shape its frame either.
    if (talk.checked && !framed) size.value = "0";
    else frameLikePicture();
  }

  function showPictures(chosen) {
    picture.replaceChildren(option(NO_PICTURE, "Không dùng ảnh", chosen === NO_PICTURE), ...listed.map((item) => option(item.id, item.name, item.id === chosen)));
    picture.value = chosen;
    consent.checked = false;
    showConsent();
    fitLength();
    frameLikePicture();
  }

  /** A tall picture in a wide frame loses its top and bottom. */
  async function frameLikePicture() {
    const chosen = listed.find((item) => item.id === picture.value);
    if (!chosen || framed || !measure || talk.checked) return;
    const real = await measure(chosen).catch(() => null);
    if (!real || framed || talk.checked || picture.value !== chosen.id || real.width === real.height) return;
    const place = sizes.findIndex((item) => (item.height > item.width) === (real.height > real.width));
    if (place >= 0) size.value = String(place);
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
  showTalk();
  return {
    node: h("div", { class: "edit-image-form video-form" },
      note,
      h("label", { class: "field" }, h("span", { text: "Mô tả video (tiếng Việt hoặc tiếng Anh)" }), prompt),
      speaking ? h("label", { class: "checkbox-row" }, talk, h("span", { text: "Có lời thoại" })) : null,
      speaking ? talkNote : null,
      capability.effects ? h("label", { class: "checkbox-row" }, effects, h("span", { text: "Có tiếng động" })) : null,
      capability.effects ? effectsField : null,
      capability.effects && values.soundHint ? h("p", { class: "note", role: "status", text: values.soundHint }) : null,
      capability.music ? h("label", { class: "checkbox-row" }, music, h("span", { text: "Có nhạc nền" })) : null,
      capability.music ? musicField : null,
      h("div", { class: "video-form-row" },
        h("label", { class: "field" }, h("span", { text: "Khung hình" }), size),
        lengthField),
      lengthNote,
      pictureField,
      uploadRow,
      consentRow,
      waiting,
      local ? null : h("p", { class: "note", text: HOST_ONLY_TEXT })),
    read() {
      const chosen = sizes[Number(size.value)] || {};
      const silent = !talk.checked;
      return {
        prompt: prompt.value,
        width: chosen.width,
        height: chosen.height,
        framed,
        seconds: Number(length.value),
        talk: talk.checked,
        music: music.checked,
        musicKind: musicKind.value,
        effects: effects.checked,
        effectsKind: effectsKind.value,
        pictureId: silent && picture.value !== NO_PICTURE ? picture.value : null,
        picture: silent ? listed.find((item) => item.id === picture.value) || null : null,
        pictures: [...listed],
        consent: consent.checked,
        uploading: silent && uploading,
        // For a form that opens again after an error.
        ...(wished === Number(length.value) ? {} : { wished }),
        ...(hint ? { lengthHint: hint } : {}),
      };
    },
  };
}

function button(act, text, onClick, extra = {}) {
  return h("button", { type: "button", class: "secondary", text, dataset: { act }, on: { click: onClick }, ...extra });
}

/** The lines of a spoken clip and who reads them, for the owner to read before the approval. */
export function scriptView(script) {
  return h("div", { class: "video-script" },
    script.title ? h("strong", { text: script.title }) : null,
    h("ul", {}, script.lines.map((line) => h("li", {}, h("b", { text: `${line.name}: ` }), h("span", { text: line.text })))),
    script.people.length ? h("small", { class: "muted", text: `Giọng đọc: ${script.people.map((person) => `${person.name} (${person.voice})`).join(", ")}` }) : null);
}

/** The live line of a video message, or null for other messages and once the clip is in the answer. */
export function videoCard(message, { local = true, blocked = false, onReview, onCancel, onRetry, onCheck }) {
  const record = message.video;
  if (!record) return null;
  const stored = Array.isArray(message.artifacts) && message.artifacts.some((item) => item?.tool === VIDEO_TOOL);
  const line = videoLine(record, { local, stored, shared: ERRORS });
  if (!line) return null;
  const about = [record.width && record.height ? sizeLabel(record) : null, record.talk ? "có lời thoại" : record.seconds ? `${record.seconds} giây` : null, record.shots > 1 ? `${record.shots} cảnh` : null, record.music && record.music !== "failed" ? "có nhạc nền" : null, record.effects === "ready" ? "có tiếng động" : null, record.picture?.name ? `ảnh mở đầu ${record.picture.name}` : null].filter(Boolean).join(" · ");
  const actions = [
    line.review ? button("video-review", "Xem và duyệt", () => onReview(record.gpuJobId), { class: "primary" }) : null,
    line.check ? button("video-check", "Kiểm tra lại", () => onCheck()) : null,
    // The only way to a finished clip that could not join the answer.
    line.download && record.id ? h("a", { class: "button secondary", href: `${API}/generations/${encodeURIComponent(record.id)}/artifact`, download: "", dataset: { act: "video-download" }, text: "Tải video về" }) : null,
    line.retry ? button("video-retry", "Tạo lại", () => onRetry(message.id), { disabled: blocked }) : null,
    line.cancel ? button("video-cancel", "Hủy", () => onCancel(message.id), { class: "danger" }) : null,
  ].filter(Boolean);
  return h("div", { class: `video-job${line.running ? " running" : ""}`, role: "group", "aria-label": "Video đang tạo", dataset: { tone: line.tone, state: record.state } },
    icon("runs"),
    h("div", { class: "video-job-text" },
      h("p", { text: line.text }),
      line.hostOnly ? h("p", { class: "note", text: HOST_ONLY_TEXT }) : null,
      about ? h("small", { class: "muted", text: about }) : null,
      record.script ? scriptView(record.script) : null),
    actions.length ? h("div", { class: "video-job-actions" }, actions) : null);
}
