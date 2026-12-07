import assert from "node:assert/strict";
import test from "node:test";
import {
  SWITCH_BUSY_TEXT,
  SWITCH_READY_TEXT,
  SWITCH_TEXT,
  modelNote,
} from "../apps/harness/static/aevra/profile.js";
import {
  UNKNOWN_SWITCH,
  canSwitch,
  switchBusy,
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
  assert.match(switchFailureText(3), /không có gì thay đổi \(mã 3\)/);
  assert.match(switchFailureText(4), /thất bại \(mã 4\)|khởi động stack mới thất bại \(mã 4\)/);
  assert.match(switchFailureText(99), /\(mã 99\)/);
  assert.match(switchFailureText(null), /không rõ mã/);
  assert.match(switchFailureText("request_invalid"), /request_invalid/);
  assert.match(switchFailureText("timeout"), /aevra stack status/);
});

test("progress and footer texts", () => {
  assert.equal(switchProgressText("core"), "Đang chuyển sang CORE…");
  assert.match(switchProgressText("unrestricted", "restarting"), /khởi động lại/);
  assert.match(switchProgressText("unrestricted", "connecting"), /kết nối lại/);
  assert.match(switchFooter(idle), /qua aevra-shell/);
  assert.match(switchFooter(UNKNOWN_SWITCH), /Cài aevra-shell/);
});

/** Drive waitForSwitch with a fake clock and scripted answers. */
function harness(rounds, { timeoutMs = 60000 } = {}) {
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
  return { run, phases, calls };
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
