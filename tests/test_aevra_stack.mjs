import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";
import {
  SWITCH_BUSY_TEXT,
  SWITCH_READY_TEXT,
  SWITCH_TEXT,
  modelNote,
} from "../apps/harness/static/aevra/profile.js";
import {
  PICKUP_MS,
  RECENT_FAILURE_MS,
  SWITCH_TIMEOUT_MS,
  SWITCH_WAITING_TEXT,
  UNKNOWN_SWITCH,
  UNREACHABLE_MS,
  canSwitch,
  recentFailure,
  resumableSwitch,
  switchBusy,
  switchBusyText,
  switchConfirm,
  switchFailureText,
  switchFooter,
  switchProgressText,
  waitForSwitch,
} from "../apps/harness/static/aevra/stack.js";

const ID = "6f1c2f0e-3a0b-4b8e-9a51-0e5f4f2f9a10";
const idle = { available: true, pending: false, state: "idle" };

test("the other profile is switchable only with an idle installed switcher", () => {
  assert.equal(canSwitch(idle, "core", "unrestricted"), true);
  assert.equal(canSwitch(idle, "unrestricted", "core"), true);
  assert.equal(canSwitch(idle, "core", "core"), false);
  assert.equal(canSwitch(idle, "core", null), false);
  assert.equal(canSwitch(idle, "core", "other"), false);
  assert.equal(canSwitch(UNKNOWN_SWITCH, "core", "unrestricted"), false);
  assert.equal(canSwitch(null, "core", "unrestricted"), false);
  assert.equal(canSwitch({ ...idle, pending: true }, "core", "unrestricted"), false);
  assert.equal(canSwitch({ ...idle, state: "running" }, "core", "unrestricted"), false);
  assert.equal(canSwitch({ ...idle, state: "failed", code: 3 }, "core", "unrestricted"), true);
  assert.equal(switchBusy({ state: "done" }), false);
});

test("model notes keep today's disabled text without the switcher", () => {
  const other = { profile: "unrestricted", selectable: false };
  assert.equal(modelNote(other, "core"), SWITCH_TEXT);
  assert.equal(modelNote(other, "core", UNKNOWN_SWITCH), SWITCH_TEXT);
  assert.match(SWITCH_TEXT, /aevra-shell/);
  assert.equal(modelNote(other, "core", idle), SWITCH_READY_TEXT);
  assert.equal(modelNote(other, "core", { ...idle, pending: true }), SWITCH_BUSY_TEXT);
  assert.equal(modelNote({ profile: "core", selectable: true }, "core", idle), "");
});

test("the confirm dialog explains stop, interruption, time and per-profile history", () => {
  const toUnrestricted = switchConfirm("core", "unrestricted");
  assert.equal(toUnrestricted.title, "Chuyển sang UNRESTRICTED");
  assert.match(toUnrestricted.message, /dừng stack CORE/);
  assert.match(toUnrestricted.message, /bị ngắt/);
  assert.match(toUnrestricted.message, /khoảng 1 phút/);
  assert.match(toUnrestricted.message, /Lịch sử chat tách theo profile/);
  assert.match(toUnrestricted.message, /UNRESTRICTED là profile thử nghiệm, không có công cụ/);
  const toCore = switchConfirm("unrestricted", "core");
  assert.match(toCore.message, /dừng stack UNRESTRICTED/);
  assert.doesNotMatch(toCore.message, /thử nghiệm/);
  assert.equal(toCore.confirmLabel, "Chuyển sang CORE");
});

