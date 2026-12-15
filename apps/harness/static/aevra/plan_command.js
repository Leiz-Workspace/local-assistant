/**
 * The /plan composer command (P7 7.2): parse the draft, then shape the run status or pause result
 * as Vietnamese lines. No DOM and no network; app.js supplies the API calls.
 */

export const PLAN_COMMAND = /^\/plan\s+([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:\s+(pause))?$/i;

export const PLAN_START = /^\/plan\s+start\s+(\{[\s\S]*\})$/i;

/** The command words of a /plan draft, or null for every other text. The run id normalizes lowercase. */
export function planCommand(text) {
  if (typeof text !== "string") return null;
  const started = PLAN_START.exec(text.trim());
  if (started) {
    try {
      const plan = JSON.parse(started[1]);
      if (plan && typeof plan === "object" && !Array.isArray(plan) && plan.version === 1 && Array.isArray(plan.steps)) return { start: true, plan };
    } catch {
      // Falls through to the invalid_plan answer below.
    }
    return { start: true, invalid: true };
  }
  const match = PLAN_COMMAND.exec(text.trim());
  if (!match) return null;
  return { runId: match[1].toLowerCase(), pause: match[2] === "pause" };
}

/** The Vietnamese status line of one plan run, or an error line through PLAN_ERRORS. */
export function planRunView(status, error = null, { planErrors, describe }) {
  if (error) return planErrors[error.code] || describe(error);
  if (!status || typeof status !== "object") return "Không đọc được plan run này.";
  const words = {
    complete: "hoàn tất",
    ready: "chờ chạy tiếp",
    inflight: "đang chạy",
    paused: "đã tạm dừng",
    failed: "đã thất bại",
    uncertain_write: "dừng chờ duyệt bước ghi",
  };
  const state = words[status.status] || status.status;
  return `Plan run ${status.run_id}: ${state}, ${status.completed_steps}/${status.total_steps} bước (${status.attempts} lượt).`;
}
