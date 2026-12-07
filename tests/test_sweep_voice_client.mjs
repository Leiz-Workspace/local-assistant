/** Regressions for voice auto-release on stop and cancel, resumed truncated readings and dotted numbers. */
import assert from "node:assert/strict";
import test from "node:test";

import { MIN_SAMPLES } from "../apps/harness/static/aevra/voice/recorder.js";
import { POLL_MS, RESUME_MS, VoiceController, speechChunks, speechText } from "../apps/harness/static/aevra/voice/voice.js";

const flush = async (rounds = 12) => {
  for (let index = 0; index < rounds; index += 1) await new Promise((resolve) => setImmediate(resolve));
};

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((ok, fail) => {
    resolve = ok;
    reject = fail;
  });
  return { promise, resolve, reject };
}

/** One controller wired to fake devices, timers, playback and a scripted harness voice API. */
function harness({ consented = true, server = {}, autoRelease = false } = {}) {
  const calls = [];
  const timers = new Map();
  let nextTimer = 1;
  let now = 0;
  let uuid = 0;
  const media = { requests: 0, tracks: [], contexts: [], nodes: [], grant: null };
  const state = {
    status: { state: "idle", remaining: 24, operations_remaining: { speak: 24, transcribe: 24 }, preparations_remaining: 3, idle_release_seconds: 120, released: null, error: null, ...server },
    transcript: "xin chào Aevra",
    transcribe: null,
    speak: null,
    prepare: null,
  };
  const setTimer = (callback, delay) => {
    const id = nextTimer++;
    timers.set(id, { callback, at: now + delay });
    return id;
  };
  const clearTimer = (id) => timers.delete(id);
  const api = {
    status: async () => {
      calls.push(["status"]);
      return { ...state.status };
    },
    prepare: async () => {
      calls.push(["prepare"]);
      if (state.prepare) return state.prepare();
      state.status = { ...state.status, state: "preparing", preparations_remaining: state.status.preparations_remaining - 1 };
      const reply = { ...state.status };
      state.status = { ...state.status, state: "ready" };
      return reply;
    },
    release: async () => {
      calls.push(["release"]);
      state.status = { ...state.status, state: "idle", released: "owner" };
      return { code: "released" };
    },
    transcribe: async (blob, id, signal) => {
      calls.push(["transcribe", blob, id, signal]);
      if (state.transcribe) return state.transcribe(blob, id, signal);
      return { id, transcript: state.transcript, stages: { asr: 0.4 } };
    },
    speak: async (text, id, signal) => {
      calls.push(["speak", text, id, signal]);
      if (state.speak) return state.speak(text, id, signal);
      return { id, audio_base64: "UklGRiQAAABXQVZF", sample_count: 1 };
    },
    cancel: async (id) => {
      calls.push(["cancel", id]);
      return { code: "cancelled" };
    },
  };
  const recorder = {
    getUserMedia: async (options) => {
      media.requests += 1;
      calls.push(["getUserMedia", options]);
      if (media.grant) await media.grant();
      const track = { stopped: 0, onended: null, stop() { this.stopped += 1; } };
      media.tracks.push(track);
      return { getTracks: () => [track] };
    },
    createContext: (options) => {
      const context = {
        sampleRate: options.sampleRate,
        closed: false,
        destination: {},
        audioWorklet: { addModule: async (url) => calls.push(["worklet", url]) },
        createMediaStreamSource: () => ({ connect() {}, disconnect() {} }),
        resume: async () => {},
        close: async () => { context.closed = true; },
      };
      media.contexts.push(context);
      return context;
    },
    createNode: (_context, name) => {
      const node = { name, port: { onmessage: null }, onprocessorerror: null, connect() {}, disconnect() {} };
      media.nodes.push(node);
      return node;
    },
    setTimer,
    clearTimer,
  };
  const inserted = [];
  const played = [];
  const env = {
    api,
    recorder,
    consented,
    consentAnswers: [],
    confirmConsent: async () => {
      calls.push(["consent"]);
      return env.consentAnswers.length ? env.consentAnswers.shift() : true;
    },
    onConsent: () => calls.push(["consent_saved"]),
    insert: (target, text) => inserted.push([target, text]),
    unlockAudio: () => {
      calls.push(["unlock"]);
      return Promise.resolve();
    },
    playback: null,
    playAudio: async (audio, current) => {
      calls.push(["play", audio]);
      if (env.playback) await env.playback(audio, current);
      if (current()) played.push(audio);
    },
    stopAudio: () => calls.push(["stopAudio"]),
    setTimer,
    clearTimer,
    now: () => now,
    uuid: () => `00000000-0000-4000-8000-${String(++uuid).padStart(12, "0")}`,
    autoRelease: () => autoRelease,
    hidden: () => false,
    audit: (event) => calls.push(["audit", event]),
    onChange: () => {},
  };
  const voice = new VoiceController(env);
  /** Run due timers in time order while moving the fake clock forward. */
  async function advance(ms) {
    const end = now + ms;
    for (;;) {
      const due = [...timers.entries()].filter(([, timer]) => timer.at <= end).sort((a, b) => a[1].at - b[1].at)[0];
      if (!due) break;
      timers.delete(due[0]);
      now = Math.max(now, due[1].at);
      due[1].callback();
      await flush();
    }
    now = end;
    await flush();
  }
  /** Feed PCM frames to the active capture node. */
  function speak(samples) {
    const node = media.nodes.at(-1);
    // A stopped capture detaches its handler; later frames are simply not delivered.
    for (let left = samples; left > 0 && node.port.onmessage; left -= 2048) node.port.onmessage({ data: new Float32Array(Math.min(2048, left)).fill(0.1) });
  }
  const named = (name) => calls.filter((call) => call[0] === name);
  voice.setCapabilities({ enabled: true, dictation: true, read_aloud: true, conversation: false, idle_release_seconds: 120 });
  return { voice, env, calls, named, media, state, inserted, played, advance, speak, timers, setNow: (value) => { now = value; } };
}