test("failure texts name the guard's exit code", () => {
  assert.match(switchFailureText(3), /từ chối trước khi dừng bất cứ gì/);
  assert.match(switchFailureText(3), /không có gì thay đổi \(mã 3\)/);
  assert.match(switchFailureText(4), /sau khi stack đã bắt đầu thay đổi/);
  assert.match(switchFailureText(4), /khởi động lại nếu có thể/);
  assert.match(switchFailureText(4), /aevra-shell status.*\(mã 4\)/);
  assert.match(switchFailureText(130), /bị ngắt/);
  assert.match(switchFailureText("interrupted"), /bị dừng giữa chừng/);
  assert.match(switchFailureText("interrupted"), /\(mã interrupted\)\.$/);
  assert.match(switchFailureText(130), /\(mã 130\)\.$/);
  assert.match(switchFailureText("config_invalid"), /~\/\.config\/aevra-shell\/config/);
  assert.match(switchFailureText("config_invalid"), /AEVRA_ROOT.*\(mã config_invalid\)/);
  assert.match(switchFailureText(99), /\(mã 99\)/);
  assert.match(switchFailureText(null), /không rõ mã/);
  assert.match(switchFailureText("request_invalid"), /request_invalid/);
  assert.match(switchFailureText("timeout"), /aevra stack status/);
  // Names inherited from Object.prototype are not exit texts.
  assert.equal(switchFailureText("constructor"), "Chuyển stack thất bại (mã constructor).");
});

test("an interrupted switch cleaned up the new stack but never claims the previous one runs", () => {
  for (const code of [130, "interrupted"]) {
    const text = switchFailureText(code);
    assert.match(text, /stack mới đã được dọn/);
    assert.match(text, /stack trước có thể không còn chạy/);
    assert.match(text, /aevra-shell status/);
    assert.match(text, /aevra stack status/);
    assert.doesNotMatch(text, /hoàn tác/);
  }
});

test("docker and port 7090 refusals say nothing changed", () => {
  const docker = switchFailureText("docker_unavailable");
  assert.match(docker, /Docker không phản hồi trên máy; không có gì thay đổi \(mã docker_unavailable\)\.$/);
  const port = switchFailureText("port_7090_busy");
  assert.match(port, /cổng 7090 đang bị một tiến trình khác giữ/);
  assert.match(port, /aevra-desktop tự chạy backend/);
  assert.match(port, /không có gì thay đổi \(mã port_7090_busy\)\.$/);
});

test("unreachable and timeout say the host may still be switching or restoring", () => {
  for (const code of ["unreachable", "timeout"]) {
    const text = switchFailureText(code);
    assert.match(text, /chuyển stack hoặc khôi phục stack trước có thể vẫn đang chạy/);
    assert.match(text, /thông báo trên desktop sẽ báo kết quả cuối cùng/);
  }
  assert.match(switchFailureText("timeout"), /Đã chờ 25 phút/);
  assert.match(switchFailureText("timeout"), /aevra stack status/);
});

test("the Model card names a target only for a running state", () => {
  const done = { available: true, state: "done", id: ID, profile: "core" };
  // A request for UNRESTRICTED waits while state.json still describes the earlier switch to CORE.
  for (const info of [
    { ...done, pending: true, queued: true },
    { ...done, pending: true, queued: false },
    { ...done, state: "failed", code: 3, pending: true, queued: false },
    { ...done, state: "running", pending: true, queued: true },
  ]) {
    assert.equal(switchBusy(info), true);
    assert.equal(switchBusyText(info), SWITCH_WAITING_TEXT);
    assert.doesNotMatch(switchBusyText(info), /CORE/);
  }
  assert.equal(SWITCH_WAITING_TEXT, "Đang chờ aevra-shell nhận yêu cầu chuyển stack…");
  const running = { ...done, state: "running", profile: "unrestricted" };
  assert.equal(switchBusyText({ ...running, pending: true, queued: false }), "Đang chuyển sang UNRESTRICTED…");
  assert.equal(switchBusyText({ ...running, pending: false, queued: false }), "Đang chuyển sang UNRESTRICTED…");
  assert.equal(switchBusyText({ pending: true, state: "idle" }), SWITCH_WAITING_TEXT);
});

test("the Settings model status busy line comes from switchBusyText", () => {
  const views = fs.readFileSync(new URL("../apps/harness/static/aevra/ui/status_views.js", import.meta.url), "utf8");
  const line = views.split("\n").find((row) => row.includes("if (switchBusy(info))"));
  assert.ok(line);
  assert.match(line, /text: switchBusyText\(info\)/);
  assert.doesNotMatch(line, /info\.profile/);
  // The stack switch no longer lives in the workspace panels.
  const panels = fs.readFileSync(new URL("../apps/harness/static/aevra/ui/panels.js", import.meta.url), "utf8");
  assert.doesNotMatch(panels, /switchBusy|stack-switch/);
});

