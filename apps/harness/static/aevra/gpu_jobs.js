/**
 * Exclusive GPU jobs (ADR-228 §5): the CORE-paused banner, the composer note, job cards and the
 * approval flow texts. No DOM access, so Node tests can import it.
 *
 * GET /gpu/state answers {enabled: false} while video and music are both off; the page then
 * shows nothing. A job that pauses CORE starts only after the owner approves its card: the page
 * reads GET /gpu/jobs/{id}/review and posts the exact digest and nonce to /decision.
 */

export const IDLE_POLL_MS = 5000;
export const ACTIVE_POLL_MS = 2000;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const CODE = /^[a-z][a-z0-9_]{0,63}$/;
const MODES = new Set(["shared", "pausing", "paused", "resuming", "failed"]);
const JOB_STATES = new Set(["awaiting_approval", "queued", "pausing", "running", "resuming", "succeeded", "failed", "cancelled", "rejected", "expired"]);
const ACTIVE_STATES = new Set(["queued", "pausing", "running", "resuming"]);
const TERMINAL_STATES = new Set(["succeeded", "failed", "cancelled", "rejected", "expired"]);

export const KIND_LABELS = Object.freeze({
  image: "tạo ảnh",
  image_edit: "sửa ảnh",
  video: "tạo video",
});

export const STATE_TEXT = Object.freeze({
  awaiting_approval: "Chờ bạn đồng ý tạm dừng chat",
  queued: "Đang chờ lượt (chờ lượt chat đang chạy xong)",
  pausing: "Đang tạm dừng model",
  running: "Đang chạy trên GPU",
  resuming: "Đang khởi động lại model",
  succeeded: "Đã xong, model đã chạy lại",
  failed: "Không thành công",
  cancelled: "Đã hủy",
  rejected: "Đã từ chối, không có gì chạy",
  expired: "Thẻ duyệt đã hết hạn, không có gì chạy",
});

