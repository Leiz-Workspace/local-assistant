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
  videoErrorText, videoJobView, videoLine, videoRequest, videoSlashCommand, videoWish, clipWish, mentionsClip, videoScript,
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
  assert.deepEqual(READY, { available: true, reason: null, sizes: [{ width: 832, height: 480 }, { width: 480, height: 832 }], seconds: 5, fps: 16, minutes: 13, talk: null, music: false });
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
  assert.deepEqual(clipWish({ clip: { prompt: "mưa rơi", seconds: 3, portrait: true, from_picture: true } }), { prompt: "mưa rơi", seconds: 3, portrait: true, fromPicture: true, talk: false, music: false, musicKind: "" });
  assert.equal(clipWish({ clip: { prompt: "Bố: đi thôi", talk: true } }).talk, true);
  assert.deepEqual(clipWish({ clip: { prompt: "", seconds: null, portrait: null, from_picture: false } }), { prompt: "", seconds: null, portrait: null, fromPicture: false, talk: false, music: false, musicKind: "" });
  for (const answer of [null, undefined, {}, { clip: null }, { clip: "x" }, { clip: { seconds: 3 } }]) assert.equal(clipWish(answer), null);
});

test("a sent message is read first and can still go to the chat", () => {
  const app = source("apps/harness/static/aevra/app.js");
  assert.match(app, /if \(!plain && !skill && videoAbility\?\.available && mentionsClip\(text\)\)/);
  assert.match(app, /onPlain: \(\) => composer\.sendPlain\(\{ text, attachments \}\)/);
  assert.match(app, /else composer\.sendPlain\(\{ text, attachments \}\);/);
  // Stop ends the question, and a draft edited meanwhile is neither sent nor filmed.
  assert.match(app, /else if \(reading\) reading\.abort\("stopped"\);/);
  assert.match(app, /controller\.signal\.reason === "stopped" \|\| \(activeId\(\) \|\| DRAFT\) !== key \|\| !composer\.holds\(\{ text, attachments \}\)/);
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
  ["apps/harness/generation.py", /"(generation_[a-z_]+)"/g],
  ["apps/harness/media_review.py", /GenerationError\(\s*"([a-z_]+)"/g],
  ["src/infrastructure/media_mux.py", /"(media_mux_[a-z_]+|media_disk_[a-z_]+|media_workdir_[a-z_]+|media_output_[a-z_]+)"/g],
];
// Log messages and field names of the same files.
const NOT_CODES = /_released$|_release_failed$|_granted$|_still_alive$|_probe_failed$|_sink_failed$|cleanup_incomplete$|^generation_job$|^media_type$/;

test("every code of the server and every /status reason has Vietnamese text", () => {
  const codes = new Set(["approval_rejected", "approval_expired", "approval_unavailable", "gpu_jobs_closed", "gpu_broker_unavailable", "gpu_broker_busy", "gpu_exclusive_disabled", "gpu_job_failed", "gpu_job_timeout", "gpu_job_memory_floor", "gpu_exclusive_voice_resident", "core_resume_failed", "measurement_lock_held", "worker_failed", "media_safety_disabled", "generation_capability_unavailable", "generation_capacity", "generation_not_found", "media_prompt_refused", "media_prompt_failed", "media_consent_required", "invalid_request", "video_picture_pending"]);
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
  const stopping = line({ state: "running", cancelRequested: true });
  assert.deepEqual([stopping.cancel, /Đang hủy/.test(stopping.text)], [false, true]);
  assert.equal(line({ state: "running", unreachable: true }).check, true);
});

test("an ended job says why and offers another try; a stored clip needs no line", () => {
  const line = (record, options) => videoLine({ id: JOB, ...record }, { shared: ERRORS, ...options });
  assert.equal(line({ state: "succeeded" }, { stored: true }), null);
  assert.match(line({ state: "succeeded" }).text, /không gắn được/);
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
  assert.deepEqual(TALKING.talk, { available: true, reason: null, people: 6, lines: 12, minutes: 44 });
  const off = (dialogue, more = {}) => videoCapability({ video: { ...STATUS.video, ...more, dialogue } }).talk;
  assert.equal(off({ available: false, reason: "dialogue_voice_unavailable", minutes: null }).reason, "dialogue_voice_unavailable");
  assert.equal(off({ available: true, reason: "configured", people: "6", lines: 12 }).available, false);
  for (const block of [undefined, null, [], "on"]) assert.equal(off(block), null);
  assert.equal(off({ available: true, people: 6, lines: 12 }, { available: false, reason: "uv_missing" }), null);
});

test("a spoken clip asks for no length and no picture", () => {
  const wanted = { prompt: " Bố và mẹ nói chuyện ", width: 832, height: 480, seconds: 5, talk: true, capability: TALKING };
  assert.deepEqual(videoRequest(wanted), { body: { kind: "dialogue", prompt: "Bố và mẹ nói chuyện", width: 832, height: 480 } });
  assert.deepEqual(videoRequest({ ...wanted, capability: READY }), { error: "dialogue_video_disabled" });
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
