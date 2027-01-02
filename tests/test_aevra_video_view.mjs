// The video form, the live line in the chat, the composer chip and the app wiring (ADR-227 §17).
// Run: node --test tests/test_aevra_video_view.mjs
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";

import { byClass, byTag, byText, find } from "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const { HOST_ONLY_TEXT, videoCapability } = await import(`${AEVRA}/video_job.js`);
const { uploadFirstFrame, videoCard, videoForm } = await import(`${AEVRA}/ui/video_view.js`);
const { createChatView } = await import(`${AEVRA}/ui/chat.js`);
const { createComposer } = await import(`${AEVRA}/ui/composer.js`);

const uuid = (n) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
const READY = videoCapability({ video: { available: true, reason: "configured", sizes: [[832, 480], [480, 832]], seconds: 5, fps: 16, minutes: 13 } });
const OFF = videoCapability({ video: { available: false, reason: "video_weights_missing", sizes: [], seconds: null, fps: null, minutes: 13 } });
const PICTURES = [{ id: uuid(1), name: "a.png", file: null }, { id: uuid(2), name: "b.png", file: null }];
const act = (root, name) => find(root, (node) => node.dataset.act === name)[0];
const field = (form, name) => find(form.node, (node) => node.attrs.name === name)[0];
const consentRow = (form) => byClass(form.node, "checkbox-row")[0];
const wait = (ms = 0) => new Promise((resolve) => setTimeout(resolve, ms));

function choose(select, value) {
  select.value = value;
  select.dispatch("change");
}

test("the form says that chat stops and that the clip needs approval", () => {
  const form = videoForm({ capability: READY, values: { prompt: "con mèo" } });
  const text = form.node.textContent;
  assert.match(text, /sau khi bạn duyệt/);
  assert.match(text, /chat dừng tối đa 13 phút/);
  assert.ok(!text.includes(HOST_ONLY_TEXT));
  assert.ok(videoForm({ capability: READY, local: false }).node.textContent.includes(HOST_ONLY_TEXT));
  assert.deepEqual(byTag(field(form, "video-size"), "option").map((item) => item.textContent), ["Ngang (832×480)", "Dọc (480×832)"]);
  assert.equal(byTag(field(form, "video-seconds"), "option").length, 5);
  const { pictures, ...read } = form.read();
  assert.deepEqual(read, { prompt: "con mèo", width: 832, height: 480, seconds: 5, talk: false, music: false, musicKind: "", effects: false, effectsKind: "", pictureId: null, picture: null, consent: false, uploading: false, framed: false });
});

test("the form keeps what the sentence or an earlier try asked for", () => {
  assert.deepEqual([videoForm({ capability: READY, values: { seconds: 3, portrait: true } }).read()].map(({ width, height, seconds }) => [width, height, seconds]), [[480, 832, 3]]);
  const cut = videoForm({ capability: READY, values: { seconds: 60 } });
  assert.equal(cut.read().seconds, 5);
  assert.match(cut.node.textContent, /vượt mức tối đa của video không lời là 5 giây, nên ở đây đang chọn 5 giây/);
  assert.equal(videoForm({ capability: READY, values: { width: 480, height: 832 } }).read().height, 832);
  assert.match(videoForm({ capability: READY, error: "Hãy mô tả video cần tạo." }).node.textContent, /Hãy mô tả video cần tạo/);
});

test("the consent box shows only with a picture and is asked again for another one", () => {
  const form = videoForm({ capability: READY, pictures: PICTURES });
  assert.equal(consentRow(form).hidden, true);
  choose(field(form, "video-picture"), uuid(1));
  assert.equal(consentRow(form).hidden, false);
  field(form, "video-consent").checked = true;
  assert.deepEqual([form.read().pictureId, form.read().consent], [uuid(1), true]);
  choose(field(form, "video-picture"), uuid(2));
  assert.equal(form.read().consent, false);
  choose(field(form, "video-picture"), "");
  assert.equal(consentRow(form).hidden, true);
  assert.equal(form.read().pictureId, null);
  // A preselected picture shows the box too, never ticked.
  const chosen = videoForm({ capability: READY, pictures: PICTURES, values: { pictureId: uuid(2), consent: true } });
  assert.equal(consentRow(chosen).hidden, false);
  assert.equal(chosen.read().consent, false);
  // A picture that is not offered any more is not kept.
  assert.equal(videoForm({ capability: READY, values: { pictureId: uuid(9) } }).read().pictureId, null);
});

