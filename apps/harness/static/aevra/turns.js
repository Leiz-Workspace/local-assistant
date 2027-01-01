/**
 * Answers the server keeps while they are written (ADR-259): they go on without this page, which follows
 * them again after a lost connection or a reload. Every stream starts with the first frame of the answer,
 * so the page writes it again from empty and no text is doubled. Only the chat on the screen holds a
 * connection, since a browser allows about six to one address for all tabs; the others are asked about
 * together. No DOM: app.js says what the page shows and has.
 */
import { ApiError, api, followChat, post, streamChat } from "./api.js";
import { connectionLost } from "./uploads.js";

const HEADER = "Aevra-Turn";
// Asking this often also tells the server that somebody still waits for the answers.
const POLL_MS = 15000;
const RETRY_MS = [1000, 2000, 4000, 8000];
// The server sends a comment every 20 seconds.
const SILENCE_MS = 60000;
// A new question waits at most this long to learn whether the server keeps answers.
const WHO_MS = 3000;
const CALL_MS = 15000;
const READY_MS = 1000;
// A stop waits at most this long for what the server has of the answer, and no longer than frames come at once.
export const LAST_MS = 1500;
const QUIET_MS = 250;
const NOTE = "aevra-turns-forget";
const MAX_NOTED = 1000;
const IDS_AT_ONCE = 100;

export const LOST_TEXT = "Mất kết nối, đang nối lại…";
export const LOOKING_TEXT = "Đang nối lại với câu trả lời…";

// Why following ends without an answer: the server does not have it, or it belongs to another account.
export const GONE = "turn_not_found";
export const OTHER = "turn_other_account";
const CHANGED = "chat_account_changed";
// Why this page closed a stream itself.
const LEFT = new ApiError("turn_left", 0);
const SILENT = new ApiError("network_unavailable", 0);

/*
 * shown(chat): whether the chat is on the screen. ready(): whether there is a session. rows(ids): the
 * stored messages of these ids, as a Map. has(chat): whether the chat is on this device and not being
 * deleted. resume(id, chat): follow an unfinished answer nobody here follows yet.
 */
let deps = { shown: () => true, ready: () => true, rows: async () => new Map(), has: async () => true, resume: async () => {} };
// What GET /turns last said: its number, the account (null: this server keeps no answers) and the turns by id.
let last = null;
let asked = 0;
let asking = null;
let timer = 0;
// A stop did not reach the server, or nobody has asked it yet what it keeps.
let owed = false;
// The open streams, those who wait for news, those who wait before the next try, and the line for short reads.
const links = new Map();
const waiting = new Set();
const naps = new Set();
let line = Promise.resolve();

const stopped = () => new DOMException("Aborted", "AbortError");
const headersFor = (account) => ({ [HEADER]: account });

async function ask() {
  const number = (asked += 1);
  let body = null;
  try {
    body = await api("/turns", { cache: "no-store", signal: AbortSignal.timeout(CALL_MS) });
  } catch (error) {
    if (error?.name === "AbortError" || error?.name === "TimeoutError") throw new ApiError("network_unavailable", 0);
    // An older server, or one whose store is closed: every answer then lives in its own stream, as before.
    if (![403, 404, 405, 501].includes(error?.status)) throw error;
  }
  // The account goes into a header, so it must be one plain word.
  const on = /^[\x21-\x7e]{1,64}$/.test(typeof body?.account === "string" ? body.account : "") && Array.isArray(body.turns);
  last = { number, account: on ? body.account : null, turns: new Map(on ? body.turns.map((turn) => [turn?.turn_id, turn]) : []) };
  return last;
}

/** What the server keeps now; throws while it cannot be reached. */
function look() {
  asking ??= ask().finally(() => { asking = null; });
  return asking;
}

/** The account the server named, null when it keeps no answers, undefined while that is not known. */
export const known = () => last?.account;

/** Whether an unfinished row belongs to somebody else than who is logged in now. */
export const foreign = (account) => Boolean(account && known() && account !== known());

/** Whether the server was asked and did not name this answer. */
export const lacks = (id) => Boolean(known() && !last.turns.has(id));

/** The account for a new question, or null when it has to go the old way. */
export async function accountNow() {
  if (!last) await Promise.race([look().catch(() => {}), new Promise((resolve) => { setTimeout(resolve, WHO_MS); })]);
  return last?.account ?? null;
}

/** Wait; ends early on `signal` and when the connection is back. */
function nap(ms, signal) {
  return new Promise((resolve) => {
    const end = () => {
      clearTimeout(handle);
      naps.delete(end);
      signal?.removeEventListener("abort", end);
      resolve();
    };
    const handle = setTimeout(end, ms);
    naps.add(end);
    signal?.addEventListener("abort", end, { once: true });
    if (signal?.aborted) end();
  });
}

