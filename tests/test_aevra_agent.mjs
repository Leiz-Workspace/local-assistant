import assert from "node:assert/strict";
import test from "node:test";

// api.js expects a browser; give it the globals it touches at load and a scripted fetch.
globalThis.window = { addEventListener() {} };
let nextBody = "";
globalThis.fetch = async () => new Response(nextBody, { status: 200, headers: { "Content-Type": "text/event-stream" } });

const agent = await import("../apps/harness/static/aevra/agent.js");
const { API, ERRORS, streamChat } = await import("../apps/harness/static/aevra/api.js");
const { renderMarkdown } = await import("../apps/harness/static/aevra/markdown.js");

const {
  AGENT_TOOLS,
  API_ROOT,
  MAX_AGENT_STEPS,
  MAX_THUMBNAIL_BYTES,
  agentStepView,
  artifactContentUrl,
  hasThumbnail,
  mergeAgentStep,
  normalizeAgentEvent,
  normalizeStoredStep,
  settleAgentSteps,
  thumbnailArtifacts,
} = agent;

const ID = "1b4e28ba-2fa1-41d2-883f-0016d3cca427";
const messageFor = (code) => ERRORS[code];

function sse(event, value) {
  return `${event ? `event: ${event}\n` : ""}data: ${typeof value === "string" ? value : JSON.stringify(value)}\n\n`;
}

function image(over = {}) {
  return { id: ID, name: "anh-ho-ba-be.png", media_type: "image/png", size: 412345, tool: "image.generate", ...over };
}

test("tool_call frames become running steps with only closed fields", () => {
  const step = normalizeAgentEvent("tool_call", { call_id: "0", index: 0, tool: "web.search", effect: "R", approval: "none", args: { query: "secret" }, text: "observation" });
  assert.deepEqual(step, { call_id: "0", tool: "web.search", effect: "R", state: "running", code: null });
  assert.equal(normalizeAgentEvent("tool_call", { call_id: "1", tool: "doc.create_docx", effect: "W", approval: "needed" }).state, "awaiting");
  // Unknown effects fall back to R; unknown approvals to none.
  assert.equal(normalizeAgentEvent("tool_call", { call_id: "2", tool: "calc", effect: "Z", approval: "maybe" }).effect, "R");
});

test("malformed agent frames are ignored", () => {
  for (const [event, payload] of [
    ["tool_call", null],
    ["tool_call", []],
    ["tool_call", { call_id: 0, tool: "calc" }],
    ["tool_call", { call_id: "x", tool: "calc" }],
    ["tool_call", { call_id: "0", tool: "<img src=x>" }],
    ["tool_call", { call_id: "0", tool: "" }],
    ["tool_result", { call_id: "0", tool: "calc", state: "done" }],
    ["plan.update", { call_id: "0", tool: "calc", state: "completed" }],
  ]) assert.equal(normalizeAgentEvent(event, payload), null, JSON.stringify(payload));
});

test("tool_result frames keep state, a finite code and the truncation flag, never text", () => {
  const step = normalizeAgentEvent("tool_result", { call_id: "0", tool: "image.generate", state: "failed", code: "image_worker_failed", bytes: 300, truncated: false, text: "secret" });
  assert.deepEqual(step, { call_id: "0", tool: "image.generate", state: "failed", code: "image_worker_failed", truncated: false });
  assert.equal(normalizeAgentEvent("tool_result", { call_id: "0", tool: "calc", state: "failed", code: "Bad Code!" }).code, null);
});

test("a result updates its call; a rejected repeat without a call is appended; the list is capped", () => {
  let steps = mergeAgentStep([], normalizeAgentEvent("tool_call", { call_id: "0", tool: "web.search", effect: "R" }));
  steps = mergeAgentStep(steps, normalizeAgentEvent("tool_result", { call_id: "0", tool: "web.search", state: "completed", code: null }));
  assert.equal(steps.length, 1);
  assert.equal(steps[0].state, "completed");
  assert.equal(steps[0].effect, "R");
  steps = mergeAgentStep(steps, normalizeAgentEvent("tool_result", { call_id: "1", tool: "web.search", state: "rejected", code: "repeated_action" }));
  assert.deepEqual(steps.map((step) => [step.call_id, step.state]), [["0", "completed"], ["1", "rejected"]]);
  assert.deepEqual(mergeAgentStep(steps, null), steps);
  let many = [];
  for (let index = 0; index < MAX_AGENT_STEPS + 3; index += 1) many = mergeAgentStep(many, { call_id: String(index), tool: "calc", state: "completed", code: null });
  assert.equal(many.length, MAX_AGENT_STEPS);
  assert.equal(many[0].call_id, "3");
});

