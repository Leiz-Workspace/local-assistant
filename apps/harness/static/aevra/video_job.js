/**
 * Video from a description (ADR-227 §17): the /video command, the chip for plain requests, the
 * request body, the live line of one job and its poller. No DOM access, so Node tests can import it.
 *
 * /status carries a video block only while ASSISTANT_VIDEO_GENERATION_ENABLED=1; without it the page
 * offers nothing. A clip is one POST /generations of kind video. Its row then names a GPU job, whose
 * approval card (gpu_jobs.js) the owner answers on the host itself; chat stops while the host works.
 * The finished MP4 is a stored artifact kept with the message, like every other file of an answer.
 */
import { PANEL_ERRORS } from "./codes.js";
import { GPU_ERRORS } from "./gpu_jobs.js";
import { EDIT_MEDIA, PROMPT_CHARS, uploadPicture } from "./image_edit.js";
import { normalizeArtifact } from "./tools.js";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const CODE = /^[a-z][a-z0-9_]{0,63}$/;
// The tool name the server stores with a clip (KIND_LIMITS video).
export const VIDEO_TOOL = "video.generate";
// The server's cap for a first frame (MAX_FIRST_FRAME_BYTES).
export const MAX_PICTURE_BYTES = 20 * 1024 * 1024;
export const MAX_PICTURES = 8;
export const MUSIC_CHARS = 200;
export const VIDEO_JOBS_KEY = "aevra-video-jobs";
const MAX_FOLLOWED = 16;
// The longest length a message can name (CLIP_SCHEMA of the server); the form cuts it to what can be made.
const MAX_NAMED_SECONDS = 3600;

const DONE = new Set(["succeeded", "failed", "cancelled", "lost"]);
export const STATE_TEXT = Object.freeze({
  created: "Đang chờ tới lượt…",
  preparing: "Đang kiểm tra mô tả…",
  awaiting_approval: "Chờ bạn duyệt để bắt đầu tạo video.",
  waiting_gpu: "Đã duyệt. Đang chờ tới lượt dùng GPU…",
  running: "Đang tạo video. Chat tạm dừng tới khi xong.",
  reviewing: "Đang kiểm tra video trước khi lưu…",
  publishing: "Đang lưu video…",
  succeeded: "Đã tạo xong video.",
  failed: "Không tạo được video.",
  cancelled: "Đã hủy tạo video.",
  lost: "Không còn theo dõi được video này.",
});
const PHASE_TEXT = Object.freeze({
  first_frame: "Đang vẽ khung hình đầu tiên…",
  scenes: "Đang viết lời, đọc giọng và vẽ nhân vật…",
  music: "Đang làm nhạc nền…",
  effects: "Đã quay xong. Đang làm tiếng động khớp với hình; chat chạy lại sau một đến hai phút…",
  muxing: "Đang ghép các khung hình thành tệp MP4…",
});
export const HOST_ONLY_TEXT = "Thẻ duyệt chỉ mở được trên chính máy chạy Aevra. Hãy mở Aevra trên máy đó và duyệt trong vòng 5 phút.";

