/** Device-local conversation store in IndexedDB, with an in-memory fallback. */
import { DEFAULT_PRESET, validAutoCompact } from "./preferences.js";
import { MAX_EARLIER_FILES, compactDigests, searchKey } from "./history.js";
import { MAX_ATTACHMENTS, keptFileId } from "./limits.js";
import { MAX_AGENT_STEPS, normalizeStoredStep, storableMessage } from "./agent.js";
import { HOST_NOTICES } from "./codes.js";

const PLAN_STATES = new Set(["running", "completed", "failed", "paused", "cancelled"]);
import { storableMemory } from "./memory.js";
import { MAX_ARTIFACTS_PER_MESSAGE, MAX_TOOLS_PER_MESSAGE, normalizeArtifact, normalizeTool } from "./tools.js";

const DB_NAME = "aevra";
// Version 2 added the compact store (ADR-208 §5.2); version 3 adds the projects store (P6.1).
// Keep it on rollback: a page built for version 2 that meets a version 3 database gets a
// VersionError on open, which lands in onerror below and falls back to memory instead of losing data.
export const VERSION = 3;
const memory = { conversations: new Map(), messages: new Map(), compacts: new Map(), projects: new Map() };
let dbPromise = null;
/**
 * persistent: false once IndexedDB is unavailable (memory only). blocked: true while another tab keeps
 * the old version open and the upgrade waits. onBlocked and onVersionChange let the page explain both.
 * onDeleted hears [[chat id, message id], ...] and [[chat id, null, the server's revision of it], ...] before
 * the rows go. whose tells who writes: { me, owner }, or null while nothing here belongs to the server (sync.js).
 */
export const storage = { persistent: true, blocked: false, onBlocked: () => {}, onVersionChange: () => {}, onDeleted: async () => {}, whose: async () => null };

/** Create missing object stores; existing stores and their data are never touched. */
export function upgrade(db, _oldVersion = 0) {
  if (!db.objectStoreNames.contains("conversations")) db.createObjectStore("conversations", { keyPath: "id" });
  if (!db.objectStoreNames.contains("messages")) db.createObjectStore("messages", { keyPath: "id" }).createIndex("conversation", "convId");
  // Added in version 2; created whenever missing, so a half-finished upgrade repairs itself.
  if (!db.objectStoreNames.contains("compact")) db.createObjectStore("compact", { keyPath: "id" }).createIndex("conversation", "convId");
  // Added in version 3 (P6.1 projects); created whenever missing, same repair rule.
  if (!db.objectStoreNames.contains("projects")) db.createObjectStore("projects", { keyPath: "id" });
}

function open() {
  if (dbPromise) return dbPromise;
  dbPromise = new Promise((resolve) => {
    let requestDb;
    try {
      requestDb = indexedDB.open(DB_NAME, VERSION);
    } catch {
      storage.persistent = false;
      resolve(null);
      return;
    }
    requestDb.onupgradeneeded = (event) => upgrade(requestDb.result, event?.oldVersion ?? 0);
    // Another tab still holds the old version open; the upgrade continues once it closes.
    requestDb.onblocked = () => {
      storage.blocked = true;
      storage.onBlocked();
    };
    requestDb.onsuccess = () => {
      const db = requestDb.result;
      storage.blocked = false;
      // A newer page wants to upgrade: let it, and tell this page to reload.
      db.onversionchange = () => {
        db.close();
        storage.onVersionChange();
      };
      resolve(db);
    };
    requestDb.onerror = () => {
      storage.persistent = false;
      resolve(null);
    };
  });
  return dbPromise;
}

/*
 * Tabs of one origin share IndexedDB but not their in-memory conversation list. After a persisted
 * change of the list, the other tabs are told to re-read it; the message carries no content. A tab
 * never receives its own posts, and memory-only storage is per tab, so it announces nothing.
 */
export const CHANGE_CHANNEL = "aevra-conversations";
const CHANGED = "changed";
let changes = null;

function changeChannel() {
  if (changes === null) {
    try {
      changes = typeof BroadcastChannel === "function" ? new BroadcastChannel(CHANGE_CHANNEL) : false;
      // Node only: an idle channel must not keep a test process alive.
      changes?.unref?.();
    } catch {
      changes = false;
    }
  }
  return changes || null;
}

function announceChange() {
  try {
    changeChannel()?.postMessage(CHANGED);
  } catch {
    // Other tabs then see the change at their next refresh.
  }
}

/** Call onChange whenever another tab saved, deleted or imported conversations; returns an unsubscribe function. */
export function watchConversations(onChange) {
  const channel = typeof onChange === "function" ? changeChannel() : null;
  if (!channel) return () => {};
  const listener = (event) => {
    if (event?.data === CHANGED) onChange();
  };
  channel.addEventListener("message", listener);
  return () => channel.removeEventListener("message", listener);
}

function done(transaction) {
  const finished = new Promise((resolve, reject) => {
    transaction.oncomplete = () => resolve();
    transaction.onerror = () => reject(transaction.error);
    transaction.onabort = () => reject(transaction.error);
  });
  // Whoever fails before waiting for it has told the reason already.
  finished.catch(() => {});
  return finished;
}

function result(requestDb) {
  return new Promise((resolve, reject) => {
    requestDb.onsuccess = () => resolve(requestDb.result);
    requestDb.onerror = () => reject(requestDb.error);
  });
}

/*
 * Chats may also be stored on the server (ADR-255 §2). There the later `savedAt` of a row wins, so a row
 * gets a new one only when it changed. `theirs` marks a row that came from the server and was not changed
 * here since: its `savedAt` is another device's clock. `sync` on a chat says what the server last had of it.
 * `by` marks a row that somebody else than the account of this browser's chats made: that account's id, or ""
 * when it was not known; such a row stays here. All four are written here alone: a page that writes back an
 * older copy takes them from the stored row.
 */

/** What counts as the content of a row, whatever the order of its fields. */
function contentOf({ savedAt: _savedAt, sync: _sync, theirs: _theirs, by: _by, children: _children, ...row }) {
  return JSON.stringify(row, (_, value) => (plain(value) ? Object.fromEntries(Object.entries(value).sort(([one], [other]) => (one < other ? -1 : 1))) : value));
}

const changed = (row, before) => !before || contentOf(row) !== contentOf(before);

/**
 * The time of a change made now; always after the version it replaces, whichever clock that came from, and
 * after what the server had of the `chat`, also when this clock was set back since.
 */
const changeTime = (before, chat = before) => Math.max(Date.now(), (before?.savedAt ?? 0) + 1, (chat?.sync?.at ?? 0) + 1);