test("the frame stands like the chosen picture until the user picks one", async () => {
  const tall = async () => ({ width: 768, height: 1024 });
  const shape = async (options, act = () => {}) => {
    const form = videoForm({ capability: READY, pictures: PICTURES, measure: tall, ...options });
    act(form);
    await wait();
    return [form.read().width, form.read().height];
  };
  assert.deepEqual(await shape({ values: { pictureId: uuid(1) } }), [480, 832]);
  assert.deepEqual(await shape({}, (form) => choose(field(form, "video-picture"), uuid(1))), [480, 832]);
  // Named in the message, or chosen in the form: the picture changes nothing.
  assert.deepEqual(await shape({ values: { pictureId: uuid(1), portrait: false } }), [832, 480]);
  assert.deepEqual(await shape({ values: { pictureId: uuid(1) } }, (form) => choose(field(form, "video-size"), "0")), [832, 480]);
  // Unknown, unreadable or no picture: the first size stays.
  assert.deepEqual(await shape({ values: { pictureId: uuid(1) }, measure: async () => null }), [832, 480]);
  assert.deepEqual(await shape({ values: { pictureId: uuid(1) }, measure: async () => { throw new Error("x"); } }), [832, 480]);
  assert.deepEqual(await shape({}), [832, 480]);
  // A form that reopens after an error has not been given a frame by the user yet.
  const [kept] = [videoForm({ capability: READY, pictures: PICTURES, measure: tall }).read()];
  assert.equal(kept.framed, false);
  assert.deepEqual(await shape({ values: { ...kept, pictureId: uuid(1) } }), [480, 832]);
  // A spoken clip does not use the picture, so its frame stays wide; without the tick it follows again.
  const both = videoCapability({ video: { available: true, reason: "configured", sizes: [[832, 480], [480, 832]], seconds: 5, fps: 16, minutes: 13, dialogue: { available: true, reason: "configured", people: 6, lines: 12, minutes: 46 } } });
  assert.deepEqual(await shape({ capability: both, values: { pictureId: uuid(1), talk: true } }), [832, 480]);
  const form = videoForm({ capability: both, pictures: PICTURES, measure: tall, values: { pictureId: uuid(1) } });
  await wait();
  const tick = field(form, "video-talk");
  tick.checked = true;
  tick.dispatch("change");
  assert.equal(form.read().width, 832);
  tick.checked = false;
  tick.dispatch("change");
  await wait();
  assert.equal(form.read().width, 480);
});

test("an uploaded picture is chosen; a failed upload says why and leaves the form usable", async () => {
  let answer = async () => ({ id: uuid(3), name: "moi.png", file: { name: "moi.png" } });
  const form = videoForm({ capability: READY, pictures: PICTURES, upload: () => answer() });
  const input = find(form.node, (node) => node.attrs.type === "file")[0];
  input.files = [{ name: "moi.png" }];
  input.dispatch("change");
  assert.equal(form.read().uploading, true);
  await wait();
  assert.equal(form.read().pictureId, uuid(3));
  assert.equal(form.read().pictures.length, 3);
  assert.equal(consentRow(form).hidden, false);
  answer = async () => { throw new Error("Ảnh hỏng"); };
  input.files = [{ name: "hong.png" }];
  input.dispatch("change");
  await wait();
  assert.match(byClass(form.node, "note")[0].textContent, /Ảnh hỏng/);
  assert.deepEqual([form.read().uploading, form.read().pictureId], [false, uuid(3)]);
});