/** Vietnamese text for every code the job service, its routes and the host broker report. */
export const GPU_ERRORS = Object.freeze({
  gpu_exclusive_disabled: "Máy chủ chưa bật tác vụ GPU độc quyền (cần bật tạo video hoặc tạo nhạc).",
  gpu_jobs_unavailable: "Dịch vụ tác vụ GPU đang tắt.",
  gpu_job_kind_invalid: "Loại tác vụ GPU không hợp lệ.",
  gpu_job_eta_invalid: "Thời lượng tác vụ GPU phải từ 1 đến 2700 giây.",
  gpu_job_request_invalid: "Yêu cầu tác vụ GPU không hợp lệ.",
  gpu_job_capacity: "Đã có đủ tác vụ GPU đang chờ (cả máy tối đa 1 chạy và 3 chờ, mỗi người tối đa 4). Hãy chờ hoặc hủy bớt.",
  gpu_job_not_found: "Không tìm thấy tác vụ GPU.",
  gpu_job_state_conflict: "Tác vụ GPU không còn ở trạng thái chờ duyệt.",
  approval_unavailable: "Máy chủ không có kho duyệt (chưa cấu hình workspace), nên không chạy tác vụ GPU nào.",
  approval_workspace_not_found: "Không tìm thấy workspace để gắn thẻ duyệt.",
  approval_expired: "Thẻ duyệt đã hết hạn (5 phút); tác vụ không chạy.",
  approval_rejected: "Bạn đã từ chối; tác vụ không chạy.",
  gpu_jobs_closed: "App dừng nên tác vụ bị hủy; model vẫn được khởi động lại trên máy.",
  gpu_job_failed: "Tác vụ GPU lỗi.",
  gpu_job_admission_timeout: "Chờ lượt chat đang chạy quá 2 phút; tác vụ không chạy.",
  core_paused: "Model đang tạm dừng vì việc khác; tác vụ không chạy.",
  gpu_exclusive_held: "Đã có tác vụ GPU độc quyền khác đang chạy.",
  gpu_exclusive_voice_resident: "Giọng nói đang được dùng; hãy tắt giọng nói rồi thử lại.",
  gpu_exclusive_inference_in_flight: "Model đang trả lời; hãy chờ xong rồi thử lại.",
  gpu_exclusive_short_lease_held: "Một tác vụ ảnh đang dùng GPU; hãy chờ xong rồi thử lại.",
  gpu_exclusive_host_paused: "Máy chủ đang báo model tạm dừng; tác vụ không chạy.",
  gpu_admission_quarantined: "Bộ điều phối GPU đã khóa sau một lỗi; cần khởi động lại stack.",
  gpu_exclusive_request_invalid: "Yêu cầu tác vụ GPU không hợp lệ.",
  gpu_broker_unavailable: "Máy chưa cài bộ điều phối GPU (aevra-gpu.path); tác vụ không chạy.",
  gpu_job_dir_failed: "Không tạo được thư mục làm việc của tác vụ.",
  gpu_broker_busy: "Bộ điều phối GPU trên máy đang có yêu cầu khác.",
  gpu_request_failed: "Không ghi được yêu cầu cho bộ điều phối GPU.",
  gpu_broker_not_running: "Bộ điều phối GPU trên máy không nhận yêu cầu trong 1 phút; không có gì thay đổi.",
  gpu_broker_lost: "Bộ điều phối GPU trên máy dừng mà không báo kết quả. Kiểm tra bằng systemctl --user status aevra-gpu.service.",
  gpu_job_never_quiet: "Trong 12 giờ không có lúc nào Aevra rảnh đủ 15 phút, nên video chưa được làm.",
  gpu_job_timeout: "Tác vụ quá thời gian và đã bị dừng.",
  request_invalid: "Bộ điều phối trên máy từ chối yêu cầu không hợp lệ.",
  request_expired: "Yêu cầu quá cũ (lệch hơn 2 phút) khi bộ điều phối nhận; không có gì thay đổi.",
  config_invalid: "Cấu hình worker GPU trên máy (~/.config/aevra/gpu-workers.json) không hợp lệ.",
  job_kind_unavailable: "Máy chưa khai báo worker cho loại tác vụ này; không có gì thay đổi.",
  worker_unavailable: "Không tìm thấy chương trình worker đã khai báo trên máy.",
  job_dir_invalid: "Thư mục làm việc của tác vụ không hợp lệ.",
  deadman_unavailable: "Không đặt được hẹn giờ tự khởi động lại model (systemd-run); model không bị tạm dừng.",
  pause_refused: "Máy chủ từ chối tạm dừng model; không có gì thay đổi.",
  pause_failed: "Tạm dừng model không thành công; model đã được khởi động lại.",
  interrupted: "Bộ điều phối trên máy bị dừng giữa chừng; model đã được khởi động lại nếu kịp.",
  worker_failed: "Worker kết thúc với lỗi.",
  worker_start_failed: "Không khởi động được worker.",
  gpu_job_memory_floor: "RAM trống xuống dưới ngưỡng an toàn nên worker bị dừng.",
  broker_error: "Bộ điều phối trên máy gặp lỗi.",
  core_resume_failed: "Model không khởi động lại được sau tác vụ. Chat vẫn tạm dừng cho tới khi chạy được lại.",
  // Codes llama-pause (scripts/aevra_stack.py) gives for a refused pause.
  measurement_lock_held: "Đang có một lần đo benchmark giữ model; không tạm dừng được.",
  measurement_lock_foreign: "Đang có một lần đo benchmark giữ model; không tạm dừng được.",
  measurement_lock_invalid: "Khóa đo benchmark trên máy không đọc được; không tạm dừng được.",
  // The app's own read-only check before it pauses chat (apps/harness/gpu_broker.py).
  measurement_lock_unverified: "App không kiểm được khóa đo benchmark trên máy; không tạm dừng model.",
  app_gpu_resident: "App đang giữ VRAM (giọng nói hoặc tác vụ ảnh); không tạm dừng được.",
  switch_in_progress: "Đang chuyển stack; không tạm dừng được.",
  core_not_running: "Model không chạy hoặc chưa sẵn sàng; không tạm dừng được.",
  core_already_paused: "Model đã đang tạm dừng.",
  exclusive_jobs_disabled: "common.env chưa bật tạo video hoặc tạo nhạc.",
  app_flag_not_loaded: "App đang chạy chưa nạp cờ tạo video hoặc tạo nhạc; cần down/up stack.",
  foreign_gpu_over_budget: "Một chương trình khác đang dùng nhiều VRAM.",
  gpu_release_unverified: "VRAM chưa được giải phóng; model giữ dừng để không tranh GPU.",
});

/** The text for one code; unknown codes keep a generic sentence plus the code. */
export function gpuErrorText(code) {
  if (typeof code !== "string" || !CODE.test(code)) return "Tác vụ GPU không thành công.";
  return GPU_ERRORS[code] || `Tác vụ GPU không thành công (mã ${code}).`;
}

function kindLabel(kind) {
  return KIND_LABELS[kind] || "một tác vụ GPU";
}