/** Whether `who` changes a row somebody else made: the change stays in this browser. */
const foreign = (before, who) => Boolean(before && who?.me) && before.by !== "" && (before.by ?? who.owner) !== who.me;

// Rows made here while it was not known who is logged in, as [store, id].
let unsure = [];

/** The mark of a row that `who` makes now, or that nobody known had made. */
function maker(row, who) {
  if (who?.me === "") unsure.push([row.convId === undefined ? "conversations" : "messages", row.id]);
  return who && who.me !== who.owner ? { by: who.me } : {};
}

function stamped({ savedAt: _savedAt, sync: _sync, theirs: _theirs, by: _by, ...row }, before, who, chat = before) {
  const { savedAt, theirs } = changed(row, before) && !foreign(before, who) ? { savedAt: changeTime(before, chat) } : before;
  const by = !before || (before.by === "" && who?.me) ? maker(row, who) : before.by === undefined ? {} : { by: before.by };
  return { ...row, ...(savedAt === undefined ? {} : { savedAt }), ...(theirs ? { theirs } : {}), ...by, ...(before?.sync ? { sync: before.sync } : {}) };
}

/** Give the rows of `unsure` to the account now known, or with null to nobody: another session has begun. */
export async function claimUnsure(who) {
  const rows = unsure;
  unsure = [];
  if (!who || !rows.length) return;
  const db = await open();
  const transaction = db.transaction(["conversations", "messages"], "readwrite");
  const finished = done(transaction);
  const [chats, messages] = ["conversations", "messages"].map((name) => transaction.objectStore(name));
  const ids = (name) => rows.filter(([store]) => store === name).map(([, id]) => id);
  const made = (await storedRows(messages, ids("messages"))).filter((row) => row?.by === "");
  const parents = (await storedRows(chats, [...new Set([...ids("conversations"), ...made.map((row) => row.convId)])])).filter(Boolean);
  const chatOf = new Map(parents.map((chat) => [chat.id, chat]));
  made.forEach(({ by: _by, ...row }) => messages.put({ ...row, savedAt: changeTime(row, chatOf.get(row.convId)), ...maker(row, who) }));
  // The chat of a claimed message counts as changed, so that the next round looks into it.
  parents.filter((chat) => !foreign(chat, who)).forEach(({ by, ...chat }) => chats.put({ ...chat, savedAt: changeTime(chat), ...(by ? { by } : maker(chat, by === "" ? who : null)) }));
  await finished;
}

/** When a row was last changed, as the server reads it; one from before `savedAt` counts from its creation. */
export const stampOf = (row) => [row.savedAt, row.createdAt].find((time) => Number.isSafeInteger(time) && time >= 0) ?? 0;

/** Whether a chat, or one of its messages, changed here after the server last had it. */
export const changedHere = (row, sync) => !row.theirs && stampOf(row) > (sync?.at ?? 0);

/** The stored rows of these ids, read within a transaction that may go on writing. */
const storedRows = (store, ids) => Promise.all(ids.map((id) => result(store.get(id))));

export function newId() {
  return crypto.randomUUID();
}

/*
 * Both stacks serve the web on the same origin, so this database is shared between profiles (ADR-201).
 * New conversations carry the profile of the stack that created them. The main models share every
 * conversation (ADR-260); with any other profile on either side it opens read-only and can only be forked.
 */
export const MAIN_PROFILES = Object.freeze(["core", "unrestricted"]);
export const LEGACY_PROFILE = "core";
const PROFILE = /^[a-z][a-z0-9_-]{0,31}$/;

export function validProfile(value) {
  return typeof value === "string" && PROFILE.test(value);
}

/** The profile a conversation belongs to; conversations stored before profiles existed were all core. */
export function conversationProfile(conversation) {
  return validProfile(conversation?.profile) ? conversation.profile : LEGACY_PROFILE;
}

/**
 * Whether a conversation may be written under the active stack profile: null when it may, or
 * { owner, active } when it belongs to another profile and not both are main models. An unknown active profile locks nothing here;
 * callers that write must first make sure the active profile is known.
 */
export function profileLock(conversation, active) {
  if (!conversation || !validProfile(active)) return null;
  const owner = conversationProfile(conversation);
  const shared = MAIN_PROFILES.includes(owner) && MAIN_PROFILES.includes(active);
  return owner === active || shared ? null : { owner, active };
}

export async function listConversations() {
  const db = await open();
  const rows = db ? await result(db.transaction("conversations").objectStore("conversations").getAll()) : [...memory.conversations.values()];
  return rows.sort((a, b) => b.updatedAt - a.updatedAt);
}

export async function loadConversation(id) {
  const rows = await rowsOf(id);
  // A loaded conversation never brings back a live approval card (ADR-203 §16).
  return rows && { conversation: rows.conversation, messages: rows.messages.map(storableMessage) };
}

/**
 * Write chats and messages in one transaction, all of it or nothing. With `touch`, the chat of a changed
 * message counts as changed too. With `unfinished`, it writes only while the messages are still unfinished
 * answers in this very transaction, and says with false that they are not.
 */
async function writeRows(db, conversations, messages, { touch = false, unfinished = false } = {}) {
  const who = await storage.whose();
  const transaction = db.transaction(["conversations", "messages"], "readwrite");
  const finished = done(transaction);
  const [chatStore, messageStore] = [transaction.objectStore("conversations"), transaction.objectStore("messages")];
  try {
    const chatIds = touch ? [...new Set(messages.map((message) => message.convId))] : conversations.map(({ id }) => id);
    const [chats, before] = await Promise.all([storedRows(chatStore, chatIds), storedRows(messageStore, messages.map(({ id }) => id))]);
    if (unfinished && (chats.includes(undefined) || !before.every(isUnfinished))) {
      await finished;
      return false;
    }
    const chatOf = new Map(chats.filter(Boolean).map((chat) => [chat.id, chat]));
    messages.forEach((message, index) => messageStore.put(stamped(message, before[index], who, chatOf.get(message.convId))));
    conversations.forEach((conversation, index) => chatStore.put(stamped(conversation, chats[index], who)));
    const edited = new Set(messages.filter((message, index) => changed(message, before[index]) && !foreign(before[index], who)).map((message) => message.convId));
    if (touch) chats.filter((chat) => edited.has(chat?.id) && !foreign(chat, who)).forEach(({ theirs: _theirs, ...chat }) => chatStore.put({ ...chat, savedAt: changeTime(chat) }));
  } catch (error) {
    // A value that cannot be stored must not leave the ones before it.
    try { transaction.abort(); } catch { /* it ended by itself */ }
    throw error;
  }
  await finished;
  return true;
}

