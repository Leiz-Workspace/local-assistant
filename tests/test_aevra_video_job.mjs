// Browser side of video generation (ADR-227 §17): capability, /video, the chip for plain sentences,
// the request body, texts of every code, the live line and the poller. Run: node --test tests/test_aevra_video_job.mjs
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";

import "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const {
  HOST_ONLY_TEXT, LOST, LOST_CONTACT_ERRORS, MAX_ERROR_POLL_MS, MAX_PICTURE_BYTES, MAX_POLL_MS, STATE_TEXT, VIDEO_JOBS_KEY,
  applyVideo, createVideoTracker, firstFramePictures, nextVideoPoll, onHost, sizeLabel, videoCapability, videoCommand,
  videoErrorText, videoJobView, videoLine, videoRequest, videoSlashCommand, videoWish, clipWish, mentionsClip, mentionsSound, SOUND_UNREAD, videoScript,
  clipMinutes, clipShots, earlierClip, lengthHint, longestClip, namedSeconds, readClipValues,
} = await import(`${AEVRA}/video_job.js`);
const { ERRORS } = await import(`${AEVRA}/api.js`);
const { MAX_SLASH_ITEMS, slashItems } = await import(`${AEVRA}/slash.js`);
const { TOOL_NAMES, attachEdited } = await import(`${AEVRA}/tools.js`);

const uuid = (n) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
const JOB = uuid(1);
const GPU_JOB = uuid(2);
const CLIP = uuid(3);
const PICTURE = uuid(4);
const STATUS = { video: { available: true, reason: "configured", sizes: [[832, 480], [480, 832]], seconds: 5, fps: 16, consent_required: true, minutes: 13 } };
const READY = videoCapability(STATUS);
const VIETNAMESE = /[ăâđêôơưàáảãạ]/u;
const row = (state, extra = {}) => ({ id: JOB, kind: "video", state, ...extra });
const finished = (extra = {}) => row("succeeded", { gpu_job_id: GPU_JOB, artifact_id: CLIP, name: "video-1.mp4", bytes: 2048, mime_type: "video/mp4", ...extra });
const source = (path) => fs.readFileSync(new URL(`../${path}`, import.meta.url), "utf8");

test("no video block in /status means no capability, no command and no menu entry", () => {
  for (const status of [null, {}, { video: null }, { video: [] }, { video: "on" }]) assert.equal(videoCapability(status), null);
  assert.equal(videoSlashCommand(null), null);
  assert.deepEqual(slashItems("/video", {}), []);
});

test("the capability takes sizes, seconds and minutes from the server", () => {
  assert.deepEqual(READY, { available: true, reason: null, sizes: [{ width: 832, height: 480 }, { width: 480, height: 832 }], seconds: 5, fps: 16, minutes: 13, talk: null, music: false, effects: false });
  assert.equal(sizeLabel(READY.sizes[0]), "Ngang (832×480)");
  assert.equal(sizeLabel(READY.sizes[1]), "Dọc (480×832)");
});

test("a server that cannot make a clip now stays unavailable with its reason", () => {
  const off = videoCapability({ video: { available: false, reason: "video_weights_missing", sizes: [], seconds: null, fps: null, minutes: 13 } });
  assert.equal(off.available, false);
  assert.equal(off.reason, "video_weights_missing");
  const entry = videoSlashCommand(off);
  assert.equal(entry.disabled, true);
  assert.match(entry.reason, /ổ chứa mô hình/);
  // Available without a usable size, length or rate is not available.
  for (const bad of [{ sizes: [] }, { sizes: [["832", 480]] }, { seconds: 0 }, { seconds: null }, { fps: null }]) {
    const capability = videoCapability({ video: { ...STATUS.video, ...bad } });
    assert.equal(capability.available, false);
    assert.equal(capability.reason, "video_unavailable");
  }
});

test("/video keeps its description and nothing else is that command", () => {
  assert.equal(videoCommand("/video"), "");
  assert.equal(videoCommand("  /video  con mèo\nchạy "), "con mèo\nchạy");
  assert.equal(videoCommand("/VIDEO con mèo"), "con mèo");
  for (const text of ["/videos a", "/video-call", "video con mèo", "xem /video", "", null, 3]) assert.equal(videoCommand(text), null);
});

test("the slash menu gains one entry and still shows every other command", () => {
  const video = videoSlashCommand(READY);
  assert.deepEqual(slashItems("/vid", { video }).map((item) => item.name), ["video"]);
  const allTools = { enabled: true, tools: Object.fromEntries(TOOL_NAMES.map((name) => [name, true])) };
  const skills = Array.from({ length: 10 }, (_, index) => ({ scope: "user", name: `skill-${index}`, state: "ok" }));
  const without = slashItems("/", { tools: allTools, skills });
  const withVideo = slashItems("/", { tools: allTools, skills, video });
  assert.equal(without.length, MAX_SLASH_ITEMS);
  assert.deepEqual(withVideo.filter((item) => item.key !== "video"), without);
});

const ASKS = [
  ["tạo cho tôi video con mèo chạy trên bãi biển", "con mèo chạy trên bãi biển"],
  ["Tạo video về Hà Nội mùa thu", "Hà Nội mùa thu"],
  ["tao cho toi video con meo", "con meo"],
  ["làm clip về biển", "biển"],
  ["lam clip canh bien", "canh bien"],
  ["Bạn có thể tạo cho tôi một video về mèo được không?", "mèo"],
  ["bạn có thể tạo video về mèo không?", "mèo"],
  ["ban co the tao cho minh video ve meo duoc khong", "ve meo"],
  ["Hãy tạo giúp mình một đoạn video 3 giây cảnh mưa rơi", "cảnh mưa rơi"],
  ["vui lòng làm một video ngắn về hoa đào nhé", "hoa đào"],
  ["Aevra ơi, tạo cho mình cái clip con voi đi", "con voi"],
  ["tôi muốn tạo một video quảng cáo cà phê", "quảng cáo cà phê"],
  ["mình cần làm video giới thiệu quán", "giới thiệu quán"],
  ["nhờ em làm video tuyết rơi", "tuyết rơi"],
  ["dựng cho tôi một video hoạt hình", "hoạt hình"],
  ["Xin chào, tạo cho anh video hoàng hôn", "hoàng hôn"],
  ["tạo cho công ty tôi một video giới thiệu", "giới thiệu"],
  ["tạo video hướng dẫn nấu phở", "hướng dẫn nấu phở"],
  ["can you make me a video of a cat?", "a cat"],
  ["please make a 5-second clip of waves", "waves"],
  ["làm ơn tạo video", ""],
  // Words that read like "chưa", "mất", "thì" or "đi" without diacritics.
  ["tạo video chùa Một Cột", "chùa Một Cột"],
  ["tạo video mặt trời mọc", "mặt trời mọc"],
  ["tạo video thi đấu bóng đá", "thi đấu bóng đá"],
  ["tạo video mèo đi dạo", "mèo đi dạo"],
];

test("a plain request for a clip is recognized with and without diacritics", () => {
  for (const [text, prompt] of ASKS) assert.equal(videoWish(text)?.prompt, prompt, text);
});

test("the wish keeps words before the request and reads the length and the shape", () => {
  const text = "Trời mưa ở Huế. Tạo video cảnh đó";
  assert.equal(videoWish(text).prompt, text);
  assert.equal(videoWish("tạo video 3 giây về mưa").seconds, 3);
  assert.equal(videoWish("tạo video về mưa").seconds, null);
  assert.equal(videoWish("tạo video dọc về mưa").portrait, true);
  assert.equal(videoWish("tạo video về mưa, khổ ngang").portrait, false);
  // "dọc bờ biển" is a place, not a shape.
  assert.equal(videoWish("tạo video người chạy dọc bờ biển").portrait, null);
});

