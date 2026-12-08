import assert from "node:assert/strict";
import test from "node:test";
import { DEFAULTS, DEFAULT_PRESET, PRESETS, PRESET_REVISION, sanitize } from "../apps/harness/static/aevra/preferences.js";
import { NO_REASONING_HINT, automaticOpen, createReasoningState, reasoningHint } from "../apps/harness/static/aevra/reasoning.js";

test("defaults use the auto preset and expand reasoning", () => {
  assert.equal(DEFAULT_PRESET, "auto");
  assert.equal(DEFAULTS.preset, "auto");
  assert.equal(DEFAULTS.presetRevision, PRESET_REVISION);
  assert.equal(DEFAULTS.expandReasoning, true);
  assert.ok(PRESETS.some(([key]) => key === DEFAULT_PRESET));
  assert.ok(Object.isFrozen(DEFAULTS));
});

test("empty, missing or malformed preferences fall back to the defaults", () => {
  for (const raw of [{}, null, undefined, "x", 7, []]) {
    assert.deepEqual(sanitize(raw), { ...DEFAULTS });
  }
});

test("expandReasoning is on unless explicitly false", () => {
  assert.equal(sanitize({ expandReasoning: false }).expandReasoning, false);
  for (const value of [true, undefined, null, 0, "false", "no"]) {
    assert.equal(sanitize({ expandReasoning: value }).expandReasoning, true, String(value));
  }
});

test("preferences saved before expandReasoning move from fast to the default once", () => {
  assert.equal(sanitize({ preset: "fast", theme: "dark" }).preset, "auto");
  // A choice saved after the setting existed is kept, including an explicit fast.
  assert.equal(sanitize({ preset: "fast", expandReasoning: true }).preset, "fast");
  assert.equal(sanitize({ preset: "fast", expandReasoning: false }).preset, "fast");
  // Other legacy choices were never an old default, so they stay.
  for (const preset of ["deep", "auto", "unlimited"]) {
    assert.equal(sanitize({ preset }).preset, preset);
  }
});

test("preferences saved before presetRevision move from balanced to auto once", () => {
  assert.equal(sanitize({ preset: "balanced" }).preset, "auto");
  assert.equal(sanitize({ preset: "balanced", expandReasoning: true, theme: "dark" }).preset, "auto");
  // A revision other than the current one is not a choice made since the move.
  for (const presetRevision of [undefined, null, 1, "2", 3]) {
    assert.equal(sanitize({ preset: "balanced", expandReasoning: true, presetRevision }).preset, "auto", String(presetRevision));
  }
  // A balanced chosen after the move carries the revision and is kept.
  assert.equal(sanitize({ preset: "balanced", expandReasoning: true, presetRevision: PRESET_REVISION }).preset, "balanced");
  for (const preset of ["fast", "deep", "unlimited", "auto"]) {
    assert.equal(sanitize({ preset, expandReasoning: true }).preset, preset);
  }
});

test("every sanitized preference carries the current revision", () => {
  for (const raw of [{}, { presetRevision: 1 }, { presetRevision: "x" }, { preset: "deep", presetRevision: 9 }]) {
    assert.equal(sanitize(raw).presetRevision, PRESET_REVISION);
  }
});

test("a balanced chosen after the move survives saving", () => {
  const moved = sanitize({ preset: "balanced", expandReasoning: true });
  assert.equal(moved.preset, "auto");
  const chosen = sanitize({ ...JSON.parse(JSON.stringify(moved)), preset: "balanced" });
  assert.equal(sanitize(JSON.parse(JSON.stringify(chosen))).preset, "balanced");
});

test("a migrated preference round-trips without changing again", () => {
  const once = sanitize({ preset: "fast" });
  const saved = JSON.parse(JSON.stringify(once));
  assert.deepEqual(sanitize(saved), once);
  const chosen = sanitize({ ...saved, preset: "fast" });
  assert.equal(sanitize(JSON.parse(JSON.stringify(chosen))).preset, "fast");
});

