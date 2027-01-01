import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

import {
  ACTIVE_POLL_MS,
  DISABLED,
  GPU_ERRORS,
  IDLE_POLL_MS,
  STATE_TEXT,
  approvalDialog,
  cancelGpuJob,
  clockText,
  composerHoldNote,
  composerPauseNote,
  corePaused,
  decideGpuJob,
  gpuBanner,
  gpuErrorText,
  gpuJobView,
  nextGpuPoll,
  normalizeGpuState,
  reviewGpuJob,
  startGpuJob,
  visibleJobs,
} from "../apps/harness/static/aevra/gpu_jobs.js";

const ID = "0b7c6a8e-3f2d-4c1b-9a7e-1d2c3b4a5f60";
const OTHER = "1b7c6a8e-3f2d-4c1b-9a7e-1d2c3b4a5f61";
const END = "2026-12-18T10:42:00Z";

function state(values = {}) {
  return normalizeGpuState({ enabled: true, mode: "shared", broker: true, approvals: true, jobs: [], ...values });
}

function raised(file, pattern) {
  const source = fs.readFileSync(new URL(`../${file}`, import.meta.url), "utf8");
  return new Set([...source.matchAll(pattern)].map((match) => match[1]));
}

test("a disabled or malformed /gpu/state shows nothing and never locks the composer", () => {
  for (const raw of [null, undefined, "x", {}, { enabled: false, mode: "paused" }, { enabled: "true", mode: "paused" }]) {
    const value = normalizeGpuState(raw);
    assert.equal(value, DISABLED);
    assert.equal(corePaused(value), false);
    assert.equal(gpuBanner(value), null);
    assert.equal(composerPauseNote(value), null);
    assert.equal(nextGpuPoll(value), 0);
  }
});

test("an unknown mode from an enabled server reads as paused (fail closed)", () => {
  const value = state({ mode: "weird" });
  assert.equal(value.mode, "paused");
  assert.equal(corePaused(value), true);
});

test("the shared mode shows no banner and polls slowly", () => {
  const value = state();
  assert.equal(gpuBanner(value), null);
  assert.equal(composerPauseNote(value), null);
  assert.equal(nextGpuPoll(value), IDLE_POLL_MS);
});

test("the paused banner names the job and the expected return time", () => {
  const value = state({ mode: "paused", job_kind: "video", retry_after: 600, expected_end: END });
  const banner = gpuBanner(value);
  const clock = clockText(Date.parse(END));
  assert.match(clock, /^\d\d:\d\d$/);
  assert.equal(banner.tone, "info");
  assert.equal(banner.text, `GPU đang dùng cho tạo video. Chat và giọng nói tạm dừng, dự kiến quay lại lúc ${clock}.`);
  assert.match(composerPauseNote(value), new RegExp(clock));
  assert.equal(nextGpuPoll(value), ACTIVE_POLL_MS);
});

test("the box says what becomes of a message during a pause, with the time when it is known", () => {
  const paused = state({ mode: "paused", job_kind: "video", expected_end: END });
  const clock = clockText(Date.parse(END));
  assert.match(composerHoldNote(paused), new RegExp(`${clock}.*sẽ chờ và tự gửi`));
  assert.match(composerHoldNote(paused, true), new RegExp(`^Tin nhắn đang chờ.*${clock}`));
  assert.doesNotMatch(composerHoldNote(state({ mode: "paused" }), true), /lúc|null|NaN/);
  assert.match(composerHoldNote(state({ mode: "failed" }), true), /chưa chạy lại được/);
  for (const shared of [state({ mode: "shared" }), null, undefined]) assert.equal(composerHoldNote(shared, true), null);
});

test("pausing, resuming, an unknown end and a failed resume each have their own text", () => {
  assert.match(gpuBanner(state({ mode: "pausing", job_kind: "image_edit" })).text, /Đang tạm dừng model để nhường GPU cho sửa ảnh/);
  assert.match(gpuBanner(state({ mode: "resuming" })).text, /Đang khởi động lại model/);
  assert.match(gpuBanner(state({ mode: "paused" })).text, /một tác vụ GPU.*tới khi tác vụ xong/);
  const failed = gpuBanner(state({ mode: "failed" }));
  assert.equal(failed.tone, "error");
  assert.match(failed.text, /llama-resume core/);
  assert.match(gpuBanner(state({ mode: "failed" }), "unrestricted").text, /llama-resume unrestricted /);
  assert.match(composerPauseNote(state({ mode: "failed" })), /chưa làm được việc này/);
  assert.equal(clockText(NaN), null);
});

