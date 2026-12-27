/** Composer slash commands: parsing, the command list, filtering and keyboard selection; no DOM, so Node tests can import it. */
import { PRESETS } from "./preferences.js";
import { TOOL_NAMES, availableTools, toolCommands } from "./tools.js";

// Stage 0 of the agent capability plan (QW3); stage 1 adds the server's chat tools (tools.js).
export const SLASH_PRESETS = Object.freeze(["fast", "balanced", "deep"]);
export const MAX_SLASH_QUERY = 64;
// The 5 built-ins plus every tool, then room for 4 skills on the bare "/" list; typing filters
// further. The popover scrolls (max-height 70vh), so the extra rows never push it off screen.
export const MAX_SLASH_ITEMS = 5 + TOOL_NAMES.length + 5;
// Matches inside a name start at two characters; a single letter matches name prefixes only.
export const MIN_INNER_MATCH = 2;
export const SLASH_TIME_ZONE = "Asia/Ho_Chi_Minh";
// Same rule as a SKILL.md skill name and its folder (ADR-210 §5.3).
const SKILL_NAME = /^[a-z][a-z0-9-]{0,63}$/;
export const SKILL_SCOPES = Object.freeze(["user", "workspace", "claude"]);
const SCOPE_LABELS = Object.freeze({ user: "của bạn", workspace: "workspace", claude: "~/.claude" });
const WEEKDAYS = ["Chủ nhật", "thứ Hai", "thứ Ba", "thứ Tư", "thứ Năm", "thứ Sáu", "thứ Bảy"];
// Vietnam has kept UTC+7 without daylight saving since 1975, so a fixed offset is exact.
const VIETNAM_OFFSET_MS = 7 * 60 * 60 * 1000;

/**
 * The command being typed when the whole draft is a single "/name" line, otherwise null.
 * Whitespace runs collapse to one space and the result is lower case without trailing spaces.
 */
export function slashQuery(text) {
  if (typeof text !== "string" || !text.startsWith("/")) return null;
  const rest = text.slice(1);
  if (rest.length > MAX_SLASH_QUERY || /[\r\n]/.test(rest) || /^[\s/]/.test(rest)) return null;
  return rest.replace(/\s+/g, " ").trimEnd().toLowerCase();
}

function presetEntry(value) {
  return PRESETS.find(([key]) => key === value) || [value, value, ""];
}

/** Built-in commands; the current preset is marked so the menu shows what is in use. */
export function builtinCommands(currentPreset = null) {
  return [
    { key: "file", name: "file", label: "/file", description: "Thêm tệp đính kèm", icon: "file", action: { type: "file" } },
    { key: "system", name: "system", label: "/system", description: "Sửa system message của hội thoại", icon: "system", action: { type: "system" } },
    ...SLASH_PRESETS.map((value) => {
      const [, label, description] = presetEntry(value);
      return {
        key: `preset:${value}`,
        name: `preset ${value}`,
        label: `/preset ${value}`,
        description: `${label}: ${description}${value === currentPreset ? " (đang dùng)" : ""}`,
        icon: "brain",
        action: { type: "preset", value },
      };
    }),
    { key: "time", name: "time", label: "/time", description: `Xem ngày giờ hiện tại (${SLASH_TIME_ZONE})`, icon: "clock", action: { type: "time" } },
    { key: "plan", name: "plan", label: "/plan <run-id>", description: "Xem trạng thái hoặc tạm dừng một plan run theo mã run", icon: "runs", action: { type: "plan" } },
  ];
}

/** A usable row of GET /skills: a known scope, a valid name and state "ok" (never shadowed or refused). */
function validSkill(skill) {
  return Boolean(skill)
    && typeof skill === "object"
    && SKILL_SCOPES.includes(skill.scope)
    && typeof skill.name === "string" && SKILL_NAME.test(skill.name)
    && skill.state === "ok"
    && !skill.shadowed_by;
}

/** The composer's skill selection for one skill: {scope, name, label}, the shape ChatInput.skill takes. */
export function skillSelection(skill) {
  return { scope: skill.scope, name: skill.name, label: `/${skill.name}` };
}

