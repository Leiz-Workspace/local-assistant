/**
 * Conversation context management in the browser (ADR-208 §5.3-5.8): which compact record applies to
 * a path, the chat request body, auto-compact before sending and the Context panel controller.
 * No DOM access and no session client: app.js binds the controller to the page, so Node tests can
 * drive every part with fakes.
 */
import { AUTO_COMPACT_RATIO, DEFAULT_AUTO_COMPACT, validAutoCompact } from "./preferences.js";
import { MAX_EARLIER_FILES, SEND_TURN_TOOLS, buildRequest, byteSize, compactDigests, compactRequest, sendablePairs } from "./history.js";
import { TEXT_EXTENSIONS, documentKind, evidenceBytes, requestAttachment } from "./limits.js";
import { MAX_SUMMARY_BYTES, validSummary } from "./store.js";

// Kill switch (ADR-208 §12): false stops sending compact, turn_tools and auto_compact, and turns
// auto-compact and manual compaction off.
export const COMPACT_ENABLED = true;
// ADR-210 §5.8: a turn's selected SKILL.md skill is sent as {scope, name}. False keeps every
// body free of `skill` (rollback without a server change); the pre-ADR-210 {installation_id,
// workspace_id} selection of stored messages is never re-sent (the server answers skill_legacy).
export const SEND_SKILL_SELECTION = true;
const SKILL_SCOPES = new Set(["user", "workspace"]);
const SKILL_NAME = /^[a-z][a-z0-9-]{0,63}$/;

/** The ChatInput.skill object of a selection, or null for none or the legacy shape. */
export function skillBody(skill) {
  if (!SEND_SKILL_SELECTION || !skill || typeof skill !== "object") return null;
  if (!SKILL_SCOPES.has(skill.scope) || typeof skill.name !== "string" || !SKILL_NAME.test(skill.name)) return null;
  return { scope: skill.scope, name: skill.name };
}
export const MAX_COMPACT_ROUNDS = 3;
export const USAGE_DEBOUNCE_MS = 300;
// A /context/usage call replaced by a newer one (another tab), or refused as busy by an older
// server, is retried this often.
export const USAGE_RETRIES = 2;
export const USAGE_RETRY_MS = 400;
// The probe the server appends when a draft ends with an answer; the browser drops it before sending.
const PROBE = "…";
// Shown in the pending answer while an auto-compaction runs (it can take about 30 s on CORE).
export const COMPACT_WAITING = "Đang tóm tắt hội thoại cũ để giữ ngữ cảnh (có thể mất khoảng nửa phút)…";
export const STALE_TOAST = "Bản tóm tắt cũ không còn khớp với hội thoại nên đã bị bỏ.";

export const compactFailureText = (reason) => `Không tóm tắt được (${reason}). Aevra sẽ bỏ các cặp cũ nhất nếu vẫn vượt giới hạn.`;
export const usageFailureText = (reason) => `Chưa đo được độ dài hội thoại (${reason}). Nếu vượt giới hạn, Aevra sẽ bỏ các cặp hỏi/đáp cũ nhất.`;
export const fallbackText = (pairs) => `Đã bỏ ${pairs} cặp hỏi/đáp cũ nhất khỏi ngữ cảnh vì vượt giới hạn.`;

/** The threshold a conversation uses: its own override, else the global preference. */
export function effectiveThreshold(conversation, settings) {
  if (validAutoCompact(conversation?.autoCompact)) {
    const value = conversation.autoCompact;
    return { value, scope: "conversation", ratio: AUTO_COMPACT_RATIO[value], isDefault: false };
  }
  const value = validAutoCompact(settings?.autoCompact) ? settings.autoCompact : DEFAULT_AUTO_COMPACT;
  return { value, scope: "global", ratio: AUTO_COMPACT_RATIO[value], isDefault: settings?.autoCompactChosen !== true };
}

/**
 * The compact record that applies to a path: the deepest one whose boundary is on the path and whose
 * digests still match the path up to that boundary. Records that are on the path but no longer match
 * (an answer edited in place, a corrupt import) are returned in `stale` for deletion.
 */
export async function activeCompact(path, records) {
  const positions = new Map(path.map((message, index) => [message.id, index]));
  const candidates = (Array.isArray(records) ? records : [])
    .filter((record) => positions.has(record?.boundaryId))
    .sort((a, b) => positions.get(b.boundaryId) - positions.get(a.boundaryId) || b.createdAt - a.createdAt);
  const stale = [];
  const digests = new Map();
  for (const record of candidates) {
    const index = positions.get(record.boundaryId);
    if (!digests.has(index)) digests.set(index, await compactDigests(path.slice(0, index + 1)));
    const { pathSha256, sourceSha256 } = digests.get(index);
    if (path[index].role === "assistant" && record.pathSha256 === pathSha256 && record.sourceSha256 === sourceSha256 && validSummary(record.summary)) {
      return { record, stale };
    }
    stale.push(record.id);
  }
  return { record: null, stale };
}

/**
 * Pairs the server dropped because they did not fit (ADR-208 §5.6). The legacy path's
 * fixed 11-pair window (trimmed_messages) is the production behaviour, not a fallback, so it is
 * never reported here.
 */
export function droppedPairs(context) {
  if (!context || typeof context !== "object") return 0;
  return Number.isInteger(context.fallback_dropped_pairs) && context.fallback_dropped_pairs > 0 ? context.fallback_dropped_pairs : 0;
}

/**
 * The request for a path: the record's pairs after its boundary plus its summary when one applies, the
 * compact path with a null summary when auto-compact is on, else the legacy request.
 */
export function requestFor(path, { record = null, threshold, system, maxBytes }) {
  const enabled = COMPACT_ENABLED;
  return buildRequest(path, system, maxBytes, {
    compact: enabled ? record : null,
    compactPath: enabled && (Boolean(record) || threshold?.value !== "off"),
    // SEND_TURN_TOOLS is the separate rollback lever of change 1 (ADR-208 §7).
    tools: enabled && SEND_TURN_TOOLS,
  });
}

/**
 * The /chat/stream (or /context/usage) body for one request. A history policy is sent only on the legacy
 * path; the server refuses it together with a summary (compact_policy_conflict).
 */
