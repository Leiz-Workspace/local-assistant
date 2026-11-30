/** Device-local preference defaults and validation; no DOM access, so Node tests can import it. */
export const PRESETS = [
  ["fast", "Fast", "Trả lời nhanh, không suy nghĩ dài"],
  ["balanced", "Balanced", "Cân bằng tốc độ và độ kỹ"],
  ["deep", "Deep", "Suy nghĩ kỹ, chậm hơn"],
  ["auto", "Auto", "Aevra tự chọn theo câu hỏi"],
  ["unlimited", "Unlimited", "Không giới hạn độ dài trả lời"],
];
export const STRATEGIES = [["evidence-first", "Evidence first"], ["recent-turns", "Recent turns"], ["strict", "Strict"]];
export const HISTORY = [["", "Giữ toàn bộ lịch sử"], ["sliding-window", "Sliding window"], ["token-budget", "Token budget"], ["extractive-compact", "Extractive compact (lưu archive, tối đa 16)"]];
export const THEMES = [["system", "Theo hệ thống"], ["dark", "Tối"], ["light", "Sáng"]];
export const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
// Balanced is the default so most answers carry a reasoning block (owner decision QĐ-1, 2026-11-30).
export const DEFAULT_PRESET = "balanced";

export const DEFAULTS = Object.freeze({
  theme: "system",
  sendOnEnter: true,
  showStats: true,
  showReasoning: true,
  expandReasoning: true,
  autoScroll: true,
  pasteToFile: 2500,
  preset: DEFAULT_PRESET,
  strategy: "evidence-first",
  history: "",
  workspace: "",
  systemPrompt: "",
  alwaysShowSidebar: false,
  voiceEnabled: true,
  voiceAutoRelease: false,
  // The one-time microphone notice; a preference flag only, never audio or text.
  voiceNotice: false,
});

function valid(list, value, fallback) {
  return list.some(([key]) => key === value) ? value : fallback;
}

/**
 * Preferences saved before expandReasoning existed always stored the old default preset "fast",
 * whether or not it was chosen, so they move to the new default once. Anything saved since then
 * carries expandReasoning and keeps its preset, including an explicit "fast".
 */
function migratedPreset(raw) {
  if (raw.preset === "fast" && !Object.hasOwn(raw, "expandReasoning")) return DEFAULT_PRESET;
  return raw.preset;
}

export function sanitize(raw) {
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
    strategy: valid(STRATEGIES, source.strategy, DEFAULTS.strategy),
    history: valid(HISTORY, source.history, DEFAULTS.history),
    workspace: typeof source.workspace === "string" && UUID.test(source.workspace) ? source.workspace : "",
    systemPrompt: typeof source.systemPrompt === "string" ? source.systemPrompt.slice(0, 8000) : "",
    alwaysShowSidebar: source.alwaysShowSidebar === true,
    voiceEnabled: source.voiceEnabled !== false,
    voiceAutoRelease: source.voiceAutoRelease === true,
    voiceNotice: source.voiceNotice === true,
  };
}
