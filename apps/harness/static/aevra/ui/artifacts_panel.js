/**
 * The Artifacts panel: every file Aevra made in the open conversation, newest first, with the same
 * download, preview, picture and player parts as under the answers. It reads the messages on this
 * device; the server only tells which of the files it no longer keeps.
 */
import { api } from "../api.js";
import { recordingName } from "../limits.js";
import { formatTime } from "../memory.js";
import { formatBytes, h } from "./dom.js";

/** The files of all messages, other versions of an answer included, each once and newest first. */
export function madeFiles(messages) {
  const files = new Map();
  for (const message of [...messages].sort((a, b) => a.createdAt - b.createdAt)) {
    for (const artifact of Array.isArray(message.artifacts) ? message.artifacts : []) {
      if (!artifact?.id || files.has(artifact.id)) continue;
      files.set(artifact.id, { artifact, messageId: message.id, at: artifact.created_at || new Date(message.createdAt || 0).toISOString() });
    }
  }
  return [...files.values()].reverse();
}

// From app.js: getState() -> {conversation, messages, stamp} or null, and fileParts(messageId, artifact) -> nodes.
let source = { getState: () => null, fileParts: () => [] };
// The open panel: its element, what it shows and the files the server said it no longer keeps.
let view = null;

export function bindArtifactsPanel(next) {
  source = next;
}

function row({ artifact, messageId, at }, gone) {
  const time = h("span", { class: "muted", text: formatTime(at) });
  if (gone) {
    const name = recordingName(artifact.name) || artifact.name;
    return h("li", { class: "row", dataset: { file: artifact.id } },
      h("div", { class: "row-main" }, h("strong", { text: name }), h("span", { class: "muted", text: `${formatBytes(artifact.size)} · không còn trên máy chủ` })), time);
  }
  const [chip, ...media] = source.fileParts(messageId, artifact);
  return h("li", { class: "row", dataset: { file: artifact.id } }, chip, h("div", { class: "file-below" }, time, media));
}

function draw() {
  const state = source.getState();
  const files = state ? madeFiles(state.messages) : [];
  // Nothing new to show: the buttons, the focus and a playing file stay as they are.
  const shown = JSON.stringify([state?.conversation.id, state?.conversation.title, state?.stamp, files.map(({ artifact }) => [artifact.id, view.gone.has(artifact.id)])]);
  if (view.shown === shown) return;
  view.shown = shown;
  const { root } = view;
  const held = root.contains(document.activeElement) ? document.activeElement : null;
  const focus = held && { act: held.dataset?.act, file: held.closest("[data-file]")?.dataset.file };
  let body = h("p", { class: "muted", text: "Mở một hội thoại rồi vào lại đây để xem các tệp Aevra đã tạo trong đó." });
  if (files.length) body = h("ul", { class: "rows" }, files.map((file) => row(file, view.gone.has(file.artifact.id))));
  else if (state) body = h("p", { class: "muted", text: "Hội thoại này chưa có tệp nào. Tệp Aevra tạo ra, như Word, Excel, ảnh, nhạc hay video, sẽ hiện ở đây." });
  root.replaceChildren(h("article", { class: "card" },
    h("h2", { text: state ? state.conversation.title : "Chưa mở hội thoại nào" }),
    files.length ? h("p", { class: "muted", role: "status", text: `${files.length} tệp, mới nhất ở trên.` }) : null,
    body));
  if (focus?.act && focus.file) root.querySelector(`[data-file="${focus.file}"] [data-act="${focus.act}"]`)?.focus({ preventScroll: true });
}

export async function renderArtifactsPanel(root, current) {
  const mine = view = { root, shown: null, gone: new Set() };
  draw();
  const listed = madeFiles(source.getState()?.messages || []).map(({ artifact }) => artifact.id);
  if (!listed.length) return;
  // Without the list nothing is called gone; a button on a lost file then says so itself.
  const kept = await api("/artifacts", { cache: "no-store" }).then(({ items }) => new Set(items.map((item) => item.id)), () => null);
  if (!kept || !current() || view !== mine) return;
  // Only files known before the question: one made meanwhile is missing from the answer, not gone.
  view.gone = new Set(listed.filter((id) => !kept.has(id)));
  draw();
}

/** Show a file that was just made, or the change of a chat, while the panel is open. */
export function artifactsPanelChanged() {
  if (view) draw();
}

export function closeArtifactsPanel() {
  view = null;
}