export function chatBody(request, { preset, strategy, history, threshold, attachments = [], skill = null, conversationId = null, turnId = null, workspace = null, isUuid = () => false, ragFileIds = [], projectFileIds = [], conversationFileIds = [], conversationArtifactIds = [], earlierPictures = [], earlierFiles = [], earlierChats = false }) {
  const body = { messages: request.messages, preset, context_strategy: strategy };
  if (request.compact) body.compact = request.compact;
  else if (history) body.history_policy = { mode: history };
  if (request.turnTools?.length) body.turn_tools = request.turnTools;
  if (COMPACT_ENABLED && threshold) body.auto_compact = threshold.value;
  if (attachments.length) body.attachments = attachments;
  const selected = skillBody(skill);
  if (selected) body.skill = selected;
  if (isUuid(conversationId)) body.conversation_id = conversationId;
  if (isUuid(turnId)) body.turn_id = turnId;
  if (workspace) body.workspace_id = workspace;
  if (ragFileIds?.length) body.rag_file_ids = ragFileIds;
  // The conversation's project files are searched with the turn's own ids (P6.4).
  if (projectFileIds?.length) body.project_file_ids = projectFileIds;
  // Kept uploads of earlier turns, which code.run may open when the server enables it (ADR-222).
  if (conversationFileIds?.length) body.conversation_file_ids = conversationFileIds;
  // Files earlier answers created; the server opens one only on an edit request (ADR-222 §14).
  if (conversationArtifactIds?.length) body.conversation_artifact_ids = conversationArtifactIds;
  // What earlier pictures showed, so a follow-up question can still be answered (ADR-201 §2.3).
  if (earlierPictures?.length) body.earlier_pictures = earlierPictures;
  // The text of files attached on earlier turns, so they stay with the conversation.
  if (earlierFiles?.length) body.earlier_files = earlierFiles;
  // Exact old pairs the model no longer gets (ADR-255 §2.1); a history policy has its own recall.
  if (request.earlierTurns?.length && !body.history_policy) body.earlier_turns = request.earlierTurns;
  // The server may look into the owner's other chats, which this browser stores there (ADR-255 §2.4).
  if (earlierChats) body.earlier_chats = true;
  return body;
}

// Kept uploads of earlier turns a request carries (ADR-222), as the server accepts.
export const MAX_CONVERSATION_FILES = 10;
// Suffixes code.run's files layout mounts (code_intent.FILE_CODE_SUFFIXES); the server's
// check stays the authority, this only keeps images from taking the eight places.
export const CONVERSATION_FILE_SUFFIXES = new Set(["docx", "pptx", "xlsx", "csv", "tsv", "json", "md", "txt", "pdf"]);

// Code files the server opens only to change them (code_intent.file_suffix, ADR-252 §2.5).
const CODE_FILE_SUFFIXES = new Set(TEXT_EXTENSIONS.filter((suffix) => !CONVERSATION_FILE_SUFFIXES.has(suffix)));

function suffixIn(name, suffixes) {
  if (typeof name !== "string" || !name.includes(".")) return false;
  return suffixes.has(name.slice(name.lastIndexOf(".") + 1).toLowerCase());
}

const folded = (text) => String(text ?? "").normalize("NFD").replace(/\p{M}/gu, "").replace(/[đĐ]/g, "d").toLowerCase().split(/\s+/).filter(Boolean).join(" ");
// A shorter stem names a file only together with its suffix (created_files.names_file).
const STEM_CHARS = 4;

/** Whether a message holds a file's full name, or its stem when long enough, as the server reads it. */
function namesFile(text, name) {
  const [said, whole] = [folded(text), folded(name)];
  if (whole && said.includes(whole)) return true;
  const stem = whole.replace(/\.[^.]*$/, "");
  return stem.length >= STEM_CHARS && ` ${said} `.split(stem).some((before, index, parts) => index < parts.length - 1 && !/[\p{L}\p{N}_]$/u.test(before) && !/^[\p{L}\p{N}_]/u.test(parts[index + 1]));
}

/** The `most` files to carry, in their order: those the message names take their places first. */
function namedFirst(files, text, most) {
  if (files.length <= most) return files;
  const named = files.filter((file) => namesFile(text, file.name));
  const chosen = new Set([...named, ...files.filter((file) => !named.includes(file))].slice(0, most));
  return files.filter((file) => chosen.has(file));
}

const latestText = (path) => (path || []).filter((message) => message?.role === "user").at(-1)?.content || "";

/**
 * The ids of the files in `found` ({name, id}, newest first): the ones the message `text` names, then
 * the others; code files only fill the places those leave.
 */
function openableIds(found, text) {
  const ids = [];
  const named = found.filter(({ name }) => namesFile(text, name));
  for (const [rows, suffixes] of [[named, CONVERSATION_FILE_SUFFIXES], [named, CODE_FILE_SUFFIXES], [found, CONVERSATION_FILE_SUFFIXES], [found, CODE_FILE_SUFFIXES]]) {
    for (const { name, id } of rows) {
      const known = typeof id === "string" ? id.toLowerCase() : "";
      if (suffixIn(name, suffixes) && KEPT_FILE.test(known) && !ids.includes(known) && ids.length < MAX_CONVERSATION_FILES) ids.push(known);
    }
  }
  return ids;
}

/**
 * The kept file ids of uploads on earlier user turns of the path (the active branch), newest
 * first, at most MAX_CONVERSATION_FILES, only for names the server can open. The current turn's
 * own attachments travel in `attachments`. Empty means the request carries no
 * conversation_file_ids and is unchanged.
 */
export function conversationFileIds(path) {
  const earlier = (path || []).filter((message) => message?.role === "user").slice(0, -1).reverse();
  return openableIds(earlier.flatMap((message) => [...(message.attachments || [])].reverse().map((file) => ({ name: file?.name, id: file?.fileId }))), latestText(path));
}

/**
 * The ids of the files earlier answers on the path created, newest first, with the same cap and
 * suffixes. Empty means the request carries no conversation_artifact_ids and is unchanged.
 */
export function conversationArtifactIds(path) {
  const answers = (path || []).slice(0, -1).filter((message) => message?.role === "assistant").reverse();
  return openableIds(answers.flatMap((message) => [...(message.artifacts || [])].reverse().map((file) => ({ name: file?.name, id: file?.id }))), latestText(path));
}