test("unknown presets fall back to the default", () => {
  for (const preset of ["FAST", "slow", "", null, 1]) {
    assert.equal(sanitize({ preset, expandReasoning: true }).preset, DEFAULT_PRESET);
  }
});

test("blocks open automatically while streaming or with expandReasoning", () => {
  assert.equal(automaticOpen({ streaming: true, expand: false }), true);
  assert.equal(automaticOpen({ streaming: false, expand: true }), true);
  assert.equal(automaticOpen({ streaming: false, expand: false }), false);
  assert.equal(automaticOpen(), false);
  assert.equal(automaticOpen({ streaming: 1, expand: 0 }), true);
});

test("the final render keeps a block open with expandReasoning on", () => {
  const state = createReasoningState();
  // The streaming render creates the block open; that toggle matches the automatic state.
  state.record("m1", true, automaticOpen({ streaming: true, expand: true }));
  assert.equal(state.isOpen("m1", automaticOpen({ streaming: false, expand: true })), true);
  assert.equal(state.size, 0);
});

test("the final render closes an untouched block with expandReasoning off", () => {
  const state = createReasoningState();
  state.record("m1", true, automaticOpen({ streaming: true, expand: false }));
  assert.equal(state.isOpen("m1", automaticOpen({ streaming: false, expand: false })), false);
});

test("a block the user opened stays open after streaming even with expandReasoning off", () => {
  const state = createReasoningState();
  state.record("m1", true, false);
  assert.equal(state.isOpen("m1", false), true);
  assert.equal(state.isOpen("m1", true), true);
  assert.equal(state.isOpen("m2", false), false);
});

test("a block the user closed stays closed despite streaming or expandReasoning", () => {
  const state = createReasoningState();
  state.record("m1", false, true);
  assert.equal(state.isOpen("m1", automaticOpen({ streaming: true, expand: true })), false);
  assert.equal(state.isOpen("m1", automaticOpen({ streaming: false, expand: true })), false);
});

test("reopening a closed block returns it to the automatic state", () => {
  const state = createReasoningState();
  state.record("m1", false, true);
  state.record("m1", true, true);
  assert.equal(state.size, 0);
  assert.equal(state.isOpen("m1", false), false);
});

test("forget drops a manual choice and leaves other messages alone", () => {
  const state = createReasoningState();
  state.record("m1", false, true);
  state.record("m2", true, false);
  state.forget("m1");
  state.forget("missing");
  assert.equal(state.isOpen("m1", true), true);
  assert.equal(state.isOpen("m2", false), true);
  assert.equal(state.size, 1);
});

function answer(over = {}) {
  return { id: "m2", role: "assistant", content: "Xin chào", reasoning: "", status: "done", context: { preset_selected: "fast" }, ...over };
}

test("a finished fast answer without reasoning shows the hint", () => {
  assert.equal(reasoningHint(answer()), NO_REASONING_HINT);
  assert.match(NO_REASONING_HINT, /Fast/);
  // Auto that resolved to fast is reported by the server as fast too.
  assert.equal(reasoningHint(answer({ status: "stopped" })), NO_REASONING_HINT);
});

test("no hint while streaming, without content, with reasoning or when reasoning is hidden", () => {
  assert.equal(reasoningHint(answer(), { streaming: true }), null);
  assert.equal(reasoningHint(answer({ content: "" })), null);
  assert.equal(reasoningHint(answer({ reasoning: "..." })), null);
  assert.equal(reasoningHint(answer(), { showReasoning: false }), null);
  assert.equal(reasoningHint(null), null);
});

test("no hint for presets with reasoning or without a context event", () => {
  for (const preset of ["balanced", "deep", "unlimited", "auto", undefined]) {
    assert.equal(reasoningHint(answer({ context: { preset_selected: preset } })), null, String(preset));
  }
  assert.equal(reasoningHint(answer({ context: undefined })), null);
  assert.equal(reasoningHint(answer({ context: null })), null);
});