async function recording(fixture, target = { key: "draft" }) {
  fixture.voice.toggleDictation(target);
  await flush();
  assert.equal(fixture.voice.mode, "recording");
  return target;
}

/** Count real sentence ends: a '.' between two digits belongs to a number. */
const sentenceEnds = (text) => (text.replace(/(?<=\d)\.(?=\d)/g, "").match(/[.!?…]/g) || []).length;

test("auto-release waits for the in-flight chunk after a stopped reading, then frees the group", async () => {
  for (const stop of [
    (voice) => voice.read("m1", "x"),
    (voice) => voice.stopReading("user_stopped"),
    (voice) => voice.handleKey({ key: "Escape" }),
  ]) {
    const fixture = harness({ server: { state: "ready" }, autoRelease: true });
    const replies = [];
    fixture.state.speak = (text, id) => {
      const reply = deferred();
      replies.push({ id, reply });
      return reply.promise;
    };
    fixture.voice.read("m1", "Câu thứ nhất của đoạn đọc.");
    await flush();
    assert.equal(replies.length, 1);
    stop(fixture.voice);
    assert.equal(fixture.voice.reading, null);
    await flush();
    assert.equal(fixture.named("release").length, 0, "never released from under a request on the wire");
    replies[0].reply.resolve({ id: replies[0].id, audio_base64: "QQ==" });
    await flush(20);
    assert.equal(fixture.named("release").length, 1);
    assert.equal(fixture.voice.resident, false);
    assert.equal(fixture.named("speak")[0][3].aborted, false);
    assert.deepEqual(fixture.named("cancel"), []);
  }
});

test("auto-release frees the group warmed by a cancelled, failed or too-short recording", async () => {
  const cases = {
    cancelled: (fixture) => fixture.voice.cancelDictation("user_cancelled"),
    escape: (fixture) => fixture.voice.handleKey({ key: "Escape" }),
    hidden: (fixture) => fixture.voice.onVisibility(true),
    mic_lost: (fixture) => fixture.media.tracks[0].onended(),
    too_short: (fixture, target) => {
      fixture.speak(MIN_SAMPLES - 1);
      fixture.voice.toggleDictation(target);
    },
  };
  for (const [name, end] of Object.entries(cases)) {
    const fixture = harness({ autoRelease: true });
    const target = await recording(fixture);
    await flush(20);
    assert.equal(fixture.named("prepare").length, 1, name);
    assert.equal(fixture.state.status.state, "ready", name);
    end(fixture, target);
    // The warm Prepare is still polling for ready; the release waits for it.
    await flush(20);
    assert.equal(fixture.named("release").length, 0, name);
    await fixture.advance(POLL_MS);
    assert.equal(fixture.voice.mode, "idle", name);
    assert.equal(fixture.named("transcribe").length, 0, name);
    assert.equal(fixture.named("release").length, 1, name);
    assert.equal(fixture.state.status.state, "idle", name);
  }
});