test("no text names CORE: the model that pauses may be UNRESTRICTED (ADR-260)", () => {
  const modes = ["pausing", "paused", "resuming", "failed"].map((mode) => state({ mode, expected_end: END }));
  const shown = [
    ...modes.flatMap((value) => [gpuBanner(value, "unrestricted").text, composerHoldNote(value), composerHoldNote(value, true), composerPauseNote(value)]),
    ...Object.values(GPU_ERRORS),
    ...Object.values(STATE_TEXT),
    approvalDialog(null).title,
  ];
  for (const text of shown) assert.doesNotMatch(text, /CORE/);
  // The other texts of the page, without its comments and names in the code.
  for (const file of ["api.js", "app.js", "codes.js", "tools.js", "ui/context_panel.js"]) {
    const source = fs.readFileSync(new URL(`../apps/harness/static/aevra/${file}`, import.meta.url), "utf8");
    for (const line of source.split("\n").filter((row) => !/^\s*(\*|\/[/*])/.test(row))) assert.doesNotMatch(line, /["`][^"`]*\bCORE\b(?!_)[^"`]* [^"`]*["`]/, `${file}: ${line.trim()}`);
  }
});

test("job cards offer review and cancel only where they make sense", () => {
  const card = gpuJobView(normalizeGpuState({ enabled: true, jobs: [{ id: ID, job_kind: "video", state: "awaiting_approval", downtime_minutes: 13, approval_id: OTHER }] }).jobs[0]);
  assert.deepEqual([card.review, card.cancel, card.tone], [true, true, "info"]);
  assert.match(card.line, /khoảng 13 phút/);
  const running = gpuJobView({ id: ID, jobKind: "image", state: "running", code: null, cancelRequested: false });
  assert.deepEqual([running.review, running.cancel], [false, true]);
  const cancelling = gpuJobView({ id: ID, jobKind: "image", state: "running", code: null, cancelRequested: true });
  assert.equal(cancelling.cancel, false);
  assert.match(cancelling.line, /đang hủy/);
  const failed = gpuJobView({ id: ID, jobKind: "video", state: "failed", code: "core_resume_failed", cancelRequested: false });
  assert.equal(failed.tone, "error");
  assert.match(failed.line, /Model không khởi động lại được/);
  for (const finished of ["succeeded", "cancelled", "rejected", "expired"]) {
    const view = gpuJobView({ id: ID, jobKind: "video", state: finished, code: null, cancelRequested: false });
    assert.deepEqual([view.review, view.cancel], [false, false], finished);
  }
});

test("a job that waits for a quiet time says so, can begin now, and is not asked about every two seconds", () => {
  const value = state({ jobs: [{ id: ID, job_kind: "video", state: "queued", quiet: true }] });
  const card = gpuJobView(value.jobs[0]);
  assert.deepEqual([card.line, card.start, card.cancel], ["Đang chờ lúc không ai dùng Aevra (15 phút)", true, true]);
  assert.equal(nextGpuPoll(value), IDLE_POLL_MS);
  const begun = state({ jobs: [{ id: ID, job_kind: "video", state: "running", quiet: true }] });
  assert.deepEqual([gpuJobView(begun.jobs[0]).start, nextGpuPoll(begun)], [false, ACTIVE_POLL_MS]);
});

test("malformed jobs are dropped and the list shows open jobs plus the last finished one", () => {
  const value = normalizeGpuState({
    enabled: true,
    mode: "shared",
    jobs: [
      { id: "x", state: "running" },
      { id: ID, state: "bogus" },
      { id: ID, job_kind: "video", state: "running", approval_id: OTHER },
      { id: OTHER, job_kind: "image", state: "failed", code: "<script>" },
      { id: OTHER, job_kind: "image", state: "succeeded" },
    ],
  });
  assert.equal(value.jobs.length, 3);
  assert.equal(value.jobs[0].approvalId, null);
  assert.equal(value.jobs[1].code, null);
  assert.deepEqual(visibleJobs(value).map((job) => job.state), ["running", "failed"]);
  assert.equal(nextGpuPoll(value), ACTIVE_POLL_MS);
});

test("the approval dialog shows the server's exact card text and remaining time", () => {
  const dialog = approvalDialog({ artifact: "Tác vụ GPU độc quyền: tạo video.", remaining_seconds: 299.7 });
  assert.equal(dialog.title, "Đồng ý tạm dừng model?");
  assert.match(dialog.message, /^Tác vụ GPU độc quyền: tạo video\.\n\nNếu chờ, .*15 phút.*12 giờ.*\n\nThẻ này hết hạn sau 299 giây\.$/);
  assert.match(approvalDialog(null).message, /sau 0 giây\.$/);
  // The last button has the focus: running now stays the usual answer.
  assert.deepEqual(dialog.actions.map((action) => action.value), ["reject", "quiet", "now"]);
});

test("the decision posts exactly the reviewed digest and nonce", async () => {
  const calls = [];
  const client = { get: async (path) => { calls.push(["GET", path]); return { scope_digest: "a".repeat(64), review_nonce: "n".repeat(43), artifact: "x" }; }, post: async (path, body) => { calls.push(["POST", path, body]); return {}; } };
  const job = { id: ID };
  const review = await reviewGpuJob(client, job);
  for (const choice of ["now", "quiet", "reject"]) await decideGpuJob(client, job, review, choice);
  await startGpuJob(client, job);
  await cancelGpuJob(client, job);
  assert.deepEqual(calls, [
    ["GET", `/gpu/jobs/${ID}/review`],
    ["POST", `/gpu/jobs/${ID}/decision`, { decision: "approve", scope_digest: "a".repeat(64), review_nonce: "n".repeat(43) }],
    ["POST", `/gpu/jobs/${ID}/decision`, { decision: "approve", scope_digest: "a".repeat(64), review_nonce: "n".repeat(43), when: "quiet" }],
    ["POST", `/gpu/jobs/${ID}/decision`, { decision: "reject", scope_digest: "a".repeat(64), review_nonce: "n".repeat(43) }],
    ["POST", `/gpu/jobs/${ID}/start`, {}],
    ["POST", `/gpu/jobs/${ID}/cancel`, {}],
  ]);
  assert.throws(() => decideGpuJob(client, job, review, "maybe"));
  assert.throws(() => reviewGpuJob(client, { id: "../x" }));
});

test("unknown and malformed codes fall back to generic text", () => {
  assert.equal(gpuErrorText("something_new"), "Tác vụ GPU không thành công (mã something_new).");
  assert.equal(gpuErrorText("<b>"), "Tác vụ GPU không thành công.");
  assert.equal(gpuErrorText(undefined), "Tác vụ GPU không thành công.");
});

test("every code the job service, its routes and the host broker report has Vietnamese text", () => {
  const codes = new Set([
    ...raised("apps/harness/gpu_jobs.py", /HarnessError\(\s*"([a-z][a-z0-9_]*)"/g),
    ...raised("apps/harness/gpu_jobs.py", /refuse\(\s*row,\s*"([a-z][a-z0-9_]*)"/g),
    ...raised("apps/harness/gpu_jobs.py", /finish\(\s*row,\s*"[a-z]+",\s*"([a-z][a-z0-9_]*)"/g),
    ...raised("apps/harness/gpu_jobs.py", /"failed" if timed_out else "cancelled",\s*"([a-z][a-z0-9_]*)"/g),
    ...raised("apps/harness/gpu_routes.py", /HarnessError\(\s*"([a-z][a-z0-9_]*)"/g),
    ...raised("apps/harness/gpu_broker.py", /return "(measurement_lock_[a-z0-9_]*)"/g),
    ...raised("apps/harness/routes.py", /"\/api\/v1\/harness\/gpu\/jobs[^"]*":\s*"([a-z][a-z0-9_]*)"/g),
    ...raised("scripts/aevra_gpu_broker.py", /BrokerRefused\(\s*"([a-z][a-z0-9_]*)"/g),
    ...raised("scripts/aevra_gpu_broker.py", /outcome = "([a-z][a-z0-9_]*)"/g),
    ...raised("scripts/aevra_gpu_broker.py", /record\(job, "failed", "([a-z][a-z0-9_]*)"/g),
    ...raised("scripts/aevra_gpu_broker.py", /found or "([a-z][a-z0-9_]*)"/g),
    ...raised("src/application/services/gpu_admission.py", /code = "(gpu_[a-z0-9_]*)"/g),
  ]);
  for (const code of ["gpu_job_admission_timeout", "gpu_broker_not_running", "job_kind_unavailable", "core_resume_failed", "gpu_job_memory_floor", "gpu_exclusive_voice_resident", "pause_refused", "measurement_lock_held", "measurement_lock_unverified"]) {
    assert.ok(codes.has(code), code);
  }
  // Generic refusals the store raises keep api.js / codes.js text; project_path_unsupported is CLI-only.
  for (const code of codes) {
    if (code === "cancelled" || code === "project_path_unsupported" || code === "gpu_exclusive_not_held" || code === "gpu_mode_transition_invalid") continue;
    assert.ok(GPU_ERRORS[code], code);
  }
  for (const text of Object.values(GPU_ERRORS)) assert.match(text, /[ăâđêôơư\u1EA0-\u1EF9àáãèéìíòóõùúý]/u);
});

test("the switch refusal for a running GPU job has Vietnamese text in api.js", () => {
  const source = fs.readFileSync(new URL("../apps/harness/static/aevra/api.js", import.meta.url), "utf8");
  assert.match(source, /gpu_job_active: "Đang có tác vụ GPU độc quyền/);
  const routes = fs.readFileSync(new URL("../apps/harness/routes.py", import.meta.url), "utf8");
  assert.match(routes, /stack_switch_refused\("gpu_job_active"/);
});

test("app.js wires the banner, the composer note and the card flow", () => {
  const source = fs.readFileSync(new URL("../apps/harness/static/aevra/app.js", import.meta.url), "utf8");
  assert.match(source, /from "\.\/gpu_jobs\.js"/);
  assert.match(source, /status\?\.gpu\?\.exclusive_jobs === true\) startGpuPoll\(\)/);
  // A pause does not lock the box: a message sent now waits in it.
  assert.match(source, /composer\.setReadOnly\(lock \? lockNote\(lock\) : null\)/);
  assert.match(source, /composer\.setPause\(composerHoldNote\(gpuState\)\)/);
  assert.match(source, /dialogChoice\(approvalDialog\(review\)\) \|\| "reject"/);
  // A failed poll keeps the last state, so a paused CORE never unlocks the composer.
  assert.match(source, /next = gpuState;/);
});
