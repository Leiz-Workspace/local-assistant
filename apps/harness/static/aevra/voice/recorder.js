/** Explicit microphone capture for dictation: bounded 16 kHz PCM in memory and immediate track release. */
export const RATE = 16000;
export const MAX_RECORD_SECONDS = 20;
export const MAX_SAMPLES = MAX_RECORD_SECONDS * RATE;
// The server refuses clips shorter than one second (audio.decode_wave).
export const MIN_SAMPLES = RATE;
export const MAX_FRAME = 2048;
export const PERMISSION_TIMEOUT_MS = 30000;
export const WORKLET_URL = "/aevra/voice/capture-worklet.js";
export const WORKLET_NAME = "aevra-capture";

/** Encode admitted mono samples as the canonical PCM16 WAV the harness accepts. */
export function waveBlob(chunks, count) {
  if (!Number.isInteger(count) || count < 1 || count > MAX_SAMPLES) throw new Error("invalid_pcm");
  const bytes = new ArrayBuffer(44 + count * 2);
  const view = new DataView(bytes);
  const text = new TextEncoder();
  new Uint8Array(bytes, 0, 4).set(text.encode("RIFF"));
  view.setUint32(4, 36 + count * 2, true);
  new Uint8Array(bytes, 8, 8).set(text.encode("WAVEfmt "));
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, RATE, true);
  view.setUint32(28, RATE * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  new Uint8Array(bytes, 36, 4).set(text.encode("data"));
  view.setUint32(40, count * 2, true);
  let index = 0;
  for (const chunk of chunks) {
    for (const sample of chunk) {
      if (!Number.isFinite(sample) || index >= count) throw new Error("invalid_pcm");
      const value = Math.max(-1, Math.min(1, sample));
      view.setInt16(44 + index * 2, Math.round(value * (value < 0 ? 32768 : 32767)), true);
      index += 1;
    }
  }
  if (index !== count) throw new Error("invalid_pcm");
  return new Blob([bytes], { type: "audio/wav" });
}

/** Map a getUserMedia or audio graph failure to a finite code without keeping its message. */
export function captureError(error) {
  const name = error?.name;
  if (name === "NotAllowedError" || name === "SecurityError") return "mic_denied";
  if (name === "NotFoundError" || name === "OverconstrainedError") return "mic_missing";
  if (name === "NotReadableError" || name === "AbortError") return "mic_busy";
  return "mic_failed";
}

/**
 * One user-requested capture at a time. States: idle, requesting, recording, done, cancelled, error.
 * A finished capture is published once as "done" with the WAV blob (or null when nothing was captured).
 */
export class DictationRecorder {
  /** Inject browser capabilities or test doubles; nothing is acquired here. */
  constructor(env, onState) {
    this.env = env;
    this.onState = onState;
    this.state = "idle";
    this.generation = 0;
    this.session = null;
  }

  /** Publish a lifecycle state with an optional finite detail (code or blob). */
  publish(state, detail = null) {
    this.state = state;
    this.env.audit?.(`capture_${state}`);
    this.onState(state, detail);
  }

  /** Stop every track synchronously, then retire graph nodes and close the context. */
  release(session) {
    this.env.clearTimer(session.timer);
    session.timer = null;
    for (const track of session.stream?.getTracks?.() ?? []) {
      track.onended = null;
      track.stop();
    }
    if (session.node) {
      session.node.port.onmessage = null;
      session.node.onprocessorerror = null;
      session.node.disconnect?.();
    }
    session.source?.disconnect?.();
    const closing = session.context?.close?.();
    closing?.catch?.(() => this.env.audit?.("capture_context_close_failed"));
    session.stream = session.context = session.source = session.node = null;
    session.chunks = [];
    session.count = 0;
  }

  /** Request a fresh device after an explicit action; a cancelled late acquisition is disposed of. */
  async start() {
    if (this.state === "requesting" || this.state === "recording") return;
    const id = ++this.generation;
    const session = { chunks: [], count: 0, stream: null, context: null, source: null, node: null, timer: null };
    this.session = session;
    this.publish("requesting");
    session.timer = this.env.setTimer(() => this.cancel("permission_timeout"), PERMISSION_TIMEOUT_MS);
    try {
      // Same raw capture as the D74-qualified recorder: no browser gain, echo or noise processing.
      session.stream = await this.env.getUserMedia({ audio: { channelCount: 1, echoCancellation: false, noiseSuppression: false, autoGainControl: false }, video: false });
      if (id !== this.generation) return this.release(session);
      session.context = this.env.createContext({ sampleRate: RATE });
      if (session.context.sampleRate !== RATE) throw new Error("unsupported_rate");
      await session.context.audioWorklet.addModule(WORKLET_URL);
      if (id !== this.generation) return this.release(session);
      session.source = session.context.createMediaStreamSource(session.stream);
      session.node = this.env.createNode(session.context, WORKLET_NAME);
      session.node.port.onmessage = (event) => this.accept(id, event.data);
      session.node.onprocessorerror = () => this.fail(id, "mic_failed");
      for (const track of session.stream.getTracks()) track.onended = () => this.fail(id, "mic_lost");
      session.source.connect(session.node);
      session.node.connect(session.context.destination);
      await session.context.resume();
      if (id !== this.generation) return this.release(session);
      this.env.clearTimer(session.timer);
      session.timer = this.env.setTimer(() => this.stop(), MAX_RECORD_SECONDS * 1000);
      this.publish("recording");
    } catch (error) {
      if (id !== this.generation) return this.release(session);
      this.fail(id, error?.message === "unsupported_rate" ? "mic_failed" : captureError(error));
    }
  }

  /** Admit bounded finite frames only for the current active capture. */
  accept(id, data) {
    if (id !== this.generation || this.state !== "recording") return;
    if (data === "limit") return this.stop();
    const session = this.session;
    if (!(data instanceof Float32Array) || !data.length || data.length > MAX_FRAME || data.some((value) => !Number.isFinite(value))) {
      return this.fail(id, "mic_failed");
    }
    const room = MAX_SAMPLES - session.count;
    const frame = data.length > room ? data.subarray(0, room) : data;
    session.chunks.push(frame.slice());
    session.count += frame.length;
    if (session.count >= MAX_SAMPLES) this.stop();
  }

  /** Stop capture now and publish only the audio admitted before the stop. */
  stop() {
    if (this.state === "requesting") return this.cancel("user_cancelled");
    if (this.state !== "recording") return;
    ++this.generation;
    const session = this.session;
    const chunks = session.chunks;
    const count = session.count;
    this.release(session);
    this.session = null;
    let blob = null;
    try {
      blob = count >= MIN_SAMPLES ? waveBlob(chunks, count) : null;
    } catch {
      return this.publish("error", "mic_failed");
    } finally {
      chunks.length = 0;
    }
    this.publish("done", blob);
  }

  /** End a capture with a failure code and keep nothing. */
  fail(id, code) {
    if (id !== this.generation) return;
    ++this.generation;
    if (this.session) this.release(this.session);
    this.session = null;
    this.publish("error", code);
  }

  /** Cancel acquisition or recording without keeping audio. */
  cancel(reason = "user_cancelled") {
    if (this.state !== "requesting" && this.state !== "recording") return;
    ++this.generation;
    if (this.session) this.release(this.session);
    this.session = null;
    this.publish("cancelled", reason);
  }
}
