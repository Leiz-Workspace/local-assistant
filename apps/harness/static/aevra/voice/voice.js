/** Dictation and read-aloud client logic: the microphone state machine, speech text, chunking and playback order. */
import { DictationRecorder, MAX_RECORD_SECONDS } from "./recorder.js";
import { withoutSkipped } from "../markdown.js";

export const LANE_LABEL = "Đọc chính tả / Đọc to (D74 ASR+TTS)";
export const VOICE_NAME = "Trúc Ly";
// The reading policy refuses longer text (reading_policy.py:60).
export const MAX_SPEAK_BYTES = 2048;
// One TTS request must stay under 20 s of audio and 256 normalized characters per sentence (prosody.py).
export const MAX_CHUNK_CHARS = 160;
export const MAX_CHUNK_SENTENCES = 3;
// Twenty seconds of 16 kHz PCM16 WAV is 640 044 bytes, about 853 kB in base64.
export const MAX_AUDIO_BASE64 = 1400000;
export const MAX_TRANSCRIPT = 8192;
export const PREPARE_TIMEOUT_MS = 180000;
export const POLL_MS = 500;
export const RESIDENT_POLL_MS = 5000;
export const NOTICE_MS = 8000;
// A request whose result is no longer wanted runs to completion (the server bounds one operation at 65 s);
// aborting it or sending /cancel would retire the group and spend one of the three Prepares per 10 minutes.
export const DRAIN_MS = 70000;
// A reading cut short by the speak budget may continue on a later click for this long; after it, it starts over.
export const RESUME_MS = 600000;
const MAX_RESUMES = 8;
const STALE = Symbol("stale");
const RESIDENT = new Set(["preparing", "ready", "busy", "retiring"]);
const RELEASE_REASONS = new Set(["owner", "idle", "revoked", "unhealthy", "expired", "shutdown"]);

export const CONSENT_TEXT = "Giọng nói chạy hoàn toàn trên máy này: Qwen3-ASR nhận dạng tiếng Việt và VieNeu-TTS đọc bằng giọng Trúc Ly. Âm thanh chỉ nằm trong RAM của máy chủ, bị xóa ngay sau mỗi lượt, không gửi ra ngoài và không lưu trong trình duyệt. Mỗi lần ghi cần bấm nút micro, tối đa 20 giây; văn bản nhận dạng được chèn vào khung soạn để bạn sửa và tự gửi. Trình duyệt sẽ hỏi quyền micro.";

export const VOICE_TEXT = {
  inserted: "Đã chèn văn bản vào khung soạn. Kiểm tra rồi tự bấm Gửi.",
  too_short: "Bản ghi ngắn hơn 1 giây nên không gửi đi nhận dạng.",
  no_speech: "Không nghe thấy lời nói trong bản ghi.",
  mic_denied: "Micro đang bị chặn. Cho phép micro cho Aevra trong trình duyệt hoặc hệ điều hành rồi thử lại.",
  mic_missing: "Không tìm thấy micro.",
  mic_busy: "Micro đang được ứng dụng khác dùng.",
  mic_failed: "Không ghi âm được. Kiểm tra micro rồi thử lại.",
  mic_lost: "Micro bị ngắt giữa chừng; đã dừng ghi và bỏ bản ghi.",
  permission_timeout: "Chưa nhận được quyền micro nên đã hủy.",
  unavailable: "Stack này chưa bật giọng nói.",
  disabled: "Giọng nói đang tắt trong Cài đặt › Giọng nói.",
  rate_limited: "Đã chuẩn bị giọng nói 3 lần trong 10 phút. Hãy chờ vài phút rồi thử lại.",
  busy: "Giọng nói đang bận với thao tác khác. Thử lại sau giây lát.",
  gpu_busy: "GPU đang bận (đang tạo ảnh hoặc không đủ khoảng 5,5 GiB trống để nạp nhận dạng giọng nói); hãy thử lại sau. Đọc to vẫn dùng được nếu GPU chỉ thiếu chỗ.",
  closed: "Phiên giọng nói đã đóng hoặc hết lượt. Bấm lại để chuẩn bị phiên mới.",
  timeout: "Xử lý giọng nói quá thời gian và đã dừng.",
  invalid_input: "Dữ liệu giọng nói không hợp lệ.",
  invalid_result: "Bộ giọng nói trả về kết quả không hợp lệ.",
  dependency_failed: "Không nạp hoặc chạy được bộ giọng nói local. Kiểm tra tài nguyên máy rồi thử lại.",
  memory_low: "Máy đang thiếu RAM trống (giọng nói cần khoảng 14 GiB trống để khởi động). Đợi việc nặng khác trên máy xong rồi thử lại.",
  retirement_unverified: "Giọng nói không tắt sạch nên bị khóa; cần khởi động lại stack.",
  cancelled: "Đã hủy thao tác giọng nói.",
  audio_failed: "Không phát được âm thanh trên thiết bị này.",
  session_required: "Phiên local đã hết hạn.",
  network_unavailable: "Không kết nối được tới Aevra web.",
  nothing_to_read: "Câu trả lời không có phần chữ để đọc.",
  read_skipped: "Có đoạn không đọc được (ví dụ chứa đường dẫn hoặc mã) nên đã bỏ qua.",
  read_truncated: "Đã đọc phần đầu; phiên giọng nói hết lượt đọc. Bấm lại để chuẩn bị phiên mới và đọc tiếp phần còn lại.",
  read_resumed: "Đang đọc tiếp phần còn lại của lần trước. Dừng rồi bấm lại để nghe từ đầu.",
  dictation_active: "Đang ghi âm hoặc nhận dạng; dừng trước khi đọc to.",
  released_owner: "Đã tắt giọng nói và giải phóng GPU.",
  released_idle: "Đã tự tắt giọng nói sau 120 giây không dùng để giải phóng GPU.",
  released_revoked: "Phiên đăng nhập bị thu hồi nên giọng nói đã tắt.",
  released_unhealthy: "Giọng nói đã tắt vì GPU hoặc RAM xuống dưới ngưỡng an toàn (ví dụ khi đọc ảnh hoặc context dài).",
  released_expired: "Phiên giọng nói đã hết thời hạn 8 phút và đã tắt.",
  released_shutdown: "Máy chủ đang tắt nên giọng nói đã dừng.",
  off_vram_low: "Stack khởi động không còn đủ VRAM cho giọng nói (cần ≥ 6 GiB trống sau khi nạp model) nên giọng nói đang tắt.",
  off_operator_disabled: "Stack được khởi động không kèm giọng nói (aevra-stack up --no-voice).",
  off_gpu_unknown: "Lúc khởi động stack không đọc được VRAM nên giọng nói đang tắt.",
};

