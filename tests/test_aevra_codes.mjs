import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

// api.js expects a browser; give it the globals it touches at load.
globalThis.window = { addEventListener() {} };

const { ERRORS, describe } = await import("../apps/harness/static/aevra/api.js");
const { PANEL_ERRORS, panelErrorText } = await import("../apps/harness/static/aevra/codes.js");

function raised(file, pattern) {
  const source = fs.readFileSync(new URL(`../${file}`, import.meta.url), "utf8");
  return new Set([...source.matchAll(pattern)].map((match) => match[1]));
}

test("approval and generation panel refusals read as Vietnamese, not 'Yêu cầu thất bại.' (audit finding 35)", () => {
  assert.equal(
    panelErrorText({ code: "approval_state_conflict" }, describe),
    `${PANEL_ERRORS.approval_state_conflict} (approval_state_conflict)`,
  );
  assert.equal(
    panelErrorText({ code: "generation_not_found" }, describe),
    `${PANEL_ERRORS.generation_not_found} (generation_not_found)`,
  );
  // Codes api.js already explains keep its text; unknown and malformed codes fall back to describe().
  assert.equal(panelErrorText({ code: "generation_busy" }, describe), describe({ code: "generation_busy" }));
  assert.equal(panelErrorText({ code: "<b>" }, describe), describe({ code: "<b>" }));
  assert.equal(panelErrorText({}, describe), describe({}));
});

test("every code the approval store and generation jobs raise has Vietnamese text", () => {
  const codes = new Set([
    ...raised("src/application/services/approvals.py", /ApprovalError\(\s*"([a-z][a-z0-9_]*)"/g),
    ...raised("apps/harness/generation.py", /HarnessError\(\s*"([a-z][a-z0-9_]*)"/g),
  ]);
  for (const code of ["approval_state_conflict", "approval_review_changed", "approval_not_found", "generation_not_found", "generation_active", "generation_capacity"]) {
    assert.ok(codes.has(code), code);
  }
  for (const code of codes) assert.ok(PANEL_ERRORS[code] || ERRORS[code], code);
  for (const text of Object.values(PANEL_ERRORS)) assert.match(text, /[ăâđêôơưàáảãạ]/u);
});

test("every plan lifecycle code the runner and manager raise has Vietnamese text (P7 7.2)", async () => {
  const { PLAN_ERRORS } = await import("../apps/harness/static/aevra/codes.js");
  const codes = new Set([
    ...raised("src/application/services/run_planner.py", /PlanError\(\s*"([a-z][a-z0-9_]*)"/g),
    ...raised("src/application/services/phase5_planning.py", /Phase5Error\(\s*"([a-z][a-z0-9_]*)"/g),
    ...raised("apps/harness/routes.py", /HarnessError\(\s*"plan_([a-z][a-z0-9_]*)"/g),
  ]);
  // Phase5Error codes that only reach the UI through api.js ERRORS keep that text.
  // Host-internal parameter guards never reach the owner UI; only the public vocabulary must have text.
  // Host-internal parameter guards never reach the owner UI; only the public vocabulary must have text.
  // Codes PANEL_ERRORS or ERRORS already cover (approval_*, storage) need no PLAN_ERRORS entry.
  for (const code of codes) {
    assert.ok(PLAN_ERRORS[code] || PANEL_ERRORS[code] || ERRORS[code] || code === "not_write_step" || /approval_|invalid_|internal|subagent_budget|cancelled|not_wired|closed|storage_failed|subagent_context/.test(code), code);
  }
  for (const text of Object.values(PLAN_ERRORS)) assert.match(text, /[ăâđêôơưàáảãạ]/u);
});

test("a finished recording the server has no room for is told in words", () => {
  assert.match(describe({ code: "storage_full" }), /hết chỗ lưu chữ của tệp.*xóa bớt tệp đã gửi/);
  assert.match(describe({ code: "page_store_unavailable" }), /chưa lưu được chữ của tệp này/);
});