test("the server is asked only about a message that speaks of clips", () => {
  for (const text of ["Làm ảnh này thành video 3 giây", "bien anh nay thanh clip", "Cho ảnh này chuyển động", "cho anh nay cu dong", "animate this photo", "Làm phim ngắn về mưa"]) assert.equal(mentionsClip(text), true, text);
  for (const text of ["Tạo ảnh con mèo", "/video mưa", "", null, "videocall mấy giờ"]) assert.equal(mentionsClip(text), false, String(text));
});

test("the server's reading fills the form, anything else means no clip", () => {
  assert.deepEqual(clipWish({ clip: { prompt: "mưa rơi", seconds: 3, portrait: true, from_picture: true } }), { prompt: "mưa rơi", seconds: 3, portrait: true, fromPicture: true, talk: false, music: false, musicKind: "", effects: true, effectsKind: "", soundsSaid: null });
  assert.equal(clipWish({ clip: { prompt: "Bố: đi thôi", talk: true } }).talk, true);
  assert.deepEqual(clipWish({ clip: { prompt: "", seconds: null, portrait: null, from_picture: false } }), { prompt: "", seconds: null, portrait: null, fromPicture: false, talk: false, music: false, musicKind: "", effects: true, effectsKind: "", soundsSaid: null });
  for (const answer of [null, undefined, {}, { clip: null }, { clip: "x" }, { clip: { seconds: 3 } }]) assert.equal(clipWish(answer), null);
});

test("a sent message is read first and can still go to the chat", () => {
  const app = source("apps/harness/static/aevra/app.js");
  assert.match(app, /if \(!plain && !skill && videoAbility\?\.available && mentionsClip\(text\)\)/);
  assert.match(app, /onPlain: command === null \? \(\) => composer\.sendPlain\(\{ text, attachments \}\) : null/);
  assert.match(app, /else composer\.sendPlain\(\{ text, attachments \}\);/);
  // Stop ends the question, and a draft edited meanwhile is neither sent nor filmed.
  assert.match(app, /else if \(reading\) reading\.abort\("stopped"\);/);
  assert.match(app, /controller\.signal\.reason === "stopped"\) return;[^]*\(activeId\(\) \|\| DRAFT\) !== key\) \{[^]*if \(!holds\(\)\) return;/);
  assert.match(app, /holds = \(\) => composer\.holds\(\{ text, attachments \}\)/);
  assert.match(app, /label: "Gửi như tin nhắn", value: "plain"/);
});

const NOT_ASKS = [
  // Questions about videos.
  "cách tạo video", "làm sao để tạo video?", "làm thế nào để làm video", "lam the nao de lam video", "tạo video thế nào", "tao video the nao",
  "video là gì", "tạo video là gì", "làm video mất bao lâu", "lam video mat bao lau", "tạo video tốn bao nhiêu tiền", "ai tạo video này?", "tạo video có khó không",
  "bạn có thể tạo video không?", "ban co the tao video khong?", "tạo video được không?", "phần mềm tạo video nào tốt", "để tạo video cần gì", "nên làm video hay viết bài?",
  "how to make a video", "how do I create a video?", "can you make a video?",
  // Summaries, translations and searches.
  "tóm tắt video này", "tom tat video nay", "tóm tắt cho tôi video về mèo", "dịch video này sang tiếng Việt", "Dịch sang tiếng Anh: tạo video về mèo", "phân tích video",
  "tìm video về mèo", "tim cho toi clip ca nhac", "tìm cho tôi clip ca nhạc", "cho tôi xem video về mèo", "xem video", "tải clip này về", "download video",
  // Edits of a file that exists.
  "sửa video này", "cắt video", "làm video này ngắn lại", "lam video nay sang hon", "làm video ngắn lại", "làm video đó sáng hơn", "tạo video từ các clip này", "tạo video từ file mp4", "make the video shorter", "make video shorter", "ghép hai clip này",
  // Something else named after video.
  "tạo phụ đề cho video", "tạo kịch bản video", "tạo tiêu đề cho video", "tạo link video", "tạo danh sách video", "tạo video call cho nhóm", "tạo clip-path cho css", "make a video player in React", "create a video upload form", "tạo video game rắn", "tạo file Word về video", "tạo ảnh con mèo", "tạo nhạc cho video", "make videos",
  // Refusals and stories.
  "đừng tạo video", "không cần tạo video", "đừng video nữa", "dùng video này", "dung video nay", "tôi đã làm video hôm qua", "tôi làm video ở công ty truyền thông", "đang làm video", "lam video xong roi",
  // Commands and empty text.
  "/video mèo", "/image tạo video", "", "   ",
];

test("the form is never offered for questions, summaries, edits, searches or other things named video", () => {
  for (const text of NOT_ASKS) assert.equal(videoWish(text), null, text);
  for (const value of [null, undefined, 5, {}]) assert.equal(videoWish(value), null);
  assert.equal(videoWish(`tạo video ${"a ".repeat(1100)}`), null);
});

test("reading a long draft stays fast", () => {
  for (const text of ["xin chào ".repeat(220), "cho tôi một ".repeat(160), `tạo ${"cho a b c 1 ".repeat(150)}`, ",".repeat(2000), "- '".repeat(600), "a ".repeat(1000)]) {
    const start = performance.now();
    videoWish(text);
    assert.ok(performance.now() - start < 200, text.slice(0, 12));
  }
});

test("a text-only clip is sent without inputs or consent", () => {
  const built = videoRequest({ prompt: "  con mèo  ", width: 832, height: 480, seconds: 5, capability: READY });
  assert.deepEqual(built, { body: { kind: "video", prompt: "con mèo", width: 832, height: 480, seconds: 5, fps: 16 } });
});

test("a clip from a picture needs the consent box", () => {
  const asked = { prompt: "mèo", width: 480, height: 832, seconds: 1, pictureId: PICTURE, capability: READY };
  assert.deepEqual(videoRequest(asked), { error: "media_consent_required" });
  assert.deepEqual(videoRequest({ ...asked, consent: "true" }), { error: "media_consent_required" });
  assert.deepEqual(videoRequest({ ...asked, consent: true }).body, { kind: "video", prompt: "mèo", width: 480, height: 832, seconds: 1, fps: 16, inputs: [{ artifact_id: PICTURE, role: "first_frame" }], consent: true });
});

test("a request outside what the server offers is refused before it is sent", () => {
  const asked = { prompt: "mèo", width: 832, height: 480, seconds: 5, capability: READY };
  assert.equal(videoRequest({ ...asked, prompt: "  " }).error, "video_prompt_required");
  assert.ok(videoRequest({ ...asked, prompt: "😀".repeat(6000) }).body);
  assert.equal(videoRequest({ ...asked, prompt: "a".repeat(6001) }).error, "video_prompt_too_long");
  for (const bad of [{ width: 480 }, { width: 1280, height: 720 }, { seconds: 0 }, { seconds: 6 }, { seconds: 2.5 }, { seconds: NaN }]) assert.equal(videoRequest({ ...asked, ...bad }).error, "video_options_invalid");
  assert.equal(videoRequest({ ...asked, pictureId: "x", consent: true }).error, "video_picture_invalid");
  assert.equal(videoRequest({ ...asked, capability: null }).error, "video_unavailable");
  assert.equal(videoRequest({ ...asked, capability: { ...READY, available: false, reason: "uv_missing" } }).error, "uv_missing");
});