/** Why the running stack has no voice, as reported by /status (ADR-201 S7); unknown reasons are ignored. */
export const VOICE_OFF_REASONS = ["vram_low", "operator_disabled", "gpu_unknown"];

/** Explain a stack started without voice; Aevra never sends audio to an outside service. */
export function voiceOffNote(reason) {
  const base = VOICE_OFF_REASONS.includes(reason)
    ? VOICE_TEXT[`off_${reason}`]
    : "Stack đang chạy chưa bật giọng nói (ASSISTANT_VOICE_ENABLED=0, hoặc máy chủ khởi động thiếu VRAM).";
  return `${base} Aevra không gửi âm thanh ra dịch vụ bên ngoài.`;
}

/** A finite voice failure code carried through promise chains. */
export class VoiceFailure extends Error {
  constructor(code) {
    super(code);
    this.code = code;
  }
}

/** Reduce any API, abort or local error to one finite voice code. */
export function voiceCode(error) {
  if (error?.name === "AbortError") return "cancelled";
  const raw = typeof error?.code === "string" ? error.code : "";
  const code = raw.startsWith("voice_") ? raw.slice(6) : raw;
  return Object.hasOwn(VOICE_TEXT, code) ? code : "dependency_failed";
}

export function voiceMessage(code) {
  return VOICE_TEXT[code] || VOICE_TEXT.dependency_failed;
}

function clock(seconds) {
  return `0:${String(Math.max(0, Math.floor(seconds))).padStart(2, "0")}`;
}

/** Insert dictated text at the selection with single spaces around it; returns the new value and caret. */
export function joinDictation(value, text, start = value.length, end = start) {
  const before = value.slice(0, start);
  const after = value.slice(end);
  const lead = before && !/\s$/.test(before) ? " " : "";
  const trail = after && !/^\s/.test(after) ? " " : "";
  const inserted = lead + text + trail;
  return { value: before + inserted + after, caret: before.length + inserted.length };
}

const URL_PATTERN = /\b(?:https?:\/\/|www\.)[^\s<>()]+/gi;