test("a first frame is uploaded only when the server can use it", async () => {
  const file = { name: "Ảnh.png", type: "image/png", size: 100 };
  const signal = new AbortController().signal;
  const kept = await uploadFirstFrame(file, signal, async (sent, name) => ({ name, content: "một con mèo", size: 100, file_id: uuid(5) }));
  assert.equal(kept.id, uuid(5));
  assert.equal(kept.file.fileId, uuid(5));
  assert.equal(kept.file.content, "một con mèo");
  const never = async () => { throw new Error("sent"); };
  await assert.rejects(uploadFirstFrame({ ...file, type: "image/gif" }, signal, never), /PNG, JPEG hoặc WEBP/);
  await assert.rejects(uploadFirstFrame({ ...file, size: 21 * 1024 * 1024 }, signal, never), /20 MB/);
  // Extracted but not kept (retention off): there is no id to start the clip from.
  await assert.rejects(uploadFirstFrame(file, signal, async (sent, name) => ({ name, content: "x", size: 1 })), /không giữ lại/);
  await assert.rejects(uploadFirstFrame(file, signal, async () => { throw Object.assign(new Error("x"), { code: "network_unavailable" }); }), /Không kết nối được/);
});

const VIDEO = { id: uuid(7), state: "awaiting_approval", gpuJobId: uuid(8), width: 832, height: 480, seconds: 5, minutes: 13, picture: null };

test("the live line opens the card of its own job, and only on the host", () => {
  const calls = [];
  const handlers = { onReview: (id) => calls.push(["review", id]), onCancel: (id) => calls.push(["cancel", id]), onRetry: (id) => calls.push(["retry", id]), onCheck: () => calls.push(["check"]) };
  const card = videoCard({ id: "m", video: VIDEO }, handlers);
  act(card, "video-review").click();
  act(card, "video-cancel").click();
  assert.deepEqual(calls, [["review", uuid(8)], ["cancel", "m"]]);
  const away = videoCard({ id: "m", video: VIDEO }, { ...handlers, local: false });
  assert.equal(act(away, "video-review"), undefined);
  assert.ok(act(away, "video-cancel"));
  assert.ok(away.textContent.includes(HOST_ONLY_TEXT));
  act(videoCard({ id: "m", video: { ...VIDEO, state: "failed", code: "video_timeout" } }, handlers), "video-retry").click();
  act(videoCard({ id: "m", video: { ...VIDEO, state: "running", unreachable: true } }, handlers), "video-check").click();
  assert.deepEqual(calls.slice(2), [["retry", "m"], ["check"]]);
  assert.equal(act(videoCard({ id: "m", video: { ...VIDEO, state: "failed" } }, { ...handlers, blocked: true }), "video-retry").disabled, true);
  assert.equal(videoCard({ id: "m" }, handlers), null);
  assert.equal(videoCard({ id: "m", video: { state: "junk" } }, handlers), null);
});

const CLIP = { id: uuid(9), name: "video-1.mp4", media_type: "video/mp4", size: 2048, tool: "video.generate", created_at: null };

function chat(message, handlers = {}) {
  const noop = () => {};
  const view = createChatView({ onCopy: noop, onRegenerate: noop, onDownload: noop, video: { local: true, onReview: noop, onCancel: noop, onRetry: noop, onCheck: noop }, ...handlers });
  const answer = { id: "a", role: "assistant", parent: null, children: [], content: "", status: "done", ...message };
  view.render({ conversation: { id: "c", title: "t" }, nodes: new Map([["a", answer]]), path: [answer], streamingId: null, busy: false });
  return view.node;
}

test("the chat shows the live line, then the clip with its download, without any error", () => {
  const live = chat({ video: VIDEO });
  assert.match(byClass(live, "video-job")[0].textContent, /Chờ bạn duyệt/);
  assert.equal(byClass(live, "message-error").length, 0);
  const downloads = [];
  const done = chat({ content: "Đã tạo xong video dài 5 giây.", video: { ...VIDEO, state: "succeeded" }, artifacts: [CLIP] }, { onDownload: (artifact) => downloads.push(artifact.id) });
  assert.equal(byClass(done, "video-job").length, 0);
  assert.match(byClass(done, "artifact-chips")[0].textContent, /video-1\.mp4/);
  byText(done, "button", /Tải về/)[0].click();
  assert.deepEqual(downloads, [CLIP.id]);
  // A clip that could not join the answer is downloaded from its job: no other page offers it.
  const loose = chat({ video: { ...VIDEO, id: "abc", state: "succeeded" } });
  assert.equal(loose.querySelectorAll('[data-act="video-download"]')[0].attrs.href, "/api/v1/harness/generations/abc/artifact");
  // Other answers are drawn as before.
  assert.equal(byClass(chat({ content: "xin chào" }), "video-job").length, 0);
});

