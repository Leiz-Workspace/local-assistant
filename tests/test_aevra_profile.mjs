import assert from "node:assert/strict";
import test from "node:test";
import {
  NO_TOOLS_TEXT,
  SWITCH_BUSY_TEXT,
  SWITCH_READY_TEXT,
  SWITCH_TEXT,
  activeModel,
  connectionText,
  modelPill,
  modelNote,
  profileBadge,
  profileName,
} from "../apps/harness/static/aevra/profile.js";

const listing = (active) => ({
  active,
  models: [
    { profile: "core", id: "qwen3.5-9b-core", status: "approved", selectable: active === "core" },
    { profile: "unrestricted", id: "qwen3.5-9b-unrestricted", status: "approved", selectable: active === "unrestricted" },
  ],
});

test("approved core shows no badge", () => {
  assert.equal(profileBadge(listing("core")), null);
  assert.equal(profileBadge({ profile: "core", model_status: "approved" }), null);
});

test("unrestricted is a main model and shows no badge either (ADR-260)", () => {
  assert.equal(profileBadge(listing("unrestricted")), null);
  assert.equal(profileBadge({ profile: "unrestricted", model_status: "approved" }), null);
  assert.equal(profileBadge({ profile: "unrestricted", model_status: "testing" }).label, "UNRESTRICTED · testing");
});

test("a profile that is not a main model shows the badge with the no-tools text", () => {
  assert.equal(NO_TOOLS_TEXT, "không có quyền công cụ");
  assert.deepEqual(profileBadge({ profile: "other", model_status: "testing" }), {
    label: "OTHER · testing",
    note: NO_TOOLS_TEXT,
    title: `OTHER · testing — ${NO_TOOLS_TEXT}`,
  });
});

test("a testing core profile is still flagged but keeps tool authority", () => {
  const badge = profileBadge({ profile: "core", model_status: "testing" });
  assert.equal(badge.label, "CORE · testing");
  assert.equal(badge.note, "");
});

test("missing or unknown data never invents a badge", () => {
  assert.equal(profileBadge(null), null);
  assert.equal(profileBadge({}), null);
  assert.equal(profileBadge({ active: null, fallback: true, models: [] }), null);
  assert.deepEqual(profileBadge({ active: "other", models: [] }).label, "OTHER");
});

test("the active row comes from the listing's active profile", () => {
  assert.equal(activeModel(listing("unrestricted")).id, "qwen3.5-9b-unrestricted");
  assert.equal(activeModel(listing("core")).id, "qwen3.5-9b-core");
  assert.equal(activeModel({ active: "core", models: [] }), null);
  assert.equal(activeModel(null), null);
});

test("model notes give the stack switch text or the no-tools text", () => {
  const unrestricted = listing("unrestricted");
  assert.equal(modelNote(unrestricted.models[0], "unrestricted"), SWITCH_TEXT);
  assert.equal(modelNote(unrestricted.models[1], "unrestricted"), "");
  assert.equal(modelNote({ profile: "other", selectable: true }, "other"), NO_TOOLS_TEXT);
  const core = listing("core");
  assert.equal(modelNote(core.models[0], "core"), "");
  assert.equal(modelNote(core.models[1], "core"), SWITCH_TEXT);
  assert.equal(modelNote(null, "core"), "");
  assert.match(SWITCH_TEXT, /stack/);
  assert.match(SWITCH_TEXT, /aevra-shell/);
});

test("status chip text names the active profile", () => {
  assert.equal(profileName("core"), "CORE");
  assert.equal(profileName("unrestricted"), "UNRESTRICTED");
  assert.equal(profileName(null), "Model");
  assert.equal(connectionText("core", true), "Đã kết nối · CORE sẵn sàng");
  assert.equal(connectionText("unrestricted", false), "Web đã kết nối · UNRESTRICTED không phản hồi");
  assert.equal(connectionText(null, true), "Đã kết nối · CORE sẵn sàng");
  assert.equal(connectionText("unrestricted", null), "Đã kết nối · local");
});

test("the model note says busy only for a switch that is really busy", () => {
  const other = { profile: "unrestricted", selectable: false };
  const idle = { available: true, pending: false, state: "idle" };
  assert.equal(modelNote(other, "core", { ...idle, pending: true }), SWITCH_BUSY_TEXT);
  assert.equal(modelNote(other, "core", { ...idle, state: "running" }), SWITCH_BUSY_TEXT);
  // A running state the server marks stale is a leftover: the switch is offered again.
  assert.equal(modelNote(other, "core", { ...idle, state: "running", stale: true }), SWITCH_READY_TEXT);
  assert.equal(modelNote(other, "core", { ...idle, stale_request: true }), SWITCH_READY_TEXT);
  assert.equal(modelNote(other, "core", { ...idle, state: "failed", code: 3 }), SWITCH_READY_TEXT);
});

test("the model button is ready only when the page is connected and the model is loaded", () => {
  const row = (loaded, online) => ({ active: "core", models: [{ profile: "core", id: "qwen-core", loaded, online }] });
  const status = { text: "Đã kết nối · CORE sẵn sàng", tone: "ok", label: null };
  assert.deepEqual(modelPill(row(true, true), { status }), { ready: true, name: "qwen-core", title: "Model" });
  // Loading, another model at the address, no status yet and a pause all show the turning circle.
  assert.deepEqual(modelPill(row(null, false), { status }), { ready: false, name: "qwen-core", title: "CORE chưa nạp xong" });
  assert.equal(modelPill(row(false, true), { status }).ready, false);
  assert.equal(modelPill(row(true, true)).ready, false);
  assert.deepEqual(modelPill(row(true, true), { status, paused: "Model đang tạm dừng" }), { ready: false, name: "qwen-core", title: "Model đang tạm dừng" });
  assert.equal(modelPill(row(true, true), { status: { text: "Web đã kết nối · CORE không phản hồi", tone: "warn" } }).ready, false);
});

test("the model button keeps the last name while the server is away and names the model of a switch", () => {
  const gone = { active: null, fallback: true, models: [] };
  const status = { text: "Mất kết nối", tone: "warn", label: null };
  assert.deepEqual(modelPill(gone, { status, known: "qwen-core" }), { ready: false, name: "qwen-core", title: "Mất kết nối" });
  assert.deepEqual(modelPill(null), { ready: false, name: "Đang kết nối…", title: "Đang kết nối…" });
  const text = "Đang chuyển sang UNRESTRICTED · Aevra đang khởi động lại…";
  assert.deepEqual(modelPill(gone, { status: { text, tone: "warn", label: "Đang nạp UNRESTRICTED…" }, known: "qwen-core" }), { ready: false, name: "Đang nạp UNRESTRICTED…", title: text });
});
