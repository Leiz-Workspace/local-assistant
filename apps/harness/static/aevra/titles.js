/**
 * The names of chats (ADR-261). A chat is called by the first words of its question until the running model
 * has named it after what it is about. Whether a name is still such a stand-in is read from the chat itself, so chats from
 * before, from other devices and from a file need no mark, and a name the user typed is never replaced.
 */
import { pathTo } from "./tree.js";
import { withoutCommand } from "./ui/command_name.js";

export const UNNAMED = "Hội thoại mới";
const BRANCH = "Nhánh của ";
const WORDS = 60;
export const MAX_TITLE = 120;
// What the server takes of one message and of the names of its files (chat_title.py TitleMessage).
const TEXT_CHARS = 4000;
const MAX_FILES = 10;

/** The first words of a question. */
export function titleFrom(text) {
  const line = withoutCommand(text).split("\n").find((part) => part.trim()) || UNNAMED;
  return line.trim().slice(0, WORDS);
}

export const branchTitle = (title) => `${BRANCH}${title}`.slice(0, MAX_TITLE);

/** Whether nobody has named the chat yet, neither the user nor a model. */
export function isStandIn({ title, forkedFrom }, nodes) {
  if (title === UNNAMED || (forkedFrom && title.startsWith(BRANCH))) return true;
  return [...nodes.values()].some((message) => message.role === "user" && !message.parent && titleFrom(message.content || "") === title);
}

/** The two ends of a long text: people write the order before or after what they paste. */
function ends(text) {
  const half = TEXT_CHARS / 2 - 1;
  return text.length <= TEXT_CHARS ? text : `${text.slice(0, half)}\n${text.slice(-half)}`;
}

function shown({ role, content, attachments, artifacts }) {
  const files = (role === "user" ? attachments : artifacts) || [];
  return { role, content: ends(content || ""), files: files.map((file) => String(file.name || "").slice(0, 255)).filter(Boolean).slice(0, MAX_FILES) };
}

/**
 * What the model reads to name a chat: its first answered question and its latest one. Of a branch only what was
 * said since counts, for the rest is what the chat it came from is called after. Null while there is nothing.
 */
export function titleRequest({ id, currNode, createdAt, forkedFrom }, nodes, origin = null) {
  const pairs = pathTo(nodes, currNode)
    .filter((message) => message.role === "assistant" && message.status === "done" && (!forkedFrom || message.createdAt >= createdAt))
    .map((answer) => [nodes.get(answer.parent), answer])
    .filter(([question]) => question?.role === "user");
  if (!pairs.length) return null;
  const told = pairs.length > 1 ? [pairs[0], pairs.at(-1)] : pairs;
  return { id, messages: told.flat().map(shown), ...(forkedFrom && origin ? { branch_of: origin.slice(0, MAX_TITLE) } : {}) };
}