/** Texts of this flow, or plainer ones than the shared tables; the rest come from those tables. */
export const VIDEO_ERRORS = Object.freeze({
  // Reasons only /status reports.
  video_generation_disabled: "Máy chủ chưa bật tạo video.",
  video_model_unknown: "Cấu hình trên máy chủ chọn một mô hình video không có.",
  video_config_invalid: "Cấu hình tạo video trên máy chủ không hợp lệ.",
  video_weights_missing: "Máy chủ thiếu tệp mô hình video, hoặc ổ chứa mô hình chưa được gắn.",
  video_worker_missing: "Máy chủ thiếu chương trình chạy mô hình video.",
  video_mux_unavailable: "Máy chủ thiếu công cụ ghép khung hình thành MP4.",
  uv_missing: "Máy chủ thiếu công cụ uv để chạy mô hình video.",
  media_safety_disabled: "Máy chủ chưa bật bước kiểm tra an toàn (ASSISTANT_MEDIA_SAFETY=1) nên chưa tạo video được.",
  generation_capability_unavailable: "Tạo video chưa sẵn sàng trên máy chủ này.",
  // Spoken clips (ADR-235).
  dialogue_video_disabled: "Máy chủ chưa bật video có lời thoại.",
  dialogue_pictures_unavailable: "Video có lời thoại cần phần sửa ảnh, mà máy chủ chưa bật.",
  dialogue_voice_unavailable: "Máy chủ chưa sẵn sàng phần giọng đọc nên chưa làm được video có lời thoại.",
  dialogue_script_failed: "Chưa viết được kịch bản cho video này; hãy thử lại hoặc mô tả rõ hơn ai nói gì.",
  dialogue_too_long: "Đoạn thoại dài quá mức làm được trong một video; hãy bớt câu hoặc rút ngắn câu.",
  dialogue_too_many_lines: "Đoạn thoại có quá nhiều câu; hãy bớt xuống tối đa 12 câu.",
  dialogue_line_too_long: "Có câu thoại quá dài; hãy tách nó thành các câu ngắn hơn, mỗi câu tối đa 160 ký tự.",
  dialogue_voice_busy: "Phần giọng nói đang được dùng; hãy đóng nó rồi thử lại.",
  dialogue_voice_failed: "Không đọc được lời thoại thành tiếng; không có gì được lưu.",
  dialogue_voice_invalid: "Không đọc được lời thoại thành tiếng; không có gì được lưu.",
  dialogue_voice_timeout: "Đọc lời thoại quá thời gian cho phép; không có gì được lưu.",
  clip_music_unavailable: "Phần làm nhạc trên máy chủ chưa sẵn sàng; hãy bỏ chọn “Có nhạc nền” rồi thử lại.",
  clip_music_too_long: "Loại nhạc nền chỉ ghi được tối đa 200 ký tự.",
  clip_effects_unavailable: "Phần làm tiếng động trên máy chủ chưa sẵn sàng; hãy bỏ chọn “Có tiếng động” rồi thử lại.",
  clip_effects_too_long: "Loại tiếng động chỉ ghi được tối đa 200 ký tự.",
  // Checks this page makes before it asks the server.
  video_unavailable: "Tạo video chưa sẵn sàng trên máy chủ này.",
  video_prompt_required: "Hãy mô tả video cần tạo.",
  video_prompt_too_long: `Mô tả dài quá ${PROMPT_CHARS} ký tự.`,
  video_options_invalid: "Khung hình hoặc độ dài đã chọn không dùng được trên máy chủ này.",
  video_picture_pending: "Ảnh mở đầu chưa tải xong nên đã bỏ; hãy tải lại ảnh.",
  video_picture_invalid: "Ảnh mở đầu phải là ảnh PNG, JPEG hoặc WEBP, nặng tối đa 20 MB.",
  media_consent_required: "Cần đánh dấu bạn có quyền dùng ảnh và khuôn mặt trong ảnh trước khi tạo video từ ảnh.",
  video_busy: "Máy đang tạo một video hoặc ảnh khác, hoặc giọng nói đang dùng GPU; hãy thử lại sau.",
  video_exclusive_required: "Chưa giải phóng được GPU cho video nên video chưa chạy; hãy thử lại sau.",
  worker_failed: "Chương trình tạo video gặp lỗi và đã dừng; không có gì được lưu.",
  media_mux_cancelled: "Việc ghép video đã bị dừng; không có gì được lưu.",
  media_mux_timeout: "Ghép video quá thời gian cho phép; không có gì được lưu.",
  media_mux_unavailable: "Máy chủ thiếu công cụ ghép khung hình thành MP4.",
  media_disk_insufficient: "Ổ đĩa của máy chủ còn quá ít chỗ trống nên không tạo video.",
  media_workdir_unavailable: "Máy chủ không dùng được thư mục làm việc của video.",
  media_output_too_large: "Video tạo ra vượt dung lượng cho phép nên không lưu.",
  invalid_request: "Máy chủ không nhận yêu cầu tạo video này; hãy thử lại với mô tả hoặc độ dài khác.",
  // How the job ended.
  approval_rejected: "Bạn đã từ chối thẻ duyệt nên video không được tạo.",
  approval_expired: "Thẻ duyệt đã hết hạn sau 5 phút nên video không được tạo.",
  gpu_jobs_closed: "Aevra đã tắt giữa chừng nên video bị hủy.",
  generation_busy: "Model bận quá lâu nên video chưa được tạo; hãy thử lại sau.",
  generation_not_found: "Máy chủ không còn giữ việc tạo video này, có thể vì đã khởi động lại. Hãy tạo lại.",
  generation_failed: "Tạo video không thành công; hãy thử lại.",
  gpu_job_failed: "Việc tạo video gặp lỗi trên GPU; không có gì được lưu.",
});

/** Vietnamese text for one code of this flow; `shared` is api.js ERRORS. The code of an unknown one stays visible. */
export function videoErrorText(code, shared = {}) {
  if (typeof code !== "string" || !CODE.test(code)) return VIDEO_ERRORS.generation_failed;
  for (const table of [VIDEO_ERRORS, GPU_ERRORS, PANEL_ERRORS, shared]) if (Object.hasOwn(table, code)) return table[code];
  return `Tạo video không thành công (mã ${code}).`;
}

const whole = (value, max) => Number.isInteger(value) && value >= 1 && value <= max;

/** The /status video block, or null when the server has none (then the page shows nothing about video). */
export function videoCapability(status) {
  const block = status && typeof status === "object" ? status.video : null;
  if (!block || typeof block !== "object" || Array.isArray(block)) return null;
  const sizes = (Array.isArray(block.sizes) ? block.sizes : [])
    .filter((size) => Array.isArray(size) && size.length === 2 && size.every((side) => whole(side, 4096)))
    .map(([width, height]) => ({ width, height }));
  const usable = sizes.length > 0 && whole(block.seconds, 60) && whole(block.fps, 60);
  const available = block.available === true && usable;
  return {
    available,
    reason: available ? null : (typeof block.reason === "string" && CODE.test(block.reason) && block.reason !== "configured" ? block.reason : "video_unavailable"),
    sizes,
    seconds: usable ? block.seconds : 0,
    fps: usable ? block.fps : 0,
    minutes: whole(block.minutes, 120) ? block.minutes : 13,
    talk: available ? talkCapability(block.dialogue) : null,
    music: available && block.music === true,
    effects: available && block.effects === true,
    ...(available ? longCapability(block) : {}),
  };
}

/** {long: {seconds, minutes}} when the server can join several shots into one silent clip, else {}. */
function longCapability({ seconds, long }) {
  if (!long || typeof long !== "object" || !whole(long.seconds, 60) || long.seconds <= seconds || !whole(long.minutes, 120)) return {};
  return { long: { seconds: long.seconds, minutes: long.minutes } };
}

/** The longest silent clip; one that starts from a picture stays within a single shot. */
export const longestClip = (capability, withPicture = false) => (!withPicture && capability.long ? capability.long.seconds : capability.seconds);

/** How many shots a silent clip of this length is filmed as. */
export const clipShots = (capability, seconds) => Math.max(1, Math.ceil(seconds / capability.seconds));