const isUnfinished = (row) => row?.status === "streaming";

export async function saveConversation(conversation) {
  const db = await open();
  if (!db) {
    memory.conversations.set(conversation.id, structuredClone(conversation));
    return;
  }
  await writeRows(db, [conversation], []);
  announceChange();
  keepStorage();
}

/** Give a chat another name in one step, unless it is gone or no longer called `from`; says whether it did. */
export async function retitle(id, from, title) {
  const db = await open();
  if (!db) {
    const chat = memory.conversations.get(id);
    if (chat?.title !== from) return false;
    memory.conversations.set(id, { ...chat, title });
    return true;
  }
  const who = await storage.whose();
  const transaction = db.transaction(["conversations"], "readwrite");
  const finished = done(transaction);
  const store = transaction.objectStore("conversations");
  const chat = await result(store.get(id));
  const same = chat?.title === from;
  if (same) store.put(stamped({ ...chat, title }, chat, who));
  await finished;
  if (same) announceChange();
  return same;
}

let keepAsked = false;

/** Ask the browser once per page not to evict the chats when the disk runs low; its answer changes nothing here. */
function keepStorage() {
  if (keepAsked) return;
  keepAsked = true;
  try {
    globalThis.navigator?.storage?.persist?.()?.catch(() => {});
  } catch { /* an older browser */ }
}

/**
 * The ids among `ids` whose questions or answers hold the query (diacritics ignored), one at a time in
 * the given order. Each chat is read on its own, so the page stays responsive; `signal` stops it.
 */
export async function* searchMessages(query, ids, signal) {
  const key = searchKey(query);
  if (!key) return;
  const db = await open();
  for (const id of ids) {
    if (signal?.aborted) return;
    const rows = db
      ? await result(db.transaction("messages").objectStore("messages").index("conversation").getAll(id))
      : [...memory.messages.values()].filter((message) => message.convId === id);
    // A new task per chat: input and drawing get their turn between two of them.
    await new Promise((resolve) => setTimeout(resolve, 0));
    if (signal?.aborted) return;
    if (rows.some((message) => (message.role === "user" || message.role === "assistant") && searchKey(message.content).includes(key))) yield id;
  }
}

/** Persist messages; a memory approval's request id and proposed text are never written (storableMessage). */
export async function saveMessages(messages) {
  const db = await open();
  const stored = messages.map(storableMessage);
  if (!db) {
    stored.forEach((message) => memory.messages.set(message.id, structuredClone(message)));
    return;
  }
  await writeRows(db, [], stored, { touch: true });
}

/** Persist a chat with messages of one turn, all of it or nothing. */
export async function saveTurn(conversation, messages) {
  const db = await open();
  const stored = messages.map(storableMessage);
  if (!db) {
    stored.forEach((message) => memory.messages.set(message.id, structuredClone(message)));
    memory.conversations.set(conversation.id, structuredClone(conversation));
    return;
  }
  await writeRows(db, [conversation], stored);
  announceChange();
  keepStorage();
}

/**
 * Persist an answer the server keeps (ADR-259) with its chat. Another tab may have stored it first, or the
 * user stopped or deleted it there: then nothing is written and the answer is false.
 */
export async function saveAnswer(conversation, message) {
  const db = await open();
  const stored = storableMessage(message);
  if (!db) {
    if (!memory.conversations.has(conversation.id) || !isUnfinished(memory.messages.get(message.id))) return false;
    memory.messages.set(message.id, structuredClone(stored));
    memory.conversations.set(conversation.id, structuredClone(conversation));
    return true;
  }
  const written = await writeRows(db, [conversation], [stored], { unfinished: true });
  if (written) announceChange();
  return written;
}

/** The stored messages of these ids, by id; one that is not on this device is left out. */
export async function readMessages(ids) {
  const db = await open();
  const rows = db ? await storedRows(db.transaction("messages").objectStore("messages"), ids) : ids.map((id) => memory.messages.get(id));
  return new Map(rows.filter(Boolean).map((row) => [row.id, row]));
}

/** The accounts that the unfinished answers of these chats name, as [account, chat]. */
export async function unfinishedOwners(chats) {
  const db = await open();
  const index = db?.transaction("messages").objectStore("messages").index("conversation");
  const rows = db ? (await Promise.all(chats.map((chat) => result(index.getAll(chat))))).flat() : [...memory.messages.values()].filter((message) => chats.includes(message.convId));
  return rows.filter((row) => isUnfinished(row) && row.account).map((row) => [row.account, row.convId]);
}

export async function deleteMessages(ids) {
  const db = await open();
  if (!db) {
    ids.forEach((id) => memory.messages.delete(id));
    return;
  }
  const rows = await storedRows(db.transaction("messages").objectStore("messages"), ids);
  await storage.onDeleted(rows.filter((row) => row && row.by === undefined).map((row) => [row.convId, row.id]));
  const transaction = db.transaction("messages", "readwrite");
  ids.forEach((id) => transaction.objectStore("messages").delete(id));
  await done(transaction);
}

export async function deleteConversation(id) {
  const loaded = await rowsOf(id);
  if (!loaded) return;
  const compacts = (await listCompacts(id)).map((record) => record.id);
  const db = await open();
  if (!db) {
    loaded.messages.forEach((message) => memory.messages.delete(message.id));
    compacts.forEach((record) => memory.compacts.delete(record));
    memory.conversations.delete(id);
    return;
  }
  await storage.onDeleted(deletedChats([loaded.conversation]));
  await removeChat(db, id);
  announceChange();
}

/** Deleted chats as onDeleted hears them; the server never had those of somebody else. */
const deletedChats = (chats) => chats.filter((chat) => chat.by === undefined).map((chat) => [chat.id, null, chat.sync?.rev ?? null]);

/**
 * Delete a chat with its messages and summaries at once. One deleted `elsewhere` stays, and the answer is
 * false, when someone went on with it here; and what somebody else wrote in it becomes a chat of its own.
 */
async function removeChat(db, id, { elsewhere = false } = {}) {
  const transaction = db.transaction(["conversations", "messages", "compact"], "readwrite");
  const finished = done(transaction);
  const store = (name) => transaction.objectStore(name);
  const [chat, messages, compacts] = await Promise.all([
    result(store("conversations").get(id)),
    ...["messages", "compact"].map((name) => result(store(name).index("conversation").getAll(id))),
  ]);
  const others = elsewhere ? messages.filter((message) => message.by !== undefined) : [];
  const own = messages.filter((message) => !others.includes(message));
  const kept = elsewhere && Boolean(chat) && own.some((message) => changedHere(message, chat.sync));
  if (!kept) {
    own.forEach((message) => store("messages").delete(message.id));
    compacts.forEach((record) => store("compact").delete(record.id));
    if (chat && others.length) {
      const { sync: _sync, theirs: _theirs, ...row } = chat;
      const said = others.find((message) => message.role === "user")?.content.trim().split("\n")[0].slice(0, 60);
      store("conversations").put({ ...row, title: said || "Hội thoại mới", systemPrompt: "", by: others[0].by });
    } else store("conversations").delete(id);
  }
  await finished;
  return !kept;
}

