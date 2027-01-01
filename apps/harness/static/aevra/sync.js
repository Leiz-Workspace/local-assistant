/**
 * Chats on the Aevra server (ADR-255 §2.2): one switch per browser, off until the owner turns it on.
 * A round compares the chats of this browser with those of the server and exchanges what differs. What
 * the server did not confirm counts as not stored, so a page closed midway loses nothing.
 */
import { ApiError, post } from "./api.js";
import { byteSize } from "./history.js";
import { changedHere, claimUnsure, listConversations, removeDeletedChat, rowsForSync, stampOf, storage, takeRows } from "./store.js";

const KEY = "aevra-chat-sync";
const SOON_MS = 5000;
const EVERY_MS = 60000;
const MAX_WAIT_MS = 300000;
// Server bounds (§2.1): a larger message stays in the browser, and one request holds at most one part.
export const MAX_ROW_BYTES = 1500000;
const MAX_DELETED = 200;
// A write waits at most this long to learn who is logged in.
const WHO_MS = 3000;
// Another tab may still be writing an answer this young; an older one was left behind by a closed page.
const WRITING_MS = 3600000;
// The page is told of received chats this often, so that a first round fills the list step by step.
const TELL_EVERY = 20;

let deps = { busy: () => [], kept: async () => false, ready: () => true, onRows: () => {}, onStatus: () => {} };
let status = { state: "off" };
let timer = 0;
let wait = 0;
let running = false;
// The chat rounds of this page start with startSync.
let started = false;
// Whether the server has named the account of this page since it was opened or logged in again.
let known = false;
let asked = null;
// Deletions made before that.
let unsure = [];

/**
 * What this browser keeps about it: `on`; `kept`, off but with the copy left on the server, whose chats
 * deleted here must still go; `owner`, the account its chats belong to; `now`, the account the server last
 * named to any tab, which may be another person's; `gone`, deletions not yet sent, as [chat id, message id]
 * or [chat id, null, the revision this browser had]; `removed`, the copy was deleted elsewhere.
 */
function readNote() {
  let note = null;
  try { note = JSON.parse(localStorage.getItem(KEY)); } catch { /* unreadable counts as off */ }
  return { on: false, kept: false, owner: null, removed: false, ...note, gone: Array.isArray(note?.gone) ? note.gone : [] };
}

function writeNote(patch) {
  const note = { ...readNote(), ...patch };
  try { localStorage.setItem(KEY, JSON.stringify(note)); } catch { /* storage may be unavailable */ }
  return note;
}

// Without a store of its own the browser forgets its chats with the page, and nothing can be compared.
const active = (note) => storage.persistent && (note.on || (note.kept && (note.gone.length > 0 || !known)));

/** Whether somebody else than the account of these chats is logged in now. */
function otherAccount() {
  const { owner, now } = readNote();
  return known && Boolean(owner) && owner !== now;
}

/** Whether chats go to the server of this account, which may then look into the older ones for an answer. */
export const syncOn = () => readNote().on && !otherAccount();

/** Whether a chat, or without one every chat, deleted here is deleted on the server and the other devices too. */
export function deletesEverywhere(chat = null) {
  const note = readNote();
  return (note.on || note.kept) && known && deps.ready() && !otherAccount() && chat?.by === undefined;
}

/** How a question before deleting goes on while deletesEverywhere. */
export const EVERYWHERE = "khỏi máy này, máy chủ và các máy khác của bạn? Không thể hoàn tác. Hội thoại đã được viết tiếp ở máy khác mà máy này chưa nhận thì vẫn còn. Điều Aevra đã ghi nhớ về bạn vẫn còn trong mục Bộ nhớ.";

/** The revisions of this account's chats; the answer also names the account. */
async function listChats(start = false, options = {}) {
  const list = await post("/chats/list", { start }, options);
  // An answer to somebody who has logged out meanwhile says nothing about who comes next.
  if (!deps.ready()) return list;
  known = true;
  const { owner, now } = readNote();
  if (now !== list.owner) writeNote({ now: list.owner });
  if (unsure.length && owner === list.owner) writeNote({ gone: [...readNote().gone, ...unsure] });
  unsure = [];
  await claimUnsure({ me: list.owner, owner });
  return list;
}

/*
 * Two people may use one browser, whose chats belong to one account (`owner`). Every write and deletion asks
 * who is logged in (`me`, "" when that cannot be told), so that nothing one of them does reaches the server
 * as the other's. Null while nothing here belongs to the server.
 */