/** What `promise` gives, unless Stop comes first. */
function orStopped(promise, signal) {
  return new Promise((resolve, reject) => {
    const end = () => reject(stopped());
    if (signal.aborted) end();
    signal.addEventListener("abort", end, { once: true });
    promise.then(resolve, reject).finally(() => signal.removeEventListener("abort", end));
  });
}

async function untilReady(signal) {
  while (!deps.ready() && !signal.aborted) await nap(READY_MS, signal);
  if (signal.aborted) throw stopped();
}

/** The next news: a round of GET /turns, another chat on the screen, or Stop. */
function news(signal) {
  return new Promise((resolve) => {
    const end = () => {
      waiting.delete(end);
      signal.removeEventListener("abort", end);
      resolve();
    };
    waiting.add(end);
    signal.addEventListener("abort", end, { once: true });
    schedule();
  });
}

const tell = () => [...waiting].forEach((end) => end());

/** Whether the connection failed, not the answer. What the server says in the stream itself has status 200. */
function lost(error, kept) {
  if (error?.status === 0 || connectionLost(error)) return true;
  return kept && (error?.code === "session_required" || error?.status === 429 || error?.status >= 500);
}

const textFor = (error) => (error?.code === "session_required" ? LOOKING_TEXT : LOST_TEXT);

/** Learn whether the server has an answer this page did not start. */
async function find(turn, { signal, onLine }) {
  for (let tries = 0; ; tries += 1) {
    await untilReady(signal);
    try {
      const list = await orStopped(look(), signal);
      if (list.account !== null && turn.account && turn.account !== list.account) throw new ApiError(OTHER, 409);
      const there = list.account !== null && list.turns.get(turn.id);
      if (!there) throw new ApiError(GONE, 404);
      Object.assign(turn, { account: list.account, kept: true, finished: there.state === "finished", parked: there.state === "parked" });
      return;
    } catch (error) {
      if (signal.aborted) throw stopped();
      if (!lost(error, true)) throw error;
      onLine(textFor(error));
    }
    await nap(RETRY_MS[tries] ?? POLL_MS, signal);
  }
}

/** Wait without a connection until the chat is on the screen or its answer is finished. */
async function away(turn, signal) {
  let since = asked;
  while (!deps.shown(turn.chat) && !turn.finished) {
    // An answer asked for earlier may not know this turn yet; each one is read once.
    const list = last?.number > since ? last : null;
    if (list) {
      since = list.number;
      if (list.account !== null && list.account !== turn.account) throw new ApiError(OTHER, 409);
      const there = list.turns.get(turn.id);
      if (!there) throw new ApiError(GONE, 404);
      Object.assign(turn, { finished: there.state === "finished", parked: there.state === "parked" });
      if (turn.finished) break;
    }
    if (turn.parked) {
      turn.parked = false;
      await inLine(() => takeUp(turn, signal), signal);
      continue;
    }
    await news(signal);
    if (signal.aborted) throw stopped();
  }
}

/** The server goes on with a parked answer once its stream is opened: open it, and give the connection back at once. */
async function takeUp(turn, signal) {
  const link = new AbortController();
  const leave = () => link.abort(LEFT);
  const limit = setTimeout(() => link.abort(SILENT), CALL_MS);
  signal.addEventListener("abort", leave, { once: true });
  try {
    await followChat(turn.id, { signal: link.signal, headers: headersFor(turn.account), onTurn: leave });
  } catch (error) {
    const reason = link.signal.aborted ? link.signal.reason : error;
    if (reason !== LEFT) throw reason;
  } finally {
    clearTimeout(limit);
    signal.removeEventListener("abort", leave);
  }
  if (signal.aborted) throw stopped();
  turn.tries = 0;
}

