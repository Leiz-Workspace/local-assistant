/** Bound chat history to the server's request limits without breaking user/assistant pairs. */
import { connectorOutcome } from "./agent.js";
import { isConnectorAction } from "./connector_tools.js";
import { IMAGE_EDIT_TOOL } from "./tools.js";

export const MAX_MESSAGES = 256;
export const MAX_BYTES = 240000;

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

/**
 * Build the chat request from the active path: complete question/answer pairs, always ending with the
 * current user turn. Returns null when that turn cannot fit; droppedPairs counts the pairs left out.
 *
 * With a compact record only pairs after its boundary are sent, plus the summary in `compact`. On the
 * compact path without a record (auto-compact on, no boundary yet) `compact` carries a null summary.
 * Otherwise `compact` is null and `messages` are exactly what the legacy path always sent.
 * `turnTools` rows index the returned messages (ADR-208 §4.4.1).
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
  const bounded = boundedHistory(turns, { maxMessages: system ? MAX_MESSAGES - 1 : MAX_MESSAGES, maxBytes: maxBytes - reserve });
  if (!bounded.length || bounded[bounded.length - 1] !== turns[turns.length - 1]) return null;
  const offset = turns.length - bounded.length;
  const shift = system ? 1 : 0;
  return {
    messages: system ? [{ role: "system", content: system }, ...bounded] : bounded,
    droppedPairs: Math.ceil((turns.length - bounded.length) / 2),
    compact: payload,
    turnTools: kept.filter((row) => row.turn >= offset).map((row) => ({ message: row.turn - offset + shift, calls: row.calls })),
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
