/**
 * How a used command or skill is shown: its name without the slash, bold, italic and in the theme's
 * colour. Only the display changes; the message itself keeps "/docx ..." for the server, copying,
 * editing, search and export.
 */
import { commandTool } from "../tools.js";
import { h } from "./dom.js";

// Commands the web client itself runs: /video becomes a stored message, /plan never does.
const VIDEO = /^\/(video)(?=\s|$)/i;
const PLAN = /^\/(plan)(?=\s|$)/i;
// Keeps the last empty line of a draft in the layer, where a block element would drop it.
const END = "\u200b";

/** The name of the known command a text starts with, as it was typed, or null ("/home/user", "/unknown"). */
export function leadingCommand(text, { draft = false } = {}) {
  if (typeof text !== "string" || !text.startsWith("/")) return null;
  return commandTool(text) || VIDEO.exec(text)?.[1] || (draft ? PLAN.exec(text)?.[1] : null) || null;
}

/** A text without the known command it starts with; a text that is only the command stays whole. */
export function withoutCommand(text) {
  const name = leadingCommand(text);
  return (name && text.slice(name.length + 1).trim()) || text;
}

/** The styled name of a command or skill; a leading slash is left out. */
export function commandName(name) {
  return h("span", { class: "command-name", text: String(name || "").replace(/^\//, "") });
}

/** The children of a user bubble: the skill of the turn, the command of the text, then the text itself. */
export function bubbleContent({ content = "", skill = null } = {}) {
  const used = skill ? skill.label || skill.name : null;
  const command = leadingCommand(content);
  const parts = [];
  if (used) parts.push(commandName(used), content ? " " : null);
  if (command) parts.push(commandName(command));
  parts.push(command ? content.slice(command.length + 1) : content);
  return parts.filter(Boolean);
}

/**
 * The same look while typing. A textarea cannot style a part of its text, so while the draft starts with
 * a known command the text is drawn by a layer over it with the same font, width and wrapping, and the
 * textarea keeps the caret, the selection and the input. The layer sets the whole draft in the plain font,
 * so no glyph moves; the styled name lies on top of its own invisible letters (app.css .draft-command).
 * The slash stays in the draft but is not drawn: both first lines start its width further left.
 */
export function createDraftLayer(textarea) {
  const text = h("div", { class: "draft-text" });
  const layer = h("div", { class: "draft-layer", "aria-hidden": "true", hidden: true }, text);
  const node = h("div", { class: "draft-field" }, layer, textarea);

  function follow() {
    // A scroll bar takes its width from the text of the textarea, so it does from the layer too.
    layer.style.right = `${Math.max(0, (textarea.offsetWidth || 0) - (textarea.clientWidth || 0))}px`;
    layer.scrollTop = textarea.scrollTop || 0;
  }

  /** Draw the layer for the current draft, or take it away when the draft starts with no command. */
  function sync() {
    const value = textarea.value;
    const name = leadingCommand(value, { draft: true });
    layer.hidden = !name;
    node.classList.toggle("has-command", Boolean(name));
    if (!name) {
      text.replaceChildren();
      return;
    }
    const slash = h("span", { class: "draft-slash", text: "/" });
    text.replaceChildren(slash, h("span", { class: "draft-command", dataset: { name }, text: name }), `${value.slice(name.length + 1)}${END}`);
    node.style.setProperty?.("--slash", `${slash.getBoundingClientRect?.().width || 0}px`);
    follow();
  }

  textarea.addEventListener("scroll", follow);
  if (typeof ResizeObserver === "function") new ResizeObserver(() => { if (!layer.hidden) follow(); }).observe(textarea);
  return { node, sync };
}
