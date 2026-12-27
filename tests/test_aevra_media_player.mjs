import assert from "node:assert/strict";
import test from "node:test";

import { byClass, byTag, find } from "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const { createChatView } = await import(`${AEVRA}/ui/chat.js`);
const { ApiError, ERRORS } = await import(`${AEVRA}/api.js`);

// Blob URLs handed out and not yet revoked.
const urls = new Map();
let made = 0;
URL.createObjectURL = (blob) => { made += 1; const url = `blob:test/${made}`; urls.set(url, blob); return url; };
URL.revokeObjectURL = (url) => { assert.ok(urls.delete(url), `revoked twice: ${url}`); };

const uuid = (n) => `1b4e28ba-2fa1-41d2-883f-${String(n).padStart(12, "0")}`;
const song = (n = 1, over = {}) => ({ id: uuid(n), name: `nhac-${n}.mp3`, media_type: "audio/mpeg", size: 2048, tool: "music.generate", ...over });
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

/** A chat view over one conversation whose answers hold the given artifacts, with a scripted loader. */
function setup(answers, loadMedia = async () => new Blob(["bytes"], { type: "text/html" })) {
  const requests = [];
  const view = createChatView({ onRerender() {}, onCopy() {}, loadMedia: (artifact, signal) => { requests.push({ id: artifact.id, signal }); return loadMedia(artifact, signal); } });
  const nodes = new Map();
  const path = [];
  const add = (artifacts) => {
    const n = path.length;
    const message = { id: `a${n}`, role: "assistant", content: `Trả lời ${n}`, reasoning: "", status: "done", parent: path.at(-1)?.id || null, children: [], artifacts };
    nodes.set(message.id, message);
    path.push(message);
    return message;
  };
  answers.forEach(add);
  const render = (streamingId = null) => view.render({ conversation: { id: "c", title: "t" }, nodes, path, streamingId, busy: Boolean(streamingId) });
  render();
  return { view, path, add, render, requests };
}

const playersOf = (view) => byClass(view.node, "media-player");
const button = (node) => byTag(node, "button")[0];

test("an older song shows Nghe and loads only on click; the element survives a re-render", async () => {
  const { view, render, requests } = setup([[song()]]);
  const [player] = playersOf(view);
  assert.equal(button(player).textContent, "Nghe");
  assert.equal(button(player).attrs["aria-label"], "Nghe nhac-1.mp3");
  assert.equal(requests.length, 0);
  button(player).focus();
  button(player).click();
  assert.match(player.textContent, /Đang tải…/);
  // A second click while loading starts nothing.
  button(player).click();
  await settle();
  assert.equal(requests.length, 1);
  const [audio] = byTag(player, "audio");
  assert.equal(document.activeElement, audio);
  assert.equal(audio.attrs["aria-label"], "nhac-1.mp3");
  // The blob keeps the checked type, not the one the response claimed.
  assert.equal(urls.get(audio.attrs.src).type, "audio/mpeg");
  render();
  assert.equal(byTag(view.node, "audio")[0], audio);
  assert.equal(document.activeElement, audio);
  assert.equal(requests.length, 1);
  assert.ok(urls.has(audio.attrs.src));
});

test("a click plays the file; a refused start leaves the controls", async () => {
  const { view } = setup([[song()]]);
  const create = document.createElement;
  let played = 0;
  document.createElement = (tag) => {
    const node = create(tag);
    if (tag === "audio") node.play = () => { played += 1; return Promise.reject(new Error("NotAllowedError")); };
    return node;
  };
  try {
    button(playersOf(view)[0]).click();
    await settle();
  } finally {
    document.createElement = create;
  }
  assert.equal(played, 1);
  assert.equal(byTag(view.node, "audio").length, 1);
});