/** One connection. `whole` reads a finished answer of a chat that is not on the screen. */
async function connect(turn, body, whole, { signal, onLine, onBegin, ...handlers }) {
  const link = new AbortController();
  const stop = () => link.abort(stopped());
  let silence = 0;
  const heard = () => {
    turn.answered = true;
    clearTimeout(silence);
    if (turn.kept) silence = setTimeout(() => link.abort(SILENT), SILENCE_MS);
  };
  const onTurn = (payload) => {
    if (payload?.state !== "begin") return;
    Object.assign(turn, { kept: true, seen: true, parked: false, tries: 0 });
    heard();
    onLine("");
    onBegin();
    if (!whole && !deps.shown(turn.chat)) link.abort(LEFT);
    else turn.live = !whole;
  };
  if (signal.aborted) throw stopped();
  signal.addEventListener("abort", stop, { once: true });
  links.set(link, { turn, whole });
  turn.answered = false;
  turn.links = (turn.links || 0) + 1;
  const options = { ...handlers, signal: link.signal, headers: turn.account ? headersFor(turn.account) : {}, onHeard: heard, onTurn };
  try {
    if (!turn.kept) return await streamChat(body, options);
    silence = setTimeout(() => link.abort(SILENT), SILENCE_MS);
    return await followChat(turn.id, options);
  } catch (error) {
    if (signal.aborted) throw stopped();
    throw link.signal.aborted ? link.signal.reason : error;
  } finally {
    clearTimeout(silence);
    signal.removeEventListener("abort", stop);
    links.delete(link);
    // After a stop it tells whether all that was written had come here.
    if (!signal.aborted) turn.live = false;
  }
}

/** One at a time, so that many answers that are not on the screen never take all connections. A stop does not wait. */
function inLine(read, signal) {
  const mine = line.then(() => { if (!signal.aborted) return read(); });
  line = mine.catch(() => {});
  return orStopped(mine, signal);
}

/**
 * Write or follow one answer until it ends, as streamChat does: resolves on [DONE], rejects with the error of
 * the answer, GONE, OTHER or an AbortError on Stop. `turn` is {id, chat, account}; without an account the
 * request goes the old way. `body` asks the question; without it the answer is one the server may already
 * have. onLine(text) says why nothing comes ("" when it comes again), onBegin() that it is written from empty.
 * On `turn` are left: kept (the server has it), seen (frames of it came here), live (until the stop, all of
 * them did), links (how many streams).
 */
export async function follow(turn, { body = null, signal, onLine = () => {}, onBegin = () => {}, ...handlers }) {
  Object.assign(turn, { kept: false, seen: false, live: false, finished: false, parked: false, tries: 0 });
  if (!body) await find(turn, { signal, onLine });
  for (;;) {
    try {
      if (turn.kept) await away(turn, signal);
      const whole = turn.kept && !deps.shown(turn.chat);
      const read = () => connect(turn, body, whole, { signal, onLine, onBegin, ...handlers });
      return await (whole ? inLine(read, signal) : read());
    } catch (error) {
      if (signal.aborted) throw stopped();
      if (error === LEFT) continue;
      if (turn.kept && error?.status === 404) throw new ApiError(GONE, 404);
      if (error?.code === CHANGED) {
        // Who is there now, for what the page says about the row.
        last = null;
        await orStopped(look().catch(() => {}), signal);
        // A question refused at once was never taken; otherwise the first account may have its answer.
        throw turn.kept || turn.tries ? new ApiError(OTHER, 409) : error;
      }
      // Once something came without `begin`, the server does not keep this answer: asking again would run it twice.
      if (!turn.account || (!turn.kept && turn.answered) || !(lost(error, turn.kept) || (turn.tries && error?.code === "session_required"))) throw error;
      onLine(textFor(error));
      turn.tries += 1;
    }
    await nap(RETRY_MS[turn.tries - 1] ?? POLL_MS, signal);
    await untilReady(signal);
  }
}

/**
 * Read once what the server has of an answer that is about to be stopped, which deletes it there. Never longer
 * than LAST_MS, and never an error. True when the answer was complete.
 */
export async function lastLook(turn, { onBegin, ...handlers }) {
  if (!turn.account) return false;
  const link = new AbortController();
  let quiet = 0;
  let limit = 0;
  const heard = () => {
    clearTimeout(quiet);
    quiet = setTimeout(() => link.abort(LEFT), QUIET_MS);
  };
  const late = new Promise((resolve) => {
    limit = setTimeout(() => {
      link.abort(LEFT);
      resolve(false);
    }, LAST_MS);
  });
  const read = followChat(turn.id, { ...handlers, signal: link.signal, headers: headersFor(turn.account), onHeard: heard, onTurn: (payload) => {
    if (payload?.state !== "begin") return;
    turn.kept = true;
    onBegin();
  } });
  const complete = await Promise.race([read.then(() => true, () => false), late]);
  clearTimeout(quiet);
  clearTimeout(limit);
  return complete;
}

// --- what the server is told ---------------------------------------------------------------------

const call = (path, body, account) => post(path, body, { headers: headersFor(account), signal: AbortSignal.timeout(CALL_MS) });
/** Whether the server refused for good; then there is nothing left to tell it. */
const refused = (error) => error?.status >= 400 && error.status < 500 && ![401, 408, 429].includes(error.status);