test("a recording cancelled while the group is still preparing releases it only once it is ready", async () => {
  const fixture = harness({ autoRelease: true });
  const gate = deferred();
  fixture.state.prepare = async () => {
    fixture.state.status = { ...fixture.state.status, state: "preparing" };
    const reply = { ...fixture.state.status };
    gate.promise.then(() => {
      fixture.state.status = { ...fixture.state.status, state: "ready" };
    });
    return reply;
  };
  await recording(fixture);
  await flush();
  fixture.voice.cancelDictation("user_cancelled");
  await fixture.advance(POLL_MS * 3);
  assert.equal(fixture.named("release").length, 0, "a preparing group is not released");
  gate.resolve();
  await fixture.advance(POLL_MS * 2);
  assert.equal(fixture.named("release").length, 1);
  assert.equal(fixture.state.status.state, "idle");
});

test("without auto-release, or when the owner releases, stop and cancel send no extra release", async () => {
  const off = harness({ server: { state: "ready" } });
  off.env.playback = () => new Promise(() => {});
  off.voice.read("m1", "Một câu để đọc.");
  await flush();
  off.voice.read("m1", "Một câu để đọc.");
  const target = await recording(off);
  off.speak(MIN_SAMPLES - 1);
  off.voice.toggleDictation(target);
  await recording(off);
  off.voice.cancelDictation("user_cancelled");
  await flush(20);
  assert.equal(off.named("release").length, 0);

  const owner = harness({ server: { state: "ready" }, autoRelease: true });
  owner.env.playback = () => new Promise(() => {});
  owner.voice.read("m1", "Một câu để đọc.");
  await flush();
  await owner.voice.release("owner");
  await flush(20);
  assert.equal(owner.named("release").length, 1, "the owner's release is the only one");

  const replaced = harness({ server: { state: "ready" }, autoRelease: true });
  const gate = deferred();
  replaced.env.playback = () => gate.promise;
  replaced.voice.read("m1", "Câu một.");
  await flush();
  replaced.voice.read("m2", "Câu hai.");
  await flush(20);
  assert.equal(replaced.named("release").length, 0, "a replacing reading keeps the group");
  gate.resolve();
  await flush(20);
  assert.equal(replaced.named("release").length, 1);
});

/** A server whose speak budget drops by one per call and whose Prepare renews it. */
function budgeted(fixture, budget = 24) {
  const { state } = fixture;
  const spoken = [];
  state.status = { ...state.status, state: "ready", operations_remaining: { speak: budget, transcribe: 24 } };
  state.speak = async (text, id) => {
    const left = state.status.operations_remaining.speak;
    if (left < 1) throw apiError("voice_closed");
    state.status = { ...state.status, operations_remaining: { ...state.status.operations_remaining, speak: left - 1 } };
    spoken.push(text);
    return { id, audio_base64: "QUFB" };
  };
  state.prepare = async () => {
    state.status = { ...state.status, state: "ready", operations_remaining: { speak: 24, transcribe: 24 }, preparations_remaining: state.status.preparations_remaining - 1 };
    return { ...state.status };
  };
  return spoken;
}

function apiError(code) {
  return Object.assign(new Error(code), { code });
}

const longAnswer = Array.from({ length: 40 }, (_, index) => `Đây là câu số ${index + 1} trong một câu trả lời rất dài để thử đọc to nhiều đoạn liên tiếp.`).join(" ");

test("clicking again after a truncated reading continues from the first unread chunk", async () => {
  const fixture = harness();
  const spoken = budgeted(fixture);
  const chunks = speechChunks(speechText(longAnswer));
  assert.ok(chunks.length > 24 && chunks.length <= 48, String(chunks.length));
  fixture.voice.read("long", longAnswer);
  await flush(400);
  assert.deepEqual(spoken, chunks.slice(0, 24));
  assert.equal(fixture.voice.notice.code, "read_truncated");
  assert.match(fixture.voice.notice.text, /đọc tiếp/);
  spoken.length = 0;
  const views = [];
  fixture.env.onChange = (voice) => {
    const state = voice.readingState("long");
    if (state?.phase === "playing") views.push(state.index);
  };
  fixture.voice.read("long", longAnswer);
  await flush(400);
  assert.deepEqual(spoken, chunks.slice(24), "the tail is read, not the start again");
  assert.equal(views[0], 24);
  assert.equal(views.at(-1), chunks.length - 1);
  assert.notEqual(fixture.voice.notice?.code, "read_truncated");
  // One Prepare renewed the budget; the per-group budget itself is unchanged.
  assert.equal(fixture.named("prepare").length, 1);
  assert.equal(fixture.named("release").length, 1);
  spoken.length = 0;
  fixture.voice.read("long", longAnswer);
  await flush(400);
  assert.equal(spoken[0], chunks[0], "after the tail is read, the next click starts over");
});