test("the finished clip is a playable artifact for the shared player, once that is merged", async (t) => {
  const { playerKind } = await import(`${AEVRA}/agent.js`);
  if (!playerKind) return t.skip("the media player of the music branch is not merged here yet");
  assert.equal(playerKind(CLIP), "video");
  const node = chat({ content: "Đã tạo xong video.", video: { ...VIDEO, state: "succeeded" }, artifacts: [CLIP] }, { loadMedia: async () => new Blob(["x"]) });
  assert.equal(byClass(node, "media-player").length, 1);
  assert.match(byClass(node, "media-player")[0].textContent, /Xem video/);
});

function composerWith(capability, handlers = {}) {
  const composer = createComposer({ getPreset: () => "auto", getSystemPrompt: () => "", onOpenContext: () => {}, onSend: () => true, ...handlers });
  composer.setVideoCapability(capability);
  const textarea = byTag(composer.node, "textarea")[0];
  return { composer, textarea, type: async (text) => { textarea.value = text; composer.setVideoCapability(capability); await wait(5); } };
}
const chip = (composer) => find(composer.node, (node) => node.dataset.tool === "video")[0];

test("a plain request offers the form as a chip and stays an ordinary message", async () => {
  const asked = [];
  const sent = [];
  const { composer, textarea, type } = composerWith(READY, { onVideo: (draft) => asked.push(draft), onSend: (draft) => { sent.push(draft.text); return true; } });
  await type("tạo cho tôi video 3 giây về mèo");
  chip(composer).click();
  assert.deepEqual(asked, [{ text: "tạo cho tôi video 3 giây về mèo", prompt: "mèo", seconds: 3, portrait: null, attachments: [] }]);
  assert.equal(textarea.value, "tạo cho tôi video 3 giây về mèo");
  composer.node.dispatch("submit");
  assert.deepEqual(sent, ["tạo cho tôi video 3 giây về mèo"]);
  assert.equal(chip(composer), undefined);
});

test("a message that was read first is sent once, unless it changed meanwhile or an answer runs", async () => {
  const sent = [];
  let stops = 0;
  const { composer, textarea, type } = composerWith(READY, { onStop: () => { stops += 1; }, onSend: (draft) => { sent.push([draft.text, draft.plain]); return draft.plain; } });
  await type("viết kịch bản video");
  composer.node.dispatch("submit");
  const asked = { text: "viết kịch bản video", attachments: [] };
  assert.equal(composer.holds(asked), true);
  textarea.value = "viết kịch bản video, à khoan";
  composer.sendPlain(asked);
  assert.equal(textarea.value, "viết kịch bản video, à khoan");
  textarea.value = "viết kịch bản video";
  assert.equal(composer.holds({ ...asked, attachments: [{ name: "a.png" }] }), false);
  composer.setBusy(true);
  composer.sendPlain(asked);
  composer.setBusy(false);
  composer.sendPlain(asked);
  assert.deepEqual(sent, [["viết kịch bản video", false], ["viết kịch bản video", true]]);
  assert.equal(textarea.value, "");
  assert.equal(stops, 0);
});

test("the chip can be hidden and never shows for other sentences or without the capability", async () => {
  const { composer, type } = composerWith(READY);
  await type("tạo video về mèo");
  find(composer.node, (node) => node.attrs["aria-label"] === "Ẩn gợi ý công cụ")[0].click();
  assert.equal(chip(composer), undefined);
  await type("tóm tắt video này");
  assert.equal(chip(composer), undefined);
  for (const capability of [null, OFF]) {
    const other = composerWith(capability);
    await other.type("tạo video về mèo");
    assert.equal(chip(other.composer), undefined);
  }
});

test("a paused CORE hides the chip and says so in the box", async () => {
  const { composer, type } = composerWith(READY);
  composer.setReadOnly("CORE đang tạm dừng cho tác vụ GPU; gửi lại được khoảng 10:30.");
  await type("tạo video về mèo");
  assert.equal(chip(composer), undefined);
  assert.match(byClass(composer.node, "composer-readonly")[0].textContent, /tạm dừng/);
});