/**
 * Delete a chat that was deleted on another device, without telling the server again. False when one of its
 * messages is newer than what the server last had: someone went on with it here, so it stays.
 */
export async function removeDeletedChat(id) {
  const removed = await removeChat(await open(), id, { elsewhere: true });
  if (removed) announceChange();
  return removed;
}

/** One chat and its messages as they are stored, or null. */
async function rowsOf(id) {
  const db = await open();
  if (!db) {
    const conversation = memory.conversations.get(id);
    return conversation ? { conversation, messages: [...memory.messages.values()].filter((message) => message.convId === id) } : null;
  }
  const transaction = db.transaction(["conversations", "messages"]);
  const conversation = await result(transaction.objectStore("conversations").get(id));
  if (!conversation) return null;
  return { conversation, messages: await result(transaction.objectStore("messages").index("conversation").getAll(id)) };
}

/**
 * The rows of one chat for the server, without the browser's own marks and without what somebody else wrote in
 * it: the next message then follows the last one before that. `stamps` are for takeRows.
 */
export async function rowsForSync(id) {
  const rows = await rowsOf(id);
  if (!rows) return null;
  const plainRow = ({ sync: _sync, theirs: _theirs, ...row }) => row;
  const others = new Map(rows.messages.filter((message) => message.by !== undefined).map((message) => [message.id, message.parent]));
  const own = rows.messages.filter((message) => message.by === undefined);
  const above = (parent) => {
    for (let left = others.size; left && others.has(parent); left -= 1) parent = others.get(parent);
    return parent;
  };
  return {
    conversation: plainRow(rows.conversation),
    messages: own.map((message) => ({ ...plainRow(message), parent: above(message.parent) })),
    stamps: new Map([rows.conversation, ...own].filter((row) => !row.theirs).map((row) => [row.id, stampOf(row)])),
  };
}

/**
 * Take over rows of one chat from the server: `conversation` or null, `messages` and the ids of deleted ones.
 * A row changed here in the meantime stays. `sync` marks what the server now has, null leaves the mark; `stamps`
 * are those of the rows it was sent (rowsForSync).
 */
export async function takeRows(id, { conversation = null, messages = [], gone = [] }, sync = null, stamps = new Map()) {
  const db = await open();
  const transaction = db.transaction(["conversations", "messages"], "readwrite");
  const finished = done(transaction);
  const [chatStore, messageStore] = [transaction.objectStore("conversations"), transaction.objectStore("messages")];
  const [[chat], before] = await Promise.all([storedRows(chatStore, [id]), storedRows(messageStore, messages.map((message) => message.id))]);
  const newer = (row, stored) => !stored || stampOf(stored) <= stampOf(row);
  let row = conversation && newer(conversation, chat) ? { ...conversation, theirs: true } : chat;
  if (row) {
    const at = Math.max(0, ...stamps.values());
    const mark = sync ? { ...sync, at } : chat?.sync;
    if (sync) {
      // Written here while the exchange ran: its time may still lie before `at`, which clocks of other devices move.
      const late = (item) => !item.theirs && item.by === undefined && stampOf(item) <= at && stamps.get(item.id) !== stampOf(item);
      const stored = await result(messageStore.index("conversation").getAll(id));
      stored.filter(late).forEach((message) => messageStore.put({ ...message, savedAt: at + 1 }));
      if (late(row)) row = { ...row, savedAt: at + 1 };
    }
    chatStore.put({ ...row, id, ...(mark ? { sync: mark } : {}) });
    messages.forEach((message, index) => { if (newer(message, before[index])) messageStore.put({ ...message, convId: id, theirs: true }); });
    gone.forEach((message) => messageStore.delete(message));
  }
  await finished;
  if (gone.length) await deleteCompactsForMessages(gone, id);
  if (conversation || messages.length || gone.length) announceChange();
}

export async function deleteAll() {
  const db = await open();
  if (!db) {
    memory.conversations.clear();
    memory.messages.clear();
    memory.compacts.clear();
    return;
  }
  // Only what this browser had: a chat made later on another device is not meant.
  await storage.onDeleted(deletedChats(await listConversations()));
  const transaction = db.transaction(["conversations", "messages", "compact"], "readwrite");
  transaction.objectStore("conversations").clear();
  transaction.objectStore("messages").clear();
  transaction.objectStore("compact").clear();
  await done(transaction);
  announceChange();
}

/** The compact records of one conversation (ADR-208 §5.2), oldest first. */
export async function listCompacts(convId) {
  const db = await open();
  const rows = db
    ? await result(db.transaction("compact").objectStore("compact").index("conversation").getAll(convId))
    : [...memory.compacts.values()].filter((record) => record.convId === convId).map((record) => structuredClone(record));
  return rows.sort((a, b) => a.createdAt - b.createdAt);
}

export async function saveCompact(record) {
  if (!record || typeof record.id !== "string" || typeof record.convId !== "string") throw new Error("invalid_compact");
  const db = await open();
  if (!db) {
    memory.compacts.set(record.id, structuredClone(record));
    return;
  }
  const transaction = db.transaction("compact", "readwrite");
  transaction.objectStore("compact").put(record);
  await done(transaction);
}

export async function deleteCompacts(ids) {
  if (!ids.length) return;
  const db = await open();
  if (!db) {
    ids.forEach((id) => memory.compacts.delete(id));
    return;
  }
  const transaction = db.transaction("compact", "readwrite");
  ids.forEach((id) => transaction.objectStore("compact").delete(id));
  await done(transaction);
}

/**
 * Delete the records whose boundary is among deleted messages. Deleting a message at or before a
 * boundary removes the boundary with its subtree, so this covers both. Returns the deleted ids.
 */
export async function deleteCompactsForMessages(messageIds, convId = null) {
  const removed = new Set(messageIds);
  let rows;
  if (convId) rows = await listCompacts(convId);
  else {
    const db = await open();
    rows = db ? await result(db.transaction("compact").objectStore("compact").getAll()) : [...memory.compacts.values()];
  }
  const ids = rows.filter((record) => removed.has(record.boundaryId)).map((record) => record.id);
  await deleteCompacts(ids);
  return ids;
}

