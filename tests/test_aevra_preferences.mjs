import assert from "node:assert/strict";
import test from "node:test";
import { AUTO_COMPACT, AUTO_COMPACT_RATIO, DEFAULTS, DEFAULT_AUTO_COMPACT, sanitize, validAutoCompact } from "../apps/harness/static/aevra/preferences.js";

test("auto-compact options, ratios and the shipped default (ADR-208 §5.1)", () => {
  assert.deepEqual(AUTO_COMPACT, [["auto", "Auto (≈85%)"], ["75", "75%"], ["60", "60%"], ["50", "50%"], ["off", "Off"]]);
  assert.deepEqual({ ...AUTO_COMPACT_RATIO }, { auto: 0.85, "75": 0.75, "60": 0.6, "50": 0.5, off: null });
  assert.ok(Object.isFrozen(AUTO_COMPACT_RATIO));
  // Auto by owner decision on 2026-12-10 (ADR-208 Amendment 1).
  assert.equal(DEFAULT_AUTO_COMPACT, "auto");
  assert.equal(DEFAULTS.autoCompact, "auto");
  assert.equal(DEFAULTS.autoCompactChosen, false);
  for (const [value] of AUTO_COMPACT) assert.equal(validAutoCompact(value), true);
  for (const value of ["", "85", "AUTO", null, undefined, 75, "off "]) assert.equal(validAutoCompact(value), false);
});

test("a stored threshold is kept only when the owner chose it", () => {
  assert.deepEqual([sanitize({}).autoCompact, sanitize({}).autoCompactChosen], ["auto", false]);
  assert.deepEqual([sanitize({ autoCompact: "60" }).autoCompact, sanitize({ autoCompact: "60" }).autoCompactChosen], ["auto", false]);
  const chosen = sanitize({ autoCompact: "60", autoCompactChosen: true });
  assert.deepEqual([chosen.autoCompact, chosen.autoCompactChosen], ["60", true]);
  // A chosen value that is not an option falls back to the default and counts as not chosen.
  const broken = sanitize({ autoCompact: "33", autoCompactChosen: true });
  assert.deepEqual([broken.autoCompact, broken.autoCompactChosen], ["auto", false]);
  assert.equal(sanitize({ autoCompact: "60", autoCompactChosen: "yes" }).autoCompactChosen, false);
  assert.equal(sanitize(null).autoCompact, "auto");
});

test("the shipped flip to auto reaches everyone who never chose, and nobody who did", () => {
  // Preferences saved while the default was "off" carry autoCompact "off" with no choice.
  assert.deepEqual([sanitize({ autoCompact: "off", autoCompactChosen: false }).autoCompact, sanitize({ autoCompact: "off" }).autoCompactChosen], ["auto", false]);
  assert.equal(sanitize({ autoCompact: "off", autoCompactChosen: true }).autoCompact, "off");
  assert.equal(sanitize({ autoCompact: "60", autoCompactChosen: true }).autoCompact, "60");
  // A rollback of the default reaches the same people the other way.
  assert.equal(sanitize({ autoCompact: "auto", autoCompactChosen: false }, { autoCompactDefault: "off" }).autoCompact, "off");
  assert.equal(sanitize({ autoCompact: "auto", autoCompactChosen: true }, { autoCompactDefault: "off" }).autoCompact, "auto");
  const flipped = { autoCompactDefault: "auto" };
  assert.equal(sanitize({}, flipped).autoCompact, "auto");
  // Saved before the flip with the old default but never chosen: follows the new default.
  assert.equal(sanitize({ autoCompact: "off", autoCompactChosen: false }, flipped).autoCompact, "auto");
  // Explicitly chose Off before the flip: stays Off.
  assert.equal(sanitize({ autoCompact: "off", autoCompactChosen: true }, flipped).autoCompact, "off");
  assert.equal(sanitize({ autoCompact: "50", autoCompactChosen: true }, flipped).autoCompact, "50");
  // A round trip through sanitize keeps the choice.
  const saved = sanitize({ ...sanitize({}), autoCompact: "75", autoCompactChosen: true });
  assert.deepEqual([sanitize(saved).autoCompact, sanitize(saved).autoCompactChosen], ["75", true]);
});

test("the other preferences are unchanged by the auto-compact fields", () => {
  const value = sanitize({ history: "token-budget", strategy: "strict", autoCompact: "auto", autoCompactChosen: true });
  // A history policy saved before it left the settings is dropped, so it cannot act unseen.
  assert.equal("history" in value, false);
  assert.equal(value.strategy, "strict");
  assert.equal(value.preset, "auto");
});
