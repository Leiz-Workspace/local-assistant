import assert from "node:assert/strict";
import test from "node:test";

// api.js expects a browser; give it the few globals it touches at load and a scripted XMLHttpRequest.
globalThis.window = { addEventListener() {} };
const fetches = [];
globalThis.fetch = async (url, options) => {
  fetches.push({ url, options });
  return { ok: fetchOk, status: fetchOk ? 200 : 403, json: async () => (fetchOk ? {} : { detail: { code: "auto_session_disabled" } }) };
};
let fetchOk = true;

class FakeXHR {
  static sent = [];
  static script = [];

  constructor() {
    this.upload = {};
    this.headers = {};
    this.status = 0;
    this.responseText = "";
  }

  open(method, url) {
    this.method = method;
    this.url = url;
  }

  setRequestHeader(name, value) {
    this.headers[name] = value;
  }

  send(body) {
    this.body = body;
    FakeXHR.sent.push(this);
    const step = FakeXHR.script.shift();
    queueMicrotask(() => step?.(this));
  }

  abort() {
    this.aborted = true;
    this.onabort?.();
  }

  respond(status, body) {
    this.status = status;
    this.responseText = body === undefined ? "" : JSON.stringify(body);
    this.onload?.();
  }
}
globalThis.XMLHttpRequest = FakeXHR;

const { API, ERRORS, describe, session, uploadAttachment } = await import("../apps/harness/static/aevra/api.js");

const extracted = { name: "Hóa đơn.pdf", content: "Nội dung", size: 10, review_required: false, truncated: false };
const pdf = { type: "application/pdf", size: 4 };

function reset() {
  FakeXHR.sent = [];
  FakeXHR.script = [];
  fetches.length = 0;
  fetchOk = true;
  session.signedOut = false;
  session.onRequired = () => {};
}

test("sends the raw file with the encoded name in a header and reports progress", async () => {
  reset();
  const progress = [];
  FakeXHR.script.push((xhr) => {
    xhr.upload.onprogress({ lengthComputable: true, loaded: 2, total: 4 });
    xhr.upload.onload();
    xhr.respond(200, extracted);
  });
  const result = await uploadAttachment(pdf, "Hóa đơn/1.pdf", { onProgress: (value) => progress.push(value) });
  assert.deepEqual(result, extracted);
  const [xhr] = FakeXHR.sent;
  assert.equal(xhr.method, "POST");
  assert.equal(xhr.url, `${API}/attachments/extract`);
  assert.equal(xhr.body, pdf);
  assert.equal(xhr.headers["X-Harness-UI"], "1");
  assert.equal(xhr.headers["X-Aevra-Filename"], "H%C3%B3a%20%C4%91%C6%A1n%2F1.pdf");
  assert.equal(xhr.headers["Content-Type"], "application/pdf");
  assert.ok(!xhr.url.includes("H%C3"), "the filename never travels in the URL");
  assert.deepEqual(progress, [{ phase: "upload", fraction: 0.5 }, { phase: "extract", fraction: 1 }]);
});

test("declares octet-stream for a type the route does not name", async () => {
  reset();
  FakeXHR.script.push((xhr) => xhr.respond(200, extracted));
  await uploadAttachment({ type: "", size: 4 }, "a.png");
  assert.equal(FakeXHR.sent[0].headers["Content-Type"], "application/octet-stream");
});

test("re-creates the session once after a 401 and retries the upload", async () => {
  reset();
  FakeXHR.script.push((xhr) => xhr.respond(401, { detail: { code: "ui_session_required" } }));
  FakeXHR.script.push((xhr) => xhr.respond(200, extracted));
  assert.deepEqual(await uploadAttachment(pdf, "a.pdf"), extracted);
  assert.equal(FakeXHR.sent.length, 2);
  assert.equal(fetches.length, 1);
  assert.equal(fetches[0].url, "/ui/session/bootstrap");
});

test("asks for the session when the retry is refused too", async () => {
  reset();
  const messages = [];
  session.onRequired = (message) => messages.push(message);
  FakeXHR.script.push((xhr) => xhr.respond(401));
  FakeXHR.script.push((xhr) => xhr.respond(401));
  await assert.rejects(uploadAttachment(pdf, "a.pdf"), (error) => error.code === "session_required" && error.status === 401);
  assert.equal(FakeXHR.sent.length, 2);
  assert.equal(messages.length, 1);
});

test("does not bootstrap after an explicit logout", async () => {
  reset();
  session.signedOut = true;
  FakeXHR.script.push((xhr) => xhr.respond(401));
  await assert.rejects(uploadAttachment(pdf, "a.pdf"), (error) => error.code === "session_required");
  assert.equal(fetches.length, 0);
  assert.equal(FakeXHR.sent.length, 1);
});

test("reports the route's finite error codes in Vietnamese", async () => {
  reset();
  FakeXHR.script.push((xhr) => xhr.respond(413, { detail: { code: "attachment_upload_too_large" } }));
  await assert.rejects(uploadAttachment(pdf, "a.pdf"), (error) => {
    assert.equal(error.code, "attachment_upload_too_large");
    assert.equal(error.status, 413);
    assert.match(describe(error), /50 MB.*\(attachment_upload_too_large\)$/);
    return true;
  });
});

test("treats a 200 without text as a failure", async () => {
  reset();
  FakeXHR.script.push((xhr) => {
    xhr.status = 200;
    xhr.responseText = "not json";
    xhr.onload();
  });
  await assert.rejects(uploadAttachment(pdf, "a.pdf"), (error) => error.code === "request_failed");
});

test("aborts the request when the chip is removed", async () => {
  reset();
  const controller = new AbortController();
  FakeXHR.script.push(() => controller.abort());
  await assert.rejects(uploadAttachment(pdf, "a.pdf", { signal: controller.signal }), (error) => error.name === "AbortError");
  assert.equal(FakeXHR.sent[0].aborted, true);
});

test("does not start an upload whose chip was already removed", async () => {
  reset();
  const controller = new AbortController();
  controller.abort();
  await assert.rejects(uploadAttachment(pdf, "a.pdf", { signal: controller.signal }), (error) => error.name === "AbortError");
  assert.equal(FakeXHR.sent.length, 0);
});

test("maps a transport failure to network_unavailable", async () => {
  reset();
  FakeXHR.script.push((xhr) => xhr.onerror());
  await assert.rejects(uploadAttachment(pdf, "a.pdf"), (error) => error.code === "network_unavailable" && error.status === 0);
});

test("every code the extraction route can return has a Vietnamese message", () => {
  const codes = [
    "attachment_upload_too_large", "attachment_type_unsupported", "attachment_empty", "attachment_text_limit",
    "attachment_busy", "attachments_unavailable", "vision_unavailable", "vision_model_mismatch",
    "vision_incomplete_result", "vision_invalid_result", "invalid_filename", "file_type_mismatch",
    "invalid_file_content", "invalid_content_length", "verification_limits_exceeded", "verification_timeout",
    "verification_unavailable", "extraction_timeout", "extraction_unavailable", "invalid_pdf_content",
    "ocr_processing_timeout", "ocr_processing_unavailable", "ocr_limits_exceeded", "request_timeout",
    "inference_busy", "special_literals_stale", "attachment_spool_full",
  ];
  for (const code of codes) assert.ok(ERRORS[code], code);
});