// Earlier pictures a request carries, and their UTF-8 bytes together, within the server's bounds.
export const MAX_EARLIER_PICTURES = 2;
export const MAX_EARLIER_PICTURE_BYTES = 32768;
// How many user turns back a picture is still carried; later turns rely on the answers given.
export const EARLIER_PICTURE_TURNS = 5;

/**
 * The extracted text of the pictures attached on the last few user turns of the path, newest first.
 * Empty when the current turn has its own attachments: those are what the message is about.
 * A picture that does not fit the byte bound is left out whole.
 */
export function earlierPictures(path) {
  const users = (path || []).filter((message) => message?.role === "user");
  if (users.at(-1)?.attachments?.length) return [];
  const found = [];
  let bytes = 0;
  for (const message of users.slice(0, -1).slice(-EARLIER_PICTURE_TURNS).reverse()) {
    for (const file of [...(message.attachments || [])].reverse()) {
      if (found.length >= MAX_EARLIER_PICTURES) return found;
      if (documentKind(file) !== "image" || typeof file.content !== "string" || !file.content) continue;
      if (found.some((item) => item.name === file.name && item.content === file.content)) continue;
      const size = evidenceBytes(file.name, file.content);
      if (bytes + size > MAX_EARLIER_PICTURE_BYTES) continue;
      bytes += size;
      // The kept file's id lets the server look at the picture itself again (ADR-201 §2.3).
      found.push(requestAttachment(file));
    }
  }
  return found;
}

// Earlier files a request carries, pictures included (MAX_EARLIER_FILES), and the UTF-8 bytes of their
// blocks together, as the server accepts (ADR-252, ADR-255).
export { MAX_EARLIER_FILES };
export const MAX_EARLIER_FILES_BYTES = 32768;
// A file that does not fit whole is sent as its start only when at least this much text is left for it.
export const MIN_EARLIER_FILE_BYTES = 2048;
// Request bytes the messages always keep before earlier files take any.
export const MESSAGES_RESERVE = 40000;
// The server reads no earlier file or picture for these commands.
const MEDIA_COMMAND = /^\s*\/(?:image|music)\b/;

/** What one earlier file takes: its bytes as the server counts them or its place in the request, whichever is larger. */
function earlierFileSize(item) {
  return Math.max(evidenceBytes(item.name, item.content), byteSize(item));
}

/** The start of a file that takes at most `room`, cut on a line or else a word in its second half (earlier_files.start_of). */
function startOfFile(item, room) {
  const take = (length) => ({ ...item, content: item.content.slice(0, length), cut: true });
  let low = 0;
  let high = item.content.length;
  while (low < high) {
    const middle = Math.ceil((low + high) / 2);
    if (earlierFileSize(take(middle)) <= room) low = middle;
    else high = middle - 1;
  }
  for (const mark of ["\n", " "]) {
    const place = item.content.lastIndexOf(mark, low);
    if (place > 0 && place >= low / 2) return take(place);
  }
  // Never half an emoji, nor a letter without the marks that follow it.
  while (low > 0 && /^(?:\p{M}|[\uDC00-\uDFFF])/u.test(item.content.slice(low, low + 1))) low -= 1;
  return take(low);
}

/**
 * The order in which files get their room: those an equal share of `room` holds whole, then the rest.
 * One long file sent last would otherwise leave nothing for the short ones before it.
 */
function smallFirst(sizes, room) {
  const ordered = [...sizes.keys()].sort((one, other) => sizes[one] - sizes[other] || one - other);
  const whole = new Set();
  let left = room;
  for (const [done, index] of ordered.entries()) {
    if (sizes[index] > left / (ordered.length - done)) break;
    whole.add(index);
    left -= sizes[index];
  }
  return [...sizes.keys()].sort((one, other) => Number(whole.has(other)) - Number(whole.has(one)) || one - other);
}

/** Whether two attachment records are one file: the same kept file, or the same name and text (kept again, it has a new id). */
function sameFile(one, other) {
  if (one.file_id && one.file_id === other.file_id) return true;
  return Boolean(one.content) && one.name === other.name && one.content === other.content;
}

/**
 * The files attached on earlier user turns of the path (the active branch), newest first and once each;
 * a file attached again on the current turn travels there instead. The newest pictures have their own field;
 * all others are files like the rest, with the text or description read from them. Of more than
 * MAX_EARLIER_FILES the ones the message names stay; `told` marks a file a note under an answer named.
 * `room` is the request bytes left for the messages and these files. Small files go whole before a long
 * one takes the rest; a file that does not fit is sent as its start, or by name alone, with `cut`, and so
 * is one whose text the extraction cut. Empty means the request is unchanged.
 */
export function earlierFiles(path, room = Infinity) {
  const users = (path || []).filter((message) => message?.role === "user");
  const current = users.at(-1);
  if (!current || MEDIA_COMMAND.test(current.content || "")) return [];
  const known = (file) => file && typeof file.name === "string" && file.name;
  const filed = (file) => requestAttachment({ ...file, content: typeof file.content === "string" ? file.content : "" });
  const own = [...(current.attachments || []).filter(known).map(filed), ...earlierPictures(path)];
  const told = new Set((path || []).flatMap((message) => (Array.isArray(message?.earlierUnread) ? message.earlierUnread : []).map((row) => row.name)));
  const every = [];
  for (const message of users.slice(0, -1).reverse()) {
    for (const file of [...(message.attachments || [])].reverse()) {
      if (!known(file)) continue;
      const item = filed(file);
      // An old record without its text is still worth its name when the server kept the file.
      if (!item.content && !item.file_id) continue;
      if ([...own, ...every].some((other) => sameFile(item, other))) continue;
      every.push(told.has(item.name) ? { ...item, told: true } : item);
    }
  }
  const found = namedFirst(every, current.content, MAX_EARLIER_FILES);
  // The question itself, and a summary of the older messages, come before any earlier file.
  const needed = byteSize({ role: "user", content: current.content || "" }) + MAX_SUMMARY_BYTES + 512;
  // Every name goes before the older messages, the newest first when not even all names fit; text takes what the messages leave.
  const names = Math.min(MAX_EARLIER_FILES_BYTES, room - needed);
  const texts = Math.min(MAX_EARLIER_FILES_BYTES, room - Math.max(MESSAGES_RESERVE, needed));
  let left = names;
  const sent = [];
  for (const item of found) {
    const name = { ...item, content: "", cut: true };
    const size = earlierFileSize(name);
    if (size > left) break;
    left -= size;
    sent.push(name);
  }
  left -= names - texts;
  const more = sent.map((name, index) => Math.max(earlierFileSize(found[index]) - earlierFileSize(name), 0));
  for (const index of smallFirst(more, left)) {
    const item = found[index];
    const size = earlierFileSize(sent[index]);
    if (!item.content) continue;
    if (more[index] <= left) sent[index] = item;
    else if (left >= MIN_EARLIER_FILE_BYTES) sent[index] = startOfFile(item, left + size);
    left -= earlierFileSize(sent[index]) - size;
  }
  return sent;
}