async function whose() {
  const note = readNote();
  if (!storage.persistent || (!note.on && !note.kept)) return null;
  if (!known && deps.ready()) {
    asked ??= listChats(false, { signal: AbortSignal.timeout(WHO_MS) }).catch(() => {}).finally(() => { asked = null; });
    await asked;
  }
  const { owner, now } = readNote();
  return { me: known && deps.ready() ? now : "", owner };
}

storage.whose = whose;

storage.onDeleted = async (rows) => {
  const who = await whose();
  if (who?.me === "") unsure.push(...rows);
  else if (who && who.me === who.owner) writeNote({ gone: [...readNote().gone, ...rows] });
};

/** A session has begun: it may be another person's. */
export function sessionBegan() {
  known = false;
  unsure = [];
  claimUnsure(null);
  wait = 0;
  if (started && active(readNote())) schedule(0);
}

/** Forget deletions the server has confirmed; others may have joined them meanwhile. */
function dropNoted(sent) {
  const done = new Set(sent.map((row) => JSON.stringify(row)));
  writeNote({ gone: readNote().gone.filter((row) => !done.has(JSON.stringify(row))) });
}

function show(next) {
  status = next;
  deps.onStatus();
}

/** The line under the switch, or "" when there is nothing to tell. */
export function syncText() {
  const note = readNote();
  if (otherAccount()) return "Chưa lưu lên máy chủ, vì việc lưu ở trình duyệt này gắn với một tài khoản khác. Muốn lưu bằng tài khoản này, hãy xuất các hội thoại ở đây ra tệp, xóa toàn bộ lịch sử, bật lưu rồi nhập lại tệp.";
  if (!note.on) return note.removed ? "Bản trên máy chủ đã được xóa từ máy khác nên đã tắt lưu ở đây. Hội thoại vẫn còn trong trình duyệt này." : "";
  const large = status.large ? ` ${status.large} tin nhắn quá lớn nên chỉ nằm trong trình duyệt này.` : "";
  const others = status.others ? ` ${status.others} hội thoại tạo lúc dùng tài khoản khác chỉ nằm trong trình duyệt này.` : "";
  if (status.state === "saving") return `Đang lưu… còn ${status.left} hội thoại.`;
  if (status.state === "saved") return `Đã lưu ${status.count} hội thoại, lần cuối lúc ${new Date(status.at).toLocaleTimeString("vi-VN", { hour: "2-digit", minute: "2-digit" })}.${large}${others}`;
  if (status.state === "full") return "Máy chủ hết chỗ để lưu thêm hội thoại. Hội thoại mới vẫn còn trong trình duyệt này; hãy báo người quản lý máy chủ.";
  if (status.state === "failed") return "Chưa lưu được, sẽ thử lại. Hội thoại vẫn còn trong trình duyệt này.";
  return "Đang kết nối với máy chủ…";
}

/** Send the noted deletions; with saving on, those of single messages go with the exchange of their chat. */
async function sendDeletions({ on, owner, gone }, store) {
  // The server keeps a chat that somebody went on with after the revision this browser had.
  const had = (rev) => (rev?.startsWith(`${store}:`) ? Number(rev.slice(store.length + 1)) : 0);
  const chats = new Map(gone.filter(([, message]) => message === null).map(([chat, , rev]) => [chat, had(rev)]));
  const sent = gone.filter(([chat, message]) => message === null || chats.has(chat));
  for (let rows = [...chats]; rows.length; rows = rows.slice(MAX_DELETED)) await post("/chats/delete", { owner, chats: rows.slice(0, MAX_DELETED) });
  dropNoted(sent);
  if (on) return sent.length > 0;
  const single = gone.filter((row) => !sent.includes(row));
  for (const id of new Set(single.map(([chat]) => chat))) {
    const rows = single.filter(([chat]) => chat === id);
    await post("/chats/merge", { owner, id, back: false, chat: null, have: [], gone: rows.map(([, message]) => message) }).catch((error) => {
      // A chat the server never had, or has deleted, holds nothing more to delete.
      if (error?.code !== "chat_not_found") throw error;
    });
    dropNoted(rows);
  }
  return false;
}

/** An answer a closed page left half written, as the page itself shows it. */
function settled({ account: _account, ...message }) {
  if (message.status !== "streaming") return message;
  return message.content ? { ...message, status: "stopped" } : { ...message, status: "error", error: "incomplete_completion" };
}

function inParts(rows) {
  const parts = [];
  let room = 0;
  for (const row of rows) {
    const size = byteSize(row);
    if (size > room) {
      parts.push([]);
      room = MAX_ROW_BYTES;
    }
    parts.at(-1).push(row);
    room -= size;
  }
  return parts;
}

