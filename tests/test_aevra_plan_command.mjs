import assert from "node:assert/strict";
import test from "node:test";

const { PLAN_COMMAND, planCommand, planRunView } = await import("../apps/harness/static/aevra/plan_command.js");

const RUN = "1b4e28ba-2fa1-41d2-883f-0016d3cca427";

const WORDS = {
  planErrors: {
    plan_not_wired: "Máy chủ chưa nối PlanManager.",
    not_found: "Không tìm thấy plan run này.",
    busy: "Plan run khác đang chạy.",
  },
  describe: (error) => `mô tả: ${error.code ?? "?"}`,
};

test("planCommand parses run id and optional pause, nothing else", () => {
  assert.deepEqual(planCommand(`/plan ${RUN}`), { runId: RUN, pause: false });
  assert.deepEqual(planCommand(`/plan ${RUN} pause`), { runId: RUN, pause: true });
  assert.deepEqual(planCommand(`/PLAN ${RUN.toUpperCase()}`), { runId: RUN.toLowerCase(), pause: false });
  assert.equal(planCommand(`/plan ${RUN} extra`), null);
  assert.equal(planCommand("/plan"), null);
  assert.equal(planCommand("/plan "), null);
  assert.equal(planCommand(`/plan ${RUN}\nmore`), null);
  assert.equal(planCommand("/plan not-a-uuid"), null);
  assert.equal(planCommand("hãy /plan giúp"), null);
  assert.equal(planCommand(null), null);
  assert.equal(planCommand(undefined), null);
  assert.ok(Object.isFrozen(PLAN_COMMAND) === false); // a RegExp, exported for reference only
});

test("planRunView speaks Vietnamese for every run state", () => {
  assert.equal(planRunView({ run_id: RUN, status: "complete", completed_steps: 2, total_steps: 2, attempts: 2 }, null, WORDS), `Plan run ${RUN}: hoàn tất, 2/2 bước (2 lượt).`);
  assert.equal(planRunView({ run_id: RUN, status: "ready", completed_steps: 1, total_steps: 3, attempts: 3 }, null, WORDS), `Plan run ${RUN}: chờ chạy tiếp, 1/3 bước (3 lượt).`);
  assert.equal(planRunView({ run_id: RUN, status: "inflight", completed_steps: 0, total_steps: 3, attempts: 1 }, null, WORDS), `Plan run ${RUN}: đang chạy, 0/3 bước (1 lượt).`);
  assert.equal(planRunView({ run_id: RUN, status: "paused", completed_steps: 1, total_steps: 2, attempts: 2 }, null, WORDS), `Plan run ${RUN}: đã tạm dừng, 1/2 bước (2 lượt).`);
  assert.equal(planRunView({ run_id: RUN, status: "failed", completed_steps: 0, total_steps: 2, attempts: 4 }, null, WORDS), `Plan run ${RUN}: đã thất bại, 0/2 bước (4 lượt).`);
  assert.equal(planRunView({ run_id: RUN, status: "uncertain_write", completed_steps: 2, total_steps: 4, attempts: 1 }, null, WORDS), `Plan run ${RUN}: dừng chờ duyệt bước ghi, 2/4 bước (1 lượt).`);
  // An unknown status keeps its raw code visible instead of a wrong Vietnamese claim.
  assert.match(planRunView({ run_id: RUN, status: "mystery", completed_steps: 0, total_steps: 1, attempts: 1 }, null, WORDS), /mystery/);
});

test("planRunView shows the error line through PLAN_ERRORS first", () => {
  assert.equal(planRunView(null, { code: "not_found" }, WORDS), "Không tìm thấy plan run này.");
  assert.equal(planRunView(null, { code: "plan_not_wired" }, WORDS), "Máy chủ chưa nối PlanManager.");
  // Unknown or foreign codes fall back to describe().
  assert.equal(planRunView(null, { code: "run_capacity" }, WORDS), "mô tả: run_capacity");
  assert.equal(planRunView(null, {}, WORDS), "mô tả: ?");
  assert.equal(planRunView(null, null, WORDS), "Không đọc được plan run này.");
  assert.equal(planRunView(null, null, WORDS), "Không đọc được plan run này.");
});

test("planCommand parses /plan start with a version 1 plan and flags anything else", () => {
  const plan = { version: 1, steps: [{ id: "a", tool: "workspace.inventory", arguments: {} }] };
  assert.deepEqual(planCommand(`/plan start ${JSON.stringify(plan)}`), { start: true, plan });
  assert.deepEqual(planCommand("/plan start {nope}"), { start: true, invalid: true });
  assert.deepEqual(planCommand('/plan start {"version":2,"steps":[]}'), { start: true, invalid: true });
  assert.deepEqual(planCommand('/plan start {"version":1}'), { start: true, invalid: true });
  assert.equal(planCommand("/plan start"), null);
});