test("a song that arrives after the owner left the conversation does not start playing", async () => {
  let arrive;
  const { view } = setup([[song()]], () => new Promise((resolve) => { arrive = resolve; }));
  const create = document.createElement;
  let played = 0;
  document.createElement = (tag) => {
    const node = create(tag);
    // The fake DOM always says connected; this player's message has left the page.
    if (tag === "audio") Object.defineProperty(node, "isConnected", { value: false });
    if (tag === "audio") node.play = () => { played += 1; return Promise.resolve(); };
    return node;
  };
  try {
    button(playersOf(view)[0]).click();
    view.render({ conversation: { id: "other", title: "t" }, nodes: new Map(), path: [], streamingId: null, busy: false });
    arrive(new Blob(["bytes"]));
    await settle();
  } finally {
    document.createElement = create;
  }
  assert.equal(played, 0);
});

test("the answer that just finished loads its song by itself, once, and older ones do not", async () => {
  const { view, add, render, requests } = setup([[song(1)]]);
  const answer = add([song(2)]);
  render(answer.id);
  assert.equal(requests.length, 0);
  render();
  await settle();
  assert.deepEqual(requests.map((item) => item.id), [uuid(2)]);
  assert.equal(byTag(playersOf(view)[1], "audio").length, 1);
  assert.equal(button(playersOf(view)[0]).textContent, "Nghe");
  render();
  await settle();
  assert.equal(requests.length, 1);
});

test("an answer that failed to load by itself does not try again on every render", async () => {
  const { view, add, render, requests } = setup([], async () => { throw new ApiError("network_unavailable", 0); });
  const answer = add([song()]);
  render(answer.id);
  render();
  await settle();
  render();
  await settle();
  assert.equal(requests.length, 1);
  assert.match(playersOf(view)[0].textContent, new RegExp(ERRORS.network_unavailable.slice(0, 20)));
});

test("a video waits for a click and carries no ACE Music credit", async () => {
  const { view, add, render, requests } = setup([]);
  const answer = add([song(3, { name: "canh.mp4", media_type: "video/mp4", tool: "video.generate" })]);
  render(answer.id);
  render();
  const [player] = playersOf(view);
  assert.equal(button(player).textContent, "Xem video");
  assert.equal(requests.length, 0);
  assert.equal(byClass(player, "player-credit").length, 0);
  button(player).click();
  await settle();
  const [video] = byTag(player, "video");
  assert.ok(video.hasAttribute("playsinline") && video.hasAttribute("controls"));
});

test("a missing file says so in Vietnamese and Thử lại loads it again", async () => {
  let gone = true;
  const { view, render } = setup([[song()]], async () => { if (gone) throw new ApiError("artifact_not_found", 404); return new Blob(["x"]); });
  const before = urls.size;
  button(playersOf(view)[0]).click();
  await settle();
  render();
  const [player] = playersOf(view);
  assert.equal(find(player, (node) => node.attrs.role === "alert")[0].textContent, "Tệp này không còn trên máy chủ nên không phát được.");
  assert.equal(button(player).textContent, "Thử lại");
  assert.equal(urls.size, before);
  gone = false;
  button(player).click();
  await settle();
  assert.equal(byTag(player, "audio").length, 1);
  assert.equal(byTag(player, "button").length, 0);
});

test("a lost session puts the button back, since the session overlay explains it", async () => {
  const { view } = setup([[song()]], async () => { throw new ApiError("session_required", 401); });
  button(playersOf(view)[0]).click();
  await settle();
  assert.equal(button(playersOf(view)[0]).textContent, "Nghe");
  assert.equal(find(view.node, (node) => node.attrs.role === "alert").length, 0);
});

test("a file the browser cannot play frees its memory and offers a retry", async () => {
  const { view } = setup([[song()]]);
  button(playersOf(view)[0]).click();
  await settle();
  const [audio] = byTag(view.node, "audio");
  audio.dispatch("error");
  assert.equal(urls.has(audio.attrs.src), false);
  assert.match(playersOf(view)[0].textContent, /Trình duyệt không phát được tệp này/);
  // A late event of the dropped element changes nothing.
  audio.dispatch("error");
  assert.equal(button(playersOf(view)[0]).textContent, "Thử lại");
});