test("a started video clears its text and its picture, and keeps the other files", () => {
  const { composer, textarea } = composerWith(READY);
  composer.useDraft("c");
  composer.seedDraft("c", { text: "/video mèo", attachments: [{ id: "1", name: "a.png", content: "x", size: 1, fileId: uuid(1) }, { id: "2", name: "b.txt", content: "y", size: 1 }] });
  composer.finishVideo(uuid(1));
  assert.equal(textarea.value, "");
  assert.deepEqual(byClass(composer.node, "chip-name").map((node) => node.textContent), ["b.txt"]);
});

test("app.js wires the form, the poller and the pause handling", () => {
  const source = fs.readFileSync(new URL(`${AEVRA}/app.js`, import.meta.url), "utf8");
  // A failed start keeps the draft: the form answers false to the composer, and the draft is cleared after the job exists.
  assert.ok(source.indexOf('post("/generations", request)') < source.indexOf("composer.finishVideo("));
  assert.match(source, /videoAbility = videoCapability\(status\)/);
  assert.match(source, /videos\.resume\(\)/);
  assert.match(source, /followVideos\(id, nodes\)/);
  // The poll of a server that is away backs off instead of failing every few seconds.
  assert.match(source, /gpuPoll\.errors \? Math\.min\(60000, 2500 \* 2 \*\* gpuPoll\.errors\)/);
  // Approval stays with the card of gpu_jobs.js; the video code never decides one.
  const video = fs.readFileSync(new URL(`${AEVRA}/video_job.js`, import.meta.url), "utf8");
  assert.ok(!/\/decision|scope_digest|\/gpu\/jobs/.test(video));
});

// --- spoken clips (ADR-235) ---
const TALKING = videoCapability({ video: { available: true, reason: "configured", sizes: [[832, 480], [480, 832]], seconds: 5, fps: 16, minutes: 13, dialogue: { available: true, reason: "configured", people: 6, lines: 12, minutes: 44 } } });

test("the spoken option hides the length and the picture and says what to expect", () => {
  assert.equal(field(videoForm({ capability: READY }), "video-talk"), undefined);
  const form = videoForm({ capability: TALKING, values: { prompt: "gia đình nói chuyện" }, pictures: PICTURES });
  const talk = field(form, "video-talk");
  choose(field(form, "video-picture"), uuid(1));
  assert.match(form.node.textContent, /video không có tiếng/);
  talk.checked = true;
  talk.dispatch("change");
  assert.match(form.node.textContent, /tối đa 6 người, 12 câu/);
  assert.match(form.node.textContent, /không khớp từng chữ/);
  const follows = videoForm({ capability: { ...TALKING, talk: { ...TALKING.talk, lips: true } }, values: { prompt: "gia đình nói chuyện", talk: true } });
  assert.match(follows.node.textContent, /cử động theo lời nói/);
  assert.doesNotMatch(follows.node.textContent, /không khớp từng chữ/);
  assert.match(form.node.textContent, /dừng tối đa 44 phút/);
  const hidden = byClass(form.node, "field").filter((node) => node.hidden);
  assert.equal(hidden.length, 2);
  assert.ok(byClass(form.node, "checkbox-row").some((node) => node.hidden));
  assert.deepEqual([form.read().talk, form.read().pictureId, form.read().picture], [true, null, null]);
  talk.checked = false;
  talk.dispatch("change");
  assert.equal(form.read().pictureId, uuid(1));
  assert.equal(videoForm({ capability: TALKING, values: { talk: true } }).read().talk, true);
});

test("a picture still uploading does not hold back a spoken clip", () => {
  const form = videoForm({ capability: TALKING, upload: () => new Promise(() => {}) });
  const input = find(form.node, (node) => node.attrs.type === "file")[0];
  input.files = [{ name: "moi.png" }];
  input.dispatch("change");
  assert.equal(form.read().uploading, true);
  const talk = field(form, "video-talk");
  talk.checked = true;
  talk.dispatch("change");
  assert.equal(form.read().uploading, false);
});

