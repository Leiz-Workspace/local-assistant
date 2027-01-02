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
  MAX_PLAYER_BYTES,
  MAX_THUMBNAIL_BYTES,
  agentStepView,
  artifactContentUrl,
  hasThumbnail,
  mergeAgentStep,
  normalizeAgentEvent,
  normalizeStoredStep,
  playerArtifacts,
  playerKind,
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
  // A turn that ended without an error code leaves a still-running step with step-specific text.
  const ended = settleAgentSteps(steps, {});
  assert.equal(ended[1].code, "tool_failed");
  assert.doesNotMatch(agentStepView(ended[1], messageFor).text, /thẻ công cụ/);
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

test("finished steps say Đã xong or Lỗi with the Vietnamese text of their code", async () => {
  const done = agentStepView({ call_id: "0", tool: "web.search", state: "completed", code: null }, messageFor);
  assert.deepEqual([done.text, done.tone, done.running], ["Tìm trên web: Đã xong", "ok", false]);
  const failed = agentStepView({ call_id: "0", tool: "image.generate", state: "failed", code: "image_worker_failed" }, messageFor);
  assert.equal(failed.text, `Vẽ ảnh: Lỗi: ${ERRORS.image_worker_failed}`);
  assert.equal(failed.tone, "error");
  // A failed step without a code, and a code the UI does not know.
  // An agent step has no tool card, so tool_failed does not use the card-pointing api.js text.
  const { AGENT_STEP_OVERRIDES } = await import("../apps/harness/static/aevra/codes.js");
  const noCode = agentStepView({ tool: "calc", state: "failed", code: null }, messageFor).text;
  assert.equal(noCode, `Tính toán: Lỗi: ${AGENT_STEP_OVERRIDES.tool_failed}`);
  assert.doesNotMatch(noCode, /thẻ công cụ/);
  assert.match(ERRORS.tool_failed, /thẻ công cụ/, "the /tool card text still names its card");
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

test("only bounded stored audio and video of a known type get a player", () => {
  const song = (over = {}) => image({ name: "nhac.mp3", media_type: "audio/mpeg", tool: "music.generate", ...over });
  assert.equal(playerKind(song()), "audio");
  assert.equal(playerKind(song({ media_type: "audio/wav" })), "audio");
  assert.equal(playerKind(song({ media_type: "video/mp4" })), "video");
  assert.equal(playerKind(song({ size: MAX_PLAYER_BYTES })), "audio");
  for (const over of [
    { media_type: "audio/ogg" },
    { media_type: "AUDIO/MPEG" },
    { media_type: "toString" },
    { media_type: "text/html" },
    { size: 0 },
    { size: 1.5 },
    { size: MAX_PLAYER_BYTES + 1 },
    { id: "../../status" },
    { id: ID.toUpperCase() },
  ]) assert.equal(playerKind(song(over)), null, JSON.stringify(over));
  assert.equal(playerKind(null), null);
  assert.deepEqual(playerArtifacts([image(), song()]).map((item) => item.name), ["nhac.mp3"]);
  assert.deepEqual(playerArtifacts(undefined), []);
  // A player never joins the thumbnails, which feed <img>.
  assert.equal(hasThumbnail(song()), false);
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

test("streamChat hands tool_call, tool_result and plan.update frames to their callbacks in order", async () => {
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
  const plans = [];
  await streamChat({ messages: [] }, {
    onAgent: (event, payload) => seen.push([event, payload.call_id, payload.state || null]),
    onArtifact: (payload) => seen.push(["artifact", payload.call_id, null]),
    onPlan: (payload) => plans.push(payload),
    onDelta: ({ content }) => deltas.push(content),
  });
  assert.deepEqual(seen, [["tool_call", "0", null], ["tool_result", "0", "completed"], ["artifact", "0", null]]);
  assert.deepEqual(plans, [{ run_id: null, state: "running", step: 1, total: 6, completed: 0 }]);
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

test("file, memory and knowledge step codes get Vietnamese text, not the raw code (audit finding 34)", async () => {
  const { AGENT_STEP_ERRORS, KB_ALIASES, agentStepMessage } = await import("../apps/harness/static/aevra/codes.js");
  const read = agentStepView({ tool: "file.read_range", state: "failed", code: "file_range_unit_invalid" }, messageFor);
  assert.equal(read.text, `Đọc tệp: Lỗi: ${AGENT_STEP_ERRORS.file_range_unit_invalid}`);
  const memory = agentStepView({ tool: "memory.remember", state: "failed", code: "memory_too_large" }, messageFor);
  assert.equal(memory.text, `Ghi nhớ: Lỗi: ${AGENT_STEP_ERRORS.memory_too_large}`);
  // knowledge.search shows the explicit /kb text for retrieval and ingestion codes.
  const kb = agentStepView({ tool: "knowledge.search", state: "failed", code: "retrieval_not_ready" }, messageFor);
  assert.equal(kb.text, `Tra tài liệu đã index: Lỗi: ${ERRORS.kb_unavailable}`);
  for (const [code, alias] of Object.entries(KB_ALIASES)) assert.ok(ERRORS[alias], `${code} -> ${alias}`);
  // api.js text wins when it has one, except where an agent step needs its own; malformed codes give nothing.
  assert.equal(agentStepMessage("tool_timeout", messageFor), ERRORS.tool_timeout);
  assert.doesNotMatch(agentStepMessage("tool_failed", messageFor), /thẻ công cụ/);
  assert.equal(agentStepMessage("<b>", messageFor), "");
  // Every finite code the two Python tool modules raise has text, so none reaches the chip raw.
  const fs = await import("node:fs");
  const codes = new Set();
  for (const file of ["src/application/services/harness_file_tools.py", "src/application/services/harness_memory.py"]) {
    const source = fs.readFileSync(new URL(`../${file}`, import.meta.url), "utf8");
    for (const match of source.matchAll(/(?:FileToolError|MemoryError)\("([a-z][a-z0-9_]*)"/g)) codes.add(match[1]);
  }
  assert.ok(codes.size >= 10);
  for (const code of codes) assert.ok(agentStepMessage(code, messageFor), code);
  // The aliases mirror chat_tools.KB_CODES exactly.
  const tools = fs.readFileSync(new URL("../apps/harness/chat_tools.py", import.meta.url), "utf8");
  const block = tools.slice(tools.indexOf("KB_CODES = {"), tools.indexOf("}", tools.indexOf("KB_CODES = {")));
  const server = Object.fromEntries([...block.matchAll(/"([a-z_]+)": "([a-z_]+)"/g)].map((m) => [m[1], m[2]]));
  assert.deepEqual(server, { ...KB_ALIASES });
});

// --- code.run (ADR-209 §8.5) ---------------------------------------------------------------------

const RUN = {
  language: "python",
  code: "print(sum(range(10)))",
  stdout: "45\n",
  stdout_truncated: false,
  stderr: "",
  status: "completed",
  exit_code: 0,
  elapsed_ms: 812,
  files: [{ name: "out.csv", state: "stored", artifact_id: ID, media_type: "text/csv", size: 12, code: null }],
};

test("class C steps keep their effect and the code.run tools have Vietnamese labels", () => {
  const call = normalizeAgentEvent("tool_call", { call_id: "1", tool: "code.run", effect: "C" });
  assert.equal(call.effect, "C");
  assert.equal(AGENT_TOOLS["code.run"].title, "Chạy mã Python");
  assert.equal(AGENT_TOOLS["doc.create_pdf"].title, "Tạo tệp PDF");
  assert.equal(AGENT_TOOLS["deck.create_pptx"].title, "Tạo bài trình chiếu");
  assert.equal(agentStepView({ tool: "code.run", state: "running" }).text, "Đang chạy mã Python trong sandbox…");
  assert.equal(agentStepView({ tool: "deck.create_pptx", state: "completed" }).text, "Tạo bài trình chiếu: Đã xong");
  assert.equal(agentStepView({ tool: "deck.create_pptx", state: "completed", truncated: true }).text, "Tạo bài trình chiếu: Đã xong, chỉ đọc được một phần kết quả");
});

test("a code.run result keeps a valid display record and drops a malformed one", () => {
  const result = normalizeAgentEvent("tool_result", { call_id: "1", tool: "code.run", state: "completed", code_run: RUN });
  assert.deepEqual(result.code_run, RUN);
  assert.notEqual(result.code_run, RUN);
  for (const bad of [{ ...RUN, status: "hacked" }, { ...RUN, code: "x".repeat(12001) }, { ...RUN, files: [{ ...RUN.files[0], artifact_id: "x" }] }, "text"]) {
    const dropped = normalizeAgentEvent("tool_result", { call_id: "1", tool: "code.run", state: "completed", code_run: bad });
    assert.equal(dropped.state, "completed");
    assert.equal("code_run" in dropped, false);
  }
  // Only code.run steps carry the record; another tool's frame never gets one.
  const other = normalizeAgentEvent("tool_result", { call_id: "2", tool: "calc", state: "completed", code_run: RUN });
  assert.equal("code_run" in other, false);
  // Unknown keys inside the record are dropped.
  const extra = normalizeAgentEvent("tool_result", { call_id: "1", tool: "code.run", state: "completed", code_run: { ...RUN, secret: "x", files: [{ ...RUN.files[0], path: "/etc" }] } });
  assert.equal("secret" in extra.code_run, false);
  assert.equal("path" in extra.code_run.files[0], false);
});

test("astral characters count once, as the server bounds them in code points", () => {
  const astral = { ...RUN, stderr: "😀".repeat(4096), stdout: "𝟘".repeat(8320), files: [{ ...RUN.files[0], name: "😀".repeat(128) }] };
  const kept = normalizeAgentEvent("tool_result", { call_id: "1", tool: "code.run", state: "completed", code_run: astral });
  assert.equal(kept.code_run.stderr, astral.stderr);
  assert.equal(kept.code_run.files[0].name, astral.files[0].name);
  const over = normalizeAgentEvent("tool_result", { call_id: "1", tool: "code.run", state: "completed", code_run: { ...astral, stderr: "😀".repeat(4097) } });
  assert.equal("code_run" in over, false);
});

test("a stored code.run step keeps its bounded record across storage and reload", () => {
  const step = mergeAgentStep(
    mergeAgentStep([], normalizeAgentEvent("tool_call", { call_id: "1", tool: "code.run", effect: "C" })),
    normalizeAgentEvent("tool_result", { call_id: "1", tool: "code.run", state: "completed", code_run: RUN }),
  )[0];
  assert.equal(step.effect, "C");
  const stored = agent.storableStep(step);
  assert.deepEqual(stored.code_run, RUN);
  const reloaded = normalizeStoredStep(JSON.parse(JSON.stringify(stored)));
  assert.equal(reloaded.effect, "C");
  assert.deepEqual(reloaded.code_run, RUN);
  // A tampered stored record is dropped; the step stays.
  const tampered = normalizeStoredStep({ ...stored, code_run: { ...RUN, stdout: "x".repeat(9000) } });
  assert.equal("code_run" in tampered, false);
  assert.equal(agent.storableStep({ ...step, code_run: { ...RUN, elapsed_ms: -1 } }).code_run, undefined);
  const message = agent.storableMessage({ id: "m", agentSteps: [{ ...step, code_run: { ...RUN, language: "js" } }] });
  assert.equal("code_run" in message.agentSteps[0], false);
});

test("O3 step.position call ids validate; the step ceiling is the O3 budget", () => {
  const step = normalizeAgentEvent("tool_call", { call_id: "0.1", tool: "web.search", effect: "R" });
  assert.deepEqual(step, { call_id: "0.1", tool: "web.search", effect: "R", state: "running", code: null });
  assert.equal(normalizeAgentEvent("tool_result", { call_id: "12.3", tool: "web.search", state: "completed", code: null }).call_id, "12.3");
  for (const call_id of ["10000.0", "1.2.3", ".5", "1.", "-1", "1.9999"]) {
    assert.equal(normalizeAgentEvent("tool_call", { call_id, tool: "calc" }), null, call_id);
  }
  let many = [];
  for (let index = 0; index < 23; index += 1) many = mergeAgentStep(many, { call_id: String(index), tool: "calc", state: "completed", code: null });
  assert.equal(many.length, MAX_AGENT_STEPS);
  assert.equal(MAX_AGENT_STEPS, 20);
});

test("plan.update frames validate into closed plan records", () => {
  const good = { run_id: null, state: "running", step: 2, total: 6, completed: 1 };
  assert.deepEqual(agent.normalizePlanUpdate(good), good);
  // An id that is not a UUID stays null; the card never shows a foreign id.
  assert.equal(agent.normalizePlanUpdate({ ...good, run_id: "not-a-uuid" }).run_id, null);
  // Anything malformed or out of bounds is dropped, never shown.
  for (const payload of [
    null,
    [],
    {},
    { state: "weird", step: 1, total: 6, completed: 0 },
    { state: "running", step: 21, total: 20, completed: 0 },
    { state: "running", step: 1, total: 0, completed: 0 },
    { state: "running", step: 1, total: 6, completed: 7 },
    { state: "running", step: -1, total: 6, completed: 0 },
  ]) {
    assert.equal(agent.normalizePlanUpdate(payload), null, JSON.stringify(payload));
  }
});

test("mergePlanUpdate keeps the latest live update and freezes a finished card", () => {
  const run_id = "8a3c1e52-6f0b-4d2a-9c7e-1b2d3f4a5b6c";
  const running = { run_id, state: "running", step: 1, total: 2, completed: 0 };
  const later = { run_id, state: "running", step: 2, total: 2, completed: 1 };
  const done = { run_id, state: "completed", step: 2, total: 2, completed: 2 };
  assert.deepEqual(agent.mergePlanUpdate(null, running), running);
  assert.deepEqual(agent.mergePlanUpdate(running, later), later);
  // A finished state freezes: a stray later frame cannot reopen the card.
  assert.deepEqual(agent.mergePlanUpdate(done, running), done);
  // A malformed record keeps the current card.
  assert.deepEqual(agent.mergePlanUpdate(running, null), running);
});

test("planCardView speaks Vietnamese and only the live state runs", () => {
  const run_id = "8a3c1e52-6f0b-4d2a-9c7e-1b2d3f4a5b6c";
  assert.deepEqual(agent.planCardView({ run_id, state: "running", step: 3, total: 12, completed: 2 }), { running: true, text: "Đang thực hiện bước 3/12…" });
  assert.deepEqual(agent.planCardView({ run_id, state: "completed", step: 12, total: 12, completed: 12 }), { running: false, text: "Đã hoàn thành 12/12 bước." });
  assert.deepEqual(agent.planCardView({ run_id, state: "completed", step: 6, total: 12, completed: 5 }), { running: false, text: "Đã hoàn thành 5/12 bước." });
  // An agent turn without a plan (run_id null): the host's cap of 6 is not a step total.
  // Its finished steps are counted above the answer: this card said "0 bước" beside "Đã làm 5 bước".
  for (const state of ["completed", "failed", "cancelled"]) assert.equal(agent.planCardView({ run_id: null, state, step: 1, total: 6, completed: 1 }), null);
  assert.deepEqual(agent.planCardView({ run_id: null, state: "running", step: 2, total: 6, completed: 1 }), { running: true, text: "Đang thực hiện bước 2…" });
  const frame = agent.normalizePlanUpdate({ run_id: null, state: "completed", step: 1, total: 6, completed: 1 });
  assert.equal(agent.planCardView(frame), null);
  const failed = agent.normalizePlanUpdate({ run_id: null, state: "failed", step: 1, total: 6, completed: 0 });
  const next = agent.normalizePlanUpdate({ run_id: null, state: "running", step: 2, total: 6, completed: 1 });
  assert.equal(agent.planCardView(agent.mergePlanUpdate(failed, next)).text, "Đang thực hiện bước 2…");
  // A step that waits for the user's approval no longer runs.
  const waits = agent.normalizePlanUpdate({ run_id: null, state: "rejected", step: 2, total: 6, completed: 1 });
  assert.equal(agent.planCardView(agent.mergePlanUpdate(next, waits)), null);
  assert.equal(agent.planCardView(null), null);
  assert.equal(agent.planCardView({ state: "weird", step: 1, total: 2, completed: 1 }), null);
});
