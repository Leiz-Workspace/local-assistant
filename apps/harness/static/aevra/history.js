/** Bound chat history to the server's request limits without breaking user/assistant pairs. */
import { connectorOutcome } from "./agent.js";
import { isConnectorAction } from "./connector_tools.js";
import { IMAGE_EDIT_TOOL } from "./tools.js";

export const MAX_MESSAGES = 256;
export const MAX_BYTES = 240000;
// Files and pictures of earlier turns one request names, as the server accepts: three full messages, whose
// names take about 4 of their 32 KB.
export const MAX_EARLIER_FILES = 30;

export function byteSize(value) {
  return new TextEncoder().encode(JSON.stringify(value)).length + 1;
}

export function boundedHistory(messages, { maxMessages = MAX_MESSAGES, maxBytes = MAX_BYTES } = {}) {
  const kept = [];
  let total = 0;
  for (let index = messages.length - 1; index >= 0 && kept.length < maxMessages; index -= 1) {
    const size = byteSize(messages[index]);
    if (total + size > maxBytes) break;
    kept.unshift(messages[index]);
    total += size;
  }
  // History policies require complete pairs, so the window must start with a user turn.
  while (kept.length > 1 && kept[0].role !== "user") kept.shift();
  return kept;
}

// Lever for ADR-208 §7 change 1 (host stubs of earlier tool runs in chat and usage requests).
// Off until the TPE-2 supplement passes and the owner answers ADR-208 §13 question 3.
export const SEND_TURN_TOOLS = false;
// Stubs sent to /context/compact only become host artifact rows of a summary (change 3), so
// they follow their own switch.
export const SEND_COMPACT_TOOLS = true;
// Server bounds of one turn_tools row (routes.TurnTools): calls per message and artifacts per call.
export const MAX_TURN_TOOL_CALLS = 8;
export const MAX_TURN_TOOL_ARTIFACTS = 4;
// Byte budget for all stub rows of one request; the newest rows are kept.
export const MAX_TURN_TOOLS_BYTES = 16384;
// Bounds of one /context/compact body (routes.CompactInput allows 254 rows, 256 KiB in all).
export const COMPACT_REQUEST_BYTES = 200000;
export const MAX_COMPACT_PAIRS = 127;
const STUB_TOOL = /^[a-z][a-z0-9_.-]{0,63}$/;
const STUB_CODE = /^[a-z][a-z0-9_]{0,63}$/;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
// Agent "completed" and tool "done" are both done; a running or awaiting record is never sent.
const STUB_STATES = Object.freeze({ completed: "done", done: "done", failed: "failed", rejected: "rejected", cancelled: "cancelled" });

/**
 * The host note sent as the answer of a turn that stopped at connector approval cards (ADR-213 §18), or "".
 * It tells the next turn's model what the owner decided and, for an approved call, the host result (the new
 * file's id and link), so a follow-up such as "tiếp tục" does not propose the same creation again. Cards not
 * decided yet are left out; with none decided the turn is not history, as before.
 */
export function connectorDecisionNote(answer) {
  if (answer?.role !== "assistant" || answer.status !== "error" || answer.error !== "approval_required") return "";
  const lines = [];
  for (const step of Array.isArray(answer.agentSteps) ? answer.agentSteps : []) {
    if (!isConnectorAction(step?.tool)) continue;
    const outcome = connectorOutcome(step);
    if (!outcome) continue;
    if (outcome.status === "approved") lines.push(`- ${step.tool}: approved by the owner and done. Host result:`, outcome.result || "(no result text)");
    else if (outcome.status === "rejected") lines.push(`- ${step.tool}: rejected by the owner; nothing was done.`);
    else if (outcome.status === "failed") lines.push(`- ${step.tool}: approved by the owner but it failed (${outcome.code || "unknown"}).`);
    else if (outcome.code === "connector_action_uncertain") lines.push(`- ${step.tool}: approved by the owner and sent to Google, but its outcome could not be confirmed; it may have run. Ask the owner to check Google before proposing it again.`);
    else lines.push(`- ${step.tool}: decided, but its result never reached the page; it may have run. Ask the owner to check Google before proposing it again.`);
  }
  return lines.length ? ["[Host: this turn stopped for the owner's approval of Google actions. Outcome:]", ...lines].join("\n") : "";
}

/**
 * Whether an answer failed after some text, whatever the reason: that text still stands and can be
 * continued. A turn that stopped at an approval card has its own note instead.
 */
export function cutAnswer(answer) {
  return answer?.role === "assistant" && answer.status === "error" && Boolean(answer.error) && answer.error !== "approval_required" && Boolean(answer.content?.trim());
}