export async function exportConversations(ids) {
  const conversations = [];
  for (const id of ids) {
    const loaded = await loadConversation(id);
    if (!loaded) continue;
    const compacts = (await listCompacts(id)).map(({ convId: _convId, ...record }) => record);
    conversations.push({ ...loaded.conversation, messages: loaded.messages.map(({ account: _account, ...message }) => message), ...(compacts.length ? { compacts } : {}) });
  }
  // Version 2 of the file adds the projects list; version 1 files stay importable (P6.1).
  return { format: "aevra-conversations", version: 2, exportedAt: new Date().toISOString(), projects: await listProjects(), conversations };
}

/** The projects of the export file format v2 (P6.1), oldest first. */
export async function listProjects() {
  const db = await open();
  const rows = db ? await result(db.transaction("projects").objectStore("projects").getAll()) : [...memory.projects.values()];
  return rows.sort((a, b) => a.createdAt - b.createdAt);
}

export async function saveProject(project) {
  // Only the closed field set of a project row is ever stored; anything else is dropped.
  const files = projectFileIds(project.fileIds);
  const stored = {
    id: project.id,
    name: project.name,
    createdAt: project.createdAt,
    ...(typeof project.instructions === "string" && project.instructions.trim() ? { instructions: project.instructions } : {}),
    ...(files?.length ? { fileIds: files } : {}),
  };
  const db = await open();
  if (!db) {
    memory.projects.set(stored.id, stored);
    return;
  }
  const transaction = db.transaction("projects", "readwrite");
  transaction.objectStore("projects").put(stored);
  await done(transaction);
}

export async function deleteProject(id) {
  const db = await open();
  if (!db) {
    memory.projects.delete(id);
    return;
  }
  const transaction = db.transaction("projects", "readwrite");
  transaction.objectStore("projects").delete(id);
  await done(transaction);
}

const ROLES = new Set(["user", "assistant", "system"]);
const STATUSES = new Set(["done", "stopped", "error", "streaming", undefined]);
const PRESETS = new Set(["fast", "balanced", "deep", "auto", "unlimited"]);
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const ERROR_CODE = /^[a-z0-9_]{1,64}$/;
// Timestamps must fall between 2020-01-01 and one day from now.
const MIN_TIME = Date.UTC(2020, 0, 1);
const isText = (value, max) => typeof value === "string" && value.length <= max;
const isTime = (value) => Number.isFinite(value) && value >= MIN_TIME && value <= Date.now() + 86400000;
const isCount = (value) => Number.isInteger(value) && value >= 0 && value <= 1e9;
const isAmount = (value) => Number.isFinite(value) && value >= 0 && value <= 1e12;

/** The closed plan record a message may store: counters only, a running one becomes cancelled. */
function storedPlan(plan) {
  if (!plan || typeof plan !== "object" || !PLAN_STATES.has(plan.state)) return null;
  const state = plan.state === "running" ? "cancelled" : plan.state;
  const numbers = [plan.step, plan.total, plan.completed].every(
    (value) => Number.isInteger(value) && value >= 0 && value <= MAX_AGENT_STEPS,
  );
  if (!numbers || plan.total < 1 || plan.completed > plan.total) return null;
  return { state, step: plan.step, total: plan.total, completed: plan.completed };
}

function validPlan(plan) {
  if (!plan || typeof plan !== "object" || !PLAN_STATES.has(plan.state)) return false;
  return [plan.step, plan.total, plan.completed].every(
    (value) => Number.isInteger(value) && value >= 0 && value <= MAX_AGENT_STEPS,
  )
    && plan.total >= 1
    && plan.completed <= plan.total;
}

function validAttachment(item) {
  return item && isText(item.name, 256) && item.name.length > 0 && isText(item.content, 65536) && item.content.length > 0
    && (item.size === undefined || isCount(item.size))
    && (item.fileId === undefined || item.fileId === null || keptFileId(item.fileId) !== null);
}

// "claude" is no longer a scope; conversations kept from before may still hold it.
const SKILL_SCOPES = new Set(["user", "workspace", "claude"]);
const SKILL_NAME = /^[a-z][a-z0-9-]{0,63}$/;

/**
 * A message's skill selection: the ADR-210 {scope, name, label} or, in conversations kept from
 * before it, {installation_id, workspace_id, label}; the old shape is shown but never re-sent.
 */
function validSkill(skill) {
  if (skill === undefined || skill === null) return true;
  if (typeof skill !== "object" || (skill.label !== undefined && !isText(skill.label, 200))) return false;
  if (skill.scope !== undefined) return SKILL_SCOPES.has(skill.scope) && typeof skill.name === "string" && SKILL_NAME.test(skill.name);
  return typeof skill.installation_id === "string" && UUID.test(skill.installation_id)
    && typeof skill.workspace_id === "string" && UUID.test(skill.workspace_id);
}

function importedSkill(skill) {
  if (!skill) return null;
  if (skill.scope !== undefined) return { scope: skill.scope, name: skill.name, label: skill.label || `/${skill.name}` };
  return { installation_id: skill.installation_id, workspace_id: skill.workspace_id, label: skill.label || "" };
}

function numbers(value, keys) {
  return value === undefined || value === null || (typeof value === "object" && keys.every((key) => value[key] === undefined || value[key] === null || isAmount(value[key])));
}