/** Exchange one chat; true when rows of it came from the server. `back` brings one back that was deleted elsewhere. */
async function exchange(id, back, owner) {
  const rows = await rowsForSync(id);
  const own = rows?.messages || [];
  const writing = own.filter((message) => message.status === "streaming");
  if (writing.some((message) => message.createdAt > Date.now() - WRITING_MS)) return false;
  // An answer may wait much longer while the server keeps it (ADR-259); another device must not take it for failed.
  if (writing.length && await deps.kept(writing.map((message) => message.id))) return false;
  const small = own.map(settled).filter((message) => byteSize(message) <= MAX_ROW_BYTES);
  const have = new Map(small.map((message) => [message.id, stampOf(message)]));
  const deleted = readNote().gone.filter(([chat, message]) => chat === id && message !== null);
  const got = { conversation: null, messages: [], gone: [] };
  const want = new Set();
  let reply;
  do {
    reply = await post("/chats/merge", { owner, id, back, chat: rows?.conversation ?? null, have: [...have], gone: deleted.map(([, message]) => message) });
    // Deleted on another device since the list was read: the next round settles it.
    if (reply.gone_at) return false;
    back = false;
    got.conversation = reply.chat || got.conversation;
    got.messages.push(...reply.messages);
    got.gone.push(...reply.gone);
    reply.messages.forEach((message) => have.set(message.id, stampOf(message)));
    reply.gone.forEach((message) => have.delete(message));
    reply.want.forEach((message) => want.add(message));
  } while (reply.more && reply.messages.length);
  dropNoted(deleted);
  // What was deleted here since the rows were read must not come back with the answer.
  const since = readNote().gone;
  if (since.some(([chat, message]) => chat === id && message === null)) return false;
  got.messages = got.messages.filter((message) => !since.some(([, other]) => other === message.id));
  const came = Boolean(got.conversation || got.messages.length || got.gone.length);
  if (came) await takeRows(id, got);
  let { rev, done } = reply;
  const parts = inParts(small.filter((message) => want.has(message.id)));
  if (parts.length) done = true;
  for (const messages of parts) {
    const answer = await post("/chats/messages", { owner, id, base: rev, messages });
    rev = answer.rev;
    done &&= answer.same;
  }
  const large = own.length - small.length;
  if (done) {
    const had = `${reply.store}:${rev}`;
    await takeRows(id, {}, { rev: had, ...(large ? { large } : {}) }, rows?.stamps);
    // A chat deleted while its messages were on the way: this browser had them too.
    const { gone } = readNote();
    if (gone.some(([chat, message]) => chat === id && message === null)) writeNote({ gone: gone.map((row) => (row[0] === id && row[1] === null ? [id, null, had] : row)) });
  }
  return came;
}

/** Another person has logged in in this browser while a round of the first one ran. */
const ACCOUNT_CHANGED = "chat_account_changed";

/** Whether an error belongs to one chat only, so that the round may go on with the others. */
const ofOneChat = (error) => !(error instanceof ApiError) || (!["chat_store_off", ACCOUNT_CHANGED].includes(error.code) && error.status >= 400 && error.status < 500 && ![401, 403, 408, 429].includes(error.status));

