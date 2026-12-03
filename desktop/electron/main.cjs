const { app, BrowserWindow, ipcMain, session, shell } = require("electron");
const fs = require("node:fs");
const { request } = require("node:http");
const path = require("node:path");
const { OPEN_CHANNEL, createDownloads } = require("./downloads.cjs");
const { installPermissions } = require("./permissions.cjs");

function webOrigin(value) {
  const parsed = new URL(value);
  if (parsed.protocol !== "http:" || parsed.hostname !== "127.0.0.1" || parsed.username || parsed.password || parsed.pathname !== "/" || parsed.search || parsed.hash) {
    throw new Error("AEVRA_WEB_URL must be a loopback HTTP origin such as http://127.0.0.1:7090");
  }
  return parsed.origin;
}

const origin = webOrigin(process.env.AEVRA_WEB_URL || "http://127.0.0.1:7090");
const healthUrl = new URL("/healthz", origin);
// The stack guard runs the app natively, so voice and PDF/image extraction work (ADR-201 amendment);
// the container web cannot sandbox on hosts that restrict unprivileged user namespaces.
const START_COMMAND = "stacks/bin/aevra-stack up core";

function isReady() {
  return new Promise((resolve) => {
    const probe = request(healthUrl, { timeout: 1500 }, (response) => {
      response.resume();
      resolve(response.statusCode === 200);
    });
    probe.on("error", () => resolve(false));
    probe.on("timeout", () => probe.destroy());
    probe.end();
  });
}

function statusPage(waitedSeconds) {
  const help = waitedSeconds >= 10
    ? `<p>Chưa thấy Aevra web tại <code>${origin}</code>.</p><p>Khởi động web trong thư mục dự án:</p><pre>${START_COMMAND}</pre><p>Cửa sổ sẽ tự kết nối khi web sẵn sàng.</p>`
    : `<p>Đang kết nối tới Aevra web tại <code>${origin}</code>…</p>`;
  const html = `<!doctype html><html lang="vi"><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'"><title>Aevra</title><style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#171923;color:#f4f5f7;font:15px/1.5 system-ui,sans-serif}main{max-width:560px;padding:24px;text-align:center}h1{font-size:28px;margin:0 0 12px}p{color:#a9b0c0;margin:8px 0}pre,code{font-family:ui-monospace,monospace;color:#d9b7ff}pre{background:#20232e;border:1px solid #3a3f50;border-radius:9px;padding:12px;white-space:pre-wrap}</style></head><body><main><h1>Aevra</h1>${help}</main></body></html>`;
  return "data:text/html;charset=utf-8," + encodeURIComponent(html);
}

async function connect(window) {
  const started = Date.now();
  let shown = -1;
  for (;;) {
    if (window.isDestroyed()) return;
    if (await isReady()) {
      await window.loadURL(origin + "/");
      return;
    }
    const waited = Math.floor((Date.now() - started) / 1000);
    const stage = waited >= 10 ? 10 : 0;
    if (stage !== shown) {
      shown = stage;
      await window.loadURL(statusPage(waited));
    }
    await new Promise((resolve) => setTimeout(resolve, 1000));
  }
}

function createWindow() {
  const window = new BrowserWindow({
    width: 1280,
    height: 820,
    minWidth: 960,
    minHeight: 640,
    title: "Aevra",
    backgroundColor: "#171923",
    webPreferences: {
      preload: path.join(__dirname, "preload.cjs"),
      contextIsolation: true,
      sandbox: true,
      nodeIntegration: false,
      webviewTag: false,
      spellcheck: false,
    },
  });
  window.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  window.webContents.on("will-navigate", (event, url) => {
    if (new URL(url).origin !== origin) event.preventDefault();
  });
  window.webContents.on("did-fail-load", (_event, _code, _description, url, isMainFrame) => {
    if (isMainFrame && url.startsWith(origin)) connect(window).catch(() => {});
  });
  // Only clipboard writes and audio-only capture (dictation) from the Aevra origin are granted; camera,
  // screen capture and every other permission stay denied (ADR-201 S5).
  installPermissions(session.defaultSession, origin);
  // Downloads are limited to same-origin blobs (exports, Tải về), generation artifacts and stored artifact
  // contents (downloads.cjs); Electron shows a save dialog unless the page asked to open the artifact.
  // "Mở bằng ứng dụng" saves a private copy under userData and hands it to the desktop's default application.
  const downloads = createDownloads({ origin, shell, fs, path, directory: path.join(app.getPath("userData"), "opened-artifacts") });
  downloads.sweep();
  session.defaultSession.on("will-download", (event, item) => downloads.onWillDownload(event, item));
  ipcMain.handle(OPEN_CHANNEL, (event, id) => downloads.openArtifact(event, id));
  connect(window).catch((error) => console.error("aevra_desktop_connect_failed", error.message));
}

app.whenReady().then(createWindow).catch((error) => {
  console.error("aevra_desktop_start_failed", error.message);
  app.exit(1);
});
app.on("window-all-closed", () => app.quit());