/** Stop an answer whose row already says so. One that does not arrive is sent when GET /turns names the turn. */
export async function stop({ id, account }) {
  if (known() === null) return;
  try {
    if (!account) throw new ApiError("network_unavailable", 0);
    await call(`/turns/${encodeURIComponent(id)}/stop`, {}, account);
  } catch (error) {
    if (refused(error)) return;
    owed = true;
    schedule();
  }
}

/** The answer is stored on this device. */
export async function received({ id, account }) {
  // When this is lost, the next page load tells it.
  await call(`/turns/${encodeURIComponent(id)}/received`, {}, account).catch(() => {});
}

// Deleted chats the server has not confirmed, as [account or "", chat id]: once a chat is gone, nothing else
// on this device tells it from a chat of another browser of the same account.
function noted() {
  try {
    const rows = JSON.parse(localStorage.getItem(NOTE));
    return Array.isArray(rows) ? rows.filter((row) => Array.isArray(row) && row.length === 2 && row.every((item) => typeof item === "string")) : [];
  } catch { return []; }
}

function note(rows) {
  try {
    if (rows.length) localStorage.setItem(NOTE, JSON.stringify(rows.slice(-MAX_NOTED)));
    else localStorage.removeItem(NOTE);
  } catch { /* storage may be unavailable */ }
}

/**
 * Delete what the server keeps of these chats, which are being deleted here. `owners` are the accounts their
 * unfinished answers name, as [account, chat]: not always the one that is logged in, or that is known yet.
 */
export async function forget(chats, owners = []) {
  const account = known();
  const named = new Set(owners.map(([, chat]) => chat));
  const mine = account === null ? [] : chats.filter((chat) => account || !named.has(chat)).map((chat) => [account || "", chat]);
  const rows = [...owners.filter(([owner]) => owner !== account), ...mine];
  if (!rows.length) return;
  note([...noted(), ...rows]);
  if (account) await sendForgotten(account, chats);
  else if (account === undefined) {
    owed = true;
    schedule();
  }
}

async function sendForgotten(account, chats) {
  for (let left = chats; left.length; left = left.slice(IDS_AT_ONCE)) {
    const some = left.slice(0, IDS_AT_ONCE);
    try {
      await call("/turns/forget", { conversation_ids: some }, account);
    } catch (error) {
      // With another account logged in the note stays until its own is back; the next round learns who is there.
      if (!refused(error) || error.code === CHANGED) {
        owed = true;
        schedule();
        return;
      }
    }
    note(noted().filter(([owner, chat]) => !(["", account].includes(owner) && some.includes(chat))));
  }
}

// --- rounds --------------------------------------------------------------------------------------

/** Bring what the server keeps and what this device has together. */
async function tidy({ account, turns }) {
  const gone = [];
  for (const [owner, chat] of noted()) {
    if (!["", account].includes(owner)) continue;
    // A chat that came back from another device is no longer meant.
    if (await deps.has(chat)) note(noted().filter((row) => row[1] !== chat));
    else gone.push(chat);
  }
  if (gone.length) await sendForgotten(account, [...new Set(gone)]);
  const rows = turns.size ? await deps.rows([...turns.keys()]) : new Map();
  for (const [id, { conversation_id: chat, state }] of turns) {
    // A turn without a row here belongs to another browser of this account.
    const status = rows.get(id)?.status;
    if (status === "streaming") await deps.resume(id, chat);
    else if (status === "stopped") await stop({ id, account });
    else if (status && state === "finished") await received({ id, account });
  }
}

async function round() {
  const list = await look();
  owed = false;
  tell();
  if (list.account !== null) await tidy(list);
}

function schedule() {
  if (timer || !(owed || waiting.size)) return;
  timer = setTimeout(tick, POLL_MS);
}

async function tick() {
  clearTimeout(timer);
  timer = 0;
  if (deps.ready()) await round().catch(() => { owed = true; });
  schedule();
}

/** Ask now what the server keeps: at the start of the page and after another login. */
export async function check() {
  owed = true;
  await tick();
}

/** Whether the server still works on one of these answers; also true when it cannot be asked. */
export async function keeps(ids) {
  const list = await look().catch(() => null);
  return list === null || ids.some((id) => list.turns.has(id));
}

/** Another chat is on the screen: give the connection of the one before back. */
export function moved() {
  for (const [link, { turn, whole }] of links) if (turn.kept && !whole && !deps.shown(turn.chat)) link.abort(LEFT);
  tell();
}

/** A session has begun: it may be another person's. */
export function sessionBegan() {
  last = null;
}

/** The connection may be back: nobody waits any longer. */
function wake() {
  [...naps].forEach((end) => end());
  if (timer) tick();
}

export function startTurns(next) {
  deps = { ...deps, ...next };
  window.addEventListener("online", wake);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) wake(); });
}