test("a stopped stream cancels running steps; a failed one marks them with its code", () => {
  const steps = [
    { call_id: "0", tool: "web.search", state: "completed", code: null },
    { call_id: "1", tool: "image.generate", state: "running", code: null },
    { call_id: "2", tool: "doc.create_docx", state: "awaiting", code: null },
  ];
  const stopped = settleAgentSteps(steps, { stopped: true });
  assert.deepEqual(stopped.map((step) => [step.state, step.code]), [["completed", null], ["cancelled", "tool_cancelled"], ["cancelled", "tool_cancelled"]]);
  const failed = settleAgentSteps(steps, { code: "agent_timeout" });
  assert.deepEqual(failed.slice(1).map((step) => [step.state, step.code]), [["failed", "agent_timeout"], ["failed", "agent_timeout"]]);
  assert.equal(settleAgentSteps(steps, { code: "<bad>" })[1].code, "tool_failed");
  assert.equal(settleAgentSteps(undefined), undefined);
});

test("running labels say what Aevra is doing in Vietnamese", () => {
  const running = (tool) => agentStepView({ call_id: "0", tool, state: "running" }, messageFor);
  assert.equal(running("web.search").text, "Đang tìm trên web…");
  assert.equal(running("web.fetch").text, "Đang mở trang…");
  assert.equal(running("image.generate").text, "Đang vẽ ảnh…");
  assert.equal(running("doc.create_docx").text, "Đang tạo tệp Word…");
  assert.equal(running("sheet.create_xlsx").text, "Đang tạo bảng tính Excel…");
  assert.equal(running("image.generate").icon, "image");
  assert.equal(running("image.generate").tone, "running");
  assert.equal(running("image.generate").running, true);
  for (const [tool, spec] of Object.entries(AGENT_TOOLS)) {
    assert.match(spec.running, /^Đang .+…$/, tool);
    assert.equal(running(tool).text, spec.running);
  }
  // A tool the UI does not know (an MCP tool) still gets a plain, generic label.
  const other = running("mcp.weather_now");
  assert.equal(other.icon, "tool");
  assert.equal(other.text, "Đang chạy công cụ mcp.weather_now…");
  assert.equal(running("Github.Search").text, "Đang chạy công cụ Github.Search…");
  assert.equal(agentStepView({ tool: "Github.Search", state: "completed" }, messageFor).text, "Công cụ Github.Search: Đã xong");
});

test("finished steps say Đã xong or Lỗi with the Vietnamese text of their code", () => {
  const done = agentStepView({ call_id: "0", tool: "web.search", state: "completed", code: null }, messageFor);
  assert.deepEqual([done.text, done.tone, done.running], ["Tìm trên web: Đã xong", "ok", false]);
  const failed = agentStepView({ call_id: "0", tool: "image.generate", state: "failed", code: "image_worker_failed" }, messageFor);
  assert.equal(failed.text, `Vẽ ảnh: Lỗi: ${ERRORS.image_worker_failed}`);
  assert.equal(failed.tone, "error");
  // A failed step without a code, and a code the UI does not know.
  assert.equal(agentStepView({ tool: "calc", state: "failed", code: null }, messageFor).text, `Tính toán: Lỗi: ${ERRORS.tool_failed}`);
  assert.equal(agentStepView({ tool: "calc", state: "failed", code: "brand_new_code" }, messageFor).text, "Tính toán: Lỗi: brand_new_code");
  const rejected = agentStepView({ tool: "web.search", state: "rejected", code: "repeated_action" }, messageFor);
  assert.equal(rejected.text, `Tìm trên web: Không chạy — ${ERRORS.repeated_action}`);
  assert.equal(agentStepView({ tool: "web.fetch", state: "cancelled", code: "tool_cancelled" }, messageFor).text, "Mở trang web: Đã dừng");
  assert.equal(agentStepView({ tool: "doc.create_docx", state: "awaiting" }, messageFor).text, "Tạo tệp Word: cần bạn duyệt trước khi chạy");
  // Without a message table the code itself is shown.
  assert.equal(agentStepView({ tool: "calc", state: "failed", code: "tool_timeout" }).text, "Tính toán: Lỗi: tool_timeout");
});

test("every code an agent step or turn can end with has Vietnamese text", () => {
  for (const code of ["tool_failed", "tool_timeout", "tool_cancelled", "repeated_action", "approval_required", "approval_denied", "agent_timeout", "agent_budget_exhausted", "agent_repeat", "agent_unknown_tool", "agent_invalid_action", "agent_policy_denied", "agent_cancelled", "invalid_tool_args", "image_worker_failed", "image_timeout"]) {
    assert.equal(typeof ERRORS[code], "string", code);
    assert.ok(ERRORS[code].length > 0, code);
  }
});