/** One round over all chats. */
async function round() {
  const note = readNote();
  let list = await listChats();
  if (note.owner !== list.owner) return show({ state: "other" });
  // The stack that runs now keeps no chats, or cannot open them: nothing here changes.
  if (list.on === null) throw new ApiError("chat_store_unavailable", 503);
  if (!list.on) {
    writeNote({ on: false, kept: false, gone: [], removed: note.on });
    return show({ state: "off" });
  }
  if (await sendDeletions({ ...note, gone: readNote().gone }, list.store)) list = await listChats();
  if (!note.on) return show({ state: "off" });
  const there = new Map(list.chats.map(([id, rev, goneAt]) => [id, { rev: `${list.store}:${rev}`, order: rev, goneAt }]));
  const chats = await listConversations();
  const here = new Set(chats.map((chat) => chat.id));
  // A chat that is gone took its messages along.
  dropNoted(readNote().gone.filter(([chat, message]) => message !== null && !here.has(chat)));
  const cut = new Set(readNote().gone.map(([chat]) => chat));
  const work = chats
    .filter((chat) => chat.by === undefined)
    .filter((chat) => there.get(chat.id)?.goneAt || chat.sync?.rev !== there.get(chat.id)?.rev || !chat.sync || changedHere(chat, chat.sync) || cut.has(chat.id))
    .map((chat) => ({ id: chat.id, goneAt: there.get(chat.id)?.goneAt }));
  const others = [...there].filter(([id, { goneAt }]) => !here.has(id) && !goneAt).sort(([, one], [, other]) => other.order - one.order);
  work.push(...others.map(([id]) => ({ id })));
  let received = [];
  const tell = async () => {
    if (received.length) await deps.onRows(received);
    received = [];
  };
  let full = false;
  let failed = false;
  try {
    for (const [index, { id, goneAt }] of work.entries()) {
      if (!readNote().on) return show({ state: "off" });
      show({ state: "saving", left: work.length - index });
      if (deps.busy().includes(id) || (full && here.has(id))) continue;
      try {
        const removed = goneAt ? await removeDeletedChat(id) : false;
        if (removed || await exchange(id, Boolean(goneAt), list.owner)) received.push(id);
      } catch (error) {
        if (error?.code === "chat_store_full") full = true;
        else if (ofOneChat(error)) failed = true;
        else throw error;
      }
      if (received.length >= TELL_EVERY) await tell();
    }
  } finally {
    await tell();
  }
  const rows = await listConversations();
  const stored = rows.filter((chat) => chat.sync?.rev.startsWith(`${list.store}:`));
  show({ state: full ? "full" : failed ? "failed" : "saved", count: stored.length, others: rows.filter((chat) => chat.by !== undefined).length, large: stored.reduce((sum, chat) => sum + (chat.sync.large || 0), 0), at: Date.now() });
}

function schedule(ms) {
  clearTimeout(timer);
  timer = setTimeout(tick, ms);
}

/** Run one round in one tab at a time, then plan the next; an error doubles the wait. */
async function tick() {
  if (!started || !active(readNote())) return;
  if (running) return schedule(SOON_MS);
  if (!deps.ready()) return schedule(EVERY_MS);
  running = true;
  let soon = false;
  try {
    const locks = globalThis.navigator?.locks;
    await (locks ? locks.request(KEY, { ifAvailable: true }, (lock) => (lock ? round() : whose())) : round());
  } catch (error) {
    // The next round asks who is logged in now.
    soon = error?.code === ACCOUNT_CHANGED;
    if (soon) known = false;
    show({ state: soon ? "connecting" : "failed" });
  } finally {
    running = false;
  }
  wait = ["failed", "full"].includes(status.state) ? Math.min(MAX_WAIT_MS, Math.max(EVERY_MS, wait * 2)) : 0;
  if (!document.hidden) schedule(soon ? SOON_MS : wait || EVERY_MS);
}

/** A turn was stored or a chat deleted: a round soon, unless the last one failed and waits already. */
export function syncSoon() {
  if (started && !wait && active(readNote())) schedule(SOON_MS);
}

/**
 * Start the rounds of this page. `busy()` gives the ids of chats being written, `kept(ids)` whether the
 * server still works on one of these answers or cannot tell, `ready()` tells whether
 * there is a session, `onRows(ids)` draws chats that came or went.
 */
export function startSync(next) {
  deps = { ...deps, ...next };
  started = true;
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) schedule(0);
  });
  return tick();
}

/** Hear of a new line under the switch; one listener, the open settings. */
export function onSyncStatus(listener) {
  deps.onStatus = listener;
}

/** Turn saving on. False when this browser holds chats for another account; an error leaves it off. */
export async function enableSync() {
  const { owner } = await listChats();
  const note = readNote();
  // An empty browser may go to another account.
  const moves = Boolean(note.owner) && note.owner !== owner;
  if (moves && (await listConversations()).length) {
    show({ state: "other" });
    return false;
  }
  const list = await listChats(true);
  if (!list.on) throw new ApiError("chat_store_unavailable", 503);
  if (list.owner !== owner) throw new ApiError(ACCOUNT_CHANGED, 409);
  writeNote({ on: true, kept: false, removed: false, owner, ...(moves ? { gone: [] } : {}) });
  wait = 0;
  show({ state: "connecting" });
  schedule(0);
  return true;
}

/** Turn saving off; `remove` also deletes the copy on the server. The chats of this browser stay. */
export async function disableSync({ remove }) {
  const who = await whose();
  if (who?.me && who.me !== who.owner) return show({ state: "other" });
  const note = readNote();
  // First off: a round that runs now must not write into the copy while it goes.
  writeNote({ on: false, kept: !remove, removed: false, ...(remove ? { gone: [] } : {}) });
  try {
    if (remove) await post("/chats/delete", { owner: note.owner, store: true });
  } catch (error) {
    writeNote(note);
    throw error;
  }
  show({ state: "off" });
}