/** The text an answer contributes as history: its own text when done, stopped or cut, else a connector decision note. */
export function answerContent(answer) {
  if (answer?.role !== "assistant") return "";
  if ((answer.status === "done" || answer.status === "stopped") && answer.content?.trim()) return answer.content;
  if (cutAnswer(answer)) return answer.content;
  return connectorDecisionNote(answer);
}

/** Whether an answer completes its question as history: text of its own, or decided connector cards. */
function sendableAnswer(answer) {
  return Boolean(answerContent(answer));
}

/**
 * Host records of the tool runs behind one answer (ADR-208 §5.4): explicit tool cards, then agent steps,
 * each {tool, state, code?, artifacts?}. Only closed fields matching the server schema are kept, so a stub
 * can never fail the request; artifact ids join the first call of the same tool, else the last call.
 */
export function turnToolCalls(answer) {
  const calls = [];
  const add = (tool, state, code) => {
    const mapped = Object.hasOwn(STUB_STATES, state) ? STUB_STATES[state] : null;
    if (!mapped || typeof tool !== "string" || !STUB_TOOL.test(tool)) return;
    calls.push({ tool, state: mapped, ...(typeof code === "string" && STUB_CODE.test(code) ? { code } : {}) });
  };
  for (const record of Array.isArray(answer?.tools) ? answer.tools : []) add(record?.name, record?.state, record?.code);
  for (const step of Array.isArray(answer?.agentSteps) ? answer.agentSteps : []) add(step?.tool, step?.state, step?.code);
  const kept = calls.slice(-MAX_TURN_TOOL_CALLS);
  if (!kept.length) return kept;
  for (const artifact of Array.isArray(answer?.artifacts) ? answer.artifacts : []) {
    if (typeof artifact?.id !== "string" || !UUID.test(artifact.id)) continue;
    const match = kept.find((item) => item.tool === artifact.tool);
    // "Sửa ảnh" runs outside the turn: its picture is no tool call's output.
    if (!match && artifact.tool === IMAGE_EDIT_TOOL) continue;
    const call = match || kept[kept.length - 1];
    call.artifacts ??= [];
    if (call.artifacts.length < MAX_TURN_TOOL_ARTIFACTS && !call.artifacts.includes(artifact.id.toLowerCase())) call.artifacts.push(artifact.id.toLowerCase());
  }
  return kept;
}

/** Complete question/answer pairs of a path after an optional boundary message id, oldest first. */
export function sendablePairs(path, { after = null } = {}) {
  const boundary = after ? path.findIndex((message) => message.id === after) : -1;
  const pairs = [];
  for (let index = boundary + 1; index < path.length - 1; index += 1) {
    if (path[index].role === "user" && sendableAnswer(path[index + 1])) pairs.push({ user: path[index], assistant: path[index + 1], index });
  }
  return pairs;
}

// The server's own window when a request carries no compact field (context_composer).
const LEGACY_PAIRS = 11;
// Exact old pairs beside the question (ADR-255 §2.1), in Unicode characters, within the server's bounds.
export const MAX_RECALLED = 4;
export const MAX_RECALLED_BYTES = 8192;
const RECALLED_USER = 1200;
const RECALLED_ASSISTANT = 900;
// The first pair of a chat comes along even when no word fits; its start is then enough.
const FIRST_USER = 400;
const FIRST_ASSISTANT = 200;
// Runs of letters and digits; the signs inside an amount, a date or a code belong to it (17.500.000, HD-2207).
const WORDS = /[\p{L}\p{M}\p{N}]+(?:[.,/_-][\p{L}\p{M}\p{N}]+)*/gu;
const PASSAGES = 3;
const GAP = " … ";

const wordsOf = (text) => new Set(searchKey(text).match(WORDS) || []);

/** At most `most` characters of a text: all of it, or passages around the heaviest matched words. */
function excerpt(text, weights, most) {
  const points = Array.from(text);
  if (points.length <= most) return text.trim();
  const places = new Map();
  for (const match of text.matchAll(WORDS)) {
    const word = searchKey(match[0]);
    if (weights.has(word) && !places.has(word)) places.set(word, Array.from(text.slice(0, match.index)).length);
  }
  const anchors = [...places].sort((one, other) => weights.get(other[0]) - weights.get(one[0])).slice(0, PASSAGES).map(([, place]) => place);
  if (!anchors.length) anchors.push(0);
  const size = Math.floor(most / anchors.length) - 2 * GAP.length;
  const spans = [];
  for (const place of anchors.sort((one, other) => one - other)) {
    const start = Math.max(0, Math.min(place - Math.floor(size / 3), points.length - size));
    const last = spans.at(-1);
    if (last && start <= last.end) last.end = start + size;
    else spans.push({ start, end: start + size });
  }
  // Never a part of a number: a passage starts and ends at a blank, when one is near.
  const blank = (from, to, step) => {
    for (let index = from; index !== to; index += step) if (/\s/u.test(points[index])) return index;
    return from;
  };
  const parts = spans.map(({ start, end }) => points.slice(start ? blank(start, start + 40, 1) : 0, end < points.length ? blank(end, end - 40, -1) : end).join("").trim());
  return `${spans[0].start ? GAP.trimStart() : ""}${parts.join(GAP)}${spans.at(-1).end < points.length ? GAP.trimEnd() : ""}`;
}