test("first-frame pictures come from the draft, then the newest of the conversation", () => {
  const draft = { name: "a.png", content: "x", size: 10, fileId: uuid(10) };
  const path = [
    { role: "user", attachments: [{ name: "cu.jpg", size: 9, fileId: uuid(11) }, { name: "notes.txt", size: 9, fileId: uuid(12) }] },
    { role: "assistant", artifacts: [{ id: uuid(13), name: "ve.png", media_type: "image/png", size: 5 }, { id: CLIP, name: "v.mp4", media_type: "video/mp4", size: 5 }, { id: uuid(14), name: "to.png", media_type: "image/png", size: MAX_PICTURE_BYTES + 1 }] },
    { role: "user", attachments: [draft] },
  ];
  assert.deepEqual(firstFramePictures(path, [draft, { name: "chua-luu.png", size: 1 }]), [
    { id: uuid(10), name: "a.png", file: draft, kind: "files" },
    { id: uuid(13), name: "ve.png", file: null },
    { id: uuid(11), name: "cu.jpg", file: null, kind: "files" },
  ]);
  assert.deepEqual(firstFramePictures(null), []);
});

// Every code the video job, its worker, the shared generation service and the media steps can report.
const PYTHON_CODES = [
  ["src/infrastructure/video_generation.py", /"(video_[a-z_]+|media_[a-z_]+|uv_missing)"/g],
  ["src/infrastructure/long_video.py", /"(video_[a-z_]+|media_[a-z_]+)"/g],
  ["apps/harness/shot_writer.py", /"(video_[a-z_]+|media_[a-z_]+)"/g],
  ["apps/harness/generation.py", /"(generation_[a-z_]+)"/g],
  ["apps/harness/media_review.py", /GenerationError\(\s*"([a-z_]+)"/g],
  ["src/infrastructure/media_mux.py", /"(media_mux_[a-z_]+|media_disk_[a-z_]+|media_workdir_[a-z_]+|media_output_[a-z_]+)"/g],
];
// Log messages and field names of the same files.
const NOT_CODES = /_released$|_release_failed$|_granted$|_still_alive$|_probe_failed$|_sink_failed$|cleanup_incomplete$|^generation_job$|^media_type$/;

test("every code of the server and every /status reason has Vietnamese text", () => {
  const codes = new Set(["approval_rejected", "approval_expired", "approval_unavailable", "gpu_jobs_closed", "gpu_broker_unavailable", "gpu_broker_busy", "gpu_exclusive_disabled", "gpu_job_failed", "gpu_job_timeout", "gpu_job_memory_floor", "gpu_exclusive_voice_resident", "core_resume_failed", "measurement_lock_held", "worker_failed", "generation_capability_unavailable", "generation_capacity", "generation_not_found", "media_prompt_refused", "media_prompt_failed", "media_consent_required", "invalid_request", "video_picture_pending", "video_shots_failed", "video_picture_too_long"]);
  for (const [file, pattern] of PYTHON_CODES) for (const [, code] of source(file).matchAll(pattern)) if (!NOT_CODES.test(code)) codes.add(code);
  assert.ok(codes.size > 60);
  for (const code of codes) {
    const text = videoErrorText(code, ERRORS);
    assert.match(text, VIETNAMESE, code);
    assert.ok(!text.includes(code), code);
  }
});

test("an unknown code stays readable and a malformed one is never printed", () => {
  assert.equal(videoErrorText("something_new", ERRORS), "Tạo video không thành công (mã something_new).");
  for (const bad of [null, undefined, 5, "<b>", "Some Text"]) assert.equal(videoErrorText(bad, ERRORS), "Tạo video không thành công; hãy thử lại.");
  assert.match(videoErrorText("toString", ERRORS), /không thành công/);
});

test("a row becomes a bounded view and a finished clip an artifact the player accepts", () => {
  assert.deepEqual(videoJobView(row("preparing", { progress: { phase: "first_frame" } })), { state: "preparing", code: null, phase: "first_frame", gpuJobId: null, cancelRequested: false, artifact: null });
  assert.equal(videoJobView(row("running", { progress: { phase: "denoising", step: 3 } })).phase, null);
  const view = videoJobView(finished());
  assert.deepEqual(view.artifact, { id: CLIP, name: "video-1.mp4", media_type: "video/mp4", size: 2048, tool: "video.generate", created_at: null });
  assert.equal(videoJobView(row("failed")).code, "generation_failed");
  assert.equal(videoJobView(row("failed", { error: { code: "<x>" } })).code, "generation_failed");
  for (const bad of [null, 4, {}, row("lost"), row("nope"), row("toString")]) assert.equal(videoJobView(bad), null);
});

test("each state has one plain line with the actions that fit it", () => {
  const line = (record, options) => videoLine({ id: JOB, gpuJobId: GPU_JOB, minutes: 13, ...record }, { shared: ERRORS, ...options });
  for (const state of Object.keys(STATE_TEXT)) assert.match(line({ state }).text, VIETNAMESE, state);
  const card = line({ state: "awaiting_approval" });
  assert.match(card.text, /Chờ bạn duyệt.*13 phút/);
  assert.deepEqual([card.review, card.hostOnly, card.cancel, card.running], [true, false, true, false]);
  const away = line({ state: "awaiting_approval" }, { local: false });
  assert.deepEqual([away.review, away.hostOnly, away.cancel], [false, true, true]);
  assert.match(HOST_ONLY_TEXT, /chính máy chạy Aevra/);
  // The card is offered only when the job of this row is known.
  assert.equal(line({ state: "awaiting_approval", gpuJobId: null }).review, false);
  assert.match(line({ state: "running" }).text, /Chat tạm dừng/);
  assert.match(line({ state: "running", phase: "muxing" }).text, /MP4/);
  // The last phase stays on the row, but a clip being checked no longer reads as being joined.
  assert.equal(line({ state: "reviewing", phase: "muxing" }).text, STATE_TEXT.reviewing);
  assert.equal(line({ state: "publishing", phase: "muxing" }).text, STATE_TEXT.publishing);
  const stopping = line({ state: "running", cancelRequested: true });
  assert.deepEqual([stopping.cancel, /Đang hủy/.test(stopping.text)], [false, true]);
  assert.equal(line({ state: "running", unreachable: true }).check, true);
});

test("an ended job says why and offers another try; a stored clip needs no line", () => {
  const line = (record, options) => videoLine({ id: JOB, ...record }, { shared: ERRORS, ...options });
  assert.equal(line({ state: "succeeded" }, { stored: true }), null);
  assert.match(line({ state: "succeeded" }).text, /không gắn được/);
  assert.deepEqual([line({ state: "succeeded" }).download, line({ state: "failed", code: "video_busy" }).download], [true, false]);
  assert.match(line({ state: "failed", code: "video_vram_insufficient" }).text, /GPU hết bộ nhớ/);
  assert.match(line({ state: "failed", code: "approval_expired" }).text, /hết hạn/);
  assert.match(line({ state: "cancelled", code: "approval_rejected" }).text, /từ chối/);
  assert.equal(line({ state: "cancelled", code: null }).text, "Đã hủy tạo video.");
  assert.match(line(LOST).text, /khởi động lại/);
  for (const state of ["failed", "cancelled", "lost"]) assert.deepEqual([line({ state }).retry, line({ state }).cancel], [true, false]);
  for (const bad of [null, {}, { state: "x" }]) assert.equal(videoLine(bad), null);
});

test("a finished clip joins the message once, with one sentence for later turns", () => {
  const message = { content: "", video: { id: JOB, state: "running", seconds: 5, width: 832, height: 480, unreachable: true } };
  const view = videoJobView(finished());
  assert.equal(applyVideo(message, view, attachEdited), true);
  applyVideo(message, view, attachEdited);
  assert.equal(message.artifacts.length, 1);
  assert.equal(message.content, "Đã tạo xong video dài 5 giây, khung 832×480.");
  assert.equal(message.video.unreachable, false);
  assert.equal(Object.hasOwn(message.video, "artifact"), false);
  // A message without a job (deleted video record, other tab) is left alone; a full one says so.
  assert.equal(applyVideo({ content: "" }, view, attachEdited), false);
  const full = { content: "", video: { id: JOB, state: "running" } };
  applyVideo(full, view, () => false);
  assert.equal(full.content, "");
});

test("only the host itself can open an approval card", () => {
  for (const name of ["localhost", "127.0.0.1", "127.1.2.3", "[::1]"]) assert.equal(onHost(name), true, name);
  for (const name of ["aevra.example.ts.net", "192.168.1.5", "127.0.0.1.example.com", "localhost.example.com", "", undefined]) assert.equal(onHost(name), false, String(name));
});

// --- the poller -----------------------------------------------------------------------------------

/** A tracker over a fake clock: `answers` are rows, errors or functions, the last one repeating. */
function rig(answers, { saved = null, applyResult = () => true, asleep = () => false, post = async () => row("cancelled") } = {}) {
  const store = new Map(saved ? [[VIDEO_JOBS_KEY, saved]] : []);
  const timers = new Map();
  const seen = { gets: 0, posts: [], views: [], delays: [] };
  let next = 1;
  const queue = [...answers];
  const tracker = createVideoTracker({
    client: {
      get: async (path) => {
        seen.gets += 1;
        seen.path = path;
        const answer = queue.length > 1 ? queue.shift() : queue[0];
        const value = typeof answer === "function" ? await answer() : answer;
        if (value instanceof Error) throw value;
        return value;
      },
      post: async (path, body) => { seen.posts.push([path, body]); return post(); },
    },
    apply: async (ref, view) => { seen.views.push(view); return applyResult(view, seen); },
    storage: { getItem: (key) => store.get(key) ?? null, setItem: (key, value) => store.set(key, value), removeItem: (key) => store.delete(key) },
    setTimer: (callback, delay) => { const id = next++; timers.set(id, { callback, delay }); return id; },
    clearTimer: (id) => timers.delete(id),
    asleep,
  });
  /** Fire the only timer and let everything settle. */
  async function step() {
    assert.ok(timers.size <= 1, "one timer per job");
    const [id, timer] = [...timers][0] || [];
    if (!timer) return false;
    timers.delete(id);
    seen.delays.push(timer.delay);
    timer.callback();
    await settle();
    return true;
  }
  return { tracker, timers, seen, step, stored: () => JSON.parse(store.get(VIDEO_JOBS_KEY) || "[]") };
}
const settle = () => new Promise((resolve) => setImmediate(() => setImmediate(resolve)));
const REF = { conversationId: "c", messageId: "m", jobId: JOB };
const failure = (status, code) => Object.assign(new Error(code), { status, code });

test("a job is followed to its end, writing only changes", async () => {
  const { tracker, seen, step, timers, stored } = rig([row("created"), row("preparing"), row("preparing"), row("awaiting_approval", { gpu_job_id: GPU_JOB }), row("running", { gpu_job_id: GPU_JOB }), finished()]);
  tracker.follow(REF);
  tracker.follow(REF);
  assert.deepEqual(stored(), [REF]);
  while (await step());
  assert.deepEqual(seen.views.map((view) => view.state), ["created", "preparing", "awaiting_approval", "running", "succeeded"]);
  assert.equal(seen.path, `/generations/${JOB}`);
  assert.equal(timers.size, 0);
  assert.deepEqual(stored(), []);
  assert.equal(tracker.follows(JOB), false);
});

test("polling slows down while nothing changes and speeds up again after a change", async () => {
  const { tracker, seen, step } = rig([...Array.from({ length: 9 }, () => row("running")), row("publishing")]);
  tracker.follow(REF);
  for (let index = 0; index < 11; index += 1) await step();
  assert.equal(seen.delays[0], 0);
  assert.equal(seen.delays[1], 2000);
  assert.ok(seen.delays[3] > seen.delays[2]);
  assert.equal(seen.delays[9], MAX_POLL_MS);
  assert.equal(seen.delays[10], 2000);
  assert.equal(nextVideoPoll(0, false), 2000);
});

test("a server that does not answer is asked ever less often, then followed again", async () => {
  let down = true;
  const { tracker, seen, step } = rig([() => (down ? failure(503, "service_unavailable") : row("running"))]);
  tracker.follow(REF);
  for (let index = 0; index < 12; index += 1) await step();
  assert.deepEqual(seen.delays.slice(0, 7), [0, 4000, 8000, 16000, 32000, 60000, 60000]);
  assert.equal(Math.max(...seen.delays), MAX_ERROR_POLL_MS);
  // One line about it, not one per failure.
  assert.deepEqual(seen.views, [{ unreachable: true }]);
  assert.ok(LOST_CONTACT_ERRORS < 12);
  down = false;
  await step();
  assert.equal(seen.views.at(-1).state, "running");
  await step();
  assert.equal(seen.delays.at(-1), 2000);
});

test("a row the server no longer has ends the job", async () => {
  const { tracker, seen, step, stored } = rig([failure(404, "generation_not_found")]);
  tracker.follow(REF);
  while (await step());
  assert.deepEqual(seen.views, [LOST]);
  assert.equal(seen.gets, 1);
  assert.deepEqual(stored(), []);
});

test("following stops when the message is gone", async () => {
  const { tracker, seen, step, stored } = rig([row("running")], { applyResult: () => false });
  tracker.follow(REF);
  while (await step());
  assert.equal(seen.gets, 1);
  assert.deepEqual(stored(), []);
});

test("a view the device could not store is written again", async () => {
  let broken = true;
  const { tracker, seen, step } = rig([finished()], { applyResult: () => { if (broken) { broken = false; throw new Error("quota"); } return true; } });
  tracker.follow(REF);
  while (await step());
  assert.deepEqual(seen.views.map((view) => view.state), ["succeeded", "succeeded"]);
});

test("a reload resumes the saved jobs and ignores damaged storage", async () => {
  const good = rig([finished()], { saved: JSON.stringify([REF, { jobId: "x", conversationId: "c", messageId: "n" }, null]) });
  good.tracker.resume();
  while (await good.step());
  assert.equal(good.seen.views.length, 1);
  for (const saved of ["{", "5", "null", "{}"]) {
    const bad = rig([row("running")], { saved });
    bad.tracker.resume();
    assert.equal(bad.timers.size, 0, saved);
  }
});

test("nothing is asked without a session; wake goes on after it", async () => {
  let lost = false;
  const { tracker, seen, step, timers } = rig([() => { lost = true; return failure(401, "session_required"); }, row("running")], { asleep: () => lost });
  tracker.follow(REF);
  await step();
  assert.equal(timers.size, 0);
  tracker.wake();
  await step();
  assert.equal(seen.gets, 1);
  lost = false;
  tracker.wake();
  await step();
  assert.equal(seen.views.at(-1).state, "running");
  assert.equal(timers.size, 1);
});

for (const state of ["created", "preparing", "awaiting_approval", "waiting_gpu", "running", "reviewing", "publishing"]) {
  test(`cancel while ${state}: the line says so until the server is done`, async () => {
    let release;
    const { tracker, seen, step, stored } = rig([row(state)], { post: () => new Promise((resolve) => { release = () => resolve(row("cancelled")); }) });
    tracker.follow(REF);
    await step();
    const cancelled = tracker.cancel("m");
    tracker.cancel("m");
    await settle();
    // Polls meanwhile do not bring the button back.
    await step();
    assert.equal(seen.views.at(-1).cancelRequested, true);
    release();
    await cancelled;
    assert.deepEqual(seen.posts, [[`/generations/${JOB}/cancel`, {}]]);
    assert.equal(seen.views.at(-1).state, "cancelled");
    assert.deepEqual(stored(), []);
    while (await step());
    assert.equal(seen.views.filter((view) => view.state === "cancelled").length, 1);
  });
}

test("a clip that finished before the cancel arrived is kept", async () => {
  const { tracker, seen, step } = rig([row("publishing")], { post: async () => finished() });
  tracker.follow(REF);
  await step();
  await tracker.cancel("m");
  assert.equal(seen.views.at(-1).state, "succeeded");
  assert.ok(seen.views.at(-1).artifact);
});

test("a cancel that failed gives the button back and reports the error", async () => {
  const { tracker, seen, step } = rig([row("running")], { post: async () => { throw failure(0, "network_unavailable"); } });
  tracker.follow(REF);
  await step();
  await assert.rejects(tracker.cancel("m"), /network_unavailable/);
  assert.equal(seen.views.at(-1).cancelRequested, false);
  await step();
  assert.equal(seen.views.at(-1).cancelRequested, false);
  // An unknown message has nothing to cancel.
  await tracker.cancel("other");
  assert.equal(seen.posts.length, 1);
});

// --- spoken clips (ADR-235) ---
const TALKING = videoCapability({ video: { ...STATUS.video, dialogue: { available: true, reason: "configured", people: 6, lines: 12, minutes: 44 } } });
const SCRIPT = { title: "Cuối tuần", people: [{ name: "Bố", voice: "Minh Đức" }, { name: "Mẹ", voice: "Đoan Trang" }], lines: [{ name: "Bố", text: "Mình đi đâu nhỉ?" }, { name: "Mẹ", text: "Đi biển nhé!" }] };

test("the spoken clip part of the capability is read with its own reason", () => {
  assert.deepEqual(TALKING.talk, { available: true, reason: null, people: 6, lines: 12, lips: false, minutes: 44 });
  const off = (dialogue, more = {}) => videoCapability({ video: { ...STATUS.video, ...more, dialogue } }).talk;
  assert.equal(off({ available: false, reason: "dialogue_voice_unavailable", minutes: null }).reason, "dialogue_voice_unavailable");
  assert.equal(off({ available: true, reason: "configured", people: "6", lines: 12 }).available, false);
  for (const block of [undefined, null, [], "on"]) assert.equal(off(block), null);
  assert.equal(off({ available: true, people: 6, lines: 12 }, { available: false, reason: "uv_missing" }), null);
});

test("a spoken clip asks for no length and no picture", () => {
  const wanted = { prompt: " Bố và mẹ nói chuyện ", width: 832, height: 480, seconds: 5, talk: true, capability: TALKING };
  assert.deepEqual(videoRequest(wanted), { body: { kind: "dialogue", prompt: "Bố và mẹ nói chuyện", width: 832, height: 480 } });
  assert.deepEqual(videoRequest({ ...wanted, capability: READY }), { error: "video_unavailable" });
  assert.equal(videoRequest({ ...wanted, talk: false }).body.kind, "video");
  assert.equal(videoRequest({ ...wanted, width: 1280, height: 704 }).error, "video_options_invalid");
});

test("the script is bounded text and unusable ones are dropped", () => {
  assert.deepEqual(videoScript(SCRIPT), SCRIPT);
  for (const value of [null, {}, { people: [], lines: [] }, { people: [], lines: [{ name: "", text: "x" }] }, { lines: "x", people: [] }]) assert.equal(videoScript(value), null);
  assert.equal(videoScript({ ...SCRIPT, lines: Array(80).fill(SCRIPT.lines[0]) }).lines.length, 24);
  assert.equal(videoScript({ ...SCRIPT, lines: [{ name: "Bố", text: "a".repeat(900) }] }).lines[0].text.length, 400);
});

test("a spoken clip shows its script before the approval and keeps it in the answer", () => {
  const waiting = videoJobView(row("awaiting_approval", { kind: "dialogue", gpu_job_id: GPU_JOB, script: SCRIPT }));
  assert.deepEqual([waiting.talk, waiting.script], [true, SCRIPT]);
  const line = videoLine(waiting);
  assert.match(line.text, /đọc lời thoại/);
  assert.equal(line.review, true);
  assert.match(videoLine(videoJobView(row("preparing", { kind: "dialogue" }))).text, /viết lời/);
  assert.match(videoLine(videoJobView(row("preparing", { kind: "dialogue", progress: { phase: "first_frame" } }))).text, /vẽ nhân vật/);
  const message = { content: "", video: { id: JOB, width: 832, height: 480, seconds: null, talk: true } };
  applyVideo(message, videoJobView(finished({ kind: "dialogue", script: SCRIPT, details: { duration_seconds: 18.375 } })), () => true);
  assert.match(message.content, /có lời thoại dài 18 giây, khung 832×480/);
  assert.match(message.content, /- Mẹ: Đi biển nhé!/);
  assert.equal("talk" in videoJobView(finished()), false);
});

test("every code of a spoken clip has its own Vietnamese text", () => {
  const codes = [...source("src/infrastructure/dialogue_video.py").matchAll(/"(dialogue_[a-z_]+)"/g)].map((match) => match[1]);
  assert.ok(codes.length > 10);
  for (const code of codes.filter((item) => item !== "dialogue_video_ready")) {
    assert.match(videoErrorText(code), VIETNAMESE);
    assert.ok(!videoErrorText(code).includes(code), code);
  }
});

test("background music is asked for, followed and credited", () => {
  const able = videoCapability({ video: { ...STATUS.video, music: true } });
  assert.equal(able.music, true);
  const wanted = { prompt: "mưa rơi", width: 832, height: 480, seconds: 5, music: true, musicKind: " piano nhẹ ", capability: able };
  assert.equal(videoRequest(wanted).body.music, "piano nhẹ");
  assert.equal(videoRequest({ ...wanted, musicKind: "" }).body.music, "");
  assert.equal("music" in videoRequest({ ...wanted, music: false }).body, false);
  assert.equal(videoRequest({ ...wanted, musicKind: "a".repeat(201) }).error, "clip_music_too_long");
  assert.equal(videoRequest({ ...wanted, capability: READY }).error, "clip_music_unavailable");
  for (const code of ["clip_music_too_long", "clip_music_unavailable"]) assert.match(videoErrorText(code), VIETNAMESE);
  const asked = clipWish({ clip: { prompt: "mưa", music: "piano" } });
  assert.deepEqual([asked.music, asked.musicKind], [true, "piano"]);
  assert.equal(clipWish({ clip: { prompt: "mưa", music: "" } }).music, true);
  assert.equal(clipWish({ clip: { prompt: "mưa", music: null } }).music, false);
  assert.match(videoLine(videoJobView(row("preparing", { progress: { phase: "music" } }))).text, /nhạc nền/);
  // The owner learns before the approval that the music is missing.
  const card = (music) => videoLine(videoJobView(row("awaiting_approval", { gpu_job_id: GPU_JOB, music }))).text;
  assert.match(card("failed"), /không làm được nhạc nền/);
  assert.doesNotMatch(card("ready"), /không làm được/);
  const text = (music) => {
    const message = { content: "", video: { id: JOB, width: 832, height: 480, seconds: 5, music: true } };
    applyVideo(message, videoJobView(finished({ music })), () => true);
    return message.content;
  };
  assert.match(text("ready"), /ACE Music/);
  assert.match(text("failed"), /không có nhạc nền/);
});

test("background sounds are on unless refused, then followed and credited", () => {
  const able = videoCapability({ video: { ...STATUS.video, effects: true } });
  assert.equal(able.effects, true);
  const wanted = { prompt: "biển", width: 832, height: 480, seconds: 5, effects: true, effectsKind: " sóng vỗ ", capability: able };
  assert.equal(videoRequest(wanted).body.effects, "sóng vỗ");
  assert.equal("effects" in videoRequest({ ...wanted, effects: false }).body, false);
  assert.equal(videoRequest({ ...wanted, effectsKind: "a".repeat(201) }).error, "clip_effects_too_long");
  assert.equal(videoRequest({ ...wanted, capability: READY }).error, "clip_effects_unavailable");
  for (const code of ["clip_effects_too_long", "clip_effects_unavailable"]) assert.match(videoErrorText(code), VIETNAMESE);
  const read = (clip, earlier) => readClipValues({ text: "biển", wish: clipWish({ clip: { prompt: "biển", ...clip } }), earlier });
  assert.deepEqual([read({ effects: "" }).effects, read({}).effects, read({ effects: null }).effects], [true, true, false]);
  assert.equal(read({ effects: "sóng" }).effectsKind, "sóng");
  // An edited question keeps the choice of its clip until it names sounds itself.
  const quiet = earlierClip([{ seconds: 5, effects: false }]);
  // An edited question gets its sounds back when it asks for them, named or not.
  assert.deepEqual([{ effects: "", sounds_said: false }, { effects: "", sounds_said: true }, { effects: "sóng", sounds_said: true }].map((said) => read(said, quiet).effects), [false, true, true]);
  // Its kind belongs to the old scene.
  const waves = earlierClip([{ seconds: 5, effects: "ready", effectsKind: "sóng" }]);
  const street = readClipValues({ text: "x", command: "phố 5 giây", earlier: waves, wish: clipWish({ clip: { prompt: "phố", seconds: 5, effects: "" } }) });
  assert.deepEqual([street.effects, street.effectsKind], [true, ""]);
  assert.match(videoLine(videoJobView(row("preparing", { progress: { phase: "effects" } }))).text, /tiếng động/);
  assert.match(videoLine(videoJobView(row("running", { progress: { phase: "effects" } }))).text, /Đã quay xong/);
  const text = (effects) => {
    const message = { content: "", video: { id: JOB, width: 832, height: 480, seconds: 5 } };
    applyVideo(message, videoJobView(finished({ effects })), () => true);
    return message.content;
  };
  assert.match(text("ready"), /HunyuanVideo-Foley/);
  assert.match(text("failed"), /không có tiếng động/);
});

// --- silent clips of several shots (ADR-227 §17) ---
const LONG = videoCapability({ video: { ...STATUS.video, long: { seconds: 30, minutes: 28 } } });

test("the longer length is read only when it is whole, and the default stays one shot", () => {
  assert.deepEqual([LONG.seconds, LONG.minutes, LONG.long], [5, 13, { seconds: 30, minutes: 28 }]);
  for (const long of [undefined, null, [], "30", {}, { seconds: 30 }, { seconds: 5, minutes: 13 }, { seconds: 61, minutes: 28 }, { seconds: "30", minutes: 28 }, { seconds: 30, minutes: 0 }, { seconds: 30, minutes: [28] }]) {
    assert.deepEqual(videoCapability({ video: { ...STATUS.video, long } }), READY);
  }
  assert.equal("long" in videoCapability({ video: { ...STATUS.video, available: false, reason: "uv_missing", long: { seconds: 30, minutes: 28 } } }), false);
  assert.deepEqual([longestClip(READY), longestClip(LONG), longestClip(LONG, true)], [5, 30, 5]);
  assert.deepEqual([1, 5, 6, 10, 11, 30].map((seconds) => clipShots(LONG, seconds)), [1, 1, 2, 2, 3, 6]);
  assert.deepEqual([clipMinutes(LONG, 5), clipMinutes(LONG, 6), clipMinutes(LONG, undefined), clipMinutes(READY, 30)], [13, 28, 13, 13]);
  assert.match(videoSlashCommand(LONG).description, /tối đa 30 giây/);
  assert.match(videoSlashCommand(READY).description, /tối đa 5 giây/);
});

test("a plain length is read with its unit", () => {
  const cases = [
    ["hoàng hôn, khoảng 30 giây", 30], ["khoang 30 giay", 30], ["30s", 30], ["a 30-second clip", 30], ["100 giây", 100], ["2 phút", 120], ["2 phut", 120], ["1 minute", 60],
    ["0,5 phút", 30], ["1.5 phút", 90], ["2,5 giây", 3], ["sóng vỗ,12 giây", 12], ["5-10 giây", 10], ["6 giây rồi 9 giây", 6], ["999 phút", 3600],
    ["hoàng hôn trên biển", null], ["ba mươi giây", null], ["30", null], ["0 giây", null], ["1.000 giây", null], ["1234 giây", null], ["A30s", null], ["3 giày", null], ["30 giấy", null], ["2 sóng", null], ["", null], [null, null], [30, null],
  ];
  for (const [text, seconds] of cases) assert.equal(namedSeconds(text), seconds, String(text));
  const start = performance.now();
  namedSeconds("1 ".repeat(3000));
  namedSeconds("12,".repeat(2000));
  assert.ok(performance.now() - start < 200);
});

test("the chip reads minutes and three digits, but only next to the request", () => {
  assert.deepEqual(videoWish("tạo video 1 phút về mưa"), { prompt: "mưa", seconds: 60, portrait: null });
  assert.deepEqual(videoWish("tạo video 0,5 phút về mưa"), { prompt: "mưa", seconds: 30, portrait: null });
  assert.equal(videoWish("tạo video 100 giây về mưa").seconds, 100);
  assert.equal(videoWish("tạo video dài khoảng 30 giây về mưa").seconds, 30);
  assert.equal(videoWish("Trời mưa ở Huế. Tạo video 10 giây cảnh đó").seconds, 10);
  assert.equal(videoWish("tạo video 20 giây: đồng hồ đếm ngược 10 giây").seconds, 20);
  // Anywhere else the number may be a time of the story, so it stays in the description.
  for (const [text, prompt] of [
    ["Tạo video cảnh biển lúc 6 giờ 30 phút sáng", "cảnh biển lúc 6 giờ 30 phút sáng"],
    ["tạo video cô gái chạy bộ 5 phút quanh hồ", "cô gái chạy bộ 5 phút quanh hồ"],
    ["tạo video đồng hồ đếm ngược 10 giây", "đồng hồ đếm ngược 10 giây"],
    ["tạo video hoàng hôn, khoảng 30 giây", "hoàng hôn, khoảng 30 giây"],
  ]) assert.deepEqual(videoWish(text), { prompt, seconds: null, portrait: null });
  assert.deepEqual(videoWish("make a 1-minute clip of waves"), { prompt: "waves", seconds: 60, portrait: null });
});

const wishOf = (clip) => clipWish({ clip: { prompt: "", seconds: null, portrait: null, from_picture: false, ...clip } });

test("the reading of a /video command fills the whole form", () => {
  const command = "hoàng hôn trên biển, sóng vỗ nhẹ, khoảng 30 giây";
  const values = readClipValues({ text: `/video ${command}`, command, wish: wishOf({ prompt: "hoàng hôn trên biển, sóng vỗ nhẹ", seconds: 30, music: "piano" }) });
  assert.deepEqual(values, { prompt: "hoàng hôn trên biển, sóng vỗ nhẹ", seconds: 30, portrait: null, fromPicture: false, talk: false, music: true, musicKind: "piano", effects: true, effectsKind: "", lengthHint: null, soundHint: null });
  // "This picture" reaches the form, which chooses it or says that there is none.
  const moving = readClipValues({ text: "x", command: "làm ảnh này chuyển động, 3 giây", wish: wishOf({ prompt: "", seconds: 3, from_picture: true }) });
  assert.deepEqual([moving.fromPicture, moving.seconds, moving.prompt], [true, 3, "làm ảnh này chuyển động, 3 giây"]);
  // A length above the maximum arrives whole, so the form can say that it was cut.
  assert.equal(readClipValues({ text: "x", command: "mưa 2 phút", wish: wishOf({ prompt: "mưa", seconds: 120 }) }).seconds, 120);
  assert.equal(clipWish({ clip: { prompt: "mưa", seconds: 3601 } }).seconds, null);
});

test("without an answer /video keeps its text and takes the number, a sentence goes to the chat", () => {
  const command = "đồng hồ đếm ngược 10 giây";
  const values = readClipValues({ text: `/video ${command}`, command, wish: null });
  assert.deepEqual([values.prompt, values.seconds], [command, 10]);
  assert.match(values.lengthHint, /lấy độ dài từ con số/);
  assert.equal(readClipValues({ text: "làm video 30 giây", wish: null }), null);
});

test("a spoken clip and a long description keep every word", () => {
  const talk = readClipValues({ text: " Làm video bố mẹ nói chuyện 30 giây ", wish: wishOf({ prompt: "bố mẹ", talk: true, seconds: 30 }) });
  assert.deepEqual([talk.prompt, talk.talk], ["Làm video bố mẹ nói chuyện 30 giây", true]);
  const command = `${"mưa rơi trên phố. ".repeat(150)}Dài khoảng 30 giây`;
  const long = readClipValues({ text: `/video ${command}`, command, wish: wishOf({ prompt: "mưa rơi" }) });
  // The server did not see the length at the end: nothing is guessed, and the user is asked to look.
  assert.deepEqual([long.prompt, long.seconds], [command, null]);
  assert.match(long.lengthHint, /kiểm tra lại ô Độ dài/);
});

test("a length the reading missed is pointed out once, for a sentence too", () => {
  assert.match(readClipValues({ text: "làm video mưa 30 giây", wish: wishOf({ prompt: "mưa" }) }).lengthHint, /kiểm tra lại ô Độ dài/);
  assert.equal(readClipValues({ text: "làm video mưa", wish: wishOf({ prompt: "mưa" }) }).lengthHint, null);
  // The server told the length from a time of the story.
  assert.equal(readClipValues({ text: "video 20 giây: đếm ngược 10 giây", wish: wishOf({ prompt: "đếm ngược 10 giây", seconds: 20 }) }).lengthHint, null);
  // "Tạo lại" on an old message whose length was cut in silence.
  assert.match(lengthHint("hoàng hôn, khoảng 30 giây", 5), /kiểm tra lại ô Độ dài/);
  for (const [text, seconds] of [["mưa 5 giây", 5], ["mưa", 5], ["mưa", null]]) assert.equal(lengthHint(text, seconds), null);
});

test("an edited command keeps the settings its new text does not name", () => {
  const earlier = earlierClip([{ seconds: 5, width: 832, height: 480, music: "ready", musicKind: "jazz" }, { seconds: 3, width: 480, height: 832 }]);
  assert.deepEqual(earlier, { talk: false, music: true, musicKind: "jazz", effects: true, seconds: 3, width: 480, height: 832 });
  assert.deepEqual(earlierClip([]), {});
  const read = (clip) => readClipValues({ text: "x", command: "mèo nhảy sau 2 giây", earlier, wish: clip && wishOf({ prompt: "mèo nhảy", ...clip }) });
  const kept = read({});
  assert.deepEqual([kept.seconds, kept.width, kept.height, kept.music, kept.musicKind], [3, 480, 832, true, "jazz"]);
  const named = read({ seconds: 20, portrait: false, music: "piano" });
  assert.deepEqual([named.seconds, named.width, named.portrait, named.musicKind], [20, null, false, "piano"]);
  assert.deepEqual([read(null).seconds, read(null).width], [2, 480]);
  assert.equal(readClipValues({ text: "x", command: "a 2 s", earlier: { talk: true }, wish: wishOf({ prompt: "b" }) }).prompt, "a 2 s");
});

/** The reading of app.js itself over stand-ins: `answer` is what the server says, or a function. */
function readings(answer, { holds = true, capability = LONG, busy = false, state = {} } = {}) {
  const app = source("apps/harness/static/aevra/app.js");
  const code = app.slice(app.indexOf("async function checkClip("), app.indexOf("function send("));
  assert.ok(code.includes("function openVideoCommand("));
  const seen = { forms: [], plain: 0, asked: [], drawn: [], checks: new Map() };
  const page = { pending: new Set(), panel: null, ...state };
  const composer = { setBusy: () => {}, holds: () => holds, sendPlain: () => { seen.plain += 1; }, hold: () => {} };
  const post = async (path, body, { signal }) => { seen.asked.push([path, body.text]); return typeof answer === "function" ? answer(signal, seen) : answer; };
  const names = { syncBusy: () => {}, toast: () => {}, videoAbility: capability, CLIP_CHECK_MS: 20, clipChecks: seen.checks, state: page, composer, post, clipWish, readClipValues, namedSeconds, mentionsSound, WISH_CHARS: 2000, isBusy: (key) => busy || page.pending.has(key), renderChat: () => seen.drawn.push([...page.pending]), activeId: () => null, DRAFT: "draft", openVideoForm: (values) => seen.forms.push(values) };
  const [open, chip] = new Function(...Object.keys(names), `${code}\nreturn [openVideoCommand, openVideoChip];`)(...Object.values(names));
  const answered = () => new Promise((resolve) => setTimeout(resolve, 40));
  return {
    seen,
    open: async (command, more = {}) => { open({ key: "draft", text: `/video ${command}`, command, attachments: [], draft: true, ...more }); await answered(); },
    chip: async (text) => { chip({ ...videoWish(text), text, attachments: [] }); await answered(); },
  };
}
const aborted = (signal) => new Promise((resolve, reject) => signal.addEventListener("abort", () => reject(new Error("aborted"))));

test("/video with a length is read first and always ends in the form", async () => {
  const command = "hoàng hôn, khoảng 30 giây";
  const read = readings({ clip: { prompt: "hoàng hôn", seconds: 30 } });
  await read.open(command);
  assert.deepEqual(read.seen.asked, [["/generations/wish", `Tạo video: ${command}`]]);
  assert.deepEqual([read.seen.forms[0].prompt, read.seen.forms[0].seconds, read.seen.forms[0].onPlain, read.seen.forms[0].draft], ["hoàng hôn", 30, null, true]);
  // No clip, a failure, a broken answer or one that is late: the untouched text and its number.
  for (const answer of [{ clip: null }, null, () => { throw new Error("503"); }, aborted]) {
    const lost = readings(answer);
    await lost.open(command);
    assert.deepEqual(lost.seen.forms.map((form) => [form.prompt, form.seconds]), [[command, 30]]);
    assert.equal(lost.seen.plain, 0);
  }
});

test("/video without a length, or on a host that cannot film, asks nothing", async () => {
  for (const [command, capability] of [["hoàng hôn", LONG], ["", LONG], ["mưa 30 giây", { ...LONG, available: false }]]) {
    const { seen, open } = readings({ clip: null }, { capability });
    await open(command, { earlier: { seconds: 3 }, parent: "p" });
    assert.deepEqual(seen.asked, []);
    assert.deepEqual(seen.forms, [{ seconds: 3, prompt: command, attachments: [], parent: "p", draft: true }]);
  }
});

test("a description that speaks of sound is read first, on a host that makes it", async () => {
  for (const text of ["biển, không có tiếng", "video câm về biển", "bien, khong co tieng", "a silent beach"]) assert.equal(mentionsSound(text), true, text);
  for (const text of ["hoàng hôn trên biển", "phố đông người", null]) assert.equal(mentionsSound(text), false, String(text));
  const answer = { clip: { prompt: "biển", seconds: null, effects: null, sounds_said: true } }, capability = { ...LONG, effects: true };
  for (const start of [(page) => page.open("biển, không có tiếng"), (page) => page.chip("tạo video 5 giây về biển, không có tiếng"), (page) => page.chip("tạo video biển, không có tiếng")]) {
    const read = readings(answer, { capability });
    await start(read);
    assert.deepEqual([read.seen.asked.length, read.seen.forms.length, read.seen.forms[0].effects], [1, 1, false]);
  }
  // Without an answer the form says nothing of a number that is not there; other hosts ask nothing.
  const lost = readings(null, { capability });
  await lost.open("biển, không có tiếng");
  assert.equal(lost.seen.forms[0].lengthHint, null);
  assert.equal(lost.seen.forms[0].soundHint, SOUND_UNREAD);
  const late = readings({ clip: { prompt: "biển", seconds: 5, effects: "" } }, { capability });
  await late.open("biển, không có tiếng");
  assert.deepEqual([late.seen.forms[0].effects, late.seen.forms[0].soundHint], [true, SOUND_UNREAD]);
  const plain = readings(answer);
  await plain.open("biển, không có tiếng");
  assert.deepEqual(plain.seen.asked, []);
});

test("the chip lets the server tell a length from a time of the story", async () => {
  const story = "cảnh biển lúc 6 giờ 30 phút sáng";
  const read = readings({ clip: { prompt: story, seconds: null } });
  await read.chip(`Tạo video ${story}`);
  assert.deepEqual(read.seen.asked, [["/generations/wish", `Tạo video: ${story}`]]);
  const [form] = read.seen.forms;
  assert.deepEqual([form.prompt, form.seconds, form.onPlain, form.draft], [story, null, null, true]);
  assert.match(form.lengthHint, /chưa chắc đó là độ dài/);
  const named = readings({ clip: { prompt: "hoàng hôn", seconds: 30 } });
  await named.chip("tạo video hoàng hôn, khoảng 30 giây");
  assert.deepEqual([named.seen.forms[0].seconds, named.seen.forms[0].lengthHint], [30, null]);
  // Without an answer the number is only a guess, and the form says so.
  const lost = readings(null);
  await lost.chip("tạo video dọc đồng hồ đếm ngược 10 giây");
  assert.deepEqual([lost.seen.forms[0].seconds, lost.seen.forms[0].portrait], [10, true]);
  assert.match(lost.seen.forms[0].lengthHint, /lấy độ dài từ con số/);
});

test("the chip asks nothing when the length is sure, absent, or an answer still runs", async () => {
  for (const [text, seconds, busy] of [["tạo video 30 giây về mưa", 30, false], ["tạo video về mưa", null, false], ["tạo video mưa rơi 5 phút", null, true]]) {
    const { seen, chip } = readings({ clip: null }, { busy });
    await chip(text);
    assert.deepEqual([seen.asked, seen.forms.map((form) => form.seconds)], [[], [seconds]], text);
  }
});

test("the chat is drawn again once a reading ends, so its editor is not left switched off", async () => {
  for (const answer of [{ clip: { prompt: "mèo", seconds: 10 } }, () => { throw new Error("503"); }]) {
    const { seen, open } = readings(answer);
    await open("mèo chạy 10 giây", { draft: false, holds: () => true });
    assert.deepEqual(seen.drawn, [[]]);
  }
  // Not over a panel, another conversation or the sign-in page.
  for (const [state, key] of [[{ panel: "settings" }, "draft"], [{}, "other"], [{ sessionLost: true }, "draft"]]) {
    const { seen, open } = readings({ clip: null }, { state });
    await open("mèo chạy 10 giây", { key });
    assert.deepEqual(seen.drawn, []);
  }
});

test("a stopped reading, a changed draft or a lost session opens nothing", async () => {
  const stopped = readings((signal, seen) => { setTimeout(() => seen.checks.get("draft").abort("stopped"), 1); return aborted(signal); });
  await stopped.open("mưa 30 giây");
  const changed = readings({ clip: { prompt: "mưa", seconds: 30 } }, { holds: false });
  await changed.open("mưa 30 giây");
  const signedOut = readings(() => { throw failure(401, "session_required"); });
  await signedOut.open("mưa 30 giây");
  // An edited question is held by its own editor.
  const edited = readings({ clip: { prompt: "mưa", seconds: 30 } });
  await edited.open("mưa 30 giây", { draft: false, holds: () => false });
  for (const { seen } of [stopped, changed, signedOut, edited]) assert.deepEqual([seen.asked.length, seen.forms, seen.plain, seen.checks.size], [1, [], 0, 0]);
});

test("app.js sends every /video through that reading and keeps what the clip was made with", () => {
  const app = source("apps/harness/static/aevra/app.js");
  assert.match(app, /openVideoCommand\(\{ key, text, command: description, attachments, draft: true \}\)/);
  assert.match(app, /openVideoCommand\(\{ key: conversation\.id, text, command: description, earlier, .*holds: \(\) => chatView\.holdsEdit\(userId, text\) \}\)/);
  assert.match(app, /onVideo: \(draft\) => openVideoChip\(draft\)/);
  assert.match(app, /lengthHint: lengthHint\(prompt, old\.video\.seconds\)/);
  assert.match(app, /shots > 1 \? \{ shots \} : \{\}\), minutes: clipMinutes\(capability, request\.seconds\)/);
});

