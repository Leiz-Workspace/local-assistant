/** Device-local preference defaults and validation; no DOM access, so Node tests can import it. */
// What each level does in the agent loop (ADR-250). The seconds are the means measured there.
export const PRESETS = [
  ["fast", "Fast", "Trả lời ngay, không có bước suy nghĩ"],
  ["balanced", "Balanced", "Suy nghĩ ngắn trước câu trả lời cuối, thêm khoảng 15 giây. Tạo hoặc sửa tệp vẫn chạy như Fast"],
  ["deep", "Deep", "Suy nghĩ lâu trước câu trả lời cuối, thêm khoảng 40 giây. Tạo hoặc sửa tệp vẫn chạy như Fast"],
  ["auto", "Auto", "Mức mặc định, hiện trả lời như Fast"],
  ["unlimited", "Unlimited", "Như Fast, nhưng câu trả lời được viết dài hết mức có thể"],
];
export const STRATEGIES = [["evidence-first", "Evidence first"], ["recent-turns", "Recent turns"], ["strict", "Strict"]];
export const HISTORY = [["", "Giữ toàn bộ lịch sử"], ["sliding-window", "Sliding window"], ["token-budget", "Token budget"], ["extractive-compact", "Extractive compact (lưu archive, tối đa 16)"]];
// Auto-compact threshold (ADR-208 §5.1): summarize older messages once the request reaches this share
// of the usable input window. "off" keeps manual compaction only.
export const AUTO_COMPACT = [["auto", "Auto (≈85%)"], ["75", "75%"], ["60", "60%"], ["50", "50%"], ["off", "Off"]];
export const AUTO_COMPACT_RATIO = Object.freeze({ auto: 0.85, "75": 0.75, "60": 0.6, "50": 0.5, off: null });
// "auto" since the owner decision of 2026-12-10 (ADR-208 Amendment 1). A user who explicitly
// chose a threshold keeps it; rollback: choose Off in Settings, or set this back to "off".
export const DEFAULT_AUTO_COMPACT = "auto";
export const THEMES = [["system", "Theo hệ thống"], ["dark", "Tối"], ["light", "Sáng"]];
export const MIGRATION_STATES = Object.freeze(["", "done", "conflict", "too_large"]);
export const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
// Auto is the default (roadmap 1.4, 2026-12-08). In the agent loop it answers as Fast; only an
// answer that the server writes outside the loop goes to balanced or deep when it is hard. It
// replaces balanced (QĐ-1, 2026-11-30), whose fixed thinking slowed every short question.
export const DEFAULT_PRESET = "auto";
// Saved with every preference; marks preferences that have seen the move to the auto default.
export const PRESET_REVISION = 2;

export const DEFAULTS = Object.freeze({
  theme: "system",
  sendOnEnter: true,
  showStats: true,
  showReasoning: true,
  expandReasoning: true,
  autoScroll: true,
  pasteToFile: 2500,
  preset: DEFAULT_PRESET,
  presetRevision: PRESET_REVISION,
  strategy: "evidence-first",
  history: "",
  autoCompact: DEFAULT_AUTO_COMPACT,
  // Whether the owner picked autoCompact; until then the shipped default applies, so a later
  // default flip reaches everyone who never chose.
  autoCompactChosen: false,
  workspace: "",
  // The old default system message. ADR-207 moved it into the global AEVRA.md; it is kept (never
  // cleared, so a rollback still has it) but no longer copied into new conversations.
  systemPrompt: "",
  // The one-time move of systemPrompt into AEVRA.md: "" (not yet), "done", "conflict" (AEVRA.md
  // already held other text) or "too_large" (over 8192 bytes).
  instructionsMigration: "",
  alwaysShowSidebar: false,
  voiceEnabled: true,
  voiceAutoRelease: false,
  // The one-time microphone notice; a preference flag only, never audio or text.
  voiceNotice: false,
});

function valid(list, value, fallback) {
  return list.some(([key]) => key === value) ? value : fallback;
}

/** Whether a value is one of the auto-compact thresholds. */
export function validAutoCompact(value) {
  return AUTO_COMPACT.some(([key]) => key === value);
}

/**
 * Preferences saved before expandReasoning existed always stored the old default preset "fast",
 * whether or not it was chosen, so they move to the new default once. Anything saved since then
 * carries expandReasoning and keeps its preset, including an explicit "fast". Likewise,
 * preferences saved before presetRevision existed stored the old default "balanced" whether or
 * not it was chosen, so they move to auto once; a "balanced" saved since then is kept.
 */
function migratedPreset(raw) {
  if (raw.preset === "fast" && !Object.hasOwn(raw, "expandReasoning")) return DEFAULT_PRESET;
  if (raw.preset === "balanced" && raw.presetRevision !== PRESET_REVISION) return DEFAULT_PRESET;
  return raw.preset;
}

/** Validate stored preferences; `autoCompactDefault` lets tests simulate a later default flip. */
export function sanitize(raw, { autoCompactDefault = DEFAULT_AUTO_COMPACT } = {}) {
  const source = raw && typeof raw === "object" ? raw : {};
  return {
    theme: valid(THEMES, source.theme, DEFAULTS.theme),
    sendOnEnter: source.sendOnEnter !== false,
    showStats: source.showStats !== false,
    showReasoning: source.showReasoning !== false,
    expandReasoning: source.expandReasoning !== false,
    autoScroll: source.autoScroll !== false,
    pasteToFile: Number.isInteger(source.pasteToFile) && source.pasteToFile >= 0 && source.pasteToFile <= 100000 ? source.pasteToFile : DEFAULTS.pasteToFile,
    preset: valid(PRESETS, migratedPreset(source), DEFAULTS.preset),
    presetRevision: PRESET_REVISION,
    strategy: valid(STRATEGIES, source.strategy, DEFAULTS.strategy),
    history: valid(HISTORY, source.history, DEFAULTS.history),
    autoCompact: source.autoCompactChosen === true ? valid(AUTO_COMPACT, source.autoCompact, autoCompactDefault) : autoCompactDefault,
    autoCompactChosen: source.autoCompactChosen === true && validAutoCompact(source.autoCompact),
    workspace: typeof source.workspace === "string" && UUID.test(source.workspace) ? source.workspace : "",
    systemPrompt: typeof source.systemPrompt === "string" ? source.systemPrompt.slice(0, 8000) : "",
    instructionsMigration: MIGRATION_STATES.includes(source.instructionsMigration) ? source.instructionsMigration : "",
    alwaysShowSidebar: source.alwaysShowSidebar === true,
    voiceEnabled: source.voiceEnabled !== false,
    voiceAutoRelease: source.voiceAutoRelease === true,
    voiceNotice: source.voiceNotice === true,
  };
}