test("a host that cannot make spoken clips says why and never sends one", () => {
  const capability = { ...TALKING, talk: { ...TALKING.talk, available: false, reason: "dialogue_voice_unavailable" } };
  const form = videoForm({ capability, values: { talk: true } });
  assert.equal(field(form, "video-talk").disabled, true);
  assert.equal(form.read().talk, false);
  assert.match(form.node.textContent, /chưa sẵn sàng phần giọng đọc/);
});

test("the live line shows the script and who reads it", () => {
  const script = { title: "Cuối tuần", people: [{ name: "Bố", voice: "Minh Đức" }], lines: [{ name: "Bố", text: "Mình đi đâu <b>nhỉ</b>?" }] };
  const card = videoCard({ id: "m", video: { state: "awaiting_approval", gpuJobId: uuid(5), talk: true, width: 832, height: 480, script } }, {});
  assert.match(card.textContent, /Bố: Mình đi đâu <b>nhỉ<\/b>\?/);
  assert.match(card.textContent, /Giọng đọc: Bố \(Minh Đức\)/);
  assert.match(card.textContent, /có lời thoại/);
  assert.ok(act(card, "video-review"));
});

test("the form offers background music only on a host that can make it", () => {
  assert.equal(field(videoForm({ capability: READY }), "video-music"), undefined);
  const form = videoForm({ capability: { ...TALKING, music: true } });
  const music = field(form, "video-music");
  const kind = field(form, "video-music-kind");
  assert.deepEqual([music.checked, form.read().music], [false, false]);
  music.checked = true;
  music.dispatch("change");
  kind.value = "piano nhẹ";
  assert.deepEqual([form.read().music, form.read().musicKind], [true, "piano nhẹ"]);
  // What the message asked for is filled in, also when the last try lost its music.
  const again = videoForm({ capability: { ...TALKING, music: true }, values: { music: "failed", musicKind: "jazz" } }).read();
  assert.deepEqual([again.music, again.musicKind], [true, "jazz"]);
  assert.equal(videoForm({ capability: READY, values: { music: true } }).read().music, false);
});

// --- silent clips of several shots (ADR-227 §17) ---
const LONG = videoCapability({ video: { available: true, reason: "configured", sizes: [[832, 480], [480, 832]], seconds: 5, fps: 16, minutes: 13, long: { seconds: 30, minutes: 28 }, dialogue: { available: true, reason: "configured", people: 6, lines: 12, minutes: 44 } } });
const lengths = (form) => byTag(field(form, "video-seconds"), "option").length;
const notes = (form) => byClass(form.node, "note").filter((node) => !node.hidden).map((node) => node.textContent).join("\n");

test("the length starts at one shot and goes up to the longest clip", () => {
  const form = videoForm({ capability: LONG });
  assert.deepEqual([form.read().seconds, lengths(form), notes(form)], [5, 30, ""]);
  assert.match(form.node.textContent, /chat dừng tối đa 13 phút trong lúc tạo\./);
  choose(field(form, "video-seconds"), "30");
  assert.equal(form.read().seconds, 30);
  assert.match(notes(form), /gồm 6 cảnh quay nối nhau.*góc máy đổi sau mỗi cảnh/);
  assert.match(form.node.textContent, /vài phút vẽ ảnh.*dừng tối đa 28 phút.*đoạn ngắn thì ít hơn/);
  choose(field(form, "video-seconds"), "4");
  assert.equal(notes(form), "");
  assert.match(form.node.textContent, /tối đa 13 phút/);
});

test("a length above the maximum is cut in plain sight", () => {
  const form = videoForm({ capability: LONG, values: { seconds: 45 }, error: "Hãy mô tả video cần tạo." });
  assert.equal(form.read().seconds, 30);
  assert.match(notes(form), /Hãy mô tả video/);
  assert.match(notes(form), /vượt mức tối đa của video không lời là 30 giây/);
  assert.doesNotMatch(notes(form), /45/);
  // The user's own choice ends the sentence; a form that opens again before it keeps it.
  assert.match(notes(videoForm({ capability: LONG, values: form.read() })), /vượt mức/);
  choose(field(form, "video-seconds"), "20");
  assert.doesNotMatch(notes(form), /vượt mức/);
  assert.equal(videoForm({ capability: LONG, values: { seconds: 30 } }).read().seconds, 30);
});