/**
 * The old pairs that fit the question best, oldest first, as [{at, user, assistant}] (ADR-255 §2.1). `hidden`
 * are the pairs the model does not get, as rows of sendablePairs, `before` the user message before the
 * question: "thế còn giá?" is about that one. The first pair always comes along ("câu đầu tiên tôi hỏi gì?"),
 * and so does the one after the best: a value is often corrected in the next message.
 */
export function recalledPairs(hidden, question, before = "", { most = MAX_RECALLED, bytes = MAX_RECALLED_BYTES } = {}) {
  if (!hidden.length) return [];
  const asked = new Map([...wordsOf(before)].map((word) => [word, 0.5]));
  for (const word of wordsOf(question)) asked.set(word, 1);
  const rows = hidden.map(({ user, assistant }) => {
    const answer = answerContent(assistant);
    return { user, answer, words: wordsOf(`${user.content}\n${answer}`) };
  });
  const weights = new Map();
  for (const [word, weight] of asked) {
    const holding = rows.filter((row) => row.words.has(word)).length;
    // A word of many pairs tells nothing about any of them.
    if (holding && holding <= Math.max(2, rows.length / 4)) weights.set(word, weight * Math.log(1 + rows.length / holding));
  }
  const scored = rows.map((row, index) => ({ ...row, index, score: [...weights].reduce((sum, [word, weight]) => sum + (row.words.has(word) ? weight : 0), 0) }));
  const best = scored.filter((row) => row.score > 0).sort((one, other) => other.score - one.score || other.index - one.index).slice(0, most);
  // The best one, the turn after it, where "à nhầm, 18 triệu" stands without a word of the question, and
  // the first pair; then the weaker ones, which a lack of room takes first.
  const after = best.length ? scored[best[0].index + 1] : null;
  const wanted = [...new Set([best[0], after, scored[0], ...best])].filter(Boolean);
  const chosen = wanted.slice(0, most).map(({ user, answer, index, score }) => ({
    index,
    row: {
      at: Math.trunc(user.createdAt) || 0,
      user: excerpt(user.content, weights, score ? RECALLED_USER : FIRST_USER),
      assistant: excerpt(answer, weights, score ? RECALLED_ASSISTANT : FIRST_ASSISTANT),
    },
  }));
  while (chosen.length && byteSize(chosen.map(({ row }) => row)) > bytes) chosen.pop();
  return chosen.sort((one, other) => one.index - other.index).map(({ row }) => row);
}

/** recalledPairs for the last question of a path; a failure costs the old pairs, never the turn. */
function recalled(path, hidden, bytes) {
  try {
    return recalledPairs(hidden, path.at(-1).content, path.slice(0, -1).findLast((message) => message.role === "user")?.content || "", { bytes });
  } catch {
    return [];
  }
}

/**
 * Build the chat request from the active path: complete question/answer pairs, always ending with the
 * current user turn. Returns null when that turn cannot fit; droppedPairs counts the pairs left out.
 *
 * With a compact record only pairs after its boundary are sent, plus the summary in `compact`. On the
 * compact path without a record (auto-compact on, no boundary yet) `compact` carries a null summary.
 * Otherwise `compact` is null and `messages` are exactly what the legacy path always sent.
 * `turnTools` rows index the returned messages (ADR-208 §4.4.1). Pairs of the path that do not reach the
 * model leave `earlierTurns`: the exact words of those that fit the question (ADR-255 §2.1).
 */