/** The longest time chat may stop for a silent clip of this length. */
export const clipMinutes = (capability, seconds) => (capability.long && seconds > capability.seconds ? capability.long.minutes : capability.minutes);

/** The spoken clip part of the video block: {available, reason, people, lines, lips, minutes}, or null without one. */
function talkCapability(block) {
  if (!block || typeof block !== "object" || Array.isArray(block)) return null;
  const available = block.available === true && whole(block.people, 12) && whole(block.lines, 60);
  return {
    available,
    reason: available ? null : (typeof block.reason === "string" && CODE.test(block.reason) && block.reason !== "configured" ? block.reason : "video_unavailable"),
    people: available ? block.people : 0,
    lines: available ? block.lines : 0,
    lips: available && block.lips === true,
    minutes: whole(block.minutes, 120) ? block.minutes : 45,
  };
}

/** "Ngang (832×480)" for one offered size. */
export function sizeLabel({ width, height }) {
  return `${width > height ? "Ngang" : width < height ? "Dọc" : "Vuông"} (${width}×${height})`;
}

/** The description after /video ("" when it is alone), or null when the text is not that command. */
export function videoCommand(text) {
  const match = /^\/video(?:\s+([\s\S]*))?$/i.exec(typeof text === "string" ? text.trim() : "");
  return match ? (match[1] || "").trim() : null;
}

/** The slash menu entry, or null without the capability; a server that cannot make one now says why. */
export function videoSlashCommand(capability) {
  if (!capability) return null;
  return {
    key: "video",
    name: "video",
    label: "/video <mô tả>",
    description: capability.available ? `Tạo một video ngắn, tối đa ${longestClip(capability)} giây` : videoErrorText(capability.reason),
    icon: "runs",
    disabled: !capability.available,
    reason: capability.available ? null : videoErrorText(capability.reason),
    action: { type: "video" },
  };
}

// --- a length named in plain text --------------------------------------------------------------------
const NUMBER = "\\d{1,3}(?:[.,]\\d{1,2})?";
const SECOND_WORDS = "giây|giay|s|secs?|seconds?";
const MINUTE_WORDS = "phút|phut|minutes?|mins?";
const LENGTH = new RegExp(`(?<![\\p{L}\\p{N}_])(?<!\\d[.,])(${NUMBER})[\\s-]{0,2}(?:(${MINUTE_WORDS})|${SECOND_WORDS})(?![\\p{L}\\p{N}_])`, "iu");

/** The first plain number with a time unit, in whole seconds, or null. It may also be a time of the story. */
export function namedSeconds(text) {
  const match = typeof text === "string" ? LENGTH.exec(text.normalize("NFC")) : null;
  const seconds = match ? Math.round(Number(match[1].replace(",", ".")) * (match[2] ? 60 : 1)) : 0;
  return seconds >= 1 ? Math.min(seconds, MAX_NAMED_SECONDS) : null;
}

const LENGTH_FROM_NUMBER = "Aevra chưa đọc kỹ được mô tả nên lấy độ dài từ con số trong đó. Hãy kiểm tra lại ô Độ dài.";
const LENGTH_UNSURE = "Mô tả có nhắc tới thời gian nhưng Aevra chưa chắc đó là độ dài video. Hãy kiểm tra lại ô Độ dài.";

/** The line that asks the user to check the length, or null when the text names none but `seconds`. */
export function lengthHint(text, seconds) {
  const named = namedSeconds(text);
  return named === null || named === seconds ? null : LENGTH_UNSURE;
}

// --- "tạo cho tôi video ..." in a plain sentence ---------------------------------------------------
// The verb must open a sentence, after polite words only, and the clip must be its object, so "cách
// tạo video", "tìm video", "tóm tắt video" and "sửa video" never match. WISH reads the draft without
// diacritics; every other rule compares diacritics when the draft has some ("chùa" is not "chưa").
export const MAX_WISH_CHARS = 2000;
const strip = (text) => text.normalize("NFD").replace(/\p{M}/gu, "").replace(/đ/g, "d").replace(/Đ/g, "D");
const WHO = "(?:toi|minh|em|anh|chi|ban|to|tui|bon minh|chung toi|chung minh|aevra|me|us)";
const LEAD = `(?:chao|hi|hello|hey|a|oi|hay|lam on|vui long|xin|nho|giup|ho|gium|dum|cho|muon|can|co the|ok|okay|roi|gio|bay gio|tiep theo|please|pls|can you|could you|would you|i want(?: you)? to|i need(?: you)? to|i'd like(?: you)? to|let's|${WHO})`;
const VERB = "(?:tao|lam|dung|render|create|make|generate|produce)";
const FILL = `(?:cho(?:\\s+[^\\s,.;:]+){1,3}\\s+(?:mot|1)|giup|ho|gium|dum|cho|ngay|luon|thu|mot|1|cai|chiec|doan|ban|nhanh|ngan|moi|a|an|one|new|short|quick|\\d{1,3}[ -]?(?:s|giay|seconds?|phut|minutes?)|${WHO})`;
const CLIP = "(?:video clip|video|clip|doan phim|phim ngan|phim hoat hinh)";
const EDGE = "(?![\\p{L}\\p{N}_])";
const START = "(?<![\\p{L}\\p{N}_])";
const WISH = new RegExp(`(?<=^|[.!?;:,\\n])[\\s"'-]*(?:${LEAD}[\\s,!]+)*(${VERB})(?:\\s+${FILL}){0,7}\\s+${CLIP}${EDGE}`, "u");
// "tôi làm video ở công ty": a person telling what they do, unless it is "giúp tôi", "nhờ em", "I want to".
const SAYS_SO = new RegExp(`(?:^|\\s)(?<!(?:giup|ho|gium|dum|nho|cho|muon|can|want|need|like|you) )(?:toi|minh|tui|to|anh|chi|em)\\s+${VERB}\\s`, "u");