function validMessage(message, convId) {
  return message && isText(message.id, 128) && message.convId === convId && ROLES.has(message.role)
    && isText(message.content, 1048576) && (message.role !== "user" || message.content.trim().length > 0)
    && (message.reasoning === undefined || isText(message.reasoning, 1048576))
    && (message.parent === null || isText(message.parent, 128)) && message.parent !== message.id
    && Array.isArray(message.children) && message.children.every((child) => isText(child, 128))
    && isTime(message.createdAt) && STATUSES.has(message.status)
    && (message.attachments === undefined || (Array.isArray(message.attachments) && message.attachments.length <= MAX_ATTACHMENTS && message.attachments.every(validAttachment)))
    && validSkill(message.skill)
    && (message.tools === undefined || (Array.isArray(message.tools) && message.tools.length <= MAX_TOOLS_PER_MESSAGE))
    && (message.artifacts === undefined || (Array.isArray(message.artifacts) && message.artifacts.length <= MAX_ARTIFACTS_PER_MESSAGE))
    && (message.agentSteps === undefined || (Array.isArray(message.agentSteps) && message.agentSteps.length <= MAX_AGENT_STEPS))
    && (message.plan === undefined || validPlan(message.plan))
    && (message.error === undefined || message.error === null || (typeof message.error === "string" && ERROR_CODE.test(message.error)))
    && (message.edited === undefined || typeof message.edited === "boolean")
    && (message.omitted === undefined || (Number.isInteger(message.omitted) && message.omitted >= 0 && message.omitted <= MAX_ATTACHMENTS))
    && (message.omittedNames === undefined || (Array.isArray(message.omittedNames) && message.omittedNames.length <= MAX_ATTACHMENTS && message.omittedNames.every((name) => isText(name, 256))))
    && (message.duplicates === undefined || (Number.isInteger(message.duplicates) && message.duplicates >= 0 && message.duplicates <= MAX_ATTACHMENTS))
    && (message.shortened === undefined || (Array.isArray(message.shortened) && message.shortened.length <= MAX_ATTACHMENTS && message.shortened.every((name) => isText(name, 256))))
    && (message.earlierUnread === undefined || (Array.isArray(message.earlierUnread) && message.earlierUnread.length <= MAX_EARLIER_FILES && message.earlierUnread.every((row) => isText(row?.name, 256) && ["none", "part"].includes(row.shown))))
    && (message.earlierChats === undefined || earlierChatRows(message.earlierChats).length === message.earlierChats?.length)
    && (message.undecided === undefined || typeof message.undecided === "boolean")
    && (message.unthought === undefined || typeof message.unthought === "boolean")
    && (message.thoughtCut === undefined || typeof message.thoughtCut === "boolean")
    && (message.historyLeftOut === undefined || typeof message.historyLeftOut === "boolean")
    && (message.hostNotice === undefined || HOST_NOTICES.includes(message.hostNotice))
    && (message.memory === undefined || message.memory === null || (typeof message.memory === "object" && !Array.isArray(message.memory)))
    && numbers(message.usage, ["prompt_tokens", "completion_tokens", "total_tokens"])
    && numbers(message.timing, ["totalMs", "firstTokenMs", "generationMs"])
    && numbers(message.context, ["input_tokens", "input_limit", "context_size", "max_tokens"]);
}

/** The earlier chats an answer rests on, as {id, title, at}; the server names at most eight (ADR-255 §2.4). */
export function earlierChatRows(value) {
  if (!Array.isArray(value) || value.length > 8) return [];
  return value.filter((row) => UUID.test(row?.id) && isText(row.title, 500) && isTime(row.at)).map(({ id, title, at }) => ({ id, title, at }));
}

/** Reject parent chains that loop, so an imported tree can never hang path or leaf walks (linear time). */
function acyclic(messages) {
  const parents = new Map(messages.map((message) => [message.id, message.parent]));
  const state = new Map();
  for (const message of messages) {
    const trail = [];
    let current = message.id;
    while (current && parents.has(current) && !state.has(current)) {
      state.set(current, "visiting");
      trail.push(current);
      current = parents.get(current);
    }
    if (current && state.get(current) === "visiting") return false;
    trail.forEach((id) => state.set(id, "done"));
  }
  return true;
}

function validConversation(source) {
  return source && isText(source.id, 128) && Array.isArray(source.messages) && source.messages.length <= 10000
    && new Set(source.messages.map((message) => message?.id)).size === source.messages.length
    && source.messages.every((message) => validMessage(message, source.id)) && acyclic(source.messages)
    && (source.title === undefined || isText(source.title, 500)) && (source.preset === undefined || PRESETS.has(source.preset))
    && (source.systemPrompt === undefined || isText(source.systemPrompt, 8000))
    && (source.profile === undefined || validProfile(source.profile))
    // A projectId is checked against the file's project list at import time, not here.
    && (source.projectId === undefined || isText(source.projectId, 128))
    && (source.forkedFrom === undefined || isText(source.forkedFrom, 128))
    && (source.createdAt === undefined || isTime(source.createdAt)) && (source.updatedAt === undefined || isTime(source.updatedAt));
}

const pick = (value, keys) => (value && typeof value === "object" ? Object.fromEntries(keys.filter((key) => Number.isFinite(value[key])).map((key) => [key, value[key]])) : undefined);
const plain = (value) => Boolean(value) && typeof value === "object" && !Array.isArray(value);

// The usage object of ADR-208 §4.1.4: numbers and closed ids only survive an import.
const USAGE_NUMBERS = ["schema_version", "context_size", "input_limit", "input_tokens", "untrimmed_tokens", "percent_used", "output_reserve", "output_max", "context_reserve", "autocompact_buffer", "free", "trimmed_pairs"];
const USAGE_FLAGS = ["exact", "probe", "preset_assumed", "fallback"];
const CATEGORY_IDS = new Set(["system", "instructions", "memory", "skills", "tools", "summary", "messages", "evidence", "mcp"]);
const CHILD_IDS = new Set(["aevra_md", "conversation_system", "history", "tool_stubs", "current", "evidence"]);
const EVIDENCE_KINDS = new Set(["attachment", "tool_result", "source"]);
const tokens = (value) => (value === null || isAmount(value) ? value : null);

function pickUsage(usage) {
  if (!plain(usage)) return null;
  const out = pick(usage, USAGE_NUMBERS);
  USAGE_FLAGS.forEach((key) => { if (typeof usage[key] === "boolean") out[key] = usage[key]; });
  if (usage.method === "prefix-marginal-v2") out.method = usage.method;
  if (usage.request === "answer" || usage.request === "draft") out.request = usage.request;
  if (PRESETS.has(usage.preset)) out.preset = usage.preset;
  out.reason = typeof usage.reason === "string" && ERROR_CODE.test(usage.reason) ? usage.reason : null;
  if (plain(usage.auto_compact) && validAutoCompact(usage.auto_compact.value)) {
    const { value, ratio, trigger_tokens: trigger } = usage.auto_compact;
    out.auto_compact = { value, ratio: Number.isFinite(ratio) && ratio > 0 && ratio < 1 ? ratio : null, trigger_tokens: isAmount(trigger) ? trigger : null };
  }
  out.categories = Array.isArray(usage.categories) ? usage.categories.slice(0, 12).filter((item) => plain(item) && CATEGORY_IDS.has(item.id)).map((item) => ({
    id: item.id,
    tokens: tokens(item.tokens),
    in_request: item.in_request === true,
    ...(typeof item.available === "boolean" ? { available: item.available } : {}),
    ...(Array.isArray(item.children) ? { children: item.children.slice(0, 16).filter((child) => plain(child) && CHILD_IDS.has(child.id)).map((child) => ({
      id: child.id,
      tokens: tokens(child.tokens),
      ...(isCount(child.index) && child.index <= 64 ? { index: child.index } : {}),
      ...(EVIDENCE_KINDS.has(child.kind) ? { kind: child.kind } : {}),
      ...(isCount(child.pairs) ? { pairs: child.pairs } : {}),
    })) } : {}),
  })) : null;
  out.decision = plain(usage.decision) && isAmount(usage.decision.input_tokens) && isAmount(usage.decision.tools_tokens)
    ? { input_tokens: usage.decision.input_tokens, tools_tokens: usage.decision.tools_tokens } : null;
  return out;
}