test("only bounded raster images of an allowed type get a thumbnail", () => {
  assert.equal(hasThumbnail(image()), true);
  assert.equal(hasThumbnail(image({ media_type: "image/jpeg", name: "a.jpg" })), true);
  assert.equal(hasThumbnail(image({ media_type: "image/webp", name: "a.webp" })), true);
  for (const over of [
    { media_type: "image/svg+xml", name: "a.svg" },
    { media_type: "image/gif" },
    { media_type: "application/pdf", name: "a.pdf" },
    { media_type: "IMAGE/PNG" },
    { size: 0 },
    { size: MAX_THUMBNAIL_BYTES + 1 },
    { size: 1.5 },
    { id: "../../status" },
    { id: ID.toUpperCase() },
  ]) assert.equal(hasThumbnail(image(over)), false, JSON.stringify(over));
  assert.equal(hasThumbnail(null), false);
  assert.equal(hasThumbnail([image()]), false);
  const docx = { id: "8f14e45f-ceea-467a-9575-6f7d2f9f2c11", name: "bao-cao.docx", media_type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document", size: 9000 };
  assert.deepEqual(thumbnailArtifacts([docx, image()]).map((item) => item.id), [ID]);
  assert.deepEqual(thumbnailArtifacts(undefined), []);
});

test("thumbnails load from the same-origin artifact content route only", () => {
  assert.equal(API_ROOT, API);
  assert.equal(artifactContentUrl(ID), `${API}/artifacts/${ID}/content`);
  assert.equal(artifactContentUrl(ID), "/api/v1/harness/artifacts/1b4e28ba-2fa1-41d2-883f-0016d3cca427/content");
  for (const bad of ["", "data:image/png;base64,AAAA", "https://evil.example/a.png", `${ID}/../x`, ID.toUpperCase(), null, 42]) {
    assert.equal(artifactContentUrl(bad), null, String(bad));
  }
});

test("stored steps are re-validated and a running one comes back cancelled", () => {
  assert.deepEqual(normalizeStoredStep({ call_id: "0", tool: "web.search", state: "running", effect: "R" }), { call_id: "0", tool: "web.search", effect: "R", state: "cancelled", code: "tool_cancelled" });
  assert.deepEqual(normalizeStoredStep({ call_id: "1", tool: "image.generate", state: "completed", effect: "A", code: null, text: "secret" }), { call_id: "1", tool: "image.generate", state: "completed", code: null, truncated: false, effect: "A" });
  assert.equal(normalizeStoredStep({ call_id: "1", tool: "calc", state: "exploded" }), null);
  assert.equal(normalizeStoredStep("step"), null);
});

test("streamChat hands tool_call and tool_result frames to onAgent in order and ignores plan.update", async () => {
  nextBody = [
    sse("tool_call", { call_id: "0", index: 0, tool: "image.generate", effect: "A", approval: "none" }),
    sse("plan.update", { run_id: null, state: "running", step: 1, total: 6, completed: 0 }),
    sse("tool_result", { call_id: "0", tool: "image.generate", state: "completed", code: null, bytes: 120, truncated: false }),
    sse("artifact", { call_id: "0", artifact_id: ID, id: ID, name: "anh.png", media_type: "image/png", size: 10 }),
    sse(null, { choices: [{ delta: { content: "Ảnh đây." } }] }),
    sse(null, "[DONE]"),
  ].join("");
  const seen = [];
  const deltas = [];
  await streamChat({ messages: [] }, {
    onAgent: (event, payload) => seen.push([event, payload.call_id, payload.state || null]),
    onArtifact: (payload) => seen.push(["artifact", payload.call_id, null]),
    onDelta: ({ content }) => deltas.push(content),
  });
  assert.deepEqual(seen, [["tool_call", "0", null], ["tool_result", "0", "completed"], ["artifact", "0", null]]);
  assert.deepEqual(deltas, ["Ảnh đây."]);
});

test("streamChat keeps the steps it saw and rejects once with the agent error code", async () => {
  nextBody = [
    sse("tool_call", { call_id: "0", index: 0, tool: "web.search", effect: "R", approval: "none" }),
    sse("tool_result", { call_id: "0", tool: "web.search", state: "completed", code: null, bytes: 50, truncated: false }),
    sse("error", { code: "agent_invalid_action", message: "x" }),
  ].join("");
  const seen = [];
  await assert.rejects(streamChat({ messages: [] }, { onAgent: (event) => seen.push(event) }), (error) => error.code === "agent_invalid_action");
  assert.deepEqual(seen, ["tool_call", "tool_result"]);
});

test("model-written Markdown image links never become images", () => {
  for (const text of [
    "![ảnh](https://example.com/a.png)",
    `![ảnh](${API}/artifacts/${ID}/content)`,
    "![x](data:image/png;base64,iVBORw0KGgo=)",
    "<img src=\"data:image/png;base64,iVBORw0KGgo=\">",
  ]) assert.doesNotMatch(renderMarkdown(text), /<img/i, text);
});