function timeMs(value) {
  const parsed = typeof value === "string" ? Date.parse(value) : NaN;
  return Number.isFinite(parsed) ? parsed : null;
}

function normalizeJob(raw) {
  if (!raw || typeof raw !== "object" || !UUID.test(raw.id ?? "") || !JOB_STATES.has(raw.state)) return null;
  return {
    id: raw.id,
    jobKind: Object.hasOwn(KIND_LABELS, raw.job_kind) ? raw.job_kind : null,
    state: raw.state,
    code: typeof raw.code === "string" && CODE.test(raw.code) ? raw.code : null,
    downtimeMinutes: Number.isInteger(raw.downtime_minutes) && raw.downtime_minutes > 0 ? raw.downtime_minutes : null,
    approvalId: raw.state === "awaiting_approval" && UUID.test(raw.approval_id ?? "") ? raw.approval_id : null,
    cancelRequested: raw.cancel_requested === true,
    // Approved for a time when nobody uses Aevra, and not begun yet.
    quiet: raw.state === "queued" && raw.quiet === true,
  };
}

export const DISABLED = Object.freeze({ enabled: false, mode: "shared", retryAfter: null, expectedEnd: null, jobKind: null, jobState: null, broker: false, approvals: false, jobs: [] });

/** Validate GET /gpu/state; anything malformed reads as disabled. */
export function normalizeGpuState(raw) {
  if (!raw || typeof raw !== "object" || raw.enabled !== true) return DISABLED;
  const mode = MODES.has(raw.mode) ? raw.mode : "paused";
  return {
    enabled: true,
    mode,
    retryAfter: Number.isInteger(raw.retry_after) && raw.retry_after > 0 ? raw.retry_after : null,
    expectedEnd: timeMs(raw.expected_end),
    jobKind: Object.hasOwn(KIND_LABELS, raw.job_kind) ? raw.job_kind : null,
    jobState: JOB_STATES.has(raw.job_state) ? raw.job_state : null,
    broker: raw.broker === true,
    approvals: raw.approvals === true,
    jobs: Array.isArray(raw.jobs) ? raw.jobs.map(normalizeJob).filter(Boolean).slice(0, 8) : [],
  };
}

/** Whether chat and voice are paused now. */
export function corePaused(state) {
  return Boolean(state?.enabled) && state.mode !== "shared";
}

/** "HH:MM" in local time, or null. */
export function clockText(ms) {
  if (!Number.isFinite(ms)) return null;
  const date = new Date(ms);
  return `${String(date.getHours()).padStart(2, "0")}:${String(date.getMinutes()).padStart(2, "0")}`;
}

/** The global banner while CORE is not serving, or null; `profile` is the stack that runs. */
export function gpuBanner(state, profile = "core") {
  if (!corePaused(state)) return null;
  const kind = kindLabel(state.jobKind);
  const back = clockText(state.expectedEnd);
  switch (state.mode) {
    case "pausing":
      return { tone: "info", text: `Đang tạm dừng model để nhường GPU cho ${kind}. Chat và giọng nói tạm dừng.` };
    case "resuming":
      return { tone: "info", text: "Tác vụ GPU đã xong. Đang khởi động lại model; chat sẽ trả lời lại sau ít phút." };
    case "failed":
      return {
        tone: "error",
        text: `Model không khởi động lại được sau tác vụ GPU nên chat vẫn tạm dừng. Trên máy chủ, chạy stacks/bin/aevra-stack llama-resume ${profile} (hoặc down rồi up stack).`,
      };
    default:
      return {
        tone: "info",
        text: back
          ? `GPU đang dùng cho ${kind}. Chat và giọng nói tạm dừng, dự kiến quay lại lúc ${back}.`
          : `GPU đang dùng cho ${kind}. Chat và giọng nói tạm dừng tới khi tác vụ xong.`,
      };
  }
}

/**
 * The composer's note while CORE is paused: what becomes of a message sent now or, with `held`, of
 * the one that already waits. Null while CORE runs.
 */
export function composerHoldNote(state, held = false) {
  if (!corePaused(state)) return null;
  const back = clockText(state.expectedEnd);
  const why = state.mode === "failed" ? "Model chưa chạy lại được sau tác vụ GPU" : `Model đang tạm dừng cho tác vụ GPU${back ? `, dự kiến chạy lại lúc ${back}` : ""}`;
  return held ? `Tin nhắn đang chờ, sẽ tự gửi khi model chạy lại. ${why}.` : `${why}. Tin nhắn bạn gửi bây giờ sẽ chờ và tự gửi khi model chạy lại.`;
}

