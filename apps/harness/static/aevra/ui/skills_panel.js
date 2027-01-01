/**
 * The Skills panel (ADR-210 §5.8): SKILL.md skills grouped by scope with their state, a workspace
 * picker, the Markdown editor of the owner's own skills (saved with sha256_base, so an edit made on
 * disk meanwhile is a conflict, never overwritten) and "Tạo skill" from a template. Workspace
 * skills are read-only. Built with h() only, so it stays strict-CSP compatible.
 */
import { api, describe, put, remove } from "../api.js";
import { confirmDialog, h } from "./dom.js";

export const SKILL_SCOPES = Object.freeze(["user", "workspace"]);
export const SCOPE_TITLES = Object.freeze({
  user: "Của bạn",
  workspace: "Workspace (chỉ đọc)",
});
export const SCOPE_HINTS = Object.freeze({
  user: "~/.config/aevra/skills/<tên>/SKILL.md, sửa được ở đây hoặc bằng aevra skills edit.",
  workspace: ".aevra/skills và .claude/skills của workspace đang chọn.",
});
export const STATE_LABELS = Object.freeze({
  ok: "Dùng được",
  shadowed: "Bị che",
  invalid_frontmatter: "Frontmatter lỗi",
  too_large: "Quá lớn",
  symlink: "Symlink, bị từ chối",
  not_owner: "Không thuộc bạn",
  unsafe_permissions: "Quyền không an toàn",
  name_mismatch: "Tên không khớp thư mục",
  scan_limit: "Vượt giới hạn quét",
});
// Same rule as the server (ADR-210 §5.3).
export const SKILL_NAME = /^[a-z][a-z0-9-]{0,63}$/;
const MAX_SKILL_CHARS = 256 * 1024;

/** The SKILL.md text "Tạo skill" starts from; the same template as `aevra skills new`. */
export function skillTemplate(name, description = "khi nào dùng skill này, 1-2 câu") {
  return `---\nname: ${name}\ndescription: ${description}\n---\n# ${name}\n\nViết cách làm việc của skill ở đây.\n`;
}

/** The rows of GET /skills grouped by scope, in precedence order; groups without rows are left out. */
export function groupSkills(rows) {
  const list = Array.isArray(rows) ? rows.filter((row) => row && SKILL_SCOPES.includes(row.scope) && typeof row.name === "string") : [];
  return SKILL_SCOPES.map((scope) => ({ scope, title: SCOPE_TITLES[scope], rows: list.filter((row) => row.scope === scope) })).filter((group) => group.rows.length);
}

/** The state badge text of one row; a shadowed row names the scope that wins. */
export function stateLabel(row) {
  if (row?.shadowed_by) return `Bị che bởi ${SCOPE_TITLES[row.shadowed_by]?.replace(/ \(chỉ đọc\)$/, "") || row.shadowed_by}`;
  return STATE_LABELS[row?.state] || String(row?.state || "");
}

/** The API path of one skill; a workspace skill carries its workspace. */
export function skillPath(scope, name, workspace = "") {
  const base = `/skills/${encodeURIComponent(scope)}/${encodeURIComponent(name)}`;
  return scope === "workspace" && workspace ? `${base}?workspace_id=${encodeURIComponent(workspace)}` : base;
}

function listPath(workspace) {
  return workspace ? `/skills?workspace_id=${encodeURIComponent(workspace)}` : "/skills";
}

// One open panel at a time; its editor draft survives a reload of the list.
let panel = null;
// The skill a link of the Plugins page asked for; the next render opens it.
let wanted = null;
// "Tạo skill" of the Plugins page: the next render leads to the name field.
let creating = false;

/** Lead to the field for a new skill's name when the panel is rendered next. */
export function createSkillNext() {
  creating = true;
}

/** Open this skill when the panel is rendered next. */
export function openSkillNext(scope, name) {
  wanted = { scope, name };
}

/** Render the panel into `root`; `current()` turns false once another panel replaced it. */
export async function renderSkillsPanel(root, current, { workspaceId = "", confirm = confirmDialog } = {}) {
  const previous = panel?.root === root ? panel : null;
  const workspaces = await api("/skills/workspaces").catch((error) => {
    if (error?.code === "session_required") throw error;
    return [];
  });
  const known = new Set((Array.isArray(workspaces) ? workspaces : []).map((item) => item.workspace_id));
  const chosen = previous?.workspace ?? workspaceId;
  const workspace = known.has(chosen) ? chosen : "";
  const rows = await api(listPath(workspace));
  if (!current()) return;
  panel = {
    root,
    current,
    confirm,
    workspaces: Array.isArray(workspaces) ? workspaces : [],
    workspace,
    rows: Array.isArray(rows) ? rows : [],
    open: previous?.open || null,
    message: "",
    tone: "muted",
    busy: false,
  };
  draw();
  const row = wanted && panel.rows.find((item) => item.scope === wanted.scope && item.name === wanted.name);
  wanted = null;
  const create = creating;
  creating = false;
  if (row) await openSkill(row);
  else if (create) {
    const field = root.querySelector(".skill-new-name");
    field?.scrollIntoView?.({ block: "center" });
    field?.focus({ preventScroll: true });
  }
}