test("a long clip is sent with its length, and a picture keeps it to one shot", () => {
  const asked = { prompt: "mưa", width: 832, height: 480, seconds: 30, capability: LONG };
  assert.deepEqual(videoRequest(asked), { body: { kind: "video", prompt: "mưa", width: 832, height: 480, seconds: 30, fps: 16 } });
  assert.equal(videoRequest({ ...asked, seconds: 31 }).error, "video_options_invalid");
  assert.equal(videoRequest({ ...asked, capability: READY }).error, "video_options_invalid");
  assert.equal(videoRequest({ ...asked, seconds: 6, pictureId: PICTURE, consent: true }).error, "video_picture_too_long");
  assert.equal(videoRequest({ ...asked, seconds: 5, pictureId: PICTURE, consent: true }).body.seconds, 5);
});

test("the line of a long clip counts its pictures and points to the card for the time", () => {
  const drawing = videoJobView(row("preparing", { progress: { phase: "first_frame", step: 2, total: 6 } }));
  assert.deepEqual([drawing.step, drawing.total], [2, 6]);
  assert.equal(videoLine({ ...drawing, shots: 6 }).text, "Đang vẽ ảnh mở đầu cho cảnh 2 trên 6…");
  assert.equal(videoLine({ ...videoJobView(row("preparing")), shots: 6 }).text, "Đang kiểm tra mô tả và chia thành 6 cảnh quay…");
  // The counts of the pictures stay behind on the message and must not reach later lines.
  assert.match(videoLine({ ...drawing, ...videoJobView(row("preparing", { progress: { phase: "music" } })), shots: 6 }).text, /nhạc nền/);
  const card = videoLine({ ...drawing, ...videoJobView(row("awaiting_approval", { gpu_job_id: GPU_JOB })), shots: 6, minutes: 28 }).text;
  assert.match(card, /Thẻ duyệt ghi rõ/);
  assert.doesNotMatch(card, /phút/);
  // One picture, damaged counts and a spoken clip read as before.
  for (const progress of [{ phase: "first_frame" }, { phase: "first_frame", step: 1, total: 1 }, { phase: "first_frame", step: null, total: 6 }, { phase: "first_frame", step: 7, total: 6 }, { phase: "first_frame", step: 0, total: 6 }]) {
    const view = videoJobView(row("preparing", { progress }));
    assert.equal("total" in view, false);
    assert.equal(videoLine(view).text, "Đang vẽ khung hình đầu tiên…");
  }
  assert.match(videoLine(videoJobView(row("preparing", { kind: "dialogue", progress: { phase: "first_frame", step: 2, total: 6 } }))).text, /vẽ nhân vật/);
});
