/** Deployment profile texts for the shell (ADR-201); no DOM access, so Node tests can import it. */

export const SWITCH_TEXT = "Đổi profile phải dừng stack (hoặc CORE) đang chạy rồi khởi động stack kia, cần owner duyệt";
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
 * The badge shown while a non-core or testing profile is active, or null for approved core.
 * Accepts either a /models listing ({active, models}) or a /status body ({profile, model_status}).
 */
export function profileBadge(source) {
  if (!source) return null;
  const profile = source.profile ?? source.active;
  const status = source.model_status ?? activeModel(source)?.status;
  if (!profile || (profile === "core" && status !== "testing")) return null;
  const label = status ? `${profileName(profile)} · ${status}` : profileName(profile);
  const note = profile === "core" ? "" : NO_TOOLS_TEXT;
  return { label, note, title: note ? `${label} — ${note}` : label };
}

/** The note shown after a model row: why it cannot be selected, or that the active profile has no tool authority. */
export function modelNote(model, active) {
  if (!model) return "";
  if (!model.selectable) return SWITCH_TEXT;
  if (model.profile === active && active !== "core") return NO_TOOLS_TEXT;
  return "";
}

/** Status chip text for the web session and the active model's readiness (true, false or null when unknown). */
export function connectionText(profile, ready) {
  const name = profileName(profile || "core");
  if (ready === false) return `Web đã kết nối · ${name} không phản hồi`;
  return ready ? `Đã kết nối · ${name} sẵn sàng` : "Đã kết nối · local";
}