/** One rule in two forms: with diacritics, and for a draft typed without any. */
function rule(source, plain = strip(source)) {
  return { marked: new RegExp(source, "iu"), plain: new RegExp(plain, "iu") };
}
// What may not follow the clip: a thing named after video, a clip that exists already, a finished one.
const NOT_A_CLIP = rule(`^[- ]?(?:call|conference|meeting|chat|player|element|tag|component|editor|creator|maker|upload|uploader|downloader|api|app|game|card|driver|codec|streaming|playlist|path|art|board|họp|này|nọ|kia|ấy|đó|đấy|vừa rồi|ở trên|đính kèm|của (?:tôi|mình|em|tớ)|xong|rồi|chưa|thì|bị|tốn|mất)${EDGE}`,
  `^[- ]?(?:(?:call|conference|meeting|chat|player|element|tag|component|editor|creator|maker|upload|uploader|downloader|api|app|game|card|driver|codec|streaming|playlist|path|art|board|nay|dinh kem|vua roi|xong)${EDGE}|(?:roi|chua|do|kia|ay)[\\s?.!]*$)`);
// "làm video ngắn lại", "make a clip shorter": a change to a clip.
const CHANGE = rule(`^ (?:cho )?(?:ngắn|dài|nhanh|chậm|nhỏ|to|sáng|tối|rõ|nét|rõ nét|đẹp|mượt|nhẹ) (?:lại|hơn|đi|lên)${EDGE}|^ (?:shorter|longer|faster|slower|louder|quieter|brighter|darker|smaller|bigger|clearer|better)${EDGE}`);
const FROM_CLIP = rule(`${START}(?:từ|from|cắt|ghép|nối|sửa|chỉnh|tóm tắt)(?: [^\\s,.;:]+){0,4} (?:video|clip|mp4|mov|mkv|avi|webm|youtube|đoạn phim)${EDGE}|\\.(?:mp4|mov|mkv|avi|webm)${EDGE}|https?:`);
const QUESTION = rule(`${START}(?:thế nào|ra sao|làm sao|là gì|bao lâu|bao nhiêu|ở đâu|tại sao|vì sao|phải không|những gì|có (?:khó|dễ|lâu|tốn|đắt)|(?:phần mềm|công cụ|ứng dụng|app|web|model|mô hình) (?:gì|nào))${EDGE}`);
const OTHER_TASK = rule(`${START}(?:tóm tắt|dịch|viết|giải thích|phân tích|tìm|sửa|kiểm tra|nghĩa|summari[sz]e|translate|explain|write|search|find|fix)${EDGE}`);
const POLITE_END = rule(`[\\s,]*${START}(?:(?:có )?(?:được|dc|đc|dk)(?: (?:không|ko|k|hông|chứ|chưa))?|nhé|nha|nhe|đi|với|giúp (?:tôi|mình|em)(?: với)?|giùm|please|pls|thanks|cảm ơn)[\\s?!.]*$`,
  `[\\s,]*${START}(?:(?:co )?(?:duoc|dc|dk)(?: (?:khong|ko|k|hong|chu|chua))?|nhe|nha|giup (?:toi|minh|em)|please|pls|thanks|cam on)[\\s?!.]*$`);
const NO_END = rule(`${START}(?:không|ko|hông)[\\s?.!]*$`);
const SUBJECT = rule(`${START}(?:về|cảnh|quay|of|about|showing)${EDGE}`);
const TALL = rule(`${START}(?:video|clip|phim|khổ|khung|khung hình|màn hình|định dạng) dọc${EDGE}|9:16|${START}vertical${EDGE}`);
const WIDE = rule(`${START}(?:video|clip|phim|khổ|khung|khung hình|màn hình|định dạng) ngang${EDGE}|16:9|${START}landscape${EDGE}`);
// Words between the clip and its subject that say nothing about the picture.
const OPENING = new RegExp(`^(?:ngắn|mới|dài|khoảng|${NUMBER} ?(?:${SECOND_WORDS}|${MINUTE_WORDS})|nói về|về|about|of)(?![\\p{L}\\p{N}])[\\s:,.–-]*`, "iu");

/**
 * What a plain sentence asks to film: {prompt, seconds, portrait} for the form, or null when it does
 * not clearly ask for a new clip. Only a chip is offered for it; the sentence itself is never changed.
 */
