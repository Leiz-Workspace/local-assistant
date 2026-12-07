/** Stack switch flow texts and polling (ADR-205); no DOM access, so Node tests can import it. */
import { profileName } from "./profile.js";

export const PROFILES = ["core", "unrestricted"];
// A switch normally takes about a minute. The page stops waiting after 25 minutes; the host
// switcher (TimeoutStartSec 3600) may still be switching or restoring the previous stack then.
export const SWITCH_TIMEOUT_MS = 25 * 60 * 1000;
export const SWITCH_POLL_MS = 2000;
// Neither /healthz nor GET /stack/switch answering for this long probably means nothing runs any
// more. A typical switch keeps the app down for one to two minutes; the guard's limits allow ~14
// minutes (app stop 60 s + llama wait 600 s + app health 180 s) plus up to 15 more for the voice
// manifest, so the texts for this code say the switch may still be in progress.
export const UNREACHABLE_MS = 15 * 60 * 1000;
// The host handler takes request.json within seconds; still queued after this, it is not running.
export const PICKUP_MS = 60 * 1000;
// A failed switch is shown in the Model card only for this long after it finished.
export const RECENT_FAILURE_MS = 30 * 60 * 1000;

// An interrupted switch cleans up the new stack but does not restart the previous one.
const PREVIOUS_MAY_BE_DOWN = "stack trước có thể không còn chạy. Hãy chạy aevra-shell status hoặc aevra stack status trên máy để kiểm tra";
// Neither the page's 25 minute wait nor 15 minutes without an answer ends the host switcher.
const STILL_RUNNING_DETAIL = "việc chuyển stack hoặc khôi phục stack trước có thể vẫn đang chạy trên máy; thông báo trên desktop sẽ báo kết quả cuối cùng";

// Guard exit codes (shared contract) and the words aevra-shell handle-request writes itself.
const EXIT_TEXT = {
  2: "aevra-stack báo sai cách gọi",
  3: "bị từ chối trước khi dừng bất cứ gì (máy không đủ VRAM/RAM, cổng đang bận hoặc còn stack khác); không có gì thay đổi",
  4: "lỗi sau khi stack đã bắt đầu thay đổi; stack trước đã được khởi động lại nếu có thể. Hãy chạy aevra-shell status trên máy để xem stack nào đang chạy",
  130: `quá trình chuyển bị ngắt: stack mới đã được dọn, nhưng ${PREVIOUS_MAY_BE_DOWN}`,
  // A SIGKILL after TimeoutStopSec (finish-request) can come before the guard's cleanup ran.
  interrupted: `bộ chuyển stack trên máy bị dừng giữa chừng (bị tắt hoặc quá thời gian): stack mới đã được dọn nếu guard kịp dọn, nhưng ${PREVIOUS_MAY_BE_DOWN}`,
  docker_unavailable: "Docker không phản hồi trên máy; không có gì thay đổi",
  port_7090_busy: "cổng 7090 đang bị một tiến trình khác giữ, ví dụ aevra-desktop tự chạy backend; không có gì thay đổi",
  config_invalid: "cấu hình của aevra-shell trên máy không hợp lệ; hãy kiểm tra ~/.config/aevra-shell/config và AEVRA_ROOT",
  request_expired: "yêu cầu đã quá cũ (lệch hơn 2 phút) khi bộ chuyển stack trên máy nhận được nên bị từ chối; không có gì thay đổi. Hãy thử chuyển lại",
};

/** The switch state to assume when GET /stack/switch cannot be read. */
export const UNKNOWN_SWITCH = Object.freeze({ available: false, pending: false, state: "idle" });

/**
 * Whether a switch is waiting or running according to GET /stack/switch. A running state the
 * server marks stale (nothing pending, started over 30 minutes ago) is a leftover, not a switch.
 */
export function switchBusy(info) {
  return Boolean(info?.pending || (info?.state === "running" && !info?.stale));
}

/** Whether a page that just loaded should follow this switch: it runs, names its target and is not stale. */
export function resumableSwitch(info) {
  return Boolean(info?.state === "running" && !info.stale && info.id && info.profile);
}

/**
 * Whether the Model card should still show this failed switch: only when the failed target is not
 * the profile that runs now (a later switch may have reached it) and it finished within 30 minutes.
 */
export function recentFailure(info, active, nowMs = Date.now()) {
  if (info?.state !== "failed" || switchBusy(info)) return false;
  if (info.profile && info.profile === active) return false;
  const finished = Date.parse(info.finished_at ?? "");
  if (!Number.isFinite(finished)) return false;
  return Math.abs(nowMs - finished) <= RECENT_FAILURE_MS;
}

/** Whether the owner can ask for `profile` now: the switcher is installed, idle, and it is not the active profile. */
export function canSwitch(info, active, profile) {
  return Boolean(info?.available) && !switchBusy(info) && PROFILES.includes(profile) && profile !== active;
}

/** The confirm dialog for switching from `from` to `to`. */
export function switchConfirm(from, to) {
  const source = profileName(from || "core");
  const target = profileName(to);
  const parts = [
    `Aevra sẽ dừng stack ${source} đang chạy rồi khởi động ${target}.`,
    "Mọi lượt chat hay tác vụ đang chạy sẽ bị ngắt, và mất khoảng 1 phút; trong lúc đó Aevra không trả lời.",
    `Lịch sử chat tách theo profile: hội thoại của ${source} chỉ xem được khi ${target} chạy.`,
  ];
  if (to === "unrestricted") parts.push("UNRESTRICTED là profile thử nghiệm, không có công cụ.");
  return { title: `Chuyển sang ${target}`, message: parts.join(" "), confirmLabel: `Chuyển sang ${target}` };
}

