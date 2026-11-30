// Renderer permission policy for the Aevra window: clipboard writes and microphone-only capture from the Aevra origin.

function originOf(value) {
  try {
    return new URL(value || "about:blank").origin;
  } catch {
    return "null";
  }
}

function fromAevra(origin, webContents) {
  return Boolean(webContents) && originOf(webContents.getURL()) === origin;
}

// A capture request must ask for audio alone; video, screen and window capture stay denied.
function audioOnly(details) {
  return Array.isArray(details?.mediaTypes) && details.mediaTypes.length === 1 && details.mediaTypes[0] === "audio";
}

function allowRequest(origin, webContents, permission, details) {
  if (!fromAevra(origin, webContents)) return false;
  if (permission === "clipboard-sanitized-write") return true;
  if (permission === "media") return audioOnly(details) && originOf(details?.requestingUrl) === origin && details?.isMainFrame !== false;
  return false;
}

function allowCheck(origin, webContents, permission, requestingOrigin, details) {
  if (!fromAevra(origin, webContents)) return false;
  if (permission === "clipboard-sanitized-write") return true;
  if (permission === "media") return details?.mediaType === "audio" && originOf(requestingOrigin) === origin && details?.isMainFrame !== false;
  return false;
}

function installPermissions(session, origin) {
  session.setPermissionRequestHandler((webContents, permission, callback, details) => callback(allowRequest(origin, webContents, permission, details)));
  session.setPermissionCheckHandler((webContents, permission, requestingOrigin, details) => allowCheck(origin, webContents, permission, requestingOrigin, details));
  // No display-media handler is installed, so Electron keeps refusing screen and window capture.
}

module.exports = { allowCheck, allowRequest, audioOnly, installPermissions, originOf };