export function videoWish(text) {
  if (typeof text !== "string") return null;
  const draft = text.trim().normalize("NFC").replace(/[\u2018\u2019]/g, "'");
  if (!draft || draft.length > MAX_WISH_CHARS || draft.startsWith("/")) return null;
  const folded = strip(draft).toLowerCase();
  // One character for one character, so a position means the same in both.
  if (folded.length !== draft.length) return null;
  const match = WISH.exec(folded);
  if (!match) return null;
  const plain = strip(draft) === draft;
  const has = (pair, value) => pair[plain ? "plain" : "marked"].test(value);
  const end = match.index + match[0].length;
  const asked = draft.slice(match.index, end).toLowerCase();
  const rest = draft.slice(end);
  const stop = /[.!?\n](?=\s|$)/u.exec(rest);
  const sentence = stop ? rest.slice(0, stop.index + 1) : rest;
  // "Đừng" (don't) and "dùng" (use) read like "dựng" (put together).
  if (match[1] === "dung" && (plain || !/(?<!\p{L})dựng(?!\p{L})/u.test(asked))) return null;
  const lead = draft.slice(0, match.index).trim();
  if (has(OTHER_TASK, lead) || [NOT_A_CLIP, CHANGE, FROM_CLIP, QUESTION].some((pair) => has(pair, sentence))) return null;
  const forMe = /(?<!\p{L})(?:(?:cho|giup|ho|gium|dum|nho) (?:toi|minh|em|anh|chi|tui|chung|ban)|me|us)(?!\p{L})/u.test(match[0]);
  const ended = has(POLITE_END, sentence);
  if (SAYS_SO.test(match[0]) && !ended) return null;
  const bare = sentence.replace(/[?!.\s]+$/u, "");
  if (has(NO_END, sentence) || bare !== sentence.trimEnd() && sentence.trimEnd().endsWith("?")) {
    // A question stays one, unless it politely asks for a clip for them or about something.
    const polite = ended || /(?<!\p{L})(?:co the|can you|could you|would you|please)(?!\p{L})/u.test(match[0]);
    if (!forMe && !(polite && has(SUBJECT, sentence))) return null;
  }
  let about = rest.trim().replace(/^[\s:,.–-]+/u, "");
  for (const pair of [POLITE_END, NO_END]) about = about.replace(pair[plain ? "plain" : "marked"], "");
  about = about.replace(/[\s?]+$/u, "");
  const said = about;
  while (OPENING.test(about)) about = about.replace(OPENING, "");
  return {
    // Words before the request may describe the clip too, so the whole draft is kept then.
    prompt: lead ? draft : about,
    // Only a number next to the request is its length; any other one may be a time of the story.
    seconds: namedSeconds(asked) ?? namedSeconds(said.slice(0, said.length - about.length)),
    portrait: has(TALL, draft) ? true : has(WIDE, draft) ? false : null,
  };
}

// --- a sent message that may ask for a clip ---------------------------------------------------------
export const WISH_CHARS = 2000;
const CLIP_WORDS = /(?<![\p{L}\p{N}_])(?:video|clip|phim|ảnh động|anh dong|(?:chuyển|cử) động|(?:chuyen|cu) dong|động đậy|dong day|animat(?:e|ed|ion)|hoạt hình|hoat hinh)(?![\p{L}\p{N}_])/iu;

/** Whether a message speaks of clips at all; only then the server is asked what it wants. */
export function mentionsClip(text) {
  return typeof text === "string" && !text.trim().startsWith("/") && CLIP_WORDS.test(text.normalize("NFC"));
}

const SOUND_WORDS = /(?<![\p{L}\p{N}_])(?:tiếng|tieng|âm|am thanh|nhạc|nhac|ồn|câm|cam|lặng|lang|sounds?|audio|noises?|silent|silence|muted?|music)(?![\p{L}\p{N}_])/iu;

/** Whether a description speaks of sound at all; the server then reads what it wants to hear. */
export const mentionsSound = (text) => typeof text === "string" && SOUND_WORDS.test(text.normalize("NFC"));

/** The form values of the server's reading, or null when the message asks for no clip. */
export function clipWish(answer) {
  const wish = answer && typeof answer === "object" ? answer.clip : null;
  if (!wish || typeof wish !== "object" || typeof wish.prompt !== "string") return null;
  return {
    prompt: wish.prompt,
    seconds: whole(wish.seconds, MAX_NAMED_SECONDS) ? wish.seconds : null,
    portrait: typeof wish.portrait === "boolean" ? wish.portrait : null,
    fromPicture: wish.from_picture === true,
    talk: wish.talk === true,
    music: typeof wish.music === "string",
    musicKind: spoken(wish.music, MUSIC_CHARS) || "",
    // A clip has the sounds of its place unless the message wants none.
    effects: wish.effects !== null,
    effectsKind: spoken(wish.effects, MUSIC_CHARS) || "",
    soundsSaid: typeof wish.sounds_said === "boolean" ? wish.sounds_said : null,
  };
}

/** Shown by the sound settings when the text speaks of sound and nobody could read what it wants. */
export const SOUND_UNREAD = "Aevra chưa kịp đọc ý bạn về âm thanh. Hãy xem lại các mục tiếng động và nhạc trước khi gửi.";

// The server's reading of a scene is at most 1200 characters, so a longer description would lose words.
const SCENE_CHARS = 1000;

/**
 * The settings of the clip an edited question already has, newest answer first; {} without one. The kind
 * of its sounds belongs to the old scene, so only whether it had any stays.
 */
export function earlierClip(clips) {
  const last = clips.at(-1);
  if (!last) return {};
  const scored = clips.find((clip) => clip.music);
  return { talk: clips.some((clip) => clip.talk), music: Boolean(scored), musicKind: scored?.musicKind, effects: last.effects !== false, seconds: last.seconds, width: last.width, height: last.height };
}

/**
 * The form values after the server read `text`, or null when it belongs in the chat. `wish` is
 * clipWish(), null without an answer. `command` is the description of a /video command: it always opens
 * the form. `earlier` holds the settings to keep where the new text names none.
 */