test("UI-only failure texts tell the owner what to run on the machine", () => {
  const unreachable = switchFailureText("unreachable");
  assert.match(unreachable, /Không kết nối được tới Aevra/);
  assert.match(unreachable, /Nếu nó đã thất bại thì có thể không còn stack nào chạy/);
  assert.match(unreachable, /aevra-shell status/);
  assert.match(unreachable, /thông báo trên desktop/);
  assert.doesNotMatch(unreachable, /có lẽ đã thất bại/);
  const lost = switchFailureText("not_picked_up");
  assert.match(lost, /aevra-shell \/ aevra-switch\.path/);
  assert.match(lost, /chưa chạy hoặc chưa được cài/);
  assert.match(lost, /aevra-shell install/);
  assert.match(lost, /systemctl --user status aevra-switch\.path/);
  // The UI leaves its request behind; it may still run until it expires, so wait before installing.
  assert.match(lost, /hết hạn 2 phút sau khi gửi/);
  assert.match(lost, /vẫn có thể chuyển stack/);
  assert.match(lost, /Hãy chờ 2 phút/);
  assert.match(unreachable, /trong 15 phút/);
});

test("an expired request says nothing changed and to try again", () => {
  const expired = switchFailureText("request_expired");
  assert.match(expired, /quá cũ/);
  assert.match(expired, /không có gì thay đổi/);
  assert.match(expired, /thử chuyển lại/);
  assert.match(expired, /\(mã request_expired\)\.$/);
});

test("a stale request.json neither blocks the switch nor reads as busy", () => {
  // The GET reports a request.json older than 120 s as stale_request, never as pending or queued.
  const stale = { available: true, pending: false, queued: false, stale_request: true, state: "idle" };
  assert.equal(switchBusy(stale), false);
  assert.equal(canSwitch(stale, "core", "unrestricted"), true);
  const other = { profile: "unrestricted", selectable: false };
  assert.equal(modelNote(other, "core", stale), SWITCH_READY_TEXT);
  // A stale request next to processing.json: the handler works, so it stays busy.
  assert.equal(switchBusy({ ...stale, pending: true }), true);
  assert.equal(canSwitch({ ...stale, pending: true }, "core", "unrestricted"), false);
});

test("a stale running state is neither busy nor resumed", () => {
  const running = { available: true, pending: false, state: "running", id: ID, profile: "unrestricted" };
  assert.equal(switchBusy(running), true);
  assert.equal(resumableSwitch(running), true);
  assert.equal(switchBusy({ ...running, stale: true }), false);
  assert.equal(resumableSwitch({ ...running, stale: true }), false);
  assert.equal(canSwitch({ ...running, stale: true }, "core", "unrestricted"), true);
  assert.equal(switchBusy({ ...running, stale: true, pending: true }), true);
  assert.equal(resumableSwitch({ ...running, id: null }), false);
  assert.equal(resumableSwitch({ ...running, state: "done" }), false);
  assert.equal(resumableSwitch(null), false);
});

test("the Model card shows only a recent failure whose target is not active", () => {
  const now = Date.parse("2026-12-07T12:00:00Z");
  const failed = { available: true, pending: false, state: "failed", profile: "unrestricted", code: 4, finished_at: "2026-12-07T11:50:00Z" };
  assert.equal(recentFailure(failed, "core", now), true);
  // A later CLI switch made the failed target active: nothing to report.
  assert.equal(recentFailure(failed, "unrestricted", now), false);
  assert.equal(recentFailure({ ...failed, finished_at: "2026-12-07T11:30:00Z" }, "core", now), true);
  assert.equal(recentFailure({ ...failed, finished_at: "2026-12-07T11:29:59Z" }, "core", now), false);
  assert.equal(recentFailure({ ...failed, finished_at: null }, "core", now), false);
  assert.equal(recentFailure({ ...failed, finished_at: "yesterday" }, "core", now), false);
  // A refused request names no profile; it still shows while recent.
  assert.equal(recentFailure({ ...failed, profile: null, code: "request_invalid" }, "core", now), true);
  assert.equal(recentFailure({ ...failed, state: "done" }, "core", now), false);
  assert.equal(recentFailure({ ...failed, pending: true }, "core", now), false);
  assert.equal(recentFailure(null, "core", now), false);
  assert.equal(RECENT_FAILURE_MS, 30 * 60 * 1000);
});

