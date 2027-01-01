import assert from "node:assert/strict";
import test from "node:test";

import { byClass, byTag } from "./aevra_ui_fake_dom.mjs";

const AEVRA = "../apps/harness/static/aevra";
const panel = await import(`${AEVRA}/ui/skills_panel.js`);
const { SCOPE_TITLES, STATE_LABELS, closeSkillsPanel, createSkillNext, groupSkills, renderSkillsPanel, skillPath, skillTemplate, stateLabel } = panel;
const { PANELS } = await import(`${AEVRA}/ui/panels.js`);
const { ERRORS } = await import(`${AEVRA}/api.js`);
const { SKILL_ERRORS } = await import(`${AEVRA}/codes.js`);

const WORKSPACE = "00000000-0000-4000-8000-0000000000a1";
const TEXT = "---\nname: viet-email\ndescription: Viết email\n---\n# Cách viết\n";
const SHA = "a".repeat(64);

function row(over = {}) {
  return { scope: "user", name: "viet-email", description: "Viết email", tier: "owner", state: "ok", shadowed_by: null, bytes: 60, truncated: false, has_files: false, editable: true, path_hint: "~/.config/aevra/skills/viet-email/SKILL.md", ignored_keys: [], workspace_label: null, version: null, ...over };
}

function json(body, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

function serve(routes) {
  const calls = [];
  globalThis.fetch = async (url, options = {}) => {
    const path = String(url).replace("/api/v1/harness", "");
    const method = options.method || "GET";
    calls.push({ path, method, body: options.body ? JSON.parse(options.body) : null });
    const reply = routes[`${method} ${path}`];
    if (!reply) return json({ detail: { code: "skill_not_found" } }, 404);
    const value = typeof reply === "function" ? reply() : reply;
    return value instanceof Response ? value : json(value);
  };
  return calls;
}

const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
const settle = async () => { for (let index = 0; index < 4; index += 1) await tick(); };

test("the panel is registered with the SKILL.md description", () => {
  assert.equal(PANELS.skills[0], "Skills");
  assert.match(PANELS.skills[1], /SKILL\.md/);
});

test("every skill code has Vietnamese text and reaches api.js ERRORS", () => {
  for (const code of ["skill_not_found", "skill_invalid_frontmatter", "skill_name_mismatch", "skill_too_large", "skill_unsafe_permissions", "skill_not_owner", "skill_symlink", "skill_scan_limit", "skill_exists", "skill_conflict", "skill_read_only", "skill_legacy"]) {
    assert.ok(SKILL_ERRORS[code], code);
    assert.equal(ERRORS[code], SKILL_ERRORS[code], code);
  }
  // The general request code keeps its own api.js text.
  assert.equal(ERRORS.invalid_request, "Dữ liệu gửi lên không hợp lệ.");
});

test("rows group by scope in precedence order with state labels", () => {
  const groups = groupSkills([row({ scope: "workspace", name: "c" }), row(), row({ scope: "claude", name: "b" }), null, { scope: "system", name: "x" }]);
  assert.deepEqual(groups.map((group) => group.scope), ["user", "workspace"]);
  assert.equal(groups[0].title, SCOPE_TITLES.user);
  assert.deepEqual(groupSkills("x"), []);
  assert.equal(stateLabel(row()), STATE_LABELS.ok);
  assert.equal(stateLabel(row({ state: "shadowed", shadowed_by: "user" })), "Bị che bởi Của bạn");
  assert.equal(stateLabel(row({ state: "symlink" })), "Symlink, bị từ chối");
  assert.equal(skillPath("workspace", "a", WORKSPACE), `/skills/workspace/a?workspace_id=${WORKSPACE}`);
  assert.equal(skillPath("user", "a", WORKSPACE), "/skills/user/a");
  assert.equal(skillTemplate("viet-email"), "---\nname: viet-email\ndescription: khi nào dùng skill này, 1-2 câu\n---\n# viet-email\n\nViết cách làm việc của skill ở đây.\n");
});

test("the panel lists skills of the chosen workspace and opens one read-only", async () => {
  const calls = serve({
    "GET /skills/workspaces": [{ workspace_id: WORKSPACE, label: "Repo" }],
    [`GET /skills?workspace_id=${WORKSPACE}`]: [row(), row({ scope: "workspace", name: "ws-skill", tier: "third_party", editable: false, workspace_label: "Repo", path_hint: "Repo/.aevra/skills/ws-skill/SKILL.md" }), row({ scope: "workspace", name: "viet-email", state: "shadowed", shadowed_by: "user", tier: "third_party", editable: false })],
    [`GET /skills/workspace/ws-skill?workspace_id=${WORKSPACE}`]: { ...row({ scope: "workspace", name: "ws-skill", editable: false }), text: TEXT, sha256: SHA },
  });
  const root = document.createElement("div");
  await renderSkillsPanel(root, () => true, { workspaceId: WORKSPACE });
  const groups = byClass(root, "skill-group");
  assert.deepEqual(groups.map((node) => node.dataset.scope), ["user", "workspace"]);
  assert.match(groups[1].textContent, /Bị che bởi/);
  assert.equal(byClass(root, "skill-workspace")[0].value, WORKSPACE);
  const wsRow = byClass(root, "skill-row").find((node) => node.dataset.name === "ws-skill");
  byClass(wsRow, "skill-open")[0].click();
  await settle();
  assert.equal(byClass(root, "skill-text")[0].textContent, TEXT);
  // Workspace skills are read-only: no Sửa and no Xoá.
  assert.equal(byClass(root, "skill-edit").length, 0);
  assert.equal(byClass(root, "skill-delete").length, 0);
  assert.ok(calls.every((call) => call.method === "GET"));
  closeSkillsPanel();
});

test("an unknown default workspace falls back to the plain list", async () => {
  const calls = serve({ "GET /skills/workspaces": [], "GET /skills": [] });
  const root = document.createElement("div");
  await renderSkillsPanel(root, () => true, { workspaceId: WORKSPACE });
  assert.deepEqual(calls.map((call) => call.path), ["/skills/workspaces", "/skills"]);
  assert.equal(byClass(root, "skill-empty").length, 1);
  assert.equal(byClass(root, "skill-workspace").length, 0);
  closeSkillsPanel();
});

test("editing a user skill saves with sha256_base and a conflict keeps the draft", async () => {
  let conflict = true;
  const calls = serve({
    "GET /skills/workspaces": [],
    "GET /skills": [row()],
    "GET /skills/user/viet-email": { ...row(), text: TEXT, sha256: SHA },
    "PUT /skills/user/viet-email": () => (conflict ? json({ detail: { code: "skill_conflict" } }, 409) : json({ ...row(), sha256: "b".repeat(64) })),
  });
  const root = document.createElement("div");
  await renderSkillsPanel(root, () => true);
  byClass(root, "skill-open")[0].click();
  await settle();
  byClass(root, "skill-edit")[0].click();
  const [area] = byClass(root, "skill-editor");
  area.value = `${TEXT}Thêm một dòng.\n`;
  area.dispatch("input");
  byClass(root, "skill-save")[0].click();
  await settle();
  const put = calls.find((call) => call.method === "PUT");
  assert.deepEqual(put.body, { text: `${TEXT}Thêm một dòng.\n`, sha256_base: SHA });
  assert.match(root.textContent, /Skill đã thay đổi trên đĩa/);
  assert.equal(byClass(root, "skill-editor")[0].value, `${TEXT}Thêm một dòng.\n`);
  conflict = false;
  byClass(root, "skill-save")[0].click();
  await settle();
  assert.match(root.textContent, /Đã lưu skill\./);
  assert.equal(byClass(root, "skill-editor").length, 0);
  closeSkillsPanel();
});

test("Tạo skill starts from the template and creates with a null base", async () => {
  const calls = serve({
    "GET /skills/workspaces": [],
    "GET /skills": [row()],
    "PUT /skills/user/ghi-chu": { ...row({ name: "ghi-chu" }), sha256: SHA },
  });
  const root = document.createElement("div");
  await renderSkillsPanel(root, () => true);
  const [form] = byClass(root, "skill-create");
  const [input] = byClass(root, "skill-new-name");
  input.value = "Bad Name";
  form.dispatch("submit");
  assert.match(root.textContent, /Tên skill gồm chữ thường/);
  byClass(root, "skill-new-name")[0].value = "viet-email";
  byClass(root, "skill-create")[0].dispatch("submit");
  assert.match(root.textContent, /Đã có skill cùng tên/);
  byClass(root, "skill-new-name")[0].value = "ghi-chu";
  byClass(root, "skill-create")[0].dispatch("submit");
  assert.equal(byClass(root, "skill-editor")[0].value, skillTemplate("ghi-chu"));
  byClass(root, "skill-save")[0].click();
  await settle();
  const put = calls.find((call) => call.method === "PUT");
  assert.deepEqual(put.body, { text: skillTemplate("ghi-chu"), sha256_base: null });
  closeSkillsPanel();
});

test("deleting asks first and sends the sha256 it showed", async () => {
  const calls = serve({
    "GET /skills/workspaces": [],
    "GET /skills": [row()],
    "GET /skills/user/viet-email": { ...row(), text: TEXT, sha256: SHA },
    [`DELETE /skills/user/viet-email?sha256_base=${SHA}`]: { removed: "directory" },
  });
  const asked = [];
  const root = document.createElement("div");
  let answer = false;
  await renderSkillsPanel(root, () => true, { confirm: async (options) => { asked.push(options); return answer; } });
  byClass(root, "skill-open")[0].click();
  await settle();
  byClass(root, "skill-delete")[0].click();
  await settle();
  assert.equal(calls.filter((call) => call.method === "DELETE").length, 0);
  answer = true;
  byClass(root, "skill-delete")[0].click();
  await settle();
  assert.equal(asked.length, 2);
  assert.equal(asked[0].danger, true);
  assert.equal(calls.filter((call) => call.method === "DELETE").length, 1);
  assert.match(root.textContent, /Đã xoá \/viet-email/);
  assert.equal(byTag(root, "pre").length, 0);
  closeSkillsPanel();
});

test("a link to a new skill leads to the name field, once", async () => {
  serve({ "GET /skills/workspaces": [], "GET /skills": [row()] });
  const root = document.createElement("div");
  createSkillNext();
  await renderSkillsPanel(root, () => true);
  assert.equal(document.activeElement, byClass(root, "skill-new-name")[0]);
  closeSkillsPanel();
  document.activeElement = null;
  await renderSkillsPanel(document.createElement("div"), () => true);
  assert.equal(document.activeElement, null);
  closeSkillsPanel();
});