export function closeSkillsPanel() {
  panel = null;
}

function say(text, tone = "muted") {
  if (!panel) return;
  panel.message = text;
  panel.tone = tone;
  draw();
}

async function reload() {
  const mine = panel;
  if (!mine) return;
  try {
    const rows = await api(listPath(mine.workspace));
    if (panel !== mine || !mine.current()) return;
    mine.rows = Array.isArray(rows) ? rows : [];
  } catch (error) {
    if (error?.code === "session_required" || panel !== mine) return;
    mine.message = describe(error);
    mine.tone = "error";
  }
  draw();
}

async function openSkill(row) {
  const mine = panel;
  try {
    const body = await api(skillPath(row.scope, row.name, mine.workspace));
    if (panel !== mine) return;
    mine.open = { scope: row.scope, name: row.name, row: body, text: body.text, sha256: body.sha256, editing: false, creating: false, draft: body.text ?? "" };
    mine.message = "";
    draw();
    // The detail stands below the whole list: bring it into view and move the focus there.
    const title = mine.root.querySelector(".skill-title");
    title?.focus({ preventScroll: true });
    // Only the panel scrolls: scrollIntoView() would also shift the app behind its fixed frame.
    if (title) mine.root.scrollTop += title.closest(".skill-detail").getBoundingClientRect().top - mine.root.getBoundingClientRect().top - 12;
  } catch (error) {
    if (error?.code !== "session_required") say(describe(error), "error");
  }
}

async function save() {
  const mine = panel;
  const open = mine?.open;
  if (!open || mine.busy) return;
  if (open.draft.length > MAX_SKILL_CHARS) return say(describe({ code: "skill_too_large" }), "error");
  mine.busy = true;
  try {
    const saved = await put(skillPath("user", open.name), { text: open.draft, sha256_base: open.creating ? null : open.sha256 });
    if (panel !== mine) return;
    mine.busy = false;
    mine.open = { ...open, text: open.draft, sha256: saved?.sha256 || open.sha256, row: saved || open.row, editing: false, creating: false };
    mine.message = saved?.state && saved.state !== "ok" ? `Đã lưu, nhưng skill chưa dùng được: ${stateLabel(saved)}.` : "Đã lưu skill.";
    mine.tone = saved?.state && saved.state !== "ok" ? "error" : "muted";
    await reload();
  } catch (error) {
    if (panel !== mine) return;
    mine.busy = false;
    if (error?.code === "session_required") return draw();
    // A conflict keeps the draft so nothing typed is lost; "Tải lại" fetches the file on disk.
    say(describe(error), "error");
  }
}

async function deleteSkill() {
  const mine = panel;
  const open = mine?.open;
  if (!open || open.scope !== "user" || mine.busy) return;
  const sure = await mine.confirm({ title: "Xoá skill", message: `Xoá SKILL.md của /${open.name}? Không hoàn tác được; các tệp khác trong thư mục skill được giữ nguyên.`, confirmLabel: "Xoá", danger: true });
  if (!sure || panel !== mine) return;
  mine.busy = true;
  try {
    await remove(`${skillPath("user", open.name)}?sha256_base=${encodeURIComponent(open.sha256 || "")}`);
    if (panel !== mine) return;
    mine.busy = false;
    mine.open = null;
    mine.message = `Đã xoá /${open.name}.`;
    mine.tone = "muted";
    await reload();
  } catch (error) {
    if (panel !== mine) return;
    mine.busy = false;
    if (error?.code !== "session_required") say(describe(error), "error");
  }
}

function startCreate(name) {
  const mine = panel;
  const value = String(name || "").trim();
  if (!SKILL_NAME.test(value)) return say("Tên skill gồm chữ thường, số và dấu gạch ngang, bắt đầu bằng chữ, tối đa 64 ký tự.", "error");
  if (mine.rows.some((row) => row.scope === "user" && row.name === value)) return say(describe({ code: "skill_exists" }), "error");
  const text = skillTemplate(value);
  mine.open = { scope: "user", name: value, row: null, text: "", sha256: null, editing: true, creating: true, draft: text };
  mine.message = "";
  draw();
}

function rowNode(row) {
  const selected = panel.open?.scope === row.scope && panel.open?.name === row.name;
  const meta = [row.workspace_label ? `workspace ${row.workspace_label}` : "", row.version ? `v${row.version}` : "", row.path_hint || ""].filter(Boolean).join(" · ");
  return h("li", { class: `row skill-row${selected ? " selected" : ""}`, dataset: { scope: row.scope, name: row.name } },
    h("div", { class: "row-main" },
      h("strong", { text: `/${row.name}` }),
      h("span", { class: "badge", dataset: { state: row.state === "ok" ? "succeeded" : row.state === "shadowed" ? "cancelled" : "failed" }, text: stateLabel(row) }),
      h("span", { class: "badge", text: row.tier === "owner" ? "của bạn" : "bên thứ ba" }),
      row.description ? h("span", { text: row.description }) : null,
      meta ? h("span", { class: "muted", text: meta }) : null,
      row.ignored_keys?.length ? h("span", { class: "muted", text: `Bỏ qua: ${row.ignored_keys.join(", ")} (skill không cấp quyền)` }) : null),
    h("div", { class: "actions" },
      h("button", { class: "secondary skill-open", type: "button", on: { click: () => openSkill(row) } }, "Xem")));
}