test("progress and footer texts", () => {
  assert.equal(switchProgressText("core"), "Đang chuyển sang CORE…");
  assert.match(switchProgressText("unrestricted", "restarting"), /khởi động lại/);
  assert.match(switchProgressText("unrestricted", "connecting"), /kết nối lại/);
  assert.match(switchFooter(idle), /qua aevra-shell/);
  assert.match(switchFooter(UNKNOWN_SWITCH), /Cài aevra-shell/);
});

/** Drive waitForSwitch with a fake clock and scripted answers. */
function harness(rounds, { timeoutMs = 60000, unreachableMs, pickupMs } = {}) {
  let clock = 0;
  let round = -1;
  const phases = [];
  const calls = { health: 0, state: 0, profile: 0 };
  const current = () => rounds[Math.min(round, rounds.length - 1)];
  const answer = (value) => (value instanceof Error ? Promise.reject(value) : Promise.resolve(value));
  const run = waitForSwitch({
    id: ID,
    target: "unrestricted",
    timeoutMs,
    ...(unreachableMs === undefined ? {} : { unreachableMs }),
    ...(pickupMs === undefined ? {} : { pickupMs }),
    intervalMs: 1000,
    now: () => clock,
    sleep: async (ms) => {
      clock += ms;
      round += 1;
    },
    health: () => { calls.health += 1; return answer(current().health); },
    getState: () => { calls.state += 1; return answer(current().state); },
    getProfile: () => { calls.profile += 1; return answer(current().profile); },
    onPhase: (phase) => phases.push(phase),
  });
  return { run, phases, calls, clock: () => clock };
}

const down = new Error("network_unavailable");

test("a switch that restarts the app and comes back on the target reconnects", async () => {
  const { run, phases } = harness([
    { health: true, state: { pending: true, state: "done", id: "old" } },
    { health: true, state: { pending: false, state: "running", id: ID } },
    { health: down },
    { health: false },
    { health: true, state: down },
    { health: true, state: { pending: false, state: "done", id: ID, code: 0 }, profile: "core" },
    { health: true, state: { pending: false, state: "done", id: ID, code: 0 }, profile: "unrestricted" },
  ]);
  assert.deepEqual(await run, { ok: true });
  assert.deepEqual(phases, ["switching", "restarting", "connecting"]);
});

test("a failed switch reports the guard's code", async () => {
  const { run } = harness([
    { health: true, state: { pending: false, state: "running", id: ID } },
    { health: true, state: { pending: false, state: "failed", id: ID, code: 3 } },
  ]);
  assert.deepEqual(await run, { ok: false, code: 3 });
});

test("a request the switcher refused as invalid ends the wait", async () => {
  const { run } = harness([
    { health: true, state: { pending: true, state: "done", id: "old" } },
    { health: true, state: { pending: false, state: "failed", id: null, code: "request_invalid" } },
  ]);
  assert.deepEqual(await run, { ok: false, code: "request_invalid" });
});

test("an earlier failure is ignored while our request is still pending", async () => {
  const { run, calls } = harness([
    { health: true, state: { pending: true, state: "failed", id: null, code: "request_invalid" } },
    { health: true, state: { pending: false, state: "done", id: ID }, profile: "unrestricted" },
  ]);
  assert.deepEqual(await run, { ok: true });
  assert.equal(calls.state, 2);
});

test("a switch that never finishes times out", async () => {
  const { run } = harness([{ health: down }], { timeoutMs: 5000 });
  assert.deepEqual(await run, { ok: false, code: "timeout" });
});

test("the defaults give up after 15 minutes unreachable and 1 minute not picked up", () => {
  assert.equal(UNREACHABLE_MS, 15 * 60 * 1000);
  // Above the guard's own budget for a good switch (60 + 600 + 180 s), below the 25 minute timeout.
  assert.ok(UNREACHABLE_MS > (60 + 600 + 180) * 1000);
  assert.ok(UNREACHABLE_MS < SWITCH_TIMEOUT_MS);
  assert.equal(PICKUP_MS, 60 * 1000);
});

