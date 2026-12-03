/** Electron grants clipboard writes and audio-only capture to the Aevra origin and nothing else. */
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import test from "node:test";

const require = createRequire(import.meta.url);
const { allowCheck, allowRequest, installPermissions } = require("../desktop/electron/permissions.cjs");

const ORIGIN = "http://127.0.0.1:7090";
const page = (url) => ({ getURL: () => url });
const aevra = page(`${ORIGIN}/#/chat/1`);
const media = (mediaTypes, extra = {}) => ({ mediaTypes, requestingUrl: `${ORIGIN}/`, isMainFrame: true, ...extra });

test("microphone-only capture from the Aevra page is granted", () => {
  assert.equal(allowRequest(ORIGIN, aevra, "media", media(["audio"])), true);
  assert.equal(allowCheck(ORIGIN, aevra, "media", ORIGIN, { mediaType: "audio", isMainFrame: true }), true);
  assert.equal(allowRequest(ORIGIN, aevra, "clipboard-sanitized-write", {}), true);
});

test("video, mixed, empty and display capture requests are denied", () => {
  for (const types of [["video"], ["audio", "video"], ["video", "audio"], [], undefined, ["audio", "audio"]]) {
    assert.equal(allowRequest(ORIGIN, aevra, "media", media(types)), false, JSON.stringify(types));
  }
  for (const mediaType of ["video", "unknown", undefined]) {
    assert.equal(allowCheck(ORIGIN, aevra, "media", ORIGIN, { mediaType }), false, String(mediaType));
  }
  for (const permission of ["display-capture", "geolocation", "notifications", "midi", "hid", "serial", "usb", "camera", "fullscreen", "openExternal"]) {
    assert.equal(allowRequest(ORIGIN, aevra, permission, media(["audio"])), false, permission);
    assert.equal(allowCheck(ORIGIN, aevra, permission, ORIGIN, { mediaType: "audio" }), false, permission);
  }
});

test("foreign pages, foreign requesters and subframes are denied", () => {
  for (const contents of [page("http://127.0.0.1:7091/"), page("http://localhost:7090/"), page("https://example.com/"), page("data:text/html,x"), page(""), null, undefined]) {
    assert.equal(allowRequest(ORIGIN, contents, "media", media(["audio"])), false);
    assert.equal(allowCheck(ORIGIN, contents, "media", ORIGIN, { mediaType: "audio" }), false);
    assert.equal(allowRequest(ORIGIN, contents, "clipboard-sanitized-write", {}), false);
  }
  assert.equal(allowRequest(ORIGIN, aevra, "media", media(["audio"], { requestingUrl: "https://example.com/frame" })), false);
  assert.equal(allowRequest(ORIGIN, aevra, "media", media(["audio"], { requestingUrl: "not a url" })), false);
  assert.equal(allowRequest(ORIGIN, aevra, "media", media(["audio"], { isMainFrame: false })), false);
  assert.equal(allowCheck(ORIGIN, aevra, "media", "https://example.com", { mediaType: "audio" }), false);
  assert.equal(allowCheck(ORIGIN, aevra, "media", ORIGIN, { mediaType: "audio", isMainFrame: false }), false);
});

test("the installed handlers apply the same policy and add no display-media handler", () => {
  const installed = {};
  const session = {
    setPermissionRequestHandler: (handler) => { installed.request = handler; },
    setPermissionCheckHandler: (handler) => { installed.check = handler; },
    setDisplayMediaRequestHandler: () => { installed.display = true; },
  };
  installPermissions(session, ORIGIN);
  const answers = [];
  installed.request(aevra, "media", (value) => answers.push(value), media(["audio"]));
  installed.request(aevra, "media", (value) => answers.push(value), media(["video"]));
  installed.request(page("https://example.com/"), "media", (value) => answers.push(value), media(["audio"]));
  assert.deepEqual(answers, [true, false, false]);
  assert.equal(installed.check(aevra, "media", ORIGIN, { mediaType: "audio" }), true);
  assert.equal(installed.check(null, "media", ORIGIN, { mediaType: "audio" }), false);
  assert.equal(installed.display, undefined);
});