// RAG scope of a turn (ADR-209 §10.3): at most this many kept file ids, as the server accepts.
export const MAX_RAG_FILES = 16;
const KEPT_FILE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

/**
 * The kept file ids this turn may search: this turn's attachments whose extraction was cut, then
 * attachments of earlier user turns on the path whose last known index state is "active" or "stale",
 * newest first, so the cap keeps the most recent files. A file whose scans were read after it was
 * indexed is stale and still searched; the server drops the ids it cannot search.
 * Empty means the request carries no rag_file_ids and is unchanged.
 */
export function ragFileIds(path, attachments = [], stateOf = () => null) {
  const ids = [];
  const add = (value) => {
    const id = typeof value === "string" ? value.toLowerCase() : "";
    if (KEPT_FILE.test(id) && !ids.includes(id) && ids.length < MAX_RAG_FILES) ids.push(id);
  };
  for (const file of attachments || []) {
    if (file?.truncated) add(file.fileId);
  }
  const earlier = (path || []).filter((message) => message?.role === "user").slice(0, -1).reverse();
  for (const message of earlier) {
    for (const file of [...(message.attachments || [])].reverse()) {
      if (["active", "stale"].includes(stateOf(file?.fileId))) add(file.fileId);
    }
  }
  return ids;
}

/** The latest answer on a path that carries a context frame. */
function lastContext(path) {
  return [...path].reverse().find((message) => message.role === "assistant" && message.context && typeof message.context === "object") || null;
}

function abortError() {
  return new DOMException("Aborted", "AbortError");
}

/**
 * Turn a `compact` result into a record: the boundary is the answer that ends the last covered pair.
 * Throws compact_invalid_output when the result does not fit the request.
 */
export async function recordFrom(payload, pairs, path, previous, { convId, mode, newId, now }) {
  const covered = payload?.covered_messages;
  if (!Number.isInteger(covered) || covered < 2 || covered % 2 || covered / 2 > pairs.length || !validSummary(payload.summary)) {
    throw Object.assign(new Error("compact_invalid_output"), { code: "compact_invalid_output" });
  }
  const boundary = pairs[covered / 2 - 1].assistant;
  const index = path.findIndex((message) => message.id === boundary.id);
  return {
    id: newId(),
    convId,
    boundaryId: boundary.id,
    previousId: previous?.id ?? null,
    coveredMessages: index + 1,
    coveredPairs: payload.summary.covered_pairs,
    ...(await compactDigests(path.slice(0, index + 1))),
    summary: payload.summary,
    summaryTokens: Number.isInteger(payload.summary_tokens) && payload.summary_tokens >= 0 ? payload.summary_tokens : 0,
    status: payload.status === "partial" ? "partial" : "applied",
    mode,
    modelId: payload.summary.model_id,
    createdAt: now(),
  };
}

/**
 * Runs measurements one after another. The server keeps one per owner and gives up the older one, so
 * the messages that go together when a pause ends would otherwise cancel each other's.
 */
export function measureInTurn(usage) {
  let last = Promise.resolve();
  return (body, { signal } = {}) => new Promise((resolve, reject) => {
    // A turn that is stopped does not wait for the measurements before it.
    const stop = () => reject(abortError());
    signal?.addEventListener("abort", stop, { once: true });
    last = last.then(async () => {
      if (signal?.aborted) return stop();
      return resolve(await usage(body, { signal }));
    }).catch(reject).finally(() => signal?.removeEventListener("abort", stop));
  });
}

const USAGE_RETRY_CODES = new Set(["context_usage_busy", "context_usage_superseded"]);

/** POST /context/usage, retried briefly when another usage call of this owner replaced it. */
async function usageWithRetry(usage, body, { signal, sleep }) {
  for (let attempt = 0; ; attempt += 1) {
    try {
      return await usage(body, { signal });
    } catch (error) {
      if (!USAGE_RETRY_CODES.has(error?.code) || attempt >= USAGE_RETRIES) throw error;
      await sleep(USAGE_RETRY_MS);
      if (signal?.aborted) throw abortError();
    }
  }
}

// Neither the measurement nor the turn can go on: stopped, signed out, or CORE is paused and the turn waits.
const ENDS_PREPARING = (error) => error?.name === "AbortError" || ["session_required", "core_paused"].includes(error?.code);

/** Whether a measured request passes the auto-compact trigger or already lost pairs. */
function overTrigger(usage) {
  const trigger = usage?.auto_compact?.trigger_tokens;
  return (Number.isFinite(trigger) && usage.untrimmed_tokens >= trigger) || usage?.trimmed_pairs > 0;
}

/**
 * Whether the request is over because of more than the text of earlier files. That text shrinks to the
 * names before anything else gives way, so a summary is worth its wait only when the rest is over too.
 * Without the ids of the created files the server does not put the text of an edited copy back.
 */
async function needsRoom(measure, body) {
  if (!overTrigger(await measure(body))) return false;
  const files = body.earlier_files || [];
  if (!files.length) return true;
  const { conversation_artifact_ids: _, ...rest } = body;
  return overTrigger(await measure({ ...rest, earlier_files: files.map((file) => ({ ...file, content: "", cut: true })) }));
}