test("a picture limits the clip to one shot, and the wished length comes back without it", () => {
  const form = videoForm({ capability: LONG, values: { seconds: 20 }, pictures: PICTURES });
  choose(field(form, "video-picture"), uuid(1));
  assert.deepEqual([form.read().seconds, lengths(form)], [5, 5]);
  assert.match(notes(form), /từ ảnh của bạn dài tối đa 5 giây\. Bỏ ảnh mở đầu thì được tới 30 giây/);
  assert.doesNotMatch(notes(form), /cảnh quay nối nhau|vượt mức/);
  // Also after the form opened again, for example without the consent.
  const again = videoForm({ capability: LONG, values: form.read(), pictures: PICTURES });
  assert.equal(again.read().seconds, 5);
  for (const each of [form, again]) {
    choose(field(each, "video-picture"), "");
    assert.deepEqual([each.read().seconds, lengths(each)], [20, 30]);
    assert.match(notes(each), /4 cảnh quay/);
  }
  // A host without long clips says nothing new about a picture.
  assert.equal(notes(videoForm({ capability: READY, pictures: PICTURES, values: { pictureId: uuid(1) } })), "");
});

test("the line about an unsure length goes once the user chose one", () => {
  const form = videoForm({ capability: LONG, values: { lengthHint: "Hãy kiểm tra lại ô Độ dài." } });
  assert.match(notes(form), /kiểm tra lại/);
  assert.equal(form.read().lengthHint, "Hãy kiểm tra lại ô Độ dài.");
  choose(field(form, "video-seconds"), "8");
  assert.doesNotMatch(notes(form), /kiểm tra lại/);
  assert.equal("lengthHint" in form.read(), false);
});

test("a spoken clip shows no line about the length of a silent one", () => {
  const form = videoForm({ capability: LONG, values: { talk: true, seconds: 45, lengthHint: "Hãy kiểm tra lại ô Độ dài." } });
  assert.equal(notes(form), "");
  assert.match(form.node.textContent, /Độ dài theo số câu, thường tối đa khoảng 40 giây/);
  const talk = field(form, "video-talk");
  talk.checked = false;
  talk.dispatch("change");
  assert.match(notes(form), /vượt mức/);
  assert.match(form.node.textContent, /tối đa 28 phút/);
});

test("the live line names the shots of a long clip", () => {
  const about = (video) => videoCard({ id: "m", video: { ...VIDEO, ...video } }, {}).textContent;
  assert.match(about({ seconds: 30, shots: 6 }), /30 giây · 6 cảnh/);
  assert.doesNotMatch(about({}), /cảnh/);
});

test("the editor of a question says whether it still holds the text that was read", () => {
  const noop = () => {};
  const view = createChatView({ onCopy: noop, onRegenerate: noop, onDownload: noop, onRerender: noop, onEdit: () => false, video: {} });
  const question = { id: "q", convId: "c", role: "user", parent: null, children: [], content: "/video mưa 30 giây" };
  const draw = () => view.render({ conversation: { id: "c", title: "t" }, nodes: new Map([["q", question]]), path: [question], streamingId: null, busy: false });
  draw();
  assert.equal(view.holdsEdit("q", question.content), false);
  act(view.node, "edit").click();
  assert.equal(view.holdsEdit("q", question.content), true);
  assert.equal(view.holdsEdit("other", question.content), false);
  view.discardEdit("c");
  assert.equal(view.holdsEdit("q", question.content), false);
});

test("the form has background sounds ticked on a host that can make them", () => {
  assert.equal(field(videoForm({ capability: READY }), "video-effects"), undefined);
  const able = { ...TALKING, effects: true };
  const form = videoForm({ capability: able, values: { effectsKind: "sóng" } });
  assert.deepEqual([form.read().effects, form.read().effectsKind], [true, "sóng"]);
  const hinted = videoForm({ capability: able, values: { soundHint: "Hãy xem lại" } });
  assert.match(hinted.node.textContent, /Hãy xem lại/);
  const box = field(form, "video-effects");
  box.checked = false;
  box.dispatch("change");
  assert.equal(form.read().effects, false);
  assert.equal(videoForm({ capability: able, values: { effects: false } }).read().effects, false);
  assert.equal(videoForm({ capability: able, values: { effects: "failed" } }).read().effects, true);
});
