/** Stack switch flow texts and polling (ADR-205); no DOM access, so Node tests can import it. */
import { profileName } from "./profile.js";

export const PROFILES = ["core", "unrestricted"];
// A switch normally takes about a minute; the host switcher itself gives up after 25 minutes.
export const SWITCH_TIMEOUT_MS = 25 * 60 * 1000;
export const SWITCH_POLL_MS = 2000;

const EXIT_TEXT = {
  2: "aevra-stack báo sai cách gọi",
  3: "máy không đủ VRAM/RAM, cổng đang bận hoặc còn stack khác; không có gì thay đổi",
  4: "khởi động stack mới thất bại",
  130: "quá trình chuyển bị ngắt",
};

/** The switch state to assume when GET /stack/switch cannot be read. */
export const UNKNOWN_SWITCH = Object.freeze({ available: false, pending: false, state: "idle" });

/** Whether a switch is waiting or running according to GET /stack/switch. */
export function switchBusy(info) {
  return Boolean(info?.pending || info?.state === "running");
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

/** Progress text for the status chip while switching to `to`. */
export function switchProgressText(to, phase) {
  const target = profileName(to);
  if (phase === "restarting") return `Đang chuyển sang ${target} · Aevra đang khởi động lại…`;
  if (phase === "connecting") return `Đang chuyển sang ${target} · đang kết nối lại…`;
  return `Đang chuyển sang ${target}…`;
}

/** Why a switch failed, from state.json's code (aevra-stack exit code or a finite word). */
export function switchFailureText(code) {
  if (code === "request_invalid") return "Bộ chuyển stack từ chối yêu cầu không hợp lệ (request_invalid).";
  if (code === "timeout") return "Quá thời gian chờ chuyển stack; hãy chạy aevra stack status trên máy để xem trạng thái.";
  const detail = EXIT_TEXT[code];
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
 * Each round checks `health()` (the web process answers), then `getState()` (GET /stack/switch);
 * once that switch is done, `getProfile()` must name `target`. Errors while the app restarts are
 * expected and only change the phase. Resolves {ok: true} or {ok: false, code}.
 */
export async function waitForSwitch({ id, target, health, getState, getProfile, sleep, now, onPhase = () => {}, timeoutMs = SWITCH_TIMEOUT_MS, intervalMs = SWITCH_POLL_MS }) {
  const deadline = now() + timeoutMs;
  let phase = null;
  const show = (next) => {
    if (next !== phase) onPhase((phase = next));
  };
  show("switching");
  while (now() < deadline) {
    await sleep(intervalMs);
    if (!(await health().catch(() => false))) {
      show("restarting");
      continue;
    }
    const state = await getState().catch(() => null);
    if (!state) {
      show("restarting");
      continue;
    }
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