export function readClipValues({ text, wish, command = null, earlier = {} }) {
  const said = command ?? text.trim();
  const soundHint = mentionsSound(said) && (wish?.soundsSaid ?? null) === null ? SOUND_UNREAD : null;
  if (!wish) return command === null ? null : { ...earlier, prompt: said, seconds: namedSeconds(said) ?? earlier.seconds, lengthHint: namedSeconds(said) === null ? null : LENGTH_FROM_NUMBER, soundHint };
  const talk = wish.talk || earlier.talk === true;
  const seconds = wish.seconds ?? earlier.seconds ?? null;
  const { soundsSaid, ...values } = wish;
  return {
    ...earlier,
    ...values,
    // The server read only the start of a long message; a spoken clip needs every line of it.
    prompt: talk || (command !== null && (!wish.prompt || said.length > SCENE_CHARS)) ? said : wish.prompt,
    talk,
    seconds,
    music: wish.music || earlier.music === true,
    musicKind: wish.musicKind || earlier.musicKind || "",
    effects: wish.effects && (earlier.effects !== false || soundsSaid === true),
    ...(wish.portrait === null ? {} : { width: null, height: null }),
    lengthHint: wish.seconds === null ? lengthHint(said, seconds) : null,
    soundHint,
  };
}

// --- the form's data -------------------------------------------------------------------------------

/**
 * The pictures a clip can start from, newest first: this draft's attachments, then what the branch
 * holds. Each is {id, name, file}; `file` is the draft attachment it came from, if any.
 */
export function firstFramePictures(path, attachments = []) {
  const found = [];
  const add = (picture, file = null) => {
    if (!picture || found.length >= MAX_PICTURES || found.some((item) => item.id === picture.id)) return;
    if (!UUID.test(picture.id) || !EDIT_MEDIA.includes(picture.media_type) || picture.size > MAX_PICTURE_BYTES) return;
    found.push({ id: picture.id, name: picture.name, file, ...(picture.kind ? { kind: picture.kind } : {}) });
  };
  for (const file of attachments || []) add(uploadPicture(file), file);
  for (const message of [...(path || [])].reverse()) {
    for (const artifact of [...(Array.isArray(message.artifacts) ? message.artifacts : [])].reverse()) add(artifact);
    for (const file of [...(message.attachments || [])].reverse()) add(uploadPicture(file));
  }
  return found;
}

/** The POST /generations body of one clip, or {error}; `pictureId` is the optional first frame. */
export function videoRequest({ prompt, width, height, seconds, pictureId = null, consent = false, talk = false, music = false, musicKind = "", effects = false, effectsKind = "", capability }) {
  if (!capability?.available) return { error: capability?.reason || "video_unavailable" };
  const text = typeof prompt === "string" ? prompt.trim() : "";
  if (!text) return { error: "video_prompt_required" };
  // The server counts characters, not UTF-16 units.
  if ([...text].length > PROMPT_CHARS) return { error: "video_prompt_too_long" };
  if (!capability.sizes.some((size) => size.width === width && size.height === height)) return { error: "video_options_invalid" };
  if (music && !capability.music) return { error: "clip_music_unavailable" };
  if (effects && !capability.effects) return { error: "clip_effects_unavailable" };
  const [tune, noises] = [musicKind, effectsKind].map((kind) => (typeof kind === "string" ? kind.trim() : ""));
  if (music && [...tune].length > MUSIC_CHARS) return { error: "clip_music_too_long" };
  if (effects && [...noises].length > MUSIC_CHARS) return { error: "clip_effects_too_long" };
  const sound = { ...(music ? { music: tune } : {}), ...(effects ? { effects: noises } : {}) };
  // A spoken clip is as long as its lines, and its pictures are drawn, so it takes neither.
  if (talk) return capability.talk?.available ? { body: { kind: "dialogue", prompt: text, width, height, ...sound } } : { error: capability.talk?.reason || "dialogue_video_disabled" };
  if (!whole(seconds, longestClip(capability))) return { error: "video_options_invalid" };
  if (pictureId !== null && seconds > longestClip(capability, true)) return { error: "video_picture_too_long" };
  const body = { kind: "video", prompt: text, width, height, seconds, fps: capability.fps, ...sound };
  if (pictureId === null) return { body };
  if (typeof pictureId !== "string" || !UUID.test(pictureId)) return { error: "video_picture_invalid" };
  if (consent !== true) return { error: "media_consent_required" };
  return { body: { ...body, inputs: [{ artifact_id: pictureId, role: "first_frame" }], consent: true } };
}

// --- one job ---------------------------------------------------------------------------------------

export const LOST = Object.freeze({ state: "lost", code: "generation_not_found", phase: null, gpuJobId: null, cancelRequested: false, artifact: null });

const MAX_SCRIPT_LINES = 24;
const spoken = (value, max) => (typeof value === "string" && value.trim() ? value.trim().slice(0, max) : null);

/** The script of a spoken clip as the server wrote it: {title, people, lines}, or null. */
export function videoScript(value) {
  if (!value || typeof value !== "object" || !Array.isArray(value.lines) || !Array.isArray(value.people)) return null;
  const lines = value.lines.slice(0, MAX_SCRIPT_LINES).map((line) => ({ name: spoken(line?.name, 60), text: spoken(line?.text, 400) })).filter((line) => line.name && line.text);
  const people = value.people.slice(0, 12).map((person) => ({ name: spoken(person?.name, 60), voice: spoken(person?.voice, 60) })).filter((person) => person.name && person.voice);
  return lines.length ? { title: spoken(value.title, 160) || "", people, lines } : null;
}