export function buildRequest(path, system, maxBytes, { compact = null, compactPath = false, tools = SEND_TURN_TOOLS } = {}) {
  const boundary = compact ? path.findIndex((message) => message.id === compact.boundaryId) : -1;
  const turns = [];
  const stubs = [];
  path.forEach((message, index) => {
    if (index <= boundary || message.role !== "user") return;
    if (index === path.length - 1) {
      turns.push({ role: "user", content: message.content });
      return;
    }
    const answer = path[index + 1];
    if (sendableAnswer(answer)) {
      const calls = tools ? turnToolCalls(answer) : [];
      if (calls.length) stubs.push({ turn: turns.length, calls });
      turns.push({ role: "user", content: message.content }, { role: "assistant", content: answerContent(answer) });
    }
  });
  const summary = compact && boundary >= 0 ? compact.summary ?? null : null;
  const payload = compact || compactPath ? { summary, covered_pairs: summary ? summary.covered_pairs : 0 } : null;
  // Stub rows are kept newest first within their own byte budget.
  const kept = [];
  let stubBytes = 0;
  for (let index = stubs.length - 1; index >= 0; index -= 1) {
    const size = byteSize({ message: 0, calls: stubs[index].calls });
    if (stubBytes + size > MAX_TURN_TOOLS_BYTES) break;
    kept.unshift(stubs[index]);
    stubBytes += size;
  }
  // The summary and the stubs travel in the same body, so they take their bytes from the history budget.
  const reserve = (payload ? byteSize(payload) : 0) + stubBytes;
  const bound = (more) => {
    const rows = boundedHistory(turns, { maxMessages: system ? MAX_MESSAGES - 1 : MAX_MESSAGES, maxBytes: maxBytes - reserve - more });
    return rows.length && rows[rows.length - 1] === turns[turns.length - 1] ? rows : null;
  };
  let bounded = bound(0);
  if (!bounded) return null;
  const pairs = sendablePairs(path);
  const sent = Math.floor(bounded.length / 2);
  const hidden = pairs.slice(0, pairs.length - (payload ? sent : Math.min(sent, LEGACY_PAIRS)));
  // They take their bytes from the messages too: a small share, and never the place of the question.
  let earlierTurns = recalled(path, hidden, Math.min(MAX_RECALLED_BYTES, Math.floor(maxBytes / 16)));
  const smaller = earlierTurns.length ? bound(byteSize(earlierTurns)) : null;
  if (smaller) bounded = smaller;
  else earlierTurns = [];
  const offset = turns.length - bounded.length;
  const shift = system ? 1 : 0;
  return {
    messages: system ? [{ role: "system", content: system }, ...bounded] : bounded,
    droppedPairs: Math.ceil((turns.length - bounded.length) / 2),
    compact: payload,
    turnTools: kept.filter((row) => row.turn >= offset).map((row) => ({ message: row.turn - offset + shift, calls: row.calls })),
    ...(earlierTurns.length ? { earlierTurns } : {}),
  };
}

/**
 * The /context/compact body for the pairs after a boundary (ADR-208 §4.4.3): oldest first, cut to about
 * COMPACT_REQUEST_BYTES and MAX_COMPACT_PAIRS, with stubs indexing these messages. Returns null when no
 * complete pair is left to summarize; `pairs` maps the result's covered_messages back to path messages.
 */
export function compactRequest(path, record, { keepRecent = "auto", mode = "manual", preset = "auto", conversationId = null, maxBytes = COMPACT_REQUEST_BYTES, tools = SEND_COMPACT_TOOLS } = {}) {
  const previous = record?.summary ?? null;
  const all = sendablePairs(path, { after: record?.boundaryId ?? null });
  let budget = maxBytes - (previous ? byteSize(previous) : 0);
  const pairs = [];
  const messages = [];
  const turnTools = [];
  for (const pair of all) {
    if (pairs.length >= MAX_COMPACT_PAIRS) break;
    const rows = [{ role: "user", content: pair.user.content }, { role: "assistant", content: answerContent(pair.assistant) }];
    const calls = tools ? turnToolCalls(pair.assistant) : [];
    const stub = calls.length ? { message: messages.length, calls } : null;
    const size = byteSize(rows) + (stub ? byteSize(stub) : 0);
    if (size > budget) break;
    budget -= size;
    pairs.push(pair);
    messages.push(...rows);
    if (stub) turnTools.push(stub);
  }
  if (!pairs.length) return null;
  const body = { messages, previous, turn_tools: turnTools, preset, keep_recent: keepRecent, mode };
  if (typeof conversationId === "string" && UUID.test(conversationId)) body.conversation_id = conversationId;
  return { body, pairs };
}

async function sha256Hex(text) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
}

/** Digests that pin a compact record to its path: message ids, and ids with roles and text, root to boundary. */
export async function compactDigests(prefix) {
  const [pathSha256, sourceSha256] = await Promise.all([
    sha256Hex(JSON.stringify(prefix.map((message) => message.id))),
    sha256Hex(JSON.stringify(prefix.map((message) => [message.id, message.role, message.content]))),
  ]);
  return { pathSha256, sourceSha256 };
}

/**
 * A conversation-search key: NFD with combining marks dropped, đ as d, lower case, spaces collapsed.
 * Titles pasted as NFD and queries typed without diacritics ("hoa don" for "Hóa đơn") then match.
 */
export function searchKey(text) {
  return String(text ?? "")
    .normalize("NFD")
    .replace(/\p{M}/gu, "")
    .replace(/[đĐ]/g, "d")
    .toLowerCase()
    .replace(/\s+/g, " ")
    .trim();
}

/** Whether a conversation title matches a search query, ignoring diacritics and Unicode form. */
export function titleMatches(title, query) {
  const key = searchKey(query);
  return !key || searchKey(title).includes(key);
}