/** The stored context frame of an imported answer: its totals, the usage object and the compact notice fields. */
function pickContext(context) {
  const out = pick(context, ["input_tokens", "input_limit", "context_size", "max_tokens", "trimmed_messages", "fallback_dropped_pairs"]);
  if (!plain(context)) return out;
  if (plain(context.usage)) out.usage = pickUsage(context.usage);
  if (plain(context.compact)) {
    out.compact = { applied: context.compact.applied === true, summary_tokens: isAmount(context.compact.summary_tokens) ? context.compact.summary_tokens : null, covered_pairs: isCount(context.compact.covered_pairs) ? context.compact.covered_pairs : 0 };
  }
  return out;
}

// Bounds of a stored summary v3 (ADR-208 §4.3.1); the server re-validates it strictly on every request.
export const MAX_SUMMARY_BYTES = 24576;
export const MAX_COMPACTS_PER_CONVERSATION = 64;
const COMPACT_STATUSES = new Set(["applied", "partial"]);
const COMPACT_MODES = new Set(["manual", "auto"]);

/** A shallow check of a summary v3: version, array caps, covered pairs and size. */
export function validSummary(summary) {
  if (!plain(summary) || summary.version !== 3) return false;
  if (!Number.isInteger(summary.covered_pairs) || summary.covered_pairs < 1 || summary.covered_pairs > 100000) return false;
  if (!isText(summary.model_id, 200) || !summary.model_id || typeof summary.prompt_sha256 !== "string" || !/^[0-9a-f]{64}$/.test(summary.prompt_sha256)) return false;
  const lists = [["items", 48], ["artifacts", 16], ["pinned", 16]];
  if (!lists.every(([key, max]) => Array.isArray(summary[key]) && summary[key].length <= max)) return false;
  return new TextEncoder().encode(JSON.stringify(summary)).length <= MAX_SUMMARY_BYTES;
}

function validCompactSource(record) {
  return plain(record) && isText(record.id, 128) && record.id.length > 0 && isText(record.boundaryId, 128)
    && (record.previousId === undefined || record.previousId === null || isText(record.previousId, 128))
    && validSummary(record.summary) && COMPACT_STATUSES.has(record.status) && COMPACT_MODES.has(record.mode)
    && (record.summaryTokens === undefined || isCount(record.summaryTokens)) && isTime(record.createdAt);
}

/** The path from the root to one message, by parent pointers (the import is already acyclic). */
function rootPath(byId, id) {
  const path = [];
  for (let current = byId.get(id); current; current = current.parent ? byId.get(current.parent) : null) path.unshift(current);
  return path;
}

/**
 * Re-validate imported compact records against the imported tree: boundaries and previous records are
 * remapped to the new ids and both digests recomputed. An invalid record is dropped, never failing the import.
 */
async function importCompacts(source, messages, ids, convId) {
  if (!Array.isArray(source.compacts)) return [];
  const byId = new Map(messages.map((message) => [message.id, message]));
  const valid = source.compacts.filter(validCompactSource)
    .filter((record) => byId.get(ids.get(record.boundaryId))?.role === "assistant")
    .sort((a, b) => a.createdAt - b.createdAt)
    .slice(-MAX_COMPACTS_PER_CONVERSATION);
  const recordIds = new Map(valid.map((record) => [record.id, newId()]));
  const out = [];
  for (const record of valid) {
    const boundaryId = ids.get(record.boundaryId);
    const prefix = rootPath(byId, boundaryId);
    out.push({
      id: recordIds.get(record.id),
      convId,
      boundaryId,
      previousId: recordIds.get(record.previousId) ?? null,
      coveredMessages: prefix.length,
      coveredPairs: record.summary.covered_pairs,
      ...(await compactDigests(prefix)),
      summary: structuredClone(record.summary),
      summaryTokens: record.summaryTokens ?? 0,
      status: record.status,
      mode: record.mode,
      modelId: record.summary.model_id,
      createdAt: record.createdAt,
    });
  }
  return out;
}

/** Write every record in one transaction over all stores, so a failure leaves nothing behind. */
async function writeAll(conversations, messages, compacts = [], projects = []) {
  const db = await open();
  const who = await storage.whose();
  [...conversations, ...messages].forEach((row) => Object.assign(row, maker(row, who)));
  if (!db) {
    messages.forEach((message) => memory.messages.set(message.id, structuredClone(message)));
    compacts.forEach((record) => memory.compacts.set(record.id, structuredClone(record)));
    conversations.forEach((conversation) => memory.conversations.set(conversation.id, structuredClone(conversation)));
    projects.forEach((project) => memory.projects.set(project.id, structuredClone(project)));
    return;
  }
  const stores = new Set(["conversations", "messages"]);
  if (compacts.length) stores.add("compact");
  if (projects.length) stores.add("projects");
  let transaction;
  try {
    transaction = db.transaction([...stores], "readwrite");
    const messageStore = transaction.objectStore("messages");
    const conversationStore = transaction.objectStore("conversations");
    messages.forEach((message) => messageStore.put(message));
    if (compacts.length) {
      const compactStore = transaction.objectStore("compact");
      compacts.forEach((record) => compactStore.put(record));
    }
    if (projects.length) {
      const projectStore = transaction.objectStore("projects");
      projects.forEach((project) => projectStore.put(project));
    }
    conversations.forEach((conversation) => conversationStore.put(conversation));
  } catch (error) {
    try { transaction?.abort(); } catch { /* already finished */ }
    throw error;
  }
  await done(transaction);
  announceChange();
}

const PROJECT_NAME_MAX = 120;
/** A project's instructions share the AEVRA.md byte bound (P6.3); the store mirrors it on import. */
const PROJECT_INSTRUCTIONS_BYTES = 8192;
/** A project holds at most this many kept file ids (P6.4); the server accepts 32 per turn. */
export const MAX_PROJECT_FILES = 32;
const KEPT_FILE_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** The normalized file ids of a project row: lowercase UUIDs, unique, capped. */
function projectFileIds(value) {
  if (!Array.isArray(value)) return undefined;
  const seen = new Set();
  for (const item of value) {
    const id = typeof item === "string" ? item.toLowerCase() : "";
    if (!KEPT_FILE_ID.test(id)) return undefined;
    seen.add(id);
  }
  return seen.size <= MAX_PROJECT_FILES ? [...seen] : undefined;
}