/** A bounded view of one generation row; null when it is not a readable video row. */
export function videoJobView(row) {
  if (!row || typeof row !== "object" || !Object.hasOwn(STATE_TEXT, row.state) || row.state === "lost") return null;
  const code = typeof row.error?.code === "string" && CODE.test(row.error.code) ? row.error.code : null;
  const artifact = row.state === "succeeded"
    ? normalizeArtifact({ id: row.artifact_id, name: row.name, media_type: row.mime_type, size: row.bytes, tool: VIDEO_TOOL })
    : null;
  const { phase, step, total } = row.progress ?? {};
  return {
    state: row.state,
    code: row.state === "failed" ? code || "generation_failed" : row.state === "cancelled" ? code : null,
    phase: Object.hasOwn(PHASE_TEXT, phase ?? "") ? phase : null,
    // The opening pictures of a clip of several shots are counted.
    ...(row.kind !== "dialogue" && phase === "first_frame" && total > 1 && whole(total, 24) && whole(step, total) ? { step, total } : {}),
    gpuJobId: UUID.test(row.gpu_job_id ?? "") ? row.gpu_job_id : null,
    cancelRequested: row.cancel_requested === true,
    artifact,
    ...(row.music === "ready" || row.music === "failed" ? { music: row.music } : {}),
    ...(row.effects === "ready" || row.effects === "failed" ? { effects: row.effects } : {}),
    ...(row.kind === "dialogue" ? { talk: true, script: videoScript(row.script), length: whole(Math.round(Number(row.details?.duration_seconds)), 120) ? Math.round(row.details.duration_seconds) : null } : {}),
  };
}

export const videoDone = (record) => DONE.has(record?.state);

/**
 * Put a job view onto its message. A finished clip joins the message's artifacts, where the player and
 * the download button pick it up, and the answer gets one sentence of text so later turns know of it.
 */
export function applyVideo(message, view, attach) {
  if (!message.video) return false;
  const { artifact = null, ...fields } = view;
  message.video = { ...message.video, unreachable: false, ...fields };
  if (view.state === "succeeded" && artifact && attach(message, artifact)) {
    const { seconds, width, height, talk, script, length, music, effects } = message.video;
    const long = talk ? length : seconds;
    if (!message.content) {
      message.content = `Đã tạo xong video${talk ? " có lời thoại" : ""}${long ? ` dài ${long} giây` : ""}${width && height ? `, khung ${width}×${height}` : ""}.`;
      // The licence of the music model asks for this credit.
      if (music === "ready") message.content += " Nhạc nền được tạo bằng ACE Music.";
      if (music === "failed") message.content += " Video không có nhạc nền vì lần này không làm được nhạc.";
      // So does the licence of the sound model.
      if (effects === "ready") message.content += " Tiếng động được tạo bằng HunyuanVideo-Foley.";
      if (effects === "failed") message.content += " Video không có tiếng động vì lần này không làm được tiếng.";
      if (talk && script) message.content += `\n\nLời thoại:\n\n${script.lines.map((line) => `- ${line.name}: ${line.text}`).join("\n")}`;
    }
  }
  return true;
}

/**
 * The live line of one video message: {text, tone, running, review, hostOnly, cancel, retry, check}, or
 * null once the clip is in the answer. `local` is whether this browser runs on the host itself.
 */
export function videoLine(record, { local = true, stored = false, shared = {} } = {}) {
  if (!record || !Object.hasOwn(STATE_TEXT, record.state)) return null;
  const line = { text: STATE_TEXT[record.state], tone: "running", running: true, review: false, hostOnly: false, cancel: false, retry: false, check: false };
  if (videoDone(record)) {
    if (record.state === "succeeded" && stored) return null;
    Object.assign(line, { running: false, retry: true, tone: record.state === "cancelled" ? "muted" : "error" });
    if (record.state === "succeeded") line.text = "Video đã xong nhưng không gắn được vào hội thoại này. Hãy tải nó ở mục Runs / Jobs.";
    else if (record.state === "cancelled") line.text = Object.hasOwn(VIDEO_ERRORS, record.code ?? "") ? VIDEO_ERRORS[record.code] : STATE_TEXT.cancelled;
    else line.text = `${STATE_TEXT[record.state]} ${videoErrorText(record.code, shared)}`;
    return line;
  }
  line.cancel = !record.cancelRequested;
  if (record.unreachable) return { ...line, text: "Mất liên lạc với máy chủ nên chưa biết video tới đâu.", tone: "error", running: false, check: true };
  if (record.cancelRequested) return { ...line, text: "Đang hủy. Nếu máy đang tạo video, chat chỉ chạy lại sau ít phút." };
  // The last phase stays on the job after filming; from then on the state says what happens.
  const phased = record.phase && !["reviewing", "publishing"].includes(record.state);
  if (phased) line.text = PHASE_TEXT[record.talk && record.phase === "first_frame" ? "scenes" : record.phase];
  else if (record.talk && record.state === "preparing") line.text = PHASE_TEXT.scenes;
  else if (record.shots > 1 && record.state === "preparing") line.text = `Đang kiểm tra mô tả và chia thành ${record.shots} cảnh quay…`;
  if (record.phase === "first_frame" && !record.talk && record.total > 1) line.text = `Đang vẽ ảnh mở đầu cho cảnh ${record.step} trên ${record.total}…`;
  if (record.state === "awaiting_approval") {
    line.text = record.talk
      ? `Hãy đọc lời thoại bên dưới rồi duyệt để quay. Thẻ duyệt ghi rõ chat dừng tối đa bao lâu.`
      : record.shots > 1 ? `${STATE_TEXT.awaiting_approval} Thẻ duyệt ghi rõ chat dừng tối đa bao lâu.`
        : `${STATE_TEXT.awaiting_approval} Chat sẽ dừng tối đa ${record.minutes || 13} phút.`;
    if (record.music === "failed") line.text += " Lần này không làm được nhạc nền, nên video sẽ không có nhạc; nếu muốn có nhạc, hãy hủy rồi tạo lại.";
    line.running = false;
    line.review = local && Boolean(record.gpuJobId);
    line.hostOnly = !local;
  }
  return line;
}