/**
 * Auto-compact before sending (ADR-208 §5.5). Returns {record, request, rounds, failed}: the record and
 * request to send, how many compactions ran and the code of a failed compaction (null when none failed).
 * An abort (the turn's stop) rejects with an AbortError, and nothing is written after it.
 *
 * args: path (ending with the current user message), record, threshold, build(record) -> request,
 * body(request) -> body, preset, conversationId, convId, signal, and the ports usage,
 * compact, save, newId, now, sleep, onWaiting(text), onStatus(payload), onRecord(record).
 */
export async function autoCompactBeforeSend(args) {
  const { path, threshold, build, body, signal } = args;
  let record = args.record ?? null;
  let request = build(record);
  const result = (extra = {}) => ({ record, request, rounds, failed: null, ...extra });
  let rounds = 0;
  if (!COMPACT_ENABLED || !request || !threshold?.ratio) return result();
  // No complete pair after the boundary: nothing could be summarized, so nothing is measured.
  if (!sendablePairs(path, { after: record?.boundaryId ?? null }).length) return result();
  for (;;) {
    if (signal?.aborted) throw abortError();
    let over;
    try {
      over = await needsRoom((item) => usageWithRetry(args.usage, item, { signal, sleep: args.sleep }), body(request));
    } catch (error) {
      if (ENDS_PREPARING(error)) throw error;
      // Without a measurement the turn goes as built; the server's fallback still applies.
      return result({ usageFailed: error?.code || "request_failed" });
    }
    if (!(over || request.droppedPairs > 0) || rounds >= MAX_COMPACT_ROUNDS) return result();
    const compaction = compactRequest(path, record, { keepRecent: "auto", mode: "auto", preset: args.preset, conversationId: args.conversationId });
    if (!compaction) return result();
    args.onWaiting?.(COMPACT_WAITING);
    // A CORE wait shows its own text; once the summary holds the slot the compaction text returns.
    const onStatus = (frame) => (["waiting", "queued"].includes(frame?.state) ? args.onStatus?.(frame) : args.onWaiting?.(COMPACT_WAITING));
    let payload;
    try {
      payload = await args.compact(compaction.body, { signal, onStatus });
    } catch (error) {
      if (ENDS_PREPARING(error)) throw error;
      // Only the kept recent pairs remain: nothing to summarize is not a failure (no toast).
      if (error?.code === "compact_nothing") return result({ nothing: true });
      return result({ failed: error?.code || "inference_unavailable" });
    }
    if (signal?.aborted) throw abortError();
    let next;
    try {
      next = await recordFrom(payload, compaction.pairs, path, record, { convId: args.convId, mode: "auto", newId: args.newId, now: args.now });
    } catch (error) {
      return result({ failed: error?.code || "compact_invalid_output" });
    }
    if (signal?.aborted) throw abortError();
    try {
      await args.save(next);
    } catch {
      // An unsaved record is never used: the turn goes as built, as after any other failure.
      return result({ failed: "compact_save_failed" });
    }
    args.onRecord?.(next);
    record = next;
    request = build(record);
    rounds += 1;
    if (!request || payload.status !== "partial") return result();
  }
}

/**
 * A usage object with the tools that go along with every question. The server counts the messages
 * only, but these tool definitions take their place in the input too (apps/harness/context_catalog.py).
 * The threshold is checked by the server without them.
 */
export function withTools(usage, catalog) {
  const tokens = Number(catalog?.tools?.aevra?.always?.tokens) || 0;
  if (!usage || !tokens) return usage;
  const limit = Number(usage.input_limit) || 0;
  const input = (Number(usage.input_tokens) || 0) + tokens;
  const room = Number(usage.free) || 0;
  const free = Math.max(0, room - tokens);
  const rows = Array.isArray(usage.categories) ? usage.categories : null;
  return {
    ...usage,
    input_tokens: input,
    percent_used: limit ? Math.round((100 * input) / limit) : 0,
    free,
    autocompact_buffer: Math.max(0, (Number(usage.autocompact_buffer) || 0) - (tokens - (room - free))),
    categories: rows ? [...rows.filter((row) => row?.id !== "tools"), { id: "tools", tokens, in_request: true }] : usage.categories,
  };
}

const IDLE = Object.freeze({ usage: null, usageState: "idle", usageError: null });
// The owner of a measurement of a chat that is not stored yet ("Chat mới").
const NEW_CHAT = "new";

/**
 * The controller the Context panel, the chat view and the composer read (ADR-208 §5.8). `bind(deps)`
 * connects it to the page:
 *   getState() -> {conversation, path, busy, readOnly} | null; profileCore() -> boolean;
 *   settings, updateSettings(patch), updateConversation(id, patch);
 *   listCompacts, saveCompact, deleteCompacts; usage(body, {signal}); compactStream(body, {signal, onStatus});
 *   system(conversation) -> string; maxBytes(system, attachments) -> number; getDraft() -> {text} | null;
 *   newConversation() -> the settings "Chat mới" would start with; isUuid, workspace(); toast(text, tone), describe(error), announce(text);
 *   markBusy(id, busy), onChange(); newId(), now(), sleep(ms), setTimer, clearTimer.
 */