test("a changed answer or another message is read from the start, and an exact budget leaves nothing to resume", async () => {
  const fixture = harness();
  const spoken = budgeted(fixture);
  fixture.voice.read("long", longAnswer);
  await flush(400);
  assert.equal(fixture.voice.notice.code, "read_truncated");
  spoken.length = 0;
  const changed = `Mở đầu khác hẳn. ${longAnswer}`;
  fixture.voice.read("long", changed);
  await flush(400);
  assert.equal(spoken[0], speechChunks(speechText(changed))[0]);
  spoken.length = 0;
  fixture.voice.read("other", longAnswer);
  await flush(400);
  assert.equal(spoken[0], speechChunks(speechText(longAnswer))[0]);

  const exact = harness();
  const words = budgeted(exact);
  const answer = Array.from({ length: 72 }, (_, index) => `Câu ngắn số ${index + 1}.`).join(" ");
  const chunks = speechChunks(speechText(answer));
  assert.equal(chunks.length, 24);
  exact.voice.read("m", answer);
  await flush(400);
  assert.equal(words.length, 24);
  assert.equal(exact.voice.notice, null);
  assert.equal(exact.voice.resumes.size, 0);
  words.length = 0;
  exact.voice.read("m", answer);
  await flush(400);
  assert.equal(words[0], chunks[0]);
});

const otherAnswer = Array.from({ length: 40 }, (_, index) => `Một câu trả lời khác, câu thứ ${index + 1}, cũng đủ dài để vượt quá số lượt đọc của một phiên.`).join(" ");

test("each message keeps its own resume point, and a resumed click says it is continuing", async () => {
  const fixture = harness();
  const spoken = budgeted(fixture);
  const first = speechChunks(speechText(longAnswer));
  const second = speechChunks(speechText(otherAnswer));
  assert.ok(second.length > 24);
  fixture.voice.read("a", longAnswer);
  await flush(400);
  assert.equal(fixture.voice.notice.code, "read_truncated");
  fixture.voice.read("b", otherAnswer);
  await flush(400);
  assert.equal(fixture.voice.notice.code, "read_truncated");
  spoken.length = 0;
  fixture.voice.read("a", longAnswer);
  assert.equal(fixture.voice.notice.code, "read_resumed");
  await flush(400);
  assert.deepEqual(spoken, first.slice(24), "reading another long message does not lose the first one's tail");
  spoken.length = 0;
  // The group has eight speak calls left after A's sixteen-chunk tail, so B continues and stops again.
  const left = 24 - (first.length - 24);
  fixture.voice.read("b", otherAnswer);
  await flush(400);
  assert.deepEqual(spoken, second.slice(24, 24 + left));
  assert.equal(fixture.voice.notice.code, "read_truncated");
  spoken.length = 0;
  fixture.voice.read("b", otherAnswer);
  await flush(400);
  assert.deepEqual(spoken, second.slice(24 + left));
  assert.equal(fixture.voice.resumes.size, 0);
});

test("stopping a resumed reading starts the message over on the next click", async () => {
  const fixture = harness();
  const spoken = budgeted(fixture);
  const chunks = speechChunks(speechText(longAnswer));
  fixture.voice.read("a", longAnswer);
  await flush(400);
  spoken.length = 0;
  let plays = 0;
  fixture.env.playback = async () => {
    plays += 1;
    if (plays === 2) fixture.voice.read("a", longAnswer);
  };
  fixture.voice.read("a", longAnswer);
  await flush(400);
  assert.equal(spoken[0], chunks[24]);
  assert.equal(fixture.voice.reading, null);
  assert.equal(fixture.voice.resumes.size, 0);
  fixture.env.playback = null;
  spoken.length = 0;
  fixture.voice.read("a", longAnswer);
  assert.notEqual(fixture.voice.notice?.code, "read_resumed");
  await flush(400);
  assert.equal(spoken[0], chunks[0]);
});