/** Turn one Markdown answer into plain Vietnamese reading text; code blocks and links are not read out. */
export function speechText(markdown) {
  const lines = [];
  let fence = null;
  for (const line of withoutSkipped(markdown).normalize("NFC").split("\n")) {
    const marker = line.match(/^\s*(`{3,}|~{3,})/);
    if (fence) {
      if (marker && marker[1][0] === fence[0] && marker[1].length >= fence.length) fence = null;
      continue;
    }
    if (marker) {
      fence = marker[1];
      lines.push("Bỏ qua khối code.");
      continue;
    }
    if (/^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$/.test(line) || /^\s*([-*_])(\s*\1){2,}\s*$/.test(line)) continue;
    let text = line
      .replace(/^\s{0,3}#{1,6}\s+/, "")
      .replace(/^\s*(>\s?)+/, "")
      .replace(/^\s*(?:[-*+]|\d{1,3}[.)])\s+(\[[ xX]\]\s+)?/, "")
      .replace(/!\[([^\]]*)\]\([^)]*\)/g, "$1")
      .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1")
      .replace(/<(?:https?:\/\/|mailto:)[^>]*>/gi, " đường dẫn ")
      .replace(URL_PATTERN, " đường dẫn ")
      .replace(/<\/?[A-Za-z][^>]*>/g, " ")
      .replace(/`+([^`]*)`+/g, "$1")
      .replace(/(\*{1,3}|_{1,3}|~~)(?=\S)([^*_~]*?\S)\1/g, "$2")
      .replace(/[*~`#]/g, " ")
      .replace(/\|/g, ", ")
      .replace(/[<>]/g, " ")
      .replace(/[\u0000-\u001f\u007f\u200b-\u200f\u2028\u2029\ufeff]/g, " ")
      .replace(/\s+/g, " ")
      .replace(/\s+,/g, ",")
      .replace(/,(\s*,)+/g, ",")
      .replace(/^[\s,]+|[\s,]+$/g, "");
    if (!text || !/[\p{L}\p{N}]/u.test(text)) continue;
    if (!/[.!?…:;,]$/.test(text)) text += ".";
    lines.push(text);
  }
  return lines.join(" ").replace(/\s+/g, " ").trim();
}

/** Spoken weight of a piece: digits grow into words when the server normalizes numbers. */
function weight(text) {
  return text.length + 4 * (text.match(/\d/g)?.length || 0);
}

/** Greedily join parts while each joined piece stays within the weight limit. */
function pack(parts, max) {
  const out = [];
  let current = "";
  for (const part of parts) {
    if (!part) continue;
    const joined = current ? `${current} ${part}` : part;
    if (current && weight(joined) > max) {
      out.push(current);
      current = part;
    } else current = joined;
  }
  if (current) out.push(current);
  return out;
}

/** Split one over-long sentence at clause marks, then at spaces, then inside a word. */
function splitLong(sentence, max) {
  if (weight(sentence) <= max) return [sentence];
  const out = [];
  for (const clause of pack(sentence.split(/(?<=[,;:–—])\s+/), max)) {
    if (weight(clause) <= max) {
      out.push(clause);
      continue;
    }
    const words = [];
    for (const word of clause.split(" ")) {
      if (weight(word) <= max) words.push(word);
      else for (let index = 0, step = Math.max(1, Math.floor(max / 5)); index < word.length; index += step) words.push(word.slice(index, index + step));
    }
    out.push(...pack(words, max));
  }
  return out;
}

/** Split reading text into ordered TTS requests at sentence boundaries, each within the server bounds. */
export function speechChunks(text, { maxChars = MAX_CHUNK_CHARS, maxSentences = MAX_CHUNK_SENTENCES } = {}) {
  const clean = String(text || "").replace(/\s+/g, " ").trim();
  if (!clean) return [];
  // A '.' between two digits (25.990.000, 0.75, 3.12.1) is part of a number, not a sentence end.
  const sentences = (clean.match(/(?:[^.!?…]|(?<=\d)\.(?=\d))+(?:[.!?…]+["'”’)\]]*|$)|[.!?…]+/g) || [clean]).map((part) => part.trim()).filter(Boolean);
  const chunks = [];
  let current = [];
  let size = 0;
  for (const piece of sentences.flatMap((sentence) => splitLong(sentence, maxChars))) {
    const cost = weight(piece);
    if (current.length && (size + 1 + cost > maxChars || current.length >= maxSentences)) {
      chunks.push(current.join(" "));
      current = [];
      size = 0;
    }
    size += (current.length ? 1 : 0) + cost;
    current.push(piece);
  }
  if (current.length) chunks.push(current.join(" "));
  const encoder = new TextEncoder();
  return chunks.filter((chunk) => /[\p{L}\p{N}]/u.test(chunk) && encoder.encode(chunk).length <= MAX_SPEAK_BYTES);
}

/** Play complete WAV chunks in order through one AudioContext created inside the user's click. */
export function browserPlayer(AudioContextClass = globalThis.AudioContext) {
  let context = null;
  let source = null;
  let finish = null;
  function stop() {
    const done = finish;
    finish = null;
    if (source) {
      source.onended = null;
      try { source.stop(); } catch { /* already stopped */ }
      source.disconnect();
      source = null;
    }
    if (context) {
      context.close().catch(() => {});
      context = null;
    }
    done?.();
  }
  return {
    unlock() {
      stop();
      if (!AudioContextClass) return Promise.reject(new VoiceFailure("audio_failed"));
      const created = new AudioContextClass();
      context = created;
      return created.resume().then(() => {
        if (created.state !== "running") throw new VoiceFailure("audio_failed");
      });
    },
    async play(encoded, current) {
      const active = context;
      if (!active) throw new VoiceFailure("audio_failed");
      const raw = Uint8Array.from(globalThis.atob(encoded), (char) => char.charCodeAt(0));
      const buffer = await active.decodeAudioData(raw.buffer);
      if (!current() || context !== active) return;
      await new Promise((resolve) => {
        finish = resolve;
        source = active.createBufferSource();
        source.buffer = buffer;
        source.connect(active.destination);
        source.onended = () => {
          if (finish !== resolve) return;
          finish = null;
          source?.disconnect();
          source = null;
          resolve();
        };
        source.start();
      });
    },
    stop,
  };
}

/**
 * The microphone and speaker state machine. Dictation: idle, consent, requesting, recording (20 s cap),
 * transcribing, then the transcript is inserted into the draft or an error notice is shown. Reading: one
 * message at a time, chunk by chunk, with the next chunk synthesized while the current one plays.
 * Nothing here touches the microphone until startDictation, and nothing is written to browser storage.
 */
export class VoiceController {
  constructor(env) {
    this.env = env;
    this.capabilities = null;
    this.offReason = null;
    this.enabled = true;
    this.consented = env.consented === true;
    this.mode = "idle";
    this.phase = null;
    this.server = null;
    this.notice = null;
    this.reading = null;
    this.generation = 0;
    this.operation = null;
    this.target = null;
    this.startedAt = 0;
    this.readyTask = null;
    this.readyKind = null;
    this.pollTimer = null;
    this.noticeTimer = null;
    this.warm = null;
    this.epoch = 0;
    // The one voice request on the wire, if any: { abort, settled }. A new request waits for it first.
    this.inflight = null;
    // Where readings cut short by the speak budget continue, per message: messageId -> { key, next, at }.
    this.resumes = new Map();
    // Only the latest stopped or cancelled use waits to auto-release the group.
    this.settleToken = 0;
    this.recorder = new DictationRecorder(env.recorder, (state, detail) => this.onCapture(state, detail));
  }

  get available() {
    return this.capabilities?.enabled === true && this.enabled;
  }

  get canDictate() {
    return this.available && this.capabilities.dictation === true;
  }

  get canRead() {
    return this.available && this.capabilities.read_aloud === true;
  }

  get resident() {
    return RESIDENT.has(this.server?.state);
  }

  get active() {
    return this.mode !== "idle" || this.reading !== null;
  }

  audit(event) {
    this.env.audit?.(event);
  }

  emit() {
    this.env.onChange?.(this);
  }

  /** Apply the /status voice block; anything but an explicitly enabled block turns voice off. */
  setCapabilities(voice) {
    const next = voice && typeof voice === "object" && voice.enabled === true ? { ...voice } : null;
    this.capabilities = next;
    this.offReason = next === null && VOICE_OFF_REASONS.includes(voice?.reason) ? voice.reason : null;
    if (!this.available) this.cancelAll("voice_unavailable");
    this.emit();
  }

  /** The notice for a refused mic or speaker click: the setting, the stack's reason, or plain unavailable. */
  unavailableCode() {
    if (this.capabilities && !this.enabled) return "disabled";
    return this.offReason ? `off_${this.offReason}` : "unavailable";
  }

  /** Apply the device setting; turning voice off also releases a resident group. */
  setEnabled(value) {
    const enabled = value !== false;
    if (enabled === this.enabled) return;
    this.enabled = enabled;
    if (!enabled) {
      this.cancelAll("voice_disabled");
      if (this.resident && this.capabilities) void this.release("setting");
    }
    this.emit();
  }

  /** Show one notice for a while; errors and results never auto-send anything. */
  say(code, tone = "info") {
    this.env.clearTimer(this.noticeTimer);
    this.notice = { code, tone, text: voiceMessage(code) };
    this.noticeTimer = this.env.setTimer(() => {
      this.noticeTimer = null;
      this.notice = null;
      this.emit();
    }, NOTICE_MS);
    this.emit();
  }

  dismiss() {
    this.env.clearTimer(this.noticeTimer);
    this.noticeTimer = null;
    this.notice = null;
    this.emit();
  }

  /** The mic button: start, stop and transcribe, or cancel, depending on the state. */
  toggleDictation(target) {
    if (this.mode === "recording") return this.recorder.stop();
    if (this.mode !== "idle") return this.cancelDictation("user_cancelled");
    return this.startDictation(target);
  }

  async startDictation(target) {
    if (!this.canDictate) return this.say(this.unavailableCode(), "error");
    if (this.mode !== "idle") return;
    if (this.reading) this.stopReading("dictation_started");
    const id = ++this.generation;
    this.target = target;
    this.dismiss();
    if (!this.consented) {
      this.mode = "consent";
      this.emit();
      let accepted = false;
      try {
        accepted = (await this.env.confirmConsent()) === true;
      } catch {
        accepted = false;
      }
      if (id !== this.generation) return;
      if (!accepted) {
        this.mode = "idle";
        this.target = null;
        this.audit("voice_consent_declined");
        this.emit();
        return void this.releaseWhenSettled();
      }
      this.consented = true;
      this.env.onConsent?.();
      this.audit("voice_consent_accepted");
    }
    await this.recorder.start();
  }

  onCapture(state, detail) {
    if (state === "requesting") this.mode = "requesting";
    else if (state === "recording") {
      this.mode = "recording";
      this.startedAt = this.env.now();
      // Load the models while the owner speaks; recording itself never waits for them.
      const warm = this.ensureReady("transcribe");
      this.warm = warm;
      warm.catch((error) => {
        // No room for dictation: say so now instead of after up to 20 seconds of recording.
        if (voiceCode(error) !== "gpu_busy" || this.warm !== warm || this.mode !== "recording") return;
        this.cancelDictation("gpu_busy");
        this.say("gpu_busy", "error");
      });
    } else if (state === "done") {
      if (detail) return void this.transcribe(detail);
      this.mode = "idle";
      this.target = null;
      this.say("too_short", "error");
      return void this.releaseWhenSettled();
    } else if (state === "error" || state === "cancelled") {
      this.mode = "idle";
      this.phase = null;
      this.target = null;
      void this.releaseWhenSettled();
      if (state === "error" || detail === "permission_timeout") return this.say(state === "error" ? detail || "mic_failed" : detail, "error");
    }
    this.emit();
  }

  /**
   * Send one voice request after any earlier one has finished, so the server never sees an abort or a
   * second concurrent call. Returns STALE without sending when the caller stopped wanting the result.
   */
  async send(current, call) {
    while (this.inflight) await this.drain(this.inflight);
    if (!current()) return STALE;
    const entry = { abort: new AbortController(), settled: null };
    const request = Promise.resolve().then(() => call(entry.abort.signal));
    entry.settled = request.then(() => {}, () => {});
    this.inflight = entry;
    try {
      return await request;
    } finally {
      if (this.inflight === entry) this.inflight = null;
    }
  }

  /** Wait for one in-flight request; only past the bound is it aborted, as a last resort. */
  async drain(entry) {
    let timer = null;
    const expired = await Promise.race([
      entry.settled.then(() => false),
      new Promise((resolve) => {
        timer = this.env.setTimer(() => resolve(true), DRAIN_MS);
      }),
    ]);
    this.env.clearTimer(timer);
    if (expired && this.inflight === entry) {
      this.inflight = null;
      entry.abort.abort();
      this.audit("voice_drain_timeout");
    }
  }

  async transcribe(blob) {
    const id = this.generation;
    const target = this.target;
    const operation = { id: this.env.uuid() };
    this.operation = operation;
    this.mode = "transcribing";
    this.phase = "preparing";
    this.emit();
    const ready = this.warm || this.ensureReady("transcribe");
    this.warm = null;
    try {
      await ready;
      if (id !== this.generation) return;
      this.phase = "recognizing";
      this.emit();
      const value = await this.send(() => id === this.generation, (signal) => this.env.api.transcribe(blob, operation.id, signal));
      if (value === STALE || id !== this.generation) return;
      const text = typeof value?.transcript === "string" ? value.transcript.trim() : "";
      if (value?.id !== operation.id || !text || text.length > MAX_TRANSCRIPT) throw new VoiceFailure("invalid_result");
      // Inserted into the draft only; the owner reviews and sends it.
      this.env.insert(target, text);
      this.audit("voice_transcript_inserted");
      this.say("inserted");
    } catch (error) {
      if (id === this.generation) this.say(voiceCode(error), "error");
    } finally {
      if (this.operation === operation) this.operation = null;
      if (id === this.generation) {
        this.mode = "idle";
        this.phase = null;
        this.target = null;
        this.emit();
        this.afterUse();
      }
    }
  }

  /**
   * Cancel consent, capture or transcription. A transcription already sent is left to finish on the server
   * and its late result is discarded by the generation check; no abort and no /cancel is sent.
   */
  cancelDictation(reason = "user_cancelled") {
    if (this.mode === "idle") return false;
    const mode = this.mode;
    ++this.generation;
    this.warm = null;
    this.mode = "idle";
    this.phase = null;
    this.target = null;
    if (mode === "requesting" || mode === "recording") this.recorder.cancel(reason);
    this.operation = null;
    this.audit(`voice_dictation_${reason}`);
    this.emit();
    void this.releaseWhenSettled();
    return true;
  }

  /** Read one assistant message aloud, or stop it when it is already being read. */
  read(messageId, markdown) {
    if (this.reading?.messageId === messageId) return void this.stopReading("user_stopped");
    if (!this.canRead) return void this.say(this.unavailableCode(), "error");
    if (this.mode !== "idle") return void this.say("dictation_active", "error");
    this.stopReading("replaced");
    const chunks = speechChunks(speechText(markdown));
    if (!chunks.length) return void this.say("nothing_to_read", "error");
    // Audio output is unlocked inside the click, before anything asynchronous happens.
    let unlocked;
    try {
      unlocked = Promise.resolve(this.env.unlockAudio());
    } catch (error) {
      unlocked = Promise.reject(error);
    }
    unlocked.catch(() => {});
    // A reading cut short by the speak budget continues from its first unread chunk with the same text.
    // The point is used up by this click, so a stopped or finished reading starts over next time.
    const key = chunks.join("\n");
    const saved = this.resumes.get(messageId);
    this.resumes.delete(messageId);
    const resume = saved?.key === key && this.env.now() - saved.at <= RESUME_MS ? saved.next : 0;
    const run = { messageId, key, total: chunks.length, index: resume, phase: "loading", operation: null, skipped: 0 };
    this.reading = run;
    this.dismiss();
    if (resume) this.say("read_resumed");
    void this.play(run, chunks, unlocked, resume);
    return run;
  }

  async play(run, chunks, unlocked, start = 0) {
    const current = () => this.reading === run;
    let pending = null;
    try {
      try {
        await unlocked;
      } catch {
        throw new VoiceFailure("audio_failed");
      }
      const status = await this.ensureReady("speak");
      if (!current()) return;
      const budget = status?.operations_remaining?.speak;
      const end = Number.isInteger(budget) ? Math.min(chunks.length, start + budget) : chunks.length;
      const limit = end - start;
      if (limit < 1) throw new VoiceFailure("closed");
      pending = this.synthesize(run, chunks[start]);
      for (let index = start; index < end; index += 1) {
        const audio = await pending;
        pending = null;
        if (!current()) return;
        // Synthesize the next chunk while this one plays; the server runs one operation at a time.
        if (index + 1 < end) {
          pending = this.synthesize(run, chunks[index + 1]);
          pending.catch(() => {});
        }
        if (audio === null) {
          run.skipped += 1;
          continue;
        }
        run.index = index;
        run.phase = "playing";
        this.emit();
        try {
          await this.env.playAudio(audio, current);
        } catch {
          throw new VoiceFailure("audio_failed");
        }
        if (!current()) return;
        run.phase = "loading";
        this.emit();
      }
      if (end < chunks.length) {
        this.remember(run.messageId, run.key, end);
        this.say("read_truncated");
      } else if (run.skipped) {
        this.say("read_skipped", run.skipped === limit ? "error" : "info");
      }
    } catch (error) {
      if (current()) {
        // A resumed reading that failed (for example a refused Prepare) keeps its point for the retry.
        if (start > 0) this.remember(run.messageId, run.key, start);
        this.say(voiceCode(error), "error");
      }
    } finally {
      pending?.catch(() => {});
      if (this.reading === run) {
        this.reading = null;
        this.env.stopAudio();
        this.emit();
        this.afterUse();
      }
    }
  }

  /** Keep where a message's reading continues; only the most recent few messages are kept. */
  remember(messageId, key, next) {
    this.resumes.delete(messageId);
    this.resumes.set(messageId, { key, next, at: this.env.now() });
    while (this.resumes.size > MAX_RESUMES) this.resumes.delete(this.resumes.keys().next().value);
  }

  async synthesize(run, text) {
    const operation = { id: this.env.uuid() };
    run.operation = operation;
    try {
      const value = await this.send(() => this.reading === run, (signal) => this.env.api.speak(text, operation.id, signal));
      if (value === STALE || this.reading !== run) return null;
      const audio = value?.audio_base64;
      if (value?.id !== operation.id || typeof audio !== "string" || !audio || audio.length > MAX_AUDIO_BASE64) throw new VoiceFailure("invalid_result");
      return audio;
    } catch (error) {
      // The reading policy refused this chunk; the group stays ready, so skip it.
      if (voiceCode(error) === "invalid_input") return null;
      throw error;
    } finally {
      if (run.operation === operation) run.operation = null;
    }
  }

  /**
   * Stop playback and issue no further chunks. A chunk already being synthesized finishes on the server
   * and is dropped when it arrives; aborting it would retire the voice group.
   */
  stopReading(reason = "user_stopped") {
    const run = this.reading;
    if (!run) return false;
    this.reading = null;
    run.operation = null;
    this.env.stopAudio();
    this.audit(`voice_reading_${reason}`);
    this.emit();
    void this.releaseWhenSettled();
    return true;
  }

  cancelAll(reason) {
    const dictation = this.cancelDictation(reason);
    const reading = this.stopReading(reason);
    return dictation || reading;
  }

  /** Escape stops capture, transcription and reading; returns true when it did something. */
  handleKey(event) {
    if (event?.key !== "Escape" || !this.active) return false;
    return this.cancelAll("escape");
  }

  /** A hidden page stops capture and releases the tracks; reading may continue in the background. */
  onVisibility(hidden) {
    if (hidden) {
      if (this.mode === "requesting" || this.mode === "recording") this.cancelDictation("page_hidden");
    } else if (this.resident) void this.refresh();
  }

  pageExit() {
    this.cancelAll("page_exit");
  }

  /** Stop everything for a lost session or logout and forget server state. */
  shutdown(reason = "session_lost") {
    // The epoch moves after cancelAll so a pending auto-release sees it and stands down.
    this.cancelAll(reason);
    this.epoch += 1;
    this.env.clearTimer(this.pollTimer);
    this.pollTimer = null;
    this.server = null;
    this.resumes.clear();
    this.emit();
  }

  /** "Tắt giọng nói": stop all voice work and release the group on the server. */
  async release(reason = "owner") {
    this.cancelAll("voice_released");
    this.epoch += 1;
    try {
      await this.env.api.release();
      this.audit("voice_released");
      if (reason === "owner") this.say("released_owner");
    } catch (error) {
      if (reason === "owner") this.say(voiceCode(error), "error");
    }
    await this.refresh();
  }

  /**
   * Auto-release after a stopped, cancelled, failed or too-short use. A request still on the wire and a
   * Prepare still loading are waited out first, so the group is never released from under them.
   */
  async releaseWhenSettled() {
    if (this.env.autoRelease?.() !== true) return;
    const token = ++this.settleToken;
    const epoch = this.epoch;
    const current = () => token === this.settleToken && epoch === this.epoch;
    await null;
    while (current() && (this.inflight || this.readyTask)) {
      await (this.inflight ? this.inflight.settled : this.readyTask.catch(() => {}));
    }
    if (current() && this.available) this.afterUse();
  }

  afterUse() {
    if (this.env.autoRelease?.() !== true || this.active || !this.resident) return;
    Promise.resolve()
      .then(() => this.env.api.release())
      .then(() => this.refresh())
      .catch(() => this.audit("voice_auto_release_failed"));
  }

  /** Read the non-content voice status; schedules a slow poll while a group is resident. */
  async refresh() {
    if (!this.capabilities) return null;
    try {
      const status = await this.env.api.status();
      this.track(status);
      this.emit();
      return status;
    } catch (error) {
      if (voiceCode(error) === "session_required") this.shutdown("session_lost");
      return null;
    }
  }

  track(status) {
    if (!status || typeof status !== "object" || typeof status.state !== "string") throw new VoiceFailure("invalid_result");
    const wasResident = this.resident;
    this.server = status;
    if (wasResident && !this.resident && RELEASE_REASONS.has(status.released) && status.released !== "owner" && !this.active) {
      this.say(`released_${status.released}`, status.released === "idle" ? "info" : "error");
    }
    if (this.resident && !this.pollTimer) {
      this.pollTimer = this.env.setTimer(() => {
        this.pollTimer = null;
        if (this.env.hidden?.()) {
          if (this.resident) this.track(this.server);
        } else void this.refresh();
      }, RESIDENT_POLL_MS);
    }
  }

  sleep(ms) {
    return new Promise((resolve) => this.env.setTimer(resolve, ms));
  }

  /** Make sure one voice group is ready, preparing it once when needed; concurrent callers of one kind share it. */
  ensureReady(kind) {
    const pending = this.readyTask;
    if (pending && this.readyKind === kind) return pending;
    const epoch = this.epoch;
    // Another kind waits its turn: a group may be ready for reading aloud and not for dictation.
    const task = (pending ? pending.then(() => {}, () => {}).then(() => this.prepareGroup(kind, epoch)) : this.prepareGroup(kind, epoch)).finally(() => {
      if (this.readyTask === task) this.readyTask = this.readyKind = null;
    });
    this.readyTask = task;
    this.readyKind = kind;
    return task;
  }

  /**
   * Only a ready group returns. Busy (an earlier request still finishing) and retiring are waited out by
   * polling, never treated as ready, so the next request is not refused with busy.
   */
  async prepareGroup(kind, epoch) {
    let status = await this.env.api.status();
    this.track(status);
    const deadline = this.env.now() + PREPARE_TIMEOUT_MS;
    let prepared = false;
    let renewed = false;
    for (;;) {
      if (status.state === "ready") {
        if (status.operations_remaining?.[kind] !== 0) return status;
        // A group prepared just now that cannot do this was loaded without it: too little free VRAM.
        if (prepared) throw new VoiceFailure("gpu_busy");
        if (renewed) return status;
        // Without a Prepare left, releasing would only take the other kind away as well.
        if (!(status.preparations_remaining > 0)) throw new VoiceFailure("rate_limited");
        // This group used up its calls for this kind; a fresh Prepare renews them.
        renewed = true;
        await this.env.api.release();
        status = await this.env.api.status();
        this.track(status);
        continue;
      }
      if (status.state === "idle" || status.state === "error") {
        if (status.error === "retirement_unverified") throw new VoiceFailure("retirement_unverified");
        if (prepared) {
          const released = RELEASE_REASONS.has(status.released) ? `released_${status.released}` : null;
          throw new VoiceFailure(released || (Object.hasOwn(VOICE_TEXT, status.error) ? status.error : "dependency_failed"));
        }
        if (epoch !== this.epoch) throw new VoiceFailure("cancelled");
        if (!(status.preparations_remaining > 0)) throw new VoiceFailure("rate_limited");
        prepared = true;
        this.audit("voice_prepare_requested");
        status = await this.env.api.prepare();
        this.track(status);
        this.emit();
        continue;
      }
      if (this.env.now() > deadline) throw new VoiceFailure("timeout");
      await this.sleep(POLL_MS);
      if (epoch !== this.epoch) throw new VoiceFailure("cancelled");
      status = await this.env.api.status();
      this.track(status);
    }
  }

  /** What the reading button of one message shows. */
  readingState(messageId) {
    const run = this.reading;
    return run?.messageId === messageId ? { phase: run.phase, index: run.index, total: run.total } : null;
  }

  /** The mic button: icon, label and state classes. */
  micView() {
    if (!this.capabilities) return { icon: "mic", label: "Nhập bằng giọng nói (stack chưa bật)", disabled: true, pressed: false, tone: "off" };
    if (!this.enabled) return { icon: "mic", label: "Nhập bằng giọng nói (đã tắt trong Cài đặt)", disabled: true, pressed: false, tone: "off" };
    if (!this.capabilities.dictation) return { icon: "mic", label: "Stack này không bật đọc chính tả", disabled: true, pressed: false, tone: "off" };
    if (this.mode === "recording") return { icon: "stop", label: "Dừng ghi âm và nhận dạng", disabled: false, pressed: true, tone: "recording" };
    if (this.mode === "requesting") return { icon: "mic", label: "Hủy yêu cầu micro", disabled: false, pressed: true, tone: "busy" };
    if (this.mode === "transcribing") return { icon: "mic", label: "Hủy nhận dạng", disabled: false, pressed: true, tone: "busy" };
    return { icon: "mic", label: `Đọc chính tả vào khung soạn (tối đa ${MAX_RECORD_SECONDS} giây)`, disabled: false, pressed: this.mode === "consent", tone: "idle" };
  }

  /** The voice bar: one status line plus the controls that apply, or null when nothing is going on. */
  view() {
    const release = this.resident || this.active;
    if (this.mode === "requesting") return { kind: "requesting", text: "Đang chờ quyền micro…", cancel: true, release };
    if (this.mode === "recording") {
      const seconds = Math.min(MAX_RECORD_SECONDS, (this.env.now() - this.startedAt) / 1000);
      return { kind: "recording", text: "Đang ghi âm · chỉ xử lý trên máy này", timer: `${clock(seconds)} / ${clock(MAX_RECORD_SECONDS)}`, stop: true, cancel: true, release: true };
    }
    if (this.mode === "transcribing") return { kind: "busy", text: this.phase === "preparing" ? "Đang chuẩn bị giọng nói…" : "Đang nhận dạng…", cancel: true, release: true };
    if (this.reading) {
      const { index, total, phase } = this.reading;
      return { kind: "reading", text: phase === "playing" ? `Đang đọc to đoạn ${index + 1}/${total} (${VOICE_NAME})` : `Đang tạo giọng đọc (${VOICE_NAME})…`, stopReading: true, release: true };
    }
    if (this.notice) return { kind: "notice", tone: this.notice.tone, text: this.notice.text, dismiss: true, release: this.resident };
    if (this.resident) {
      const preparing = this.server.state === "preparing";
      const idle = this.server.idle_release_seconds || this.capabilities?.idle_release_seconds || 120;
      return { kind: "resident", text: preparing ? "Đang chuẩn bị giọng nói…" : `Giọng nói đang bật · tự tắt sau ${idle} giây không dùng`, release: true };
    }
    return null;
  }
}