function editorNode(open) {
  const editable = open.scope === "user";
  const title = open.creating ? `Tạo /${open.name}` : `/${open.name}`;
  const children = [h("h3", { class: "skill-title", tabindex: "-1", text: title })];
  if (open.row?.path_hint) children.push(h("p", { class: "muted", text: open.row.path_hint }));
  if (open.editing) {
    const area = h("textarea", { class: "skill-editor", rows: 18, spellcheck: false, "aria-label": "Nội dung SKILL.md", on: { input: () => { open.draft = area.value; } } });
    area.value = open.draft;
    children.push(area, h("div", { class: "actions" },
      h("button", { class: "primary skill-save", type: "button", disabled: panel.busy, on: { click: () => save() } }, "Lưu"),
      open.creating ? null : h("button", { class: "secondary skill-reload", type: "button", on: { click: () => openSkill(open) } }, "Tải lại từ đĩa"),
      h("button", { class: "secondary skill-cancel", type: "button", on: { click: () => { if (open.creating) panel.open = null; else { open.editing = false; open.draft = open.text ?? ""; } draw(); } } }, "Hủy")));
  } else {
    children.push(open.text == null
      ? h("p", { class: "error", text: stateLabel(open.row) })
      : h("pre", { class: "raw skill-text", text: open.text }));
    const actions = [];
    if (editable && open.text != null) actions.push(h("button", { class: "secondary skill-edit", type: "button", on: { click: () => { open.editing = true; open.draft = open.text; draw(); } } }, "Sửa"));
    if (editable) actions.push(h("button", { class: "danger skill-delete", type: "button", disabled: panel.busy, on: { click: () => deleteSkill() } }, "Xoá"));
    actions.push(h("button", { class: "secondary skill-close", type: "button", on: { click: () => { panel.open = null; draw(); } } }, "Đóng"));
    children.push(h("div", { class: "actions" }, ...actions));
  }
  return h("article", { class: "card skill-detail" }, ...children);
}

function workspaceNode() {
  if (!panel.workspaces.length) return null;
  const select = h("select", { class: "skill-workspace", "aria-label": "Workspace", on: { change: () => { panel.workspace = select.value; panel.open = null; reload(); } } },
    h("option", { value: "", text: "Không chọn workspace" }),
    ...panel.workspaces.map((item) => h("option", { value: item.workspace_id, text: item.label, selected: item.workspace_id === panel.workspace })));
  select.value = panel.workspace;
  return h("label", { class: "field" }, h("span", { text: "Workspace" }), select);
}

function createNode() {
  const input = h("input", { type: "text", class: "skill-new-name", maxlength: 64, placeholder: "vd. viet-email", "aria-label": "Tên skill mới" });
  return h("form", { class: "stack skill-create", on: { submit: (event) => { event.preventDefault(); startCreate(input.value); } } },
    h("label", { class: "field" }, h("span", { text: "Tên skill mới" }), input),
    h("div", {}, h("button", { class: "secondary skill-create-button", type: "submit" }, "Tạo skill")));
}

function draw() {
  if (!panel) return;
  const groups = groupSkills(panel.rows);
  const listCard = h("article", { class: "card" },
    h("h2", { text: "Skill" }),
    h("p", { class: "muted", text: "Gõ /tên-skill trong khung chat để dùng một skill cho tin nhắn đó. Skill chỉ là hướng dẫn: không cấp quyền và không chạy script nào." }),
    workspaceNode(),
    groups.length
      ? groups.map((group) => h("section", { class: "skill-group", dataset: { scope: group.scope } },
        h("h3", { text: group.title }),
        h("p", { class: "muted", text: SCOPE_HINTS[group.scope] }),
        h("ul", { class: "rows" }, group.rows.map(rowNode))))
      : h("p", { class: "muted skill-empty", text: "Chưa có skill nào. Tạo skill đầu tiên bên dưới hoặc đặt thư mục <tên>/SKILL.md vào ~/.config/aevra/skills." }),
    panel.message ? h("p", { class: panel.tone === "error" ? "error" : "result", role: panel.tone === "error" ? "alert" : "status", text: panel.message }) : null);
  const createCard = h("article", { class: "card" }, h("h2", { text: "Tạo skill" }), createNode());
  panel.root.replaceChildren(...[listCard, panel.open ? editorNode(panel.open) : null, createCard].filter(Boolean));
}