test("at most eight files stay loaded; the oldest one that is not playing is freed", async () => {
  const before = urls.size;
  const { view, render } = setup(Array.from({ length: 10 }, (_, index) => [song(index + 1)]));
  const players = playersOf(view);
  for (const player of players.slice(0, 8)) button(player).click();
  await settle();
  byTag(players[0], "audio")[0].paused = false;
  assert.equal(urls.size, before + 8);
  button(players[8]).click();
  await settle();
  assert.equal(urls.size, before + 8);
  assert.equal(byTag(players[0], "audio").length, 1);
  assert.equal(button(players[1]).textContent, "Nghe");
  render();
  assert.equal(byTag(view.node, "audio").length, 8);
  // The freed one loads again on request.
  button(playersOf(view)[1]).click();
  await settle();
  assert.equal(byTag(playersOf(view)[1], "audio").length, 1);
  assert.equal(urls.size, before + 8);
});

test("a download dropped before it ends is aborted and never becomes a blob URL", async () => {
  const pending = [];
  const { view, requests } = setup(Array.from({ length: 9 }, (_, index) => [song(index + 1)]), () => new Promise((resolve) => pending.push(resolve)));
  const before = urls.size;
  for (const player of playersOf(view)) button(player).click();
  assert.deepEqual(requests.map((item) => item.signal.aborted), [true, ...Array(8).fill(false)]);
  assert.equal(button(playersOf(view)[0]).textContent, "Nghe");
  pending.forEach((resolve) => resolve(new Blob(["x"])));
  await settle();
  assert.equal(urls.size, before + 8);
  assert.equal(button(playersOf(view)[0]).textContent, "Nghe");
});

test("a song made by music.generate credits ACE Music with a safe link, before and after loading", async () => {
  const { view } = setup([[song(), song(2, { name: "giong.wav", media_type: "audio/wav", tool: null })]]);
  const [made, other] = playersOf(view);
  const check = () => {
    const [credit] = byClass(made, "player-credit");
    assert.equal(credit.textContent, "Tạo bằng ACE Music");
    const [link] = byTag(credit, "a");
    assert.equal(link.attrs.href, "https://acemusic.ai");
    assert.equal(link.attrs.rel, "noopener noreferrer");
    assert.equal(link.attrs.target, "_blank");
  };
  check();
  button(made).click();
  await settle();
  check();
  assert.equal(byClass(other, "player-credit").length, 0);
});

test("only playable files get a player, and none without a loader", () => {
  const picture = { id: uuid(5), name: "a.png", media_type: "image/png", size: 10, tool: "image.generate" };
  const { view } = setup([[picture, song(6, { size: 0 })], []]);
  assert.equal(byClass(view.node, "artifact-players").length, 0);
  const plain = createChatView({ onRerender() {}, onCopy() {} });
  const message = { id: "a", role: "assistant", content: "x", status: "done", parent: null, children: [], artifacts: [song()] };
  plain.render({ conversation: { id: "c", title: "t" }, nodes: new Map([["a", message]]), path: [message], streamingId: null, busy: false });
  assert.equal(playersOf(plain).length, 0);
});

test("every music code has its own Vietnamese text", () => {
  const codes = ["disabled", "config_invalid", "weights_missing", "runtime_missing", "mux_unavailable", "unavailable", "busy", "request_invalid", "gpu_unavailable", "vram_insufficient", "memory_insufficient", "disk_insufficient", "workdir_unavailable", "worker_failed", "timeout", "output_invalid", "refused", "text_invalid", "plan_failed"].map((code) => `music_${code}`);
  const texts = codes.map((code) => ERRORS[code]);
  assert.ok(texts.every((text) => typeof text === "string" && text.length > 20));
  assert.equal(new Set(texts).size, codes.length);
});
