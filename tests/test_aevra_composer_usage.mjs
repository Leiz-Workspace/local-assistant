import assert from "node:assert/strict";
import test from "node:test";

import { byTag, find } from "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const { createComposer, largestCategories, ringLevel, usageRing } = await import(`${AEVRA}/ui/composer.js`);

function usage(over = {}) {
  return {
    exact: true, input_tokens: 12000, input_limit: 24000, context_size: 32768,
    auto_compact: { value: "auto", ratio: 0.85, trigger_tokens: 20400 },
    categories: [
      { id: "system", tokens: 1800, in_request: true },
      { id: "instructions", tokens: 200, in_request: true },
      { id: "memory", tokens: 600, in_request: true },
      { id: "skills", tokens: 0, in_request: true },
      { id: "tools", tokens: null, in_request: false },
      { id: "summary", tokens: 1900, in_request: true },
      { id: "messages", tokens: 7300, in_request: true },
      { id: "evidence", tokens: 200, in_request: true },
      { id: "mcp", tokens: null, in_request: false, available: false },
    ],
    ...over,
  };
}

test("the ring level warns at the trigger ratio (else 80%) and is critical from 95%", () => {
  assert.equal(ringLevel(79), "normal");
  assert.equal(ringLevel(80), "warning");
  assert.equal(ringLevel(94, 0.85), "warning");
  assert.equal(ringLevel(84, 0.85), "normal");
  assert.equal(ringLevel(85, 0.85), "warning");
  assert.equal(ringLevel(50, 0.5), "warning");
  assert.equal(ringLevel(49, 0.5), "normal");
  assert.equal(ringLevel(95, 0.5), "critical");
  assert.equal(ringLevel(120), "critical");
});

test("usageRing adds the last answer and the draft to the server's input", () => {
  assert.deepEqual(usageRing(usage(), { completionTokens: 600, draftTokens: 120 }), { used: 12720, limit: 24000, percent: 53, level: "normal" });
  assert.equal(usageRing(usage({ input_tokens: 20400 })).level, "warning");
  assert.equal(usageRing(usage({ input_tokens: 22800 })).level, "critical");
  // Off: 80% is the warning line.
  assert.equal(usageRing(usage({ input_tokens: 19200, auto_compact: { value: "off", ratio: null, trigger_tokens: null } })).level, "warning");
  // A missing limit never divides by zero.
  assert.equal(usageRing({ input_tokens: 5 }).percent, 0);
});

test("largestCategories keeps the five largest in-request categories", () => {
  assert.deepEqual(largestCategories(usage()).map((row) => row.id), ["messages", "summary", "system", "memory", "instructions"]);
  assert.equal(largestCategories(usage())[0].label, "Tin nhắn (Messages)");
  assert.deepEqual(largestCategories(usage({ categories: null })), []);
});

test("setUsage drives the ring and the popover lists categories and Mở Context", () => {
  const opened = [];
  const composer = createComposer({ getPreset: () => "auto", getSystemPrompt: () => "", onOpenContext: () => opened.push(true) });
  const ring = find(composer.node, (node) => node.classes().includes("ring-button"))[0];
  composer.setUsage(usage({ input_tokens: 19000 }), { completionTokens: 1000 });
  // (19000 + 1000) / 24000 = 83%: under the 85% trigger.
  assert.equal(ring.attrs["aria-label"], "Context đã dùng khoảng 83%");
  assert.equal(byTag(ring, "svg")[0].attrs.class, "ring ring-normal");
  composer.setUsage(usage({ input_tokens: 19500 }), { completionTokens: 1000 });
  assert.equal(byTag(ring, "svg")[0].attrs.class, "ring ring-warning");
  document.body.children = [];
  ring.click();
  const popover = document.body.children.at(-1);
  const text = popover.textContent;
  assert.match(text, /Đã dùng khoảng 85% · 20,5K \/ 24,0K token/);
  assert.match(text, /Tin nhắn \(Messages\)/);
  assert.match(text, /Bản nháp và tệp \(ước tính\)/);
  assert.equal(byTag(popover, "dt").length, 6);
  const open = find(popover, (node) => node.tagName === "BUTTON" && node.textContent === "Mở Context")[0];
  open.click();
  assert.deepEqual(opened, [true]);
  // null returns to the setContext estimate.
  composer.setUsage(null);
  composer.setContext({ input_tokens: 2400, input_limit: 24000, usage: { completion_tokens: 0 } });
  assert.equal(ring.attrs["aria-label"], "Context đã dùng khoảng 10%");
  // An object without a usable limit is ignored the same way.
  composer.setUsage({ input_tokens: 99999 });
  assert.equal(ring.attrs["aria-label"], "Context đã dùng khoảng 10%");
});
