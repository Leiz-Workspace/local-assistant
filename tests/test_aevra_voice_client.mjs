/** Aevra dictation and read-aloud client logic with fake devices, fake timers and a scripted voice API. */
import assert from "node:assert/strict";
import test from "node:test";

import { MAX_SAMPLES, MIN_SAMPLES, WORKLET_NAME, WORKLET_URL, captureError, waveBlob } from "../apps/harness/static/aevra/voice/recorder.js";
import {
  DRAIN_MS,
  MAX_CHUNK_CHARS,
  MAX_CHUNK_SENTENCES,
  MAX_SPEAK_BYTES,
  NOTICE_MS,
  POLL_MS,
  PREPARE_TIMEOUT_MS,
  RESIDENT_POLL_MS,
  VoiceController,
  joinDictation,
  speechChunks,
  speechText,
  voiceCode,
  voiceOffNote,
} from "../apps/harness/static/aevra/voice/voice.js";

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

function apiError(code) {
  return Object.assign(new Error(code), { code });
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
      // Like the server: every Prepare renews the calls of the group.
      state.status = { ...state.status, state: "ready", operations_remaining: { speak: 24, transcribe: 24 } };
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

test("loading voice and reading its status never asks for the microphone", async () => {
  const { voice, media, named } = harness();
  await voice.refresh();
  assert.equal(media.requests, 0);
  assert.equal(named("getUserMedia").length, 0);
  assert.deepEqual(named("status").length, 1);
  assert.equal(named("prepare").length, 0);
  assert.equal(voice.micView().disabled, false);
});

test("without the server capability the mic stays disabled and never records", async () => {
  const { voice, media, named } = harness();
  voice.setCapabilities({ enabled: false, dictation: false, read_aloud: false });
  assert.equal(voice.micView().disabled, true);
  await voice.startDictation({ key: "draft" });
  assert.equal(media.requests, 0);
  assert.equal(voice.notice.code, "unavailable");
  voice.setCapabilities({ enabled: true, dictation: true, read_aloud: true });
  voice.setEnabled(false);
  assert.equal(voice.micView().disabled, true);
  await voice.startDictation({ key: "draft" });
  assert.equal(voice.notice.code, "disabled");
  assert.equal(named("getUserMedia").length, 0);
});

test("a stack started without voice names the guard's reason and still never records", async () => {
  const { voice, media, named } = harness();
  voice.setCapabilities({ enabled: false, dictation: false, read_aloud: false, reason: "vram_low" });
  assert.equal(voice.offReason, "vram_low");
  await voice.startDictation({ key: "draft" });
  assert.equal(voice.notice.code, "off_vram_low");
  assert.match(voice.notice.text, /6 GiB/);
  voice.read("m1", "Xin chào.");
  assert.equal(voice.notice.code, "off_vram_low");
  assert.equal(voice.reading, null);
  assert.equal(media.requests, 0);
  assert.equal(named("getUserMedia").length, 0);
  assert.equal(named("prepare").length, 0);
  voice.setCapabilities({ enabled: false, reason: "operator_disabled" });
  await voice.startDictation({ key: "draft" });
  assert.equal(voice.notice.code, "off_operator_disabled");
  voice.setCapabilities({ enabled: false, reason: "made_up" });
  assert.equal(voice.offReason, null);
  await voice.startDictation({ key: "draft" });
  assert.equal(voice.notice.code, "unavailable");
  voice.setCapabilities({ enabled: true, dictation: true, read_aloud: true, reason: "vram_low" });
  assert.equal(voice.offReason, null);
  voice.setCapabilities(null);
  assert.equal(voice.offReason, null);
});

test("the voice-off note covers every guard reason and falls back for unknown ones", () => {
  assert.match(voiceOffNote("vram_low"), /VRAM/);
  assert.match(voiceOffNote("operator_disabled"), /--no-voice/);
  assert.match(voiceOffNote("gpu_unknown"), /VRAM/);
  for (const reason of [undefined, null, "", "VRAM_LOW", "<script>"]) {
    assert.match(voiceOffNote(reason), /ASSISTANT_VOICE_ENABLED=0/);
  }
  for (const reason of ["vram_low", "operator_disabled", "gpu_unknown", null]) {
    assert.match(voiceOffNote(reason), /không gửi âm thanh ra dịch vụ bên ngoài/);
  }
});

test("the consent notice appears once and declining never touches the microphone", async () => {
  const fixture = harness({ consented: false });
  const { voice, env, media, named } = fixture;
  env.consentAnswers.push(false);
  await voice.startDictation({ key: "draft" });
  assert.equal(media.requests, 0);
  assert.equal(voice.mode, "idle");
  assert.equal(named("consent_saved").length, 0);
  await recording(fixture);
  assert.equal(named("consent").length, 2);
  assert.equal(named("consent_saved").length, 1);
  voice.cancelDictation();
  await recording(fixture);
  assert.equal(named("consent").length, 2);
  assert.equal(media.requests, 2);
  voice.cancelDictation();
});

test("dictation releases the tracks on stop, transcribes once and only inserts the text", async () => {
  const fixture = harness();
  const { voice, media, named, inserted, calls } = fixture;
  const target = await recording(fixture);
  assert.deepEqual(named("worklet").map((call) => call[1]), [WORKLET_URL]);
  assert.equal(media.nodes[0].name, WORKLET_NAME);
  assert.equal(named("getUserMedia")[0][1].video, false);
  fixture.speak(MIN_SAMPLES + 4000);
  voice.toggleDictation(target);
  assert.equal(media.tracks[0].stopped, 1);
  assert.equal(media.contexts[0].closed, true);
  await fixture.advance(POLL_MS);
  await flush();
  const [request] = named("transcribe");
  assert.equal(request[1].type, "audio/wav");
  assert.equal(request[1].size, 44 + 2 * (MIN_SAMPLES + 4000));
  assert.match(request[2], /^[0-9a-f-]{36}$/);
  assert.deepEqual(inserted, [[target, "xin chào Aevra"]]);
  assert.equal(voice.mode, "idle");
  assert.equal(voice.notice.code, "inserted");
  // The client only speaks to the voice routes; nothing reaches chat.
  const names = new Set(calls.map((call) => call[0]));
  for (const name of names) assert.ok(["getUserMedia", "worklet", "status", "prepare", "transcribe", "audit"].includes(name), name);
});

test("the twenty second cap stops at exactly 320000 samples and still transcribes", async () => {
  const fixture = harness({ server: { state: "ready" } });
  const { voice, media, named } = fixture;
  await recording(fixture);
  fixture.speak(MAX_SAMPLES + 5000);
  assert.equal(media.tracks[0].stopped, 1);
  await flush();
  const [request] = named("transcribe");
  assert.equal(request[1].size, 44 + 2 * MAX_SAMPLES);
  assert.equal(request[1].size, 640044);
  assert.equal(voice.mode, "idle");
});

test("the twenty second timer stops a capture whose frames stall", async () => {
  const fixture = harness({ server: { state: "ready" } });
  const { voice, media, named } = fixture;
  await recording(fixture);
  fixture.speak(MIN_SAMPLES * 2);
  await fixture.advance(19999);
  assert.equal(voice.mode, "recording");
  assert.equal(voice.view().timer, "0:19 / 0:20");
  await fixture.advance(1);
  assert.equal(media.tracks[0].stopped, 1);
  assert.equal(named("transcribe").length, 1);
});

test("Escape and a hidden page stop the tracks and discard the audio", async () => {
  const fixture = harness({ server: { state: "ready" } });
  const { voice, media, named } = fixture;
  assert.equal(voice.handleKey({ key: "Escape" }), false);
  await recording(fixture);
  fixture.speak(MIN_SAMPLES * 2);
  assert.equal(voice.handleKey({ key: "Enter" }), false);
  assert.equal(voice.handleKey({ key: "Escape" }), true);
  assert.equal(media.tracks[0].stopped, 1);
  assert.equal(media.contexts[0].closed, true);
  assert.equal(voice.mode, "idle");
  await recording(fixture);
  fixture.speak(MIN_SAMPLES * 2);
  voice.onVisibility(true);
  assert.equal(media.tracks[1].stopped, 1);
  assert.equal(voice.mode, "idle");
  await fixture.advance(30000);
  assert.equal(named("transcribe").length, 0);
});

test("a microphone grant that arrives after cancel is released at once", async () => {
  const fixture = harness();
  const { voice, media } = fixture;
  const grant = deferred();
  media.grant = () => grant.promise;
  voice.toggleDictation({ key: "draft" });
  await flush();
  assert.equal(voice.mode, "requesting");
  voice.toggleDictation({ key: "draft" });
  assert.equal(voice.mode, "idle");
  grant.resolve();
  await flush();
  assert.equal(media.tracks[0].stopped, 1);
  assert.equal(media.contexts.length, 0);
  assert.equal(voice.mode, "idle");
});

test("a transcript that arrives after cancel is dropped without aborting the request or sending cancel", async () => {
  const fixture = harness({ server: { state: "ready" } });
  const { voice, state, named, inserted } = fixture;
  const late = deferred();
  state.transcribe = () => late.promise;
  const target = await recording(fixture);
  fixture.speak(MIN_SAMPLES * 2);
  voice.toggleDictation(target);
  await flush();
  assert.equal(voice.mode, "transcribing");
  const [, , id, signal] = named("transcribe")[0];
  assert.equal(voice.handleKey({ key: "Escape" }), true);
  assert.equal(voice.mode, "idle");
  // Aborting or cancelling would retire the group and spend a Prepare (3 per 10 minutes).
  assert.equal(signal.aborted, false);
  await flush();
  assert.deepEqual(named("cancel"), []);
  assert.ok(voice.inflight, "the request is still tracked until it finishes");
  late.resolve({ id, transcript: "muộn" });
  await flush();
  assert.deepEqual(inserted, []);
  assert.equal(voice.inflight, null);
  assert.equal(voice.mode, "idle");
  assert.equal(voice.notice, null);
});

test("microphone and length failures become finite notices without an upload", async () => {
  const denied = harness();
  denied.env.recorder.getUserMedia = async () => { throw Object.assign(new Error("private detail"), { name: "NotAllowedError" }); };
  await denied.voice.startDictation({ key: "draft" });
  await flush();
  assert.equal(denied.voice.notice.code, "mic_denied");
  assert.equal(denied.voice.mode, "idle");

  const lost = harness();
  await recording(lost);
  lost.media.tracks[0].onended();
  assert.equal(lost.media.tracks[0].stopped, 1);
  assert.equal(lost.voice.notice.code, "mic_lost");

  const short = harness();
  const target = await recording(short);
  short.speak(MIN_SAMPLES - 1);
  short.voice.toggleDictation(target);
  await flush();
  assert.equal(short.voice.notice.code, "too_short");
  assert.equal(short.named("transcribe").length, 0);

  const invalid = harness();
  await recording(invalid);
  invalid.media.nodes[0].port.onmessage({ data: new Float32Array([NaN]) });
  assert.equal(invalid.voice.notice.code, "mic_failed");
  assert.equal(invalid.media.tracks[0].stopped, 1);

  assert.equal(captureError({ name: "NotFoundError" }), "mic_missing");
  assert.equal(captureError({ name: "NotReadableError" }), "mic_busy");
  assert.equal(captureError(new TypeError("x")), "mic_failed");
});

test("a rate-limited or GPU-busy Prepare stops before any transcription", async () => {
  const limited = harness({ server: { preparations_remaining: 0 } });
  const target = await recording(limited);
  limited.speak(MIN_SAMPLES * 2);
  limited.voice.toggleDictation(target);
  await flush();
  assert.equal(limited.voice.notice.code, "rate_limited");
  assert.equal(limited.named("prepare").length, 0);
  assert.equal(limited.named("transcribe").length, 0);

  const gpu = harness();
  gpu.state.prepare = async () => { throw apiError("voice_gpu_busy"); };
  // The refusal arrives while the microphone is open and ends the recording by itself.
  gpu.voice.toggleDictation({});
  await flush();
  assert.equal(gpu.voice.mode, "idle");
  assert.equal(gpu.voice.notice.code, "gpu_busy");
  assert.equal(gpu.named("prepare").length, 1);
  assert.equal(gpu.named("transcribe").length, 0);
});

test("a failed Prepare is reported once and not retried by the same dictation", async () => {
  const fixture = harness();
  fixture.state.prepare = async () => {
    fixture.state.status = { ...fixture.state.status, state: "preparing" };
    const reply = { ...fixture.state.status };
    fixture.state.status = { ...fixture.state.status, state: "error", error: "dependency_failed" };
    return reply;
  };
  const target = await recording(fixture);
  fixture.speak(MIN_SAMPLES * 2);
  fixture.voice.toggleDictation(target);
  await fixture.advance(POLL_MS * 4);
  assert.equal(fixture.named("prepare").length, 1);
  assert.equal(fixture.voice.notice.code, "dependency_failed");
});

test("an exhausted transcribe budget releases the group and prepares a fresh one", async () => {
  const fixture = harness({ server: { state: "ready", operations_remaining: { speak: 24, transcribe: 0 } } });
  const target = await recording(fixture);
  fixture.speak(MIN_SAMPLES * 2);
  fixture.voice.toggleDictation(target);
  await fixture.advance(POLL_MS);
  const order = fixture.calls.map((call) => call[0]).filter((name) => ["release", "prepare", "transcribe"].includes(name));
  assert.deepEqual(order, ["release", "prepare", "transcribe"]);
});

/** Make every Prepare load the reader alone, as the server does when the GPU is crowded. */
function crowded(fixture) {
  fixture.state.prepare = async () => {
    const left = fixture.state.status.preparations_remaining - 1;
    fixture.state.status = { ...fixture.state.status, state: "preparing", preparations_remaining: left };
    const reply = { ...fixture.state.status };
    fixture.state.status = { ...fixture.state.status, state: "ready", operations_remaining: { speak: 24, transcribe: 0 } };
    return reply;
  };
}

test("a crowded GPU stops the recording at once and sends no audio", async () => {
  const fixture = harness();
  crowded(fixture);
  await recording(fixture);
  await fixture.advance(POLL_MS * 2);
  assert.equal(fixture.voice.mode, "idle");
  assert.equal(fixture.voice.notice.code, "gpu_busy");
  assert.equal(fixture.named("prepare").length, 1);
  assert.equal(fixture.named("transcribe").length, 0);
  assert.equal(fixture.inserted.length, 0);
});

test("dictation without a Prepare left keeps the reader that is ready", async () => {
  const fixture = harness({ server: { state: "ready", preparations_remaining: 0, operations_remaining: { speak: 24, transcribe: 0 } } });
  const target = await recording(fixture);
  fixture.speak(MIN_SAMPLES * 2);
  fixture.voice.toggleDictation(target);
  await fixture.advance(POLL_MS);
  assert.equal(fixture.voice.notice.code, "rate_limited");
  assert.equal(fixture.named("release").length, 0);
  fixture.voice.read("m1", "Xin chào Aevra.");
  await fixture.advance(POLL_MS);
  assert.equal(fixture.named("speak").length, 1);
});

test("reading aloud does not inherit the refusal of a dictation still preparing", async () => {
  const fixture = harness();
  crowded(fixture);
  await recording(fixture);
  fixture.voice.cancelDictation();
  fixture.voice.read("m1", "Xin chào Aevra.");
  await fixture.advance(POLL_MS * 6);
  assert.equal(fixture.named("prepare").length, 1);
  assert.equal(fixture.named("speak").length, 1);
  assert.equal(fixture.played.length, 1);
});

test("speech text drops code, links and model control markers", () => {
  const text = speechText([
    "# Kết quả",
    "Xem **chi tiết** tại [trang này](https://example.org/a) hoặc https://example.org/b.",
    "```python",
    "print('không đọc')",
    "```",
    "- Mục một",
    "| Cột | Giá trị |",
    "|---|---|",
    "| A | 1 |",
    "Lệnh `uv run` <|im_start|> <en>xong</en>\u0007",
    "---",
  ].join("\n"));
  assert.ok(!text.includes("https"));
  assert.ok(!text.includes("print"));
  assert.ok(!text.includes("<|") && !text.includes("<en>") && !/[<>|`*#]/.test(text));
  assert.ok(!/[\u0000-\u001f]/.test(text));
  assert.match(text, /^Kết quả\. Xem chi tiết tại trang này hoặc đường dẫn\./);
  assert.ok(text.includes("Bỏ qua khối code."));
  assert.ok(text.includes("Mục một."));
  assert.ok(text.includes("A, 1."));
  assert.equal(speechText("```\nchỉ có code\n```"), "Bỏ qua khối code.");
  assert.equal(speechText(""), "");
  assert.equal(speechText("***\n\n   "), "");
});

test("speech chunks keep order and every word within the server bounds", () => {
  const sentences = Array.from({ length: 40 }, (_, index) => `Câu thứ ${index + 1} nói về giọng đọc Trúc Ly trên máy local.`);
  const text = sentences.join(" ");
  const chunks = speechChunks(text);
  assert.ok(chunks.length > 1);
  assert.equal(chunks.join(" "), text);
  const encoder = new TextEncoder();
  for (const chunk of chunks) {
    assert.ok(chunk.length + 4 * (chunk.match(/\d/g)?.length || 0) <= MAX_CHUNK_CHARS, chunk);
    assert.ok(encoder.encode(chunk).length <= MAX_SPEAK_BYTES);
    assert.ok((chunk.match(/[.!?…]/g) || []).length <= MAX_CHUNK_SENTENCES);
  }
  const long = Array.from({ length: 120 }, () => "chữ").join(" ");
  const pieces = speechChunks(long);
  assert.ok(pieces.length > 1);
  assert.equal(pieces.join(" "), long);
  assert.ok(pieces.every((piece) => piece.length <= MAX_CHUNK_CHARS));
  const word = speechChunks("a".repeat(1000));
  assert.ok(word.every((piece) => piece.length <= MAX_CHUNK_CHARS));
  assert.equal(word.join("").replaceAll(" ", ""), "a".repeat(1000));
  assert.deepEqual(speechChunks("   "), []);
  assert.deepEqual(speechChunks("... !!!"), []);
});

test("read aloud plays chunks in order, prefetches one, and a second click stops without aborting the in-flight chunk", async () => {
  const fixture = harness({ server: { state: "ready" } });
  const { voice, env, state, named, calls, played } = fixture;
  const replies = [];
  state.speak = (text, id) => {
    const reply = deferred();
    replies.push({ text, id, reply });
    return reply.promise;
  };
  const playing = [];
  env.playback = () => {
    const done = deferred();
    playing.push(done);
    return done.promise;
  };
  const answer = Array.from({ length: 12 }, (_, index) => `Đây là câu số ${index + 1} của câu trả lời.`).join(" ");
  voice.read("m1", answer);
  // Audio output is unlocked inside the click, before any request.
  assert.equal(calls[0][0], "unlock");
  assert.deepEqual(voice.readingState("m1"), { phase: "loading", index: 0, total: speechChunks(speechText(answer)).length });
  await flush();
  assert.equal(replies.length, 1);
  replies[0].reply.resolve({ id: replies[0].id, audio_base64: "QQ==" });
  await flush();
  assert.equal(voice.readingState("m1").phase, "playing");
  assert.equal(replies.length, 2, "the next chunk is synthesized while the first plays");
  playing[0].resolve();
  await flush();
  assert.deepEqual(played, ["QQ=="]);
  assert.equal(voice.view().stopReading, true);
  voice.read("m1", answer);
  assert.equal(voice.readingState("m1"), null);
  assert.equal(named("speak")[1][3].aborted, false);
  await flush();
  assert.deepEqual(named("cancel"), []);
  assert.ok(named("stopAudio").length >= 1);
  replies[1].reply.resolve({ id: replies[1].id, audio_base64: "Qg==" });
  await flush();
  // The late chunk is dropped and no further chunk is requested.
  assert.equal(named("play").length, 1);
  assert.equal(named("speak").length, 2);
  assert.equal(voice.inflight, null);
});

test("a chunk refused by the reading policy is skipped and the rest still plays", async () => {
  const fixture = harness({ server: { state: "ready" } });
  let count = 0;
  fixture.state.speak = async (_text, id) => {
    count += 1;
    if (count === 2) throw apiError("voice_invalid_input");
    return { id, audio_base64: `A${count}==` };
  };
  const answer = Array.from({ length: 9 }, (_, index) => `Câu đọc thử số ${index + 1} dài vừa phải cho một đoạn.`).join(" ");
  const total = speechChunks(speechText(answer)).length;
  assert.ok(total >= 3);
  fixture.voice.read("m2", answer);
  await flush(40);
  assert.equal(fixture.played.length, total - 1);
  assert.ok(!fixture.played.includes("A2=="));
  assert.equal(fixture.voice.notice.code, "read_skipped");
  assert.equal(fixture.voice.reading, null);
});

test("reading stops at the remaining speak budget and a broken reply ends with a notice", async () => {
  const fixture = harness({ server: { state: "ready", operations_remaining: { speak: 1, transcribe: 24 } } });
  const answer = Array.from({ length: 9 }, (_, index) => `Câu đọc thử số ${index + 1} dài vừa phải cho một đoạn.`).join(" ");
  fixture.voice.read("m3", answer);
  await flush(40);
  assert.equal(fixture.named("speak").length, 1);
  assert.equal(fixture.voice.notice.code, "read_truncated");

  const broken = harness({ server: { state: "ready" } });
  broken.state.speak = async () => ({ id: "00000000-0000-4000-8000-999999999999", audio_base64: "QQ==" });
  broken.voice.read("m4", "Một câu ngắn.");
  await flush(20);
  assert.equal(broken.voice.notice.code, "invalid_result");
  assert.equal(broken.played.length, 0);

  const empty = harness({ server: { state: "ready" } });
  empty.voice.read("m5", "```\ncode\n```\nhttps://example.org");
  assert.equal(empty.named("speak").length, 0);
});

test("dictation and reading never overlap", async () => {
  const fixture = harness({ server: { state: "ready" } });
  const { voice, named } = fixture;
  fixture.env.playback = () => new Promise(() => {});
  voice.read("m1", "Một câu để đọc.");
  await flush();
  assert.ok(voice.reading);
  await recording(fixture);
  assert.equal(voice.reading, null);
  assert.ok(named("stopAudio").length >= 1);
  voice.read("m1", "Một câu để đọc.");
  assert.equal(voice.notice.code, "dictation_active");
  assert.equal(voice.reading, null);
  voice.cancelDictation();
});

test("release reasons from the server become notices and Tắt giọng nói releases", async () => {
  const fixture = harness({ server: { state: "ready" } });
  const { voice, state, named } = fixture;
  await voice.refresh();
  assert.equal(voice.view().kind, "resident");
  assert.equal(voice.view().release, true);
  state.status = { ...state.status, state: "idle", released: "unhealthy" };
  await fixture.advance(RESIDENT_POLL_MS);
  assert.equal(voice.notice.code, "released_unhealthy");
  await fixture.advance(NOTICE_MS);
  assert.equal(voice.notice, null);
  state.status = { ...state.status, state: "ready", released: null };
  await voice.refresh();
  await voice.release("owner");
  assert.equal(named("release").length, 1);
  assert.equal(voice.notice.code, "released_owner");
  assert.equal(voice.resident, false);
});

test("auto-release frees the group right after a dictation", async () => {
  const fixture = harness({ server: { state: "ready" }, autoRelease: true });
  const target = await recording(fixture);
  fixture.speak(MIN_SAMPLES * 2);
  fixture.voice.toggleDictation(target);
  await flush(20);
  assert.equal(fixture.inserted.length, 1);
  assert.equal(fixture.named("release").length, 1);
});

test("a lost session stops capture and forgets the voice group", async () => {
  const fixture = harness({ server: { state: "ready" } });
  await fixture.voice.refresh();
  await recording(fixture);
  fixture.voice.shutdown("session_lost");
  assert.equal(fixture.media.tracks[0].stopped, 1);
  assert.equal(fixture.voice.server, null);
  assert.equal(fixture.voice.view(), null);
});

test("voice code and spacing helpers stay finite", () => {
  assert.equal(voiceCode(apiError("voice_no_speech")), "no_speech");
  assert.equal(voiceCode(apiError("session_required")), "session_required");
  assert.equal(voiceCode(apiError("something_new")), "dependency_failed");
  assert.equal(voiceCode(apiError("voice_memory_low")), "memory_low");
  assert.equal(voiceCode(Object.assign(new Error("x"), { name: "AbortError" })), "cancelled");
  assert.deepEqual(joinDictation("", "xin chào"), { value: "xin chào", caret: 8 });
  assert.deepEqual(joinDictation("Hỏi:", "xin chào"), { value: "Hỏi: xin chào", caret: 13 });
  assert.deepEqual(joinDictation("ab", "X", 1, 1), { value: "a X b", caret: 4 });
  assert.deepEqual(joinDictation("a cũ b", "mới", 2, 4), { value: "a mới b", caret: 5 });
  assert.throws(() => waveBlob([], 0));
  assert.throws(() => waveBlob([new Float32Array(2)], MAX_SAMPLES + 1));
});

test("no voice flow reads or writes browser storage", async () => {
  const touched = [];
  const spy = (name) => new Proxy({}, { get: (_target, key) => { touched.push([name, String(key)]); return () => null; } });
  const saved = Object.fromEntries(["localStorage", "sessionStorage", "indexedDB", "caches"].map((name) => [name, Object.getOwnPropertyDescriptor(globalThis, name)]));
  for (const name of Object.keys(saved)) Object.defineProperty(globalThis, name, { configurable: true, get: () => spy(name) });
  try {
    const fixture = harness({ consented: false });
    const target = await recording(fixture);
    fixture.speak(MIN_SAMPLES * 2);
    fixture.voice.toggleDictation(target);
    await fixture.advance(POLL_MS);
    fixture.voice.read("m1", "Câu một. Câu hai.");
    await flush(30);
    await fixture.voice.release("owner");
    assert.equal(fixture.inserted.length, 1);
    assert.equal(fixture.played.length, 1);
  } finally {
    for (const [name, descriptor] of Object.entries(saved)) {
      if (descriptor) Object.defineProperty(globalThis, name, descriptor);
      else delete globalThis[name];
    }
  }
  assert.deepEqual(touched, []);
});

test("the voice API sends raw WAV and JSON with the browser boundary headers", async () => {
  const fetches = [];
  let unauthorized = 1;
  globalThis.window ??= { addEventListener() {} };
  const previousFetch = globalThis.fetch;
  globalThis.fetch = async (url, options) => {
    fetches.push({ url, options });
    if (url === "/ui/session/bootstrap") return { ok: true, status: 200, json: async () => ({}) };
    if (url.endsWith("/voice/transcribe") && unauthorized-- > 0) return { ok: false, status: 401, json: async () => ({}) };
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  };
  try {
    const { API, voiceApi } = await import("../apps/harness/static/aevra/api.js");
    const blob = new Blob([new Uint8Array(44)], { type: "audio/wav" });
    const id = "00000000-0000-4000-8000-000000000001";
    const abort = new AbortController();
    await voiceApi.transcribe(blob, id, abort.signal);
    const uploads = fetches.filter((call) => call.url === `${API}/voice/transcribe`);
    assert.equal(uploads.length, 2, "one bootstrap retry after a 401");
    for (const { options } of uploads) {
      assert.equal(options.method, "POST");
      assert.equal(options.body, blob);
      assert.equal(options.signal, abort.signal);
      assert.equal(options.credentials, "same-origin");
      assert.deepEqual(options.headers, { "X-Harness-UI": "1", "Content-Type": "audio/wav", "X-Voice-Id": id });
    }
    await voiceApi.speak("Xin chào", id, abort.signal);
    const speak = fetches.at(-1);
    assert.equal(speak.url, `${API}/voice/speak`);
    assert.deepEqual(JSON.parse(speak.options.body), { text: "Xin chào" });
    assert.deepEqual(speak.options.headers, { "X-Harness-UI": "1", "X-Voice-Id": id, "Content-Type": "application/json" });
    await voiceApi.cancel(id);
    const cancel = fetches.at(-1);
    assert.equal(cancel.options.keepalive, true);
    assert.deepEqual(JSON.parse(cancel.options.body), { id });
    await voiceApi.prepare();
    const prepare = fetches.at(-1);
    assert.equal(prepare.url, `${API}/voice/prepare`);
    assert.equal(prepare.options.body, undefined);
    assert.deepEqual(prepare.options.headers, { "X-Harness-UI": "1" });
    await voiceApi.release();
    assert.equal(fetches.at(-1).url, `${API}/voice/release`);
    await voiceApi.status();
    assert.equal(fetches.at(-1).options.method, undefined);
  } finally {
    globalThis.fetch = previousFetch;
  }
});

/** A reading whose second chunk is held on the wire, for the stop and replace tests. */
async function heldReading(fixture) {
  const replies = [];
  fixture.state.speak = (text, id) => {
    const reply = deferred();
    replies.push({ text, id, reply });
    return reply.promise;
  };
  fixture.voice.read("m1", "Câu thứ nhất của đoạn đọc.");
  await flush();
  assert.equal(replies.length, 1);
  return replies;
}

test("stopping a reading, reading another message or Escape never aborts and never sends cancel", async () => {
  for (const stop of [
    (voice) => voice.stopReading("user_stopped"),
    (voice) => voice.read("m1", "x"),
    (voice) => voice.handleKey({ key: "Escape" }),
  ]) {
    const fixture = harness({ server: { state: "ready" } });
    const replies = await heldReading(fixture);
    stop(fixture.voice);
    assert.equal(fixture.voice.reading, null);
    await flush();
    const [, , , signal] = fixture.named("speak")[0];
    assert.equal(signal.aborted, false);
    assert.deepEqual(fixture.named("cancel"), []);
    replies[0].reply.resolve({ id: replies[0].id, audio_base64: "QQ==" });
    await flush();
    assert.deepEqual(fixture.played, []);
    assert.equal(fixture.named("speak").length, 1);
    assert.equal(fixture.voice.notice, null);
  }
});

test("a new reading waits for the stale chunk to finish before sending its own", async () => {
  const fixture = harness({ server: { state: "ready" } });
  const { voice, named } = fixture;
  const replies = await heldReading(fixture);
  voice.read("m2", "Một câu khác.");
  await flush();
  assert.equal(voice.readingState("m2").phase, "loading");
  assert.equal(named("speak").length, 1, "nothing is sent while the stale request is on the wire");
  replies[0].reply.resolve({ id: replies[0].id, audio_base64: "QQ==" });
  await flush();
  assert.equal(named("speak").length, 2);
  replies[1].reply.resolve({ id: replies[1].id, audio_base64: "Qg==" });
  await flush();
  assert.deepEqual(fixture.played, ["Qg=="]);
  assert.deepEqual(named("cancel"), []);
  assert.ok(named("speak").every((call) => call[3].aborted === false));
});

test("a stale request that fails is still drained and the next one proceeds", async () => {
  const fixture = harness({ server: { state: "ready" } });
  const { voice, named } = fixture;
  const replies = await heldReading(fixture);
  voice.stopReading("user_stopped");
  voice.read("m2", "Một câu khác.");
  await flush();
  replies[0].reply.reject(apiError("voice_timeout"));
  await flush();
  assert.equal(named("speak").length, 2);
  assert.equal(voice.notice, null, "a stale failure is not reported");
  replies[1].reply.resolve({ id: replies[1].id, audio_base64: "Qg==" });
  await flush();
  assert.deepEqual(fixture.played, ["Qg=="]);
});

test("the drain is bounded: past DRAIN_MS the stale request is aborted once and the next proceeds", async () => {
  const fixture = harness({ server: { state: "ready" } });
  const { voice, named, calls } = fixture;
  const replies = await heldReading(fixture);
  voice.read("m2", "Một câu khác.");
  await flush();
  await fixture.advance(DRAIN_MS - 1);
  assert.equal(named("speak").length, 1);
  assert.equal(named("speak")[0][3].aborted, false);
  await fixture.advance(1);
  assert.equal(named("speak")[0][3].aborted, true);
  assert.ok(calls.some((call) => call[0] === "audit" && call[1] === "voice_drain_timeout"));
  assert.equal(named("speak").length, 2);
  assert.deepEqual(named("cancel"), []);
  replies[0].reply.resolve({ id: replies[0].id, audio_base64: "QQ==" });
  replies[1].reply.resolve({ id: replies[1].id, audio_base64: "Qg==" });
  await flush();
  assert.deepEqual(fixture.played, ["Qg=="]);
});

test("starting dictation while reading stops the reading without aborting its chunk", async () => {
  const fixture = harness({ server: { state: "ready" } });
  const { voice, named, inserted } = fixture;
  const replies = await heldReading(fixture);
  const target = await recording(fixture);
  assert.equal(voice.reading, null);
  assert.equal(named("speak")[0][3].aborted, false);
  assert.deepEqual(named("cancel"), []);
  fixture.speak(MIN_SAMPLES * 2);
  voice.toggleDictation(target);
  await flush();
  assert.equal(named("transcribe").length, 0, "the transcription waits for the stale chunk");
  replies[0].reply.resolve({ id: replies[0].id, audio_base64: "QQ==" });
  await flush();
  assert.equal(named("transcribe").length, 1);
  assert.deepEqual(inserted, [[target, "xin chào Aevra"]]);
  assert.deepEqual(fixture.played, []);
});

test("a cancelled transcription is not aborted and a new dictation waits for it", async () => {
  const fixture = harness({ server: { state: "ready" } });
  const { voice, state, named, inserted } = fixture;
  const late = deferred();
  state.transcribe = () => late.promise;
  let target = await recording(fixture);
  fixture.speak(MIN_SAMPLES * 2);
  voice.toggleDictation(target);
  await flush();
  const [, , firstId, signal] = named("transcribe")[0];
  voice.toggleDictation(target);
  assert.equal(voice.mode, "idle");
  state.transcribe = null;
  target = await recording(fixture, { key: "second" });
  fixture.speak(MIN_SAMPLES * 2);
  voice.toggleDictation(target);
  await flush();
  assert.equal(named("transcribe").length, 1);
  late.resolve({ id: firstId, transcript: "muộn" });
  await flush();
  assert.equal(signal.aborted, false);
  assert.equal(named("transcribe").length, 2);
  assert.deepEqual(inserted, [[target, "xin chào Aevra"]]);
  assert.deepEqual(named("cancel"), []);
});

test("busy and retiring are polled until ready, never treated as ready", async () => {
  const fixture = harness({ server: { state: "busy" } });
  const { voice, state, named } = fixture;
  let resolved = false;
  const ready = voice.ensureReady("speak").then((status) => {
    resolved = true;
    return status;
  });
  await flush();
  assert.equal(resolved, false);
  await fixture.advance(POLL_MS * 3);
  assert.equal(resolved, false);
  state.status = { ...state.status, state: "retiring" };
  await fixture.advance(POLL_MS * 2);
  assert.equal(resolved, false);
  state.status = { ...state.status, state: "ready" };
  await fixture.advance(POLL_MS);
  assert.equal(resolved, true);
  assert.equal((await ready).state, "ready");
  assert.equal(named("prepare").length, 0);
  assert.equal(named("release").length, 0);
});

test("a group that retires while waiting is prepared once, and a busy wait still times out", async () => {
  const fixture = harness({ server: { state: "retiring" } });
  const { voice, state, named } = fixture;
  const ready = voice.ensureReady("transcribe");
  await flush();
  state.status = { ...state.status, state: "idle", released: "owner" };
  // One poll sees idle and prepares; the next sees the fresh group ready.
  await fixture.advance(POLL_MS * 2);
  assert.equal((await ready).state, "ready");
  assert.equal(named("prepare").length, 1);

  const stuck = harness({ server: { state: "busy" } });
  const waiting = stuck.voice.ensureReady("speak");
  const outcome = waiting.then(() => "ready", (error) => error.code);
  await flush();
  await stuck.advance(PREPARE_TIMEOUT_MS + POLL_MS * 2);
  assert.equal(await outcome, "timeout");
  assert.equal(stuck.named("prepare").length, 0);
});

test("an exhausted budget on a busy group waits for ready before release and Prepare", async () => {
  const fixture = harness({ server: { state: "busy", operations_remaining: { speak: 0, transcribe: 24 } } });
  const { voice, state, calls } = fixture;
  const ready = voice.ensureReady("speak");
  await fixture.advance(POLL_MS * 2);
  assert.equal(fixture.named("release").length, 0, "a busy group is never released from under its request");
  state.status = { ...state.status, state: "ready" };
  await fixture.advance(POLL_MS * 2);
  await ready;
  const order = calls.map((call) => call[0]).filter((name) => ["release", "prepare"].includes(name));
  assert.deepEqual(order, ["release", "prepare"]);
});