/** Whether this browser runs on the host: the server answers approval cards only on loopback (tailnet.py). */
export function onHost(hostname) {
  return hostname === "localhost" || hostname === "[::1]" || /^127(?:\.\d{1,3}){3}$/.test(hostname || "");
}

// --- following jobs --------------------------------------------------------------------------------

const FIRST_POLL_MS = 2000;
export const MAX_POLL_MS = 10000;
export const MAX_ERROR_POLL_MS = 60000;
// After this many failed reads in a row, about a minute, the line says the server is out of reach.
export const LOST_CONTACT_ERRORS = 4;

/** The next delay: 2 s after any change, then slower while nothing changes. */
export function nextVideoPoll(previous, changed) {
  return changed || !previous ? FIRST_POLL_MS : Math.min(MAX_POLL_MS, Math.round(previous * 1.5));
}

/**
 * Follow video jobs until they end, across reloads: the open jobs are kept in `storage` and resumed by
 * resume(). `apply(ref, view)` writes a view onto the message and resolves false when it is gone.
 * `client` is {get, post}; `asleep()` is true while no session exists, when nothing is asked.
 */
export function createVideoTracker({ client, apply, storage, setTimer, clearTimer, asleep = () => false }) {
  const jobs = new Map();

  function saved() {
    try {
      const rows = JSON.parse(storage.getItem(VIDEO_JOBS_KEY) || "[]");
      return (Array.isArray(rows) ? rows : []).filter((row) => UUID.test(row?.jobId ?? "") && typeof row.conversationId === "string" && typeof row.messageId === "string");
    } catch {
      return [];
    }
  }

  function save(rows) {
    try {
      if (rows.length) storage.setItem(VIDEO_JOBS_KEY, JSON.stringify(rows.slice(-MAX_FOLLOWED)));
      else storage.removeItem(VIDEO_JOBS_KEY);
    } catch { /* without storage the open conversation still resumes its own jobs */ }
  }

  function drop(item) {
    clearTimer(item.timer);
    item.timer = 0;
    jobs.delete(item.messageId);
    save(saved().filter((row) => row.messageId !== item.messageId));
  }

  function schedule(item, delay) {
    if (jobs.get(item.messageId) !== item) return;
    clearTimer(item.timer);
    item.delay = delay;
    item.timer = setTimer(() => { item.timer = 0; poll(item); }, delay);
  }

  /** Write one view; the job is forgotten when it ended or its message is gone. Resolves whether it goes on. */
  async function settle(item, view) {
    const shown = item.cancelling && !videoDone(view) ? { ...view, cancelRequested: true } : view;
    const key = JSON.stringify(shown);
    const changed = key !== item.key;
    if (changed) {
      if (await apply(item, shown) === false) {
        drop(item);
        return { open: false, changed };
      }
      // Set only now: a view that could not be stored is written again at the next poll.
      item.key = key;
    }
    if (videoDone(shown)) drop(item);
    return { open: !videoDone(shown), changed };
  }

  async function poll(item) {
    if (item.busy || jobs.get(item.messageId) !== item || asleep()) return;
    item.busy = true;
    let delay = null;
    try {
      const view = await client.get(`/generations/${item.jobId}`).then(videoJobView, (error) => {
        if (error?.status === 404) return LOST;
        throw error;
      });
      if (!view) throw new Error("generation_row_invalid");
      item.errors = 0;
      const { open, changed } = await settle(item, view);
      if (open) delay = nextVideoPoll(item.delay, changed);
    } catch (error) {
      // A lost session has its own screen; wake() goes on after it.
      if (error?.code === "session_required") return;
      item.errors += 1;
      delay = Math.min(MAX_ERROR_POLL_MS, FIRST_POLL_MS * 2 ** item.errors);
      if (item.errors === LOST_CONTACT_ERRORS) {
        item.key = "";
        await Promise.resolve(apply(item, { unreachable: true })).catch(() => {});
      }
    } finally {
      item.busy = false;
      if (delay !== null) schedule(item, delay);
    }
  }

  function follow({ conversationId, messageId, jobId }) {
    if (!UUID.test(jobId ?? "") || jobs.has(messageId)) return;
    const item = { conversationId, messageId, jobId, key: "", delay: 0, errors: 0, timer: 0, busy: false, cancelling: false };
    jobs.set(messageId, item);
    save([...saved().filter((row) => row.messageId !== messageId), { conversationId, messageId, jobId }]);
    schedule(item, 0);
  }

  return {
    follow,
    follows: (jobId) => [...jobs.values()].some((item) => item.jobId === jobId),
    /** Follow what an earlier page of this browser was following. */
    resume: () => saved().forEach(follow),
    /** Ask again now: after a decision, when the page is shown again or the server is back. */
    wake() {
      for (const item of jobs.values()) {
        item.errors = 0;
        if (!item.busy) schedule(item, 0);
      }
    },
    /**
     * Cancel one job. The server answers only when it is final, after minutes when the host was already
     * working, so the line shows "Đang hủy" meanwhile and polling goes on.
     */
    async cancel(messageId) {
      const item = jobs.get(messageId);
      if (!item || item.cancelling) return;
      item.cancelling = true;
      await apply(item, { cancelRequested: true });
      try {
        const view = videoJobView(await client.post(`/generations/${item.jobId}/cancel`, {}));
        if (view && jobs.get(messageId) === item) await settle(item, view);
      } catch (error) {
        item.cancelling = false;
        item.key = "";
        if (jobs.get(messageId) === item && !item.busy) schedule(item, 0);
        // The row shows cancel_requested when the request did arrive.
        await apply(item, { cancelRequested: false });
        throw error;
      }
    },
  };
}