function skillDescription(skill) {
  const text = typeof skill.description === "string" ? skill.description.trim() : "";
  const where = skill.scope === "workspace" && typeof skill.workspace_label === "string" && skill.workspace_label
    ? `workspace ${skill.workspace_label}`
    : SCOPE_LABELS[skill.scope];
  return `Skill ${where}${text ? ` · ${text}` : ""}`;
}

/** One command per usable skill from GET /skills (ADR-210 §5.8); other rows are skipped. */
export function skillCommands(skills) {
  if (!Array.isArray(skills)) return [];
  return skills.filter(validSkill).map((skill) => ({
    key: `skill:${skill.scope}:${skill.name}`,
    name: skill.name,
    label: `/${skill.name}`,
    description: skillDescription(skill),
    icon: "skills",
    action: { type: "skill", skill: skillSelection(skill) },
  }));
}

/** Commands whose name starts with the query, then those containing it (two characters or more), in list order, at most `limit`. */
export function filterCommands(commands, query, limit = MAX_SLASH_ITEMS) {
  if (typeof query !== "string" || !Array.isArray(commands)) return [];
  const ranked = [];
  commands.forEach((command, index) => {
    const rank = command.name.startsWith(query) ? 0 : query.length >= MIN_INNER_MATCH && command.name.includes(query) ? 1 : -1;
    if (rank >= 0) ranked.push({ command, rank, index });
  });
  return ranked.sort((a, b) => a.rank - b.rank || a.index - b.index).slice(0, limit).map(({ command }) => command);
}

/**
 * The menu items for a draft, or an empty list when the draft is not a slash command.
 * tools is the /status chat_tools object; when the server runs /time, it replaces the device-clock /time.
 * video is the /video entry (video_job.js videoSlashCommand), or null when the server has none.
 */
export function slashItems(text, { skills = [], preset = null, tools = null, video = null } = {}) {
  const query = slashQuery(text);
  if (query === null) return [];
  const serverTime = availableTools(tools)?.has("time") === true;
  const builtins = builtinCommands(preset).filter((command) => !(serverTime && command.action.type === "time"));
  return filterCommands([...builtins, ...(video ? [video] : []), ...toolCommands(tools), ...skillCommands(skills)], query, MAX_SLASH_ITEMS + (video ? 1 : 0));
}

/** Keep the highlighted command when the list changes (for example when skills arrive); otherwise the first. */
export function pickActive(items, key) {
  if (!items.length) return -1;
  const index = items.findIndex((item) => item.key === key);
  return index === -1 ? 0 : index;
}

/** Move the highlight with wrap-around. */
export function moveActive(active, delta, length) {
  if (!length) return -1;
  if (active < 0 || active >= length) return delta > 0 ? 0 : length - 1;
  return (active + delta + length) % length;
}

/** What a key press means while the menu is open: "select", "next", "previous", or null to leave it to the composer. */
export function slashKey(event) {
  if (!event || event.isComposing || event.keyCode === 229) return null;
  if (event.key === "Enter") return "select";
  if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return null;
  if (event.key === "ArrowDown") return "next";
  if (event.key === "ArrowUp") return "previous";
  return null;
}

/** The /time notice, computed on this device for Asia/Ho_Chi_Minh; it is shown only and never sent to the server. */
export function timeText(date) {
  if (!(date instanceof Date) || Number.isNaN(date.getTime())) throw new TypeError("timeText needs a valid Date");
  const local = new Date(date.getTime() + VIETNAM_OFFSET_MS);
  const pad = (value) => String(value).padStart(2, "0");
  const day = `${local.getUTCFullYear()}-${pad(local.getUTCMonth() + 1)}-${pad(local.getUTCDate())}`;
  return `Bây giờ là ${pad(local.getUTCHours())}:${pad(local.getUTCMinutes())}, ${WEEKDAYS[local.getUTCDay()]} ${day} (${SLASH_TIME_ZONE}, theo đồng hồ thiết bị này). Giờ chỉ được gửi kèm khi bạn hỏi giờ; mỗi tin nhắn đã kèm ngày của máy chủ.`;
}
