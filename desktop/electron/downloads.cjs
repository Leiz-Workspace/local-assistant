// Download policy for the Aevra window: which URLs may download, and "Mở bằng ứng dụng" for stored artifacts.

const ARTIFACT_PATH = "/api/v1/harness/artifacts/";
const GENERATION_PATH = "/api/v1/harness/generations/";
const OPEN_CHANNEL = "aevra:open-artifact";
const ARTIFACT_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
// Only document, sheet, slide, plain text and raster image artifacts are handed to the desktop's default
// application. HTML, SVG and anything else may run script in a browser, so they stay download-only.
const OPEN_EXTENSIONS = new Set(["pdf", "docx", "xlsx", "pptx", "csv", "md", "txt", "png", "jpg", "jpeg", "webp"]);
const MAX_OPEN_BYTES = 50 * 1024 * 1024;
const MAX_PENDING = 4;
const OPEN_TIMEOUT_MS = 120000;
const KEEP_OPENED_MS = 24 * 60 * 60 * 1000;
const NAME_CHARS = 120;
const UNSAFE_NAME = /[\u0000-\u001f\u007f-\u009f/\\:*?"<>|]/g;

function parseUrl(value) {
  try {
    return new URL(String(value));
  } catch {
    return null;
  }
}

/** Return the artifact id when url is exactly <origin>/api/v1/harness/artifacts/<id>/content, else null. */
function artifactContentId(origin, url) {
  const parsed = parseUrl(url);
  if (!parsed || parsed.origin !== origin || parsed.username || parsed.password || parsed.search || parsed.hash) return null;
  if (!parsed.pathname.startsWith(ARTIFACT_PATH) || !parsed.pathname.endsWith("/content")) return null;
  const id = parsed.pathname.slice(ARTIFACT_PATH.length, -"/content".length);
  return ARTIFACT_ID.test(id) ? id : null;
}

/** Same-origin blobs (exports, Tải về), generation artifacts and stored artifact contents may download. */
function downloadAllowed(origin, url) {
  const text = String(url || "");
  return text.startsWith(`blob:${origin}/`) || text.startsWith(`${origin}${GENERATION_PATH}`) || artifactContentId(origin, text) !== null;
}

/** Turn the server-suggested name into one local file name: no directories, controls or hidden prefix. */
function safeFileName(name) {
  const raw = String(name || "").normalize("NFC");
  const base = raw.slice(Math.max(raw.lastIndexOf("/"), raw.lastIndexOf("\\")) + 1);
  const value = base.replace(UNSAFE_NAME, "_").replace(/^[\s.]+|[\s.]+$/g, "");
  const dot = value.lastIndexOf(".");
  const suffix = dot > 0 && value.length - dot <= 16 ? value.slice(dot) : "";
  const room = NAME_CHARS - Array.from(suffix).length;
  const stem = Array.from(suffix ? value.slice(0, dot) : value).slice(0, room).join("");
  return (stem.replace(/[\s.]+$/g, "") || "aevra-tep") + suffix;
}

/** Return the lower-case extension when that file type may be opened in another application, else null. */
function openExtension(name) {
  const value = String(name || "");
  const dot = value.lastIndexOf(".");
  if (dot <= 0) return null;
  const extension = value.slice(dot + 1).toLowerCase();
  return OPEN_EXTENSIONS.has(extension) ? extension : null;
}

function originOf(value) {
  const parsed = parseUrl(value || "about:blank");
  return parsed ? parsed.origin : "null";
}

/** Only the top frame of a page from the Aevra origin may ask to open an artifact. */
function fromAevraTop(origin, event) {
  const frame = event?.senderFrame;
  return Boolean(frame) && !frame.parent && originOf(frame.url) === origin;
}

/**
 * Build the download controller. Dependencies are injected so tests run without Electron:
 * shell.openPath, fs (sync API), path, the private directory for opened copies, timers and a logger.
 */
function createDownloads({ origin, shell, fs, path, directory, now = Date.now, timers = globalThis, log = console }) {
  const pending = new Map();

  function finish(id, code) {
    const entry = pending.get(id);
    if (!entry) return;
    pending.delete(id);
    timers.clearTimeout(entry.timer);
    log.info(`aevra_desktop_open_finished code=${code || "ok"}`);
    entry.resolve(code ? { ok: false, code } : { ok: true });
  }

  /** Remove opened copies older than a day; a copy still open in another application is not touched sooner. */
  function sweep() {
    let removed = 0;
    try {
      for (const entry of fs.readdirSync(directory, { withFileTypes: true })) {
        if (!entry.isDirectory() || !ARTIFACT_ID.test(entry.name)) continue;
        const target = path.join(directory, entry.name);
        if (now() - fs.lstatSync(target).mtimeMs < KEEP_OPENED_MS) continue;
        fs.rmSync(target, { recursive: true, force: true });
        removed += 1;
      }
    } catch (error) {
      if (error?.code !== "ENOENT") log.warn("aevra_desktop_open_sweep_failed");
    }
    return removed;
  }

  /** IPC handler: validate the sender and id, then let the session download the artifact for opening. */
  function openArtifact(event, id) {
    if (!fromAevraTop(origin, event)) return Promise.resolve({ ok: false, code: "open_refused" });
    if (typeof id !== "string" || !ARTIFACT_ID.test(id)) return Promise.resolve({ ok: false, code: "open_invalid" });
    if (pending.has(id) || pending.size >= MAX_PENDING) return Promise.resolve({ ok: false, code: "open_busy" });
    return new Promise((resolve) => {
      const timer = timers.setTimeout(() => {
        const item = pending.get(id)?.item;
        finish(id, "open_timeout");
        try {
          item?.cancel();
        } catch {
          // The item may already be gone; the timeout result stands.
        }
      }, OPEN_TIMEOUT_MS);
      pending.set(id, { resolve, timer, item: null });
      log.info("aevra_desktop_open_requested");
      try {
        event.sender.downloadURL(`${origin}${ARTIFACT_PATH}${id}/content`);
      } catch {
        finish(id, "open_failed");
      }
    });
  }

  function opened(id, item, target) {
    let info;
    try {
      info = fs.lstatSync(target);
    } catch {
      finish(id, "open_failed");
      return;
    }
    if (!info.isFile() || info.size > MAX_OPEN_BYTES || info.size !== item.getReceivedBytes()) {
      finish(id, "open_failed");
      return;
    }
    try {
      fs.chmodSync(target, 0o600);
    } catch {
      finish(id, "open_failed");
      return;
    }
    Promise.resolve()
      .then(() => shell.openPath(target))
      // openPath resolves with an error message, never rejects for a missing handler; the text may hold the path.
      .then((message) => finish(id, message ? "open_no_application" : null), () => finish(id, "open_no_application"));
  }

  /** will-download handler: refuse URLs outside the allowlist; an open request saves to the private directory. */
  function onWillDownload(event, item) {
    const url = item.getURL();
    if (!downloadAllowed(origin, url)) {
      event.preventDefault();
      log.warn("aevra_desktop_download_refused");
      return "refused";
    }
    const id = artifactContentId(origin, url);
    const entry = id === null ? undefined : pending.get(id);
    if (!entry || entry.item) return "save";
    const name = safeFileName(item.getFilename());
    if (item.getTotalBytes() > MAX_OPEN_BYTES) {
      event.preventDefault();
      finish(id, "open_too_large");
      return "refused";
    }
    const folder = path.join(directory, id);
    const target = path.join(folder, name);
    try {
      fs.mkdirSync(directory, { recursive: true, mode: 0o700 });
      fs.chmodSync(directory, 0o700);
      fs.rmSync(folder, { recursive: true, force: true });
      fs.mkdirSync(folder, { mode: 0o700 });
    } catch {
      event.preventDefault();
      finish(id, "open_failed");
      return "refused";
    }
    entry.item = item;
    // Setting the path here skips the save dialog; the copy lives only in Aevra's private directory.
    item.setSavePath(target);
    item.once("done", (_event, state) => {
      if (state !== "completed") {
        finish(id, state === "cancelled" ? "open_cancelled" : "open_failed");
        return;
      }
      // The type is checked once the download completed, so a refused request reads as a failure, not a type.
      if (!openExtension(name)) {
        try {
          fs.rmSync(folder, { recursive: true, force: true });
        } catch {
          log.warn("aevra_desktop_open_cleanup_failed");
        }
        finish(id, "open_type_unsupported");
        return;
      }
      opened(id, item, target);
    });
    return "open";
  }

  return { onWillDownload, openArtifact, sweep, pending };
}

module.exports = {
  ARTIFACT_PATH,
  MAX_OPEN_BYTES,
  MAX_PENDING,
  OPEN_CHANNEL,
  OPEN_EXTENSIONS,
  OPEN_TIMEOUT_MS,
  artifactContentId,
  createDownloads,
  downloadAllowed,
  fromAevraTop,
  openExtension,
  safeFileName,
};