test("a resume point expires after RESUME_MS, but holds up to the limit", async () => {
  const chunks = speechChunks(speechText(longAnswer));
  const late = harness();
  const lateSpoken = budgeted(late);
  late.voice.read("a", longAnswer);
  await flush(400);
  lateSpoken.length = 0;
  late.setNow(RESUME_MS + 1);
  late.voice.read("a", longAnswer);
  assert.notEqual(late.voice.notice?.code, "read_resumed");
  await flush(400);
  assert.equal(lateSpoken[0], chunks[0], "a stale point is not used");

  const edge = harness();
  const edgeSpoken = budgeted(edge);
  edge.voice.read("a", longAnswer);
  await flush(400);
  edgeSpoken.length = 0;
  edge.setNow(RESUME_MS);
  edge.voice.read("a", longAnswer);
  await flush(400);
  assert.equal(edgeSpoken[0], chunks[24]);
});

test("a resumed reading that fails keeps its point, and only the latest few messages are kept", async () => {
  const fixture = harness();
  const spoken = budgeted(fixture);
  const chunks = speechChunks(speechText(longAnswer));
  fixture.voice.read("a", longAnswer);
  await flush(400);
  fixture.state.status = { ...fixture.state.status, preparations_remaining: 0 };
  spoken.length = 0;
  fixture.voice.read("a", longAnswer);
  await flush(400);
  assert.equal(fixture.voice.notice.code, "rate_limited");
  assert.deepEqual(spoken, []);
  fixture.state.status = { ...fixture.state.status, preparations_remaining: 3 };
  fixture.voice.read("a", longAnswer);
  await flush(400);
  assert.equal(spoken[0], chunks[24], "the retry after a refused Prepare still continues");

  const many = harness();
  const words = budgeted(many);
  many.state.status = { ...many.state.status, preparations_remaining: 100 };
  for (let index = 0; index < 9; index += 1) {
    many.voice.read(`m${index}`, longAnswer);
    await flush(400);
  }
  assert.equal(many.voice.resumes.size, 8);
  words.length = 0;
  many.voice.read("m0", longAnswer);
  await flush(400);
  assert.equal(words[0], chunks[0], "the oldest point was dropped");
  words.length = 0;
  many.voice.read("m8", longAnswer);
  await flush(400);
  assert.equal(words[0], chunks[24]);
});

test("shutdown forgets every resume point", async () => {
  const fixture = harness();
  budgeted(fixture);
  fixture.voice.read("a", longAnswer);
  await flush(400);
  assert.equal(fixture.voice.resumes.size, 1);
  fixture.voice.shutdown();
  assert.equal(fixture.voice.resumes.size, 0);
});

test("speech chunks keep dotted numbers, decimals and versions whole", () => {
  for (const text of [
    "Giá iPhone là 25.990.000 đồng.",
    "Phiên bản Python 3.12.1 đã ra mắt.",
    "Tỷ lệ là 0.75 trên tổng số.",
  ]) assert.deepEqual(speechChunks(text), [text]);
  const mixed = "Xin chào. Giá là 1.250.000 đồng, giảm 3,5%.";
  assert.deepEqual(speechChunks(mixed), [mixed]);
  const many = Array.from({ length: 12 }, (_, index) => `Món ${index + 1} giá ${index + 1}.250.000 đồng.`).join(" ");
  const chunks = speechChunks(many);
  assert.ok(chunks.length > 1);
  assert.equal(chunks.join(" "), many);
  for (const chunk of chunks) {
    assert.ok(sentenceEnds(chunk) <= 3, chunk);
    assert.ok(!/\d\.$/.test(chunk.replace(/\.$/, "")) && !/^\d{3}\b/.test(chunk), chunk);
  }
});

test("a '.' without a digit on both sides still ends a sentence", () => {
  const one = { maxSentences: 1 };
  assert.deepEqual(speechChunks("Năm 2024. 5 người đến.", one), ["Năm 2024.", "5 người đến."]);
  assert.deepEqual(speechChunks("Bước 1.Tiếp theo là bước hai.", one), ["Bước 1.", "Tiếp theo là bước hai."]);
  assert.deepEqual(speechChunks("Câu một.Câu hai.", one), ["Câu một.", "Câu hai."]);
  assert.deepEqual(speechChunks("Số .5 và 7. Hết.", one), ["Số .", "5 và 7.", "Hết."]);
  assert.deepEqual(speechChunks("Giá 25.990.000 đồng. Hết.", one), ["Giá 25.990.000 đồng.", "Hết."]);
});