test("an app that never comes back is reported unreachable after 15 minutes, not 25", async () => {
  const { run, phases, clock } = harness([{ health: down, state: down }], { timeoutMs: 25 * 60 * 1000 });
  assert.deepEqual(await run, { ok: false, code: "unreachable" });
  // The first failing round is at 1 s; fifteen minutes later the wait ends.
  assert.equal(clock(), 1000 + UNREACHABLE_MS);
  assert.deepEqual(phases, ["switching", "restarting"]);
});

test("any answer resets the unreachable count", async () => {
  const rounds = [];
  // 5 failing rounds, one round where only the switch GET answers, then 5 failing rounds again.
  for (let index = 0; index < 5; index += 1) rounds.push({ health: down, state: down });
  rounds.push({ health: false, state: { pending: false, state: "running", id: ID } });
  for (let index = 0; index < 5; index += 1) rounds.push({ health: down, state: down });
  rounds.push({ health: true, state: { pending: false, state: "done", id: ID }, profile: "unrestricted" });
  const { run } = harness(rounds, { unreachableMs: 5000 });
  assert.deepEqual(await run, { ok: true });
});

test("the unreachable boundary is inclusive and counts only rounds where both checks fail", async () => {
  // health fails but the GET answers: never unreachable, so the plain timeout applies.
  const half = harness([{ health: down, state: { pending: false, state: "running", id: ID } }], { timeoutMs: 20000, unreachableMs: 5000 });
  assert.deepEqual(await half.run, { ok: false, code: "timeout" });
  const exact = harness([{ health: down, state: down }], { timeoutMs: 20000, unreachableMs: 5000 });
  assert.deepEqual(await exact.run, { ok: false, code: "unreachable" });
  assert.equal(exact.clock(), 6000);
});

test("a request the host handler never takes is reported after 60 s", async () => {
  const { run, clock } = harness([{ health: true, state: { pending: true, queued: true, state: "idle" } }], { timeoutMs: 25 * 60 * 1000 });
  assert.deepEqual(await run, { ok: false, code: "not_picked_up" });
  assert.equal(clock(), PICKUP_MS);
});

test("a request that turned stale while no poll answered is reported as not picked up", async () => {
  const rounds = [];
  for (let index = 0; index < 70; index += 1) rounds.push({ health: down, state: down });
  rounds.push({ health: true, state: { pending: false, queued: false, stale_request: true, state: "done", id: "older" } });
  const { run } = harness(rounds, { timeoutMs: 25 * 60 * 1000 });
  assert.deepEqual(await run, { ok: false, code: "not_picked_up" });
});

test("a stale request is not reported before 60 s, nor while processing.json exists", async () => {
  const early = harness([{ health: true, state: { pending: false, stale_request: true, state: "idle" } }], { timeoutMs: 30000 });
  assert.deepEqual(await early.run, { ok: false, code: "timeout" });
  const busy = harness([{ health: true, state: { pending: true, queued: false, stale_request: true, state: "running", id: ID } }], { timeoutMs: 90000 });
  assert.deepEqual(await busy.run, { ok: false, code: "timeout" });
});

test("a request taken just before 60 s is followed to the end", async () => {
  const rounds = [];
  for (let index = 0; index < 59; index += 1) rounds.push({ health: true, state: { pending: true, queued: true, state: "idle" } });
  rounds.push({ health: true, state: { pending: true, queued: false, state: "running", id: ID } });
  rounds.push({ health: true, state: { pending: false, queued: false, state: "done", id: ID }, profile: "unrestricted" });
  const { run } = harness(rounds, { timeoutMs: 25 * 60 * 1000 });
  assert.deepEqual(await run, { ok: true });
});

test("an interrupted handler's failure ends the wait with its word", async () => {
  const { run } = harness([
    { health: true, state: { pending: true, queued: false, state: "running", id: ID } },
    { health: true, state: { pending: false, queued: false, state: "failed", id: ID, code: "interrupted" } },
  ]);
  assert.deepEqual(await run, { ok: false, code: "interrupted" });
});