export function createContextController() {
  let deps = null;
  const listeners = new Set();
  const state = {
    convId: null,
    key: "",
    version: 0,
    records: null,
    active: null,
    ...IDLE,
    usageFor: null,
    // What the measurement was made of; another path, preset or system message makes it an old one.
    usageKey: null,
    compacting: null,
    panelOpen: false,
    popoverOpen: false,
    // The tools, skills and instruction files the server listed last; they belong to the owner, not to a chat.
    catalog: null,
    // Settles once the record for the latest synced path is resolved.
    ready: Promise.resolve(),
  };
  let seq = 0;
  let usageTimer = null;
  let usageAbort = null;
  let usageWaiters = [];
  // What the next measurement was asked to list, and the one that is running.
  let wanted = { detail: false, catalog: false };
  let usageRun = null;
  let compactAbort = null;

  const current = () => deps?.getState?.() || null;
  const conversationOf = (view) => view?.conversation || null;
  const pathOf = (view) => (Array.isArray(view?.path) ? view.path : []);

  function notify() {
    if (!listeners.size) return;
    const value = snapshot();
    listeners.forEach((listener) => {
      try { listener(value); } catch { /* a broken view never stops the others */ }
    });
  }

  function threshold(conversation = conversationOf(current())) {
    return effectiveThreshold(conversation, deps?.settings);
  }

  function onPath(record, path) {
    return Boolean(record && path.some((message) => message.id === record.boundaryId));
  }

  /** The record shown for the current path, or null while it is not resolved yet. */
  function shownRecord(path = pathOf(current())) {
    return onPath(state.active, path) ? state.active : null;
  }

  function blockedReason(view = current()) {
    const conversation = conversationOf(view);
    if (!COMPACT_ENABLED || !conversation) return "no_conversation";
    if (view.readOnly) return "read_only";
    if (!deps.profileCore?.()) return "profile";
    if (view.busy || state.compacting) return "busy";
    const record = shownRecord(pathOf(view));
    return sendablePairs(pathOf(view), { after: record?.boundaryId ?? null }).length ? null : "nothing";
  }

  function lastFallback(path) {
    const last = lastContext(path);
    const pairs = droppedPairs(last?.context);
    return pairs ? { droppedPairs: pairs, messageId: last.id } : null;
  }

  function snapshot() {
    const view = current();
    const conversation = conversationOf(view);
    const path = pathOf(view);
    const last = lastContext(path);
    const record = shownRecord(path);
    const own = state.usageFor === (conversation?.id ?? NEW_CHAT) ? state.usage : null;
    const reason = deps ? blockedReason(view) : "no_conversation";
    const level = threshold(conversation);
    return {
      conversationId: conversation?.id ?? null,
      title: conversation?.title ?? "",
      readOnly: Boolean(view?.readOnly),
      busy: Boolean(view?.busy || state.compacting),
      profileCore: Boolean(deps?.profileCore?.()),
      usage: own || last?.context?.usage || null,
      // The last measurement of this chat, without the fallback to the numbers of its last answer.
      measured: own,
      usageState: state.usageState,
      usageError: state.usageError,
      catalog: state.catalog,
      decision: last?.context?.usage?.decision ?? null,
      threshold: level,
      defaultReason: DEFAULT_AUTO_COMPACT === "off" ? "measurement_pending" : null,
      compact: record ? { id: record.id, coveredMessages: record.coveredMessages, coveredPairs: record.coveredPairs, createdAt: record.createdAt, mode: record.mode, status: record.status, summaryTokens: record.summaryTokens, summary: record.summary } : null,
      compacting: state.compacting ? { mode: state.compacting.mode, startedAt: state.compacting.startedAt } : null,
      canCompact: reason === null,
      compactBlockedReason: reason,
      lastFallback: lastFallback(path),
    };
  }

  /** Re-resolve the record for the current path when the conversation, the path or the records changed. */
  function sync() {
    if (!deps) return;
    const view = current();
    const conversation = conversationOf(view);
    const path = pathOf(view);
    const convId = conversation?.id ?? null;
    const key = `${convId}|${state.version}|${path.map((message) => message.id).join(",")}`;
    if (key === state.key) return;
    state.key = key;
    if (convId !== state.convId) {
      state.convId = convId;
      state.records = null;
      state.active = null;
      Object.assign(state, IDLE, { usageFor: null });
      usageAbort?.abort();
      if (state.panelOpen && convId) refreshUsage();
    }
    const mine = ++seq;
    state.ready = (async () => {
      if (!convId) {
        state.active = null;
        notify();
        return;
      }
      if (!state.records) state.records = await deps.listCompacts(convId);
      if (mine !== seq) return;
      const { record, stale } = await activeCompact(path, state.records);
      if (mine !== seq) return;
      if (stale.length) {
        await deps.deleteCompacts(stale).catch(() => {});
        state.records = (state.records || []).filter((item) => !stale.includes(item.id));
        deps.toast?.(STALE_TOAST, "info");
      }
      const changed = state.active?.id !== record?.id;
      state.active = record;
      notify();
      if (changed) deps.onChange?.();
    })().catch(() => {});
  }

  /** Forget cached records (after messages were deleted or edited in place) and resolve again. */
  function reload({ records = true } = {}) {
    if (records) state.records = null;
    state.version += 1;
    sync();
  }

  function usageBody(view, record) {
    const conversation = conversationOf(view);
    const path = pathOf(view);
    const draft = deps.getDraft?.();
    const level = threshold(conversation);
    const system = deps.system(conversation);
    const pictures = earlierPictures([...path, { id: "next", role: "user", content: "" }]);
    const next = [...path, { id: "next", role: "user", content: draft?.text || "" }];
    const files = earlierFiles(next, deps.maxBytes(system, pictures));
    const maxBytes = deps.maxBytes(system, [...pictures, ...files]);
    let request;
    let probe = false;
    if (typeof draft?.text === "string" && draft.text.trim()) {
      request = requestFor([...path, { id: "draft", role: "user", content: draft.text }], { record, threshold: level, system, maxBytes });
    } else {
      // Build with a probe turn so the byte bound matches a real send, then let the server append its own probe.
      request = requestFor([...path, { id: "probe", role: "user", content: PROBE }], { record, threshold: level, system, maxBytes });
      if (request) request = { ...request, messages: request.messages.slice(0, -1) };
      // Nothing was said yet: the probe stays and the server is told what it is, so the base request is measured.
      if (request && !request.messages.some((message) => message.role !== "system")) {
        probe = true;
        request = { ...request, messages: [...request.messages, { role: "user", content: PROBE }] };
      }
    }
    if (!request || !request.messages.some((message) => message.role !== "system")) return null;
    const body = chatBody(request, {
      earlierPictures: pictures,
      earlierFiles: files,
      // The server reads the edited copy of a file in its place, here as in the message.
      conversationArtifactIds: conversationArtifactIds(next),
      preset: conversation.preset || deps.settings.preset,
      strategy: deps.settings.strategy,
      history: deps.settings.history,
      threshold: level,
      conversationId: conversation.id,
      workspace: deps.workspace?.() || null,
      isUuid: deps.isUuid || (() => false),
    });
    return probe ? { ...body, probe } : body;
  }

  /** The chat that is open, or the one "Chat mới" would start. */
  function measuredView() {
    const view = current();
    const started = view ? null : deps?.newConversation?.();
    return view || (started ? { conversation: started, path: [] } : null);
  }

  function usageKey(view) {
    const conversation = conversationOf(view);
    const last = pathOf(view).at(-1);
    return JSON.stringify([state.key, conversation.preset || deps.settings.preset, threshold(conversation).value, deps.system(conversation), last?.status, last?.content?.length]);
  }

  /** The measurement of the chat as it is now, or null: none was made, or something changed since. */
  function freshUsage() {
    const view = measuredView();
    const conversation = conversationOf(view);
    if (!conversation || !state.usage || !state.usageKey || state.usageFor !== (conversation.id ?? NEW_CHAT)) return null;
    return state.usageKey === usageKey(view) ? state.usage : null;
  }

  async function runUsage({ detail, catalog }) {
    usageAbort?.abort();
    const abort = new AbortController();
    usageAbort = abort;
    sync();
    await state.ready;
    if (abort.signal.aborted) return;
    const view = measuredView();
    const conversation = conversationOf(view);
    if (!conversation) {
      Object.assign(state, IDLE, { usageFor: null });
      return;
    }
    const owner = conversation.id ?? NEW_CHAT;
    const moved = () => (conversationOf(current())?.id ?? NEW_CHAT) !== owner;
    const body = usageBody(view, shownRecord(pathOf(view)));
    if (!body) {
      Object.assign(state, IDLE, { usageFor: owner });
      return;
    }
    const key = usageKey(view);
    if (detail) body.detail = true;
    if (catalog) body.catalog = true;
    state.usageState = "loading";
    state.usageError = null;
    notify();
    try {
      const usage = await usageWithRetry(deps.usage, body, { signal: abort.signal, sleep: deps.sleep || ((ms) => new Promise((resolve) => setTimeout(resolve, ms))) });
      if (usage?.catalog) state.catalog = usage.catalog;
      if (abort.signal.aborted || moved()) return;
      Object.assign(state, { usage, usageState: "idle", usageError: null, usageFor: owner, usageKey: key });
    } catch (error) {
      if (error?.name === "AbortError" || abort.signal.aborted || moved()) return;
      Object.assign(state, { usageState: "error", usageError: error?.code || "request_failed", usageFor: owner });
    } finally {
      if (usageAbort === abort) {
        usageAbort = null;
        // Given up without a newer measurement (the turn is being sent): nothing is running any more.
        if (state.usageState === "loading") state.usageState = "idle";
      }
    }
  }

  /**
   * POST /context/usage for the active path, debounced; a newer call aborts the older one. Who waits
   * for the older one then gets the newer one, which also lists what the older one was asked for.
   */
  function refreshUsage({ detail = false, catalog = false } = {}) {
    if (!deps) return Promise.resolve();
    wanted = { detail: wanted.detail || detail, catalog: wanted.catalog || catalog };
    return new Promise((resolve) => {
      usageWaiters.push(resolve);
      (deps.clearTimer || clearTimeout)(usageTimer);
      usageTimer = (deps.setTimer || setTimeout)(() => {
        usageTimer = null;
        const run = { ...wanted, waiters: usageWaiters };
        usageWaiters = [];
        wanted = { detail: false, catalog: false };
        if (usageRun) {
          run.waiters.unshift(...usageRun.waiters.splice(0));
          run.detail ||= usageRun.detail;
          run.catalog ||= usageRun.catalog;
        }
        usageRun = run;
        runUsage(run).catch(() => {}).finally(() => {
          if (usageRun === run) usageRun = null;
          notify();
          run.waiters.forEach((done) => done());
        });
      }, USAGE_DEBOUNCE_MS);
    });
  }

  const shown = () => state.panelOpen || state.popoverOpen;

  /** Give up the measurement that runs and the one that is about to: nobody looks, or a turn is sent. */
  function stopMeasuring() {
    (deps?.clearTimer || clearTimeout)(usageTimer);
    usageTimer = null;
    wanted = { detail: false, catalog: false };
    usageAbort?.abort();
    usageWaiters.splice(0).forEach((done) => done());
  }

  function setThreshold(value, { scope = "global" } = {}) {
    if (!deps) return;
    const conversation = conversationOf(current());
    if (scope === "conversation") {
      if (!conversation || (value !== null && !validAutoCompact(value))) return;
      deps.updateConversation(conversation.id, { autoCompact: value });
    } else {
      if (!validAutoCompact(value)) return;
      deps.updateSettings({ autoCompact: value, autoCompactChosen: true });
    }
    notify();
    if (shown()) refreshUsage();
  }

  function remember(record) {
    if (record.convId !== state.convId) return;
    state.records = [...(state.records || []).filter((item) => item.id !== record.id), record];
    state.version += 1;
  }

  /** Manual "Compact session": keeps the newest pair verbatim when at least two are left. */
  async function compactNow() {
    if (!deps) return { ok: false, code: "no_conversation" };
    const view = current();
    const reason = blockedReason(view);
    if (reason) return { ok: false, code: reason };
    const conversation = conversationOf(view);
    const path = pathOf(view);
    const record = shownRecord(path);
    const left = sendablePairs(path, { after: record?.boundaryId ?? null }).length;
    const compaction = compactRequest(path, record, { keepRecent: left >= 2 ? 1 : 0, mode: "manual", preset: conversation.preset || deps.settings.preset, conversationId: conversation.id });
    if (!compaction) return { ok: false, code: "nothing" };
    const abort = new AbortController();
    compactAbort = abort;
    state.compacting = { mode: "manual", startedAt: deps.now(), abort };
    deps.markBusy?.(conversation.id, true);
    notify();
    try {
      const payload = await deps.compactStream(compaction.body, { signal: abort.signal });
      if (abort.signal.aborted) throw abortError();
      const next = await recordFrom(payload, compaction.pairs, path, record, { convId: conversation.id, mode: "manual", newId: deps.newId, now: deps.now });
      if (abort.signal.aborted) throw abortError();
      await deps.saveCompact(next);
      remember(next);
      if (onPath(next, pathOf(current()))) state.active = next;
      // The open Context panel reports the outcome itself; elsewhere (the chat action) a toast does.
      if (!state.panelOpen) {
        const text = `Đã tóm tắt ${next.coveredMessages} tin nhắn trước.`;
        deps.toast?.(text);
        deps.announce?.(text);
      }
      return { ok: true };
    } catch (error) {
      if (error?.name === "AbortError") {
        if (!state.panelOpen) deps.toast?.("Đã hủy tóm tắt.");
        return { ok: false, code: "cancelled" };
      }
      if (error?.code !== "session_required" && !state.panelOpen) deps.toast?.(`Không tóm tắt được hội thoại: ${deps.describe ? deps.describe(error) : error?.code}`, "error", 8000);
      return { ok: false, code: error?.code || "inference_unavailable" };
    } finally {
      if (compactAbort === abort) compactAbort = null;
      state.compacting = null;
      deps.markBusy?.(conversation.id, false);
      sync();
      notify();
      deps.onChange?.();
      if (shown()) refreshUsage();
    }
  }

  /** Stop the running compaction; during an auto-compact this stops the turn, as its stop button does. */
  function cancelCompact() {
    state.compacting?.abort?.abort();
  }

  /** Delete every record whose boundary is on the current path, so no summary applies here any more. */
  async function clearCompact() {
    if (!deps) return;
    const view = current();
    const conversation = conversationOf(view);
    if (!conversation) return;
    const path = pathOf(view);
    const records = state.records || await deps.listCompacts(conversation.id);
    const ids = records.filter((record) => onPath(record, path)).map((record) => record.id);
    await deps.deleteCompacts(ids);
    state.records = records.filter((record) => !ids.includes(record.id));
    state.active = null;
    state.version += 1;
    sync();
    notify();
    deps.onChange?.();
    if (shown()) refreshUsage();
  }

  /**
   * Everything generate() needs before streaming: the applicable record (stale ones deleted with one
   * toast), auto-compact when over the threshold, and the final request. Throws AbortError on stop.
   */
  async function prepareSend({ conversation, path, system, maxBytes, attachments = [], earlierFiles: files = [], skill = null, signal, abort, onWaiting, onStatus }) {
    const level = threshold(conversation);
    // A store or digest failure never blocks the turn: it is then sent without a summary.
    const records = await deps.listCompacts(conversation.id).catch(() => []);
    const { record, stale } = await activeCompact(path, records).catch(() => ({ record: null, stale: [] }));
    if (stale.length) {
      await deps.deleteCompacts(stale).catch(() => {});
      deps.toast?.(STALE_TOAST, "info");
      if (conversation.id === state.convId) reload();
    }
    const build = (item) => requestFor(path, { record: item, threshold: level, system, maxBytes });
    if (!COMPACT_ENABLED || level.value === "off" || !deps.profileCore?.()) return { record, request: build(record), threshold: level, failed: null };
    stopMeasuring();
    let started = false;
    try {
      const outcome = await autoCompactBeforeSend({
        path,
        record,
        threshold: level,
        build,
        body: (request) => chatBody(request, { preset: conversation.preset || deps.settings.preset, strategy: deps.settings.strategy, history: deps.settings.history, threshold: level, attachments, earlierPictures: earlierPictures(path), earlierFiles: files, conversationArtifactIds: conversationArtifactIds(path), skill, conversationId: conversation.id, workspace: deps.workspace?.() || null, isUuid: deps.isUuid || (() => false) }),
        preset: conversation.preset || deps.settings.preset,
        conversationId: conversation.id,
        convId: conversation.id,
        signal,
        usage: deps.usage,
        compact: deps.compactStream,
        save: deps.saveCompact,
        newId: deps.newId,
        now: deps.now,
        sleep: deps.sleep || ((ms) => new Promise((resolve) => setTimeout(resolve, ms))),
        onWaiting: (text) => {
          if (!started) {
            started = true;
            state.compacting = { mode: "auto", startedAt: deps.now(), abort };
            notify();
          }
          onWaiting?.(text);
        },
        onStatus,
        onRecord: (next) => {
          remember(next);
          if (conversation.id === state.convId) sync();
        },
      });
      if (outcome.failed && outcome.failed !== "session_required") deps.toast?.(compactFailureText(deps.describe ? deps.describe({ code: outcome.failed }) : outcome.failed), "error", 8000);
      if (outcome.usageFailed) deps.toast?.(usageFailureText(deps.describe ? deps.describe({ code: outcome.usageFailed }) : outcome.usageFailed), "error");
      return { ...outcome, threshold: level };
    } finally {
      if (started) {
        state.compacting = null;
        notify();
        deps.onChange?.();
      }
    }
  }

  return {
    bind(value) {
      deps = { ...value, usage: measureInTurn(value.usage) };
      state.key = "";
      sync();
    },
    snapshot,
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    refreshUsage,
    freshUsage,
    catalog: () => state.catalog,
    setThreshold,
    compactNow,
    cancelCompact,
    clearCompact,
    // Page hooks used by app.js (not part of the panel interface).
    sync,
    reload,
    prepareSend,
    threshold,
    compactView() {
      const record = shownRecord();
      return record ? { boundaryId: record.boundaryId, coveredMessages: record.coveredMessages, createdAt: record.createdAt, mode: record.mode, summary: record.summary } : null;
    },
    setPanelOpen(open) {
      const opened = open && !state.panelOpen;
      state.panelOpen = Boolean(open);
      if (opened) refreshUsage({ catalog: true });
      if (!shown()) stopMeasuring();
    },
    /** Measure once after the page loads, so that the ring counts the tools before its popover was opened. */
    async learnTools() {
      if (state.catalog || !deps?.profileCore?.() || current()?.busy) return false;
      await refreshUsage({ catalog: true });
      return Boolean(state.catalog);
    },
    /** The popover of the ring opened or closed; an open one measures, also a chat with no message yet. */
    setPopoverOpen(open) {
      state.popoverOpen = Boolean(open);
      if (open) return refreshUsage({ catalog: true });
      if (!shown()) stopMeasuring();
      return Promise.resolve();
    },
    turnEnded() {
      // The answer's own numbers are newer than a measurement made before it.
      if (!shown()) Object.assign(state, IDLE, { usageFor: null });
      state.usageKey = null;
      sync();
      notify();
      if (shown()) refreshUsage();
    },
    isCompacting: () => Boolean(state.compacting),
  };
}

export const contextController = createContextController();
