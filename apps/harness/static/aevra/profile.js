/** Deployment profile texts for the shell (ADR-201); no DOM access, so Node tests can import it. */
// stack.js imports profileName from here; both sides use the other only inside functions.
import { switchBusy } from "./stack.js";
import { MAIN_PROFILES } from "./store.js";

export const SWITCH_TEXT = "Đổi profile phải dừng stack đang chạy rồi khởi động stack kia; cài aevra-shell để chuyển từ đây, hoặc chạy aevra stack switch";
export const SWITCH_READY_TEXT = "Chọn để dừng stack đang chạy và khởi động profile này (khoảng 1 phút)";
export const SWITCH_BUSY_TEXT = "Đang chuyển stack…";
export const NO_TOOLS_TEXT = "không có quyền công cụ";

/** The row of the active profile in a /models listing, or null. */
export function activeModel(models) {
  return models?.models?.find((model) => model.profile === models.active) || null;
}

/** A short display name for a profile: CORE for core, the profile name otherwise. */
export function profileName(profile) {
  if (!profile) return "Model";
  return profile === "core" ? "CORE" : String(profile).toUpperCase();
}

/**
 * The badge shown while a testing profile or one that is not a main model is active, else null (ADR-260).
 * Accepts either a /models listing ({active, models}) or a /status body ({profile, model_status}).
 */
export function profileBadge(source) {
  if (!source) return null;
  const profile = source.profile ?? source.active;
  const status = source.model_status ?? activeModel(source)?.status;
  const main = MAIN_PROFILES.includes(profile);
  if (!profile || (main && status !== "testing")) return null;
  const label = status ? `${profileName(profile)} · ${status}` : profileName(profile);
  const note = main ? "" : NO_TOOLS_TEXT;
  return { label, note, title: note ? `${label} — ${note}` : label };
}

/**
 * The note shown after a model row: how another profile is switched to (by the host switcher when
 * `switcher` from GET /stack/switch says it is installed), or that the active profile has no tool authority.
 */
export function modelNote(model, active, switcher = null) {
  if (!model) return "";
  if (!model.selectable) {
    if (!switcher?.available) return SWITCH_TEXT;
    return switchBusy(switcher) ? SWITCH_BUSY_TEXT : SWITCH_READY_TEXT;
  }
  if (model.profile === active && !MAIN_PROFILES.includes(active)) return NO_TOOLS_TEXT;
  return "";
}

/**
 * The model button of the message box, the one place that shows the model and whether it can answer:
 * {ready, name, title}. `status` is the page's last status ({text, tone, label}), `known` the last model
 * name seen, which stays while the server is away. Not ready means the button shows that it is loading.
 */
export function modelPill(models, { status = null, paused = null, known = null } = {}) {
  const active = activeModel(models);
  const ready = status?.tone === "ok" && !paused && active?.online === true && active.loaded !== false;
  const name = status?.label || active?.id || known || (ready ? "Model" : "Đang kết nối…");
  const offline = active && (active.online === false || active.loaded === false);
  const why = paused || (status?.label ? status.text : null) || (offline ? `${profileName(active.profile)} chưa nạp xong` : status?.tone === "warn" ? status.text : "Đang kết nối…");
  return { ready, name, title: ready ? "Model" : why };
}

/** Status text for screen readers about the web session and the active model's readiness (true, false or null when unknown). */
export function connectionText(profile, ready) {
  const name = profileName(profile || "core");
  if (ready === false) return `Web đã kết nối · ${name} không phản hồi`;
  return ready ? `Đã kết nối · ${name} sẵn sàng` : "Đã kết nối · local";
}