/** Why an action other than sending a message is refused while CORE is paused, or null. */
export function composerPauseNote(state) {
  if (!corePaused(state)) return null;
  const back = clockText(state.expectedEnd);
  if (state.mode === "failed") return "Model chưa chạy lại sau tác vụ GPU nên chưa làm được việc này.";
  return back ? `Model đang tạm dừng cho tác vụ GPU; hãy thử lại khoảng ${back}.` : "Model đang tạm dừng cho tác vụ GPU; hãy thử lại khi tác vụ xong.";
}

/** One job card: title, status line, tone and which buttons it offers. */
export function gpuJobView(job) {
  const title = `Tác vụ GPU: ${kindLabel(job.jobKind)}`;
  let line = STATE_TEXT[job.state] || job.state;
  if (job.quiet) line = "Đang chờ lúc không ai dùng Aevra (15 phút)";
  if (job.state === "awaiting_approval" && job.downtimeMinutes) line += ` (chat dừng khoảng ${job.downtimeMinutes} phút)`;
  if (job.cancelRequested && ACTIVE_STATES.has(job.state)) line += "; đang hủy";
  if ((job.state === "failed" || job.state === "expired") && job.code) line = `${line}: ${gpuErrorText(job.code)}`;
  const tone = job.state === "failed" ? "error" : job.state === "succeeded" ? "ok" : TERMINAL_STATES.has(job.state) ? "muted" : "info";
  return {
    title,
    line,
    tone,
    review: job.state === "awaiting_approval",
    start: Boolean(job.quiet) && !job.cancelRequested,
    cancel: job.state === "awaiting_approval" || (ACTIVE_STATES.has(job.state) && !job.cancelRequested),
  };
}

/** The cards to show: every open job and the last finished one. */
export function visibleJobs(state) {
  const jobs = state?.jobs || [];
  const open = jobs.filter((job) => !TERMINAL_STATES.has(job.state));
  const last = jobs.find((job) => TERMINAL_STATES.has(job.state));
  return last ? [...open, last] : open;
}

/** Poll faster while anything moves; a job may wait for a quiet time for hours. */
export function nextGpuPoll(state) {
  if (!state?.enabled) return 0;
  const moving = corePaused(state) || state.jobs.some((job) => !TERMINAL_STATES.has(job.state) && !job.quiet);
  return moving ? ACTIVE_POLL_MS : IDLE_POLL_MS;
}

/** The approval dialog for a review from GET /gpu/jobs/{id}/review; its values go to decideGpuJob. */
export function approvalDialog(review) {
  const artifact = typeof review?.artifact === "string" ? review.artifact : "";
  return {
    title: "Đồng ý tạm dừng model?",
    message: `${artifact}\n\nNếu chờ, Aevra bắt đầu khi 15 phút liền không ai dùng, và bỏ sau 12 giờ. Khởi động lại Aevra thì việc đang chờ cũng bị bỏ.\n\nThẻ này hết hạn sau ${Math.max(0, Math.floor(Number(review?.remaining_seconds) || 0))} giây.`,
    actions: [
      { label: "Từ chối", value: "reject" },
      { label: "Đồng ý, chờ lúc không ai dùng", value: "quiet" },
      { label: "Đồng ý, chạy ngay", value: "now", tone: "primary" },
    ],
  };
}

function jobPath(job, suffix = "") {
  if (!UUID.test(job?.id ?? "")) throw new Error("gpu_job_not_found");
  return `/gpu/jobs/${encodeURIComponent(job.id)}${suffix}`;
}

/** Read the exact card the owner decides on. */
export function reviewGpuJob(client, job) {
  return client.get(jobPath(job, "/review"));
}

/** Post the owner's choice ("now", "quiet" or "reject") with the reviewed digest and nonce; nothing else is sent. */
export function decideGpuJob(client, job, review, choice) {
  if (!["now", "quiet", "reject"].includes(choice)) throw new Error("gpu_job_request_invalid");
  const decision = choice === "reject" ? "reject" : "approve";
  return client.post(jobPath(job, "/decision"), { decision, scope_digest: review.scope_digest, review_nonce: review.review_nonce, ...(choice === "quiet" ? { when: "quiet" } : {}) });
}

/** Begin a job that waits for a quiet time now. */
export function startGpuJob(client, job) {
  return client.post(jobPath(job, "/start"), {});
}

export function cancelGpuJob(client, job) {
  return client.post(jobPath(job, "/cancel"), {});
}