/** Shown while a request waits for aevra-shell: state.json may still describe an earlier switch. */
export const SWITCH_WAITING_TEXT = "Đang chờ aevra-shell nhận yêu cầu chuyển stack…";

/**
 * The Model card's progress line for a busy switch. Only a running state.json names its target;
 * a queued request, or a pending one before state.json says running, shows SWITCH_WAITING_TEXT.
 */
export function switchBusyText(info) {
  if (info?.queued || (info?.pending && info?.state !== "running") || !info?.profile) return SWITCH_WAITING_TEXT;
  return `Đang chuyển sang ${profileName(info.profile)}…`;
}

/** Progress text for the status chip while switching to `to`. */
export function switchProgressText(to, phase) {
  const target = profileName(to);
  if (phase === "restarting") return `Đang chuyển sang ${target} · Aevra đang khởi động lại…`;
  if (phase === "connecting") return `Đang chuyển sang ${target} · đang kết nối lại…`;
  return `Đang chuyển sang ${target}…`;
}

/** Why a switch failed, from state.json's code (aevra-stack exit code or a finite word) or a UI-only code. */
export function switchFailureText(code) {
  if (code === "request_invalid") return "Bộ chuyển stack từ chối yêu cầu không hợp lệ (request_invalid).";
  if (code === "timeout") return `Đã chờ 25 phút mà chuyển stack chưa xong: ${STILL_RUNNING_DETAIL}. Hãy chạy aevra stack status trên máy để xem trạng thái.`;
  if (code === "unreachable") return `Không kết nối được tới Aevra trong 15 phút: ${STILL_RUNNING_DETAIL}. Nếu nó đã thất bại thì có thể không còn stack nào chạy; hãy chạy aevra-shell status trên máy để kiểm tra.`;
  if (code === "not_picked_up") return "Bộ chuyển stack trên máy (aevra-shell / aevra-switch.path) chưa nhận yêu cầu sau 1 phút: có lẽ nó chưa chạy hoặc chưa được cài. Yêu cầu này hết hạn 2 phút sau khi gửi; nếu bộ chuyển bắt đầu chạy trước lúc đó, nó vẫn có thể chuyển stack. Hãy chờ 2 phút, rồi chạy aevra-shell install hoặc systemctl --user status aevra-switch.path trên máy và thử lại.";
  const detail = Object.hasOwn(EXIT_TEXT, code) ? EXIT_TEXT[code] : null;
  const shown = code === null || code === undefined ? "không rõ mã" : `mã ${code}`;
  return `Chuyển stack thất bại${detail ? `: ${detail}` : ""} (${shown}).`;
}

/** The note under the model list or Model card about how profiles are switched. */
export function switchFooter(info) {
  if (info?.available) return "Đổi model cần benchmark và owner duyệt; web không tải model. Mỗi stack chạy một profile; chuyển stack sẽ dừng stack đang chạy rồi khởi động stack kia qua aevra-shell.";
  return "Đổi model cần benchmark và owner duyệt; web không tải model. Mỗi stack chạy một profile. Cài aevra-shell để chuyển stack từ đây, hoặc chạy aevra stack switch <profile> trên máy.";
}

/**
 * Wait until the switch `id` to `target` finishes and the new stack answers.
 * Each round checks `health()` (the web process answers) and `getState()` (GET /stack/switch);
 * once that switch is done, `getProfile()` must name `target`. Errors while the app restarts are
 * expected and only change the phase, but when both checks keep failing for `unreachableMs` the
 * app is gone (code "unreachable"), and a request still queued `pickupMs` after the call was never
 * taken by the host handler (code "not_picked_up"). Resolves {ok: true} or {ok: false, code}.
 */
export async function waitForSwitch({ id, target, health, getState, getProfile, sleep, now, onPhase = () => {}, timeoutMs = SWITCH_TIMEOUT_MS, intervalMs = SWITCH_POLL_MS, unreachableMs = UNREACHABLE_MS, pickupMs = PICKUP_MS }) {
  const started = now();
  const deadline = started + timeoutMs;
  let phase = null;
  // When the current run of rounds with neither /healthz nor the switch GET answering began.
  let downSince = null;
  const show = (next) => {
    if (next !== phase) onPhase((phase = next));
  };
  show("switching");
  while (now() < deadline) {
    await sleep(intervalMs);
    const healthy = await health().catch(() => false);
    const state = await getState().catch(() => null);
    if (!healthy && !state) {
      downSince ??= now();
      if (now() - downSince >= unreachableMs) return { ok: false, code: "unreachable" };
      show("restarting");
      continue;
    }
    downSince = null;
    if (!healthy || !state) {
      show("restarting");
      continue;
    }
    // A stale request (older than the host expiry) can only be this page's own, never taken.
    if ((state.queued === true || (state.stale_request === true && !state.pending)) && now() - started >= pickupMs) return { ok: false, code: "not_picked_up" };
    if (state.id !== id) {
      // A request the switcher refused as invalid leaves a failed state without an id; while a
      // request is still pending, state.json may name an earlier switch.
      if (!state.pending && state.state === "failed" && state.id == null) return { ok: false, code: state.code ?? null };
      show("switching");
      continue;
    }
    if (state.state === "failed") return { ok: false, code: state.code ?? null };
    if (state.state !== "done") {
      show("switching");
      continue;
    }
    show("connecting");
    if ((await getProfile().catch(() => null)) === target) return { ok: true };
  }
  return { ok: false, code: "timeout" };
}
