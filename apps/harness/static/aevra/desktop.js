/**
 * "Mở bằng ứng dụng" for stored artifacts when the page runs inside the Aevra Electron shell, whose preload
 * exposes aevraDesktop.openArtifact(id). The main process downloads the artifact with the page's session,
 * keeps a private copy and hands it to the desktop's default application (desktop/electron/downloads.cjs).
 */

// Same list as downloads.cjs: HTML, SVG and other types that may run script stay download-only.
export const OPEN_EXTENSIONS = new Set(["pdf", "docx", "xlsx", "pptx", "csv", "md", "txt", "png", "jpg", "jpeg", "webp"]);
export const OPEN_CODES = new Set([
  "open_unavailable",
  "open_refused",
  "open_invalid",
  "open_busy",
  "open_timeout",
  "open_too_large",
  "open_type_unsupported",
  "open_cancelled",
  "open_no_application",
  "open_failed",
]);
const ARTIFACT_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

/** Return the Electron bridge when it offers openArtifact, else null (browser tabs have none). */
export function desktopBridge(scope = globalThis) {
  const bridge = scope?.aevraDesktop;
  return bridge && typeof bridge.openArtifact === "function" ? bridge : null;
}

function extensionOf(name) {
  const value = typeof name === "string" ? name : "";
  const dot = value.lastIndexOf(".");
  return dot > 0 ? value.slice(dot + 1).toLowerCase() : "";
}

/** Whether the chip should offer "Mở bằng ứng dụng" for this stored artifact. */
export function canOpenInApp(artifact, scope = globalThis) {
  return Boolean(desktopBridge(scope)) && ARTIFACT_ID.test(artifact?.id || "") && OPEN_EXTENSIONS.has(extensionOf(artifact?.name));
}

/** Ask the shell to open the artifact; resolves when the application was started, throws {code} otherwise. */
export async function openInApp(artifact, scope = globalThis) {
  if (!canOpenInApp(artifact, scope)) throw { code: "open_unavailable" };
  let result;
  try {
    result = await desktopBridge(scope).openArtifact(artifact.id);
  } catch {
    result = null;
  }
  if (result?.ok === true) return true;
  throw { code: OPEN_CODES.has(result?.code) ? result.code : "open_failed" };
}