/** A project row of the file format v2 (P6.1): a name, optional instructions and a creation time. */
function validProject(project) {
  return plain(project) && isText(project.id, 128) && project.id.length > 0 && isText(project.name, PROJECT_NAME_MAX) && project.name.length > 0 && isTime(project.createdAt)
    && (project.instructions === undefined || (isText(project.instructions, PROJECT_INSTRUCTIONS_BYTES) && new TextEncoder().encode(project.instructions).length <= PROJECT_INSTRUCTIONS_BYTES))
    && (project.fileIds === undefined || projectFileIds(project.fileIds) !== undefined);
}

export async function importConversations(data) {
  if (data?.format !== "aevra-conversations" || !Array.isArray(data.conversations)) throw new Error("invalid_import");
  // Version 1 files have no projects; version 2 files carry them and must list valid rows.
  if (data.version !== 1 && data.version !== 2) throw new Error("invalid_import");
  const projects = data.version === 2 ? data.projects : [];
  if (!Array.isArray(projects) || projects.length > 1000 || !projects.every(validProject)) throw new Error("invalid_import");
  if (data.conversations.length > 1000 || !data.conversations.every(validConversation)) throw new Error("invalid_import");
  const projectIds = new Set(projects.map((project) => project.id));
  const conversations = [];
  // The new id of every chat of the file, so that a branch stays below the chat it came from.
  const chatIds = new Map();
  const records = [];
  const compacts = [];
  for (const source of data.conversations) {
    const ids = new Map(source.messages.map((message) => [message.id, newId()]));
    const convId = newId();
    chatIds.set(source.id, convId);
    const messages = source.messages.map((message) => ({
      id: ids.get(message.id),
      role: message.role,
      content: message.content,
      reasoning: message.reasoning || "",
      status: message.status === "streaming" ? "stopped" : message.status,
      attachments: message.attachments?.map((file) => ({ name: file.name, content: file.content, size: file.size ?? file.content.length, ...(keptFileId(file.fileId) ? { fileId: keptFileId(file.fileId) } : {}), ...(file.truncated === true ? { truncated: true } : {}) })),
      skill: importedSkill(message.skill),
      ...(message.error ? { error: message.error } : {}),
      ...(message.edited ? { edited: true } : {}),
      ...(message.omitted ? { omitted: message.omitted } : {}),
      ...(message.omittedNames?.length ? { omittedNames: message.omittedNames } : {}),
      ...(message.duplicates ? { duplicates: message.duplicates } : {}),
      ...(message.shortened?.length ? { shortened: message.shortened } : {}),
      ...(message.earlierUnread?.length ? { earlierUnread: message.earlierUnread.map(({ name, shown, kept }) => ({ name, shown, ...(kept === true ? { kept: true } : {}) })) } : {}),
      ...(message.earlierChats?.length ? { earlierChats: earlierChatRows(message.earlierChats) } : {}),
      ...(message.undecided ? { undecided: true } : {}),
      ...(message.unthought ? { unthought: true } : {}),
      ...(message.thoughtCut ? { thoughtCut: true } : {}),
      ...(message.historyLeftOut ? { historyLeftOut: true } : {}),
      ...(message.hostNotice ? { hostNotice: message.hostNotice } : {}),
      // Tool records and artifact rows are re-validated field by field; malformed entries are dropped.
      ...(message.role === "assistant" && message.tools?.length ? { tools: message.tools.map((record) => normalizeTool(record?.state === "running" ? { ...record, state: "failed", code: "tool_cancelled" } : record)).filter(Boolean) } : {}),
      ...(message.role === "assistant" && message.artifacts?.length ? { artifacts: message.artifacts.map(normalizeArtifact).filter(Boolean) } : {}),
      // Agent steps keep only their closed fields; a step still running in the file becomes cancelled.
      ...(message.role === "assistant" && message.agentSteps?.length ? { agentSteps: message.agentSteps.map(normalizeStoredStep).filter(Boolean) } : {}),
      // The plan card keeps its closed counters; a still-running plan reloads as cancelled.
      ...(message.role === "assistant" && message.plan ? { plan: storedPlan(message.plan) } : {}),
      // The memory chip and proposal card state is re-validated and bounded; anything malformed is dropped.
      ...(message.role === "assistant" && storableMemory(message.memory) ? { memory: storableMemory(message.memory) } : {}),
      ...(message.usage ? { usage: pick(message.usage, ["prompt_tokens", "completion_tokens", "total_tokens"]) } : {}),
      ...(message.timing ? { timing: pick(message.timing, ["totalMs", "firstTokenMs", "generationMs"]) } : {}),
      ...(message.context ? { context: pickContext(message.context) } : {}),
      createdAt: message.createdAt,
      convId,
      parent: message.parent ? ids.get(message.parent) ?? null : null,
      children: message.children.map((child) => ids.get(child)).filter(Boolean),
    }));
    records.push(...messages);
    compacts.push(...await importCompacts(source, messages, ids, convId));
    // Only known fields are kept; anything else in the file is ignored. A projectId survives only
    // when it names one of the projects in the file, so an import never creates dangling references.
    conversations.push({ id: convId, title: String(source.title || "Hội thoại nhập").slice(0, 120), createdAt: source.createdAt ?? Date.now(), updatedAt: source.updatedAt ?? Date.now(), currNode: ids.get(source.currNode) ?? messages.at(-1)?.id ?? null, pinned: source.pinned === true, preset: source.preset || DEFAULT_PRESET, systemPrompt: source.systemPrompt || "", ...(source.profile ? { profile: source.profile } : {}), ...(validAutoCompact(source.autoCompact) ? { autoCompact: source.autoCompact } : {}), ...(isText(source.projectId, 128) && projectIds.has(source.projectId) ? { projectId: source.projectId } : {}) });
  }
  // A chat may stand in the file before the one it came from, or without it.
  data.conversations.forEach((source, index) => {
    const origin = chatIds.get(source.forkedFrom);
    if (origin) conversations[index].forkedFrom = origin;
  });
  try {
    // Project rows keep only their closed fields, exactly like conversation rows.
    await writeAll(conversations, records, compacts, projects.map(({ id, name, createdAt, instructions, fileIds }) => {
      const files = projectFileIds(fileIds);
      return { id, name, createdAt, ...(typeof instructions === "string" && instructions.trim() ? { instructions } : {}), ...(files?.length ? { fileIds: files } : {}) };
    }));
  } catch {
    throw new Error("import_storage_failed");
  }
  return conversations.length;
}
