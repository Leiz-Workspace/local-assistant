import assert from "node:assert/strict";
import test from "node:test";
import { PRESETS } from "../apps/harness/static/aevra/preferences.js";
import {
  MAX_SLASH_ITEMS,
  MAX_SLASH_QUERY,
  SLASH_PRESETS,
  SLASH_TIME_ZONE,
  builtinCommands,
  filterCommands,
  moveActive,
  pickActive,
  skillCommands,
  skillSelection,
  slashItems,
  slashKey,
  slashQuery,
  timeText,
} from "../apps/harness/static/aevra/slash.js";
import { TOOL_NAMES } from "../apps/harness/static/aevra/tools.js";

const SKILL = { installation_id: "11111111-1111-4111-8111-111111111111", workspace_id: "22222222-2222-4222-8222-222222222222", id: "deploy-notes", version: "1.2.0", sha256: "x", permissions: [] };
const names = (items) => items.map((item) => item.name);

test("a draft opens the menu only while it is one slash line", () => {
  assert.equal(slashQuery("/"), "");
  assert.equal(slashQuery("/File"), "file");
  assert.equal(slashQuery("/preset   de"), "preset de");
  assert.equal(slashQuery("/time "), "time");
  assert.equal(slashQuery(`/${"a".repeat(MAX_SLASH_QUERY)}`), "a".repeat(MAX_SLASH_QUERY));
  for (const text of ["", "hello", " /file", "/ file", "//note", "/file\nx", "/file\r", "hi /file", `/${"a".repeat(MAX_SLASH_QUERY + 1)}`, null, undefined, 7, ["/file"]]) {
    assert.equal(slashQuery(text), null, JSON.stringify(text));
  }
});

test("built-in commands cover file, system, three presets and time", () => {
  assert.deepEqual(names(builtinCommands()), ["file", "system", "preset fast", "preset balanced", "preset deep", "time"]);
  assert.deepEqual(builtinCommands().map((item) => item.action), [{ type: "file" }, { type: "system" }, { type: "preset", value: "fast" }, { type: "preset", value: "balanced" }, { type: "preset", value: "deep" }, { type: "time" }]);
  assert.deepEqual([...SLASH_PRESETS], ["fast", "balanced", "deep"]);
  for (const value of SLASH_PRESETS) assert.ok(PRESETS.some(([key]) => key === value), value);
  assert.ok(Object.isFrozen(SLASH_PRESETS));
  const keys = builtinCommands().map((item) => item.key);
  assert.equal(new Set(keys).size, keys.length);
});

test("only the preset in use is marked", () => {
  const marked = (preset) => builtinCommands(preset).filter((item) => item.description.includes("(đang dùng)")).map((item) => item.name);
  assert.deepEqual(marked("balanced"), ["preset balanced"]);
  assert.deepEqual(marked("deep"), ["preset deep"]);
  // Presets without a slash command (auto, unlimited) and unknown values mark nothing.
  for (const preset of ["auto", "unlimited", "bogus", null, undefined]) assert.deepEqual(marked(preset), [], String(preset));
  assert.match(builtinCommands().find((item) => item.name === "preset fast").description, /^Fast: /);
});

test("each installed skill becomes a command with the same selection as the + menu", () => {
  const [command] = skillCommands([SKILL]);
  assert.equal(command.name, "deploy-notes");
  assert.equal(command.label, "/deploy-notes");
  assert.equal(command.key, `skill:${SKILL.installation_id}`);
  assert.match(command.description, /deploy-notes@1\.2\.0 · workspace 22222222$/);
  assert.deepEqual(command.action, { type: "skill", skill: { installation_id: SKILL.installation_id, workspace_id: SKILL.workspace_id, label: "deploy-notes@1.2.0" } });
  assert.deepEqual(command.action.skill, skillSelection(SKILL));
});

test("malformed skill rows and non-list answers are skipped", () => {
  const broken = [
    null,
    "deploy",
    { ...SKILL, id: undefined },
    { ...SKILL, id: "Deploy" },
    { ...SKILL, id: "1deploy" },
    { ...SKILL, id: "deploy notes" },
    { ...SKILL, id: `a${"b".repeat(64)}` },
    { ...SKILL, version: 1 },
    { ...SKILL, version: "" },
    { ...SKILL, version: "v".repeat(65) },
    { ...SKILL, installation_id: "" },
    { ...SKILL, workspace_id: null },
  ];
  assert.deepEqual(skillCommands(broken), []);
  assert.equal(skillCommands([...broken, SKILL]).length, 1);
  assert.equal(skillCommands([{ ...SKILL, id: `a${"b".repeat(63)}` }]).length, 1);
  for (const value of [null, undefined, {}, "x", 3]) assert.deepEqual(skillCommands(value), [], String(value));
});

test("filtering puts name prefixes before other matches and keeps list order", () => {
  const commands = [...builtinCommands(), ...skillCommands([{ ...SKILL, id: "deploy" }])];
  assert.deepEqual(names(filterCommands(commands, "")), ["file", "system", "preset fast", "preset balanced", "preset deep", "time", "deploy"]);
  assert.deepEqual(names(filterCommands(commands, "p")), ["preset fast", "preset balanced", "preset deep"]);
  assert.deepEqual(names(filterCommands(commands, "preset ")), ["preset fast", "preset balanced", "preset deep"]);
  assert.deepEqual(names(filterCommands(commands, "preset")), ["preset fast", "preset balanced", "preset deep"]);
  assert.deepEqual(names(filterCommands(commands, "fast")), ["preset fast"]);
  assert.deepEqual(names(filterCommands(commands, "de")), ["deploy", "preset deep"]);
  assert.deepEqual(names(filterCommands(commands, "preset deep")), ["preset deep"]);
  assert.deepEqual(names(filterCommands(commands, "time")), ["time"]);
  // One letter matches name prefixes only, so "/s" does not list every name containing an s.
  assert.deepEqual(names(filterCommands(commands, "s")), ["system"]);
  assert.deepEqual(names(filterCommands(commands, "t")), ["time"]);
  assert.deepEqual(names(filterCommands(commands, "st")), ["system", "preset fast"]);
  assert.deepEqual(filterCommands(commands, "zzz"), []);
  assert.deepEqual(filterCommands(commands, null), []);
  assert.deepEqual(filterCommands(null, ""), []);
});

test("the bare menu keeps room for skills after every built-in and tool", () => {
  assert.ok(MAX_SLASH_ITEMS >= 22 && MAX_SLASH_ITEMS <= 24, String(MAX_SLASH_ITEMS));
  const allTools = { enabled: true, tools: Object.fromEntries(TOOL_NAMES.map((name) => [name, true])) };
  const skills = Array.from({ length: 10 }, (_, index) => ({ ...SKILL, installation_id: `id-${index}`, id: `skill-${index}` }));
  const items = slashItems("/", { tools: allTools, skills });
  assert.equal(items.length, MAX_SLASH_ITEMS);
  const fixed = items.filter((item) => !item.key.startsWith("skill:")).length;
  // Built-ins and tools always fit, and at least two skills still show on the bare list.
  assert.equal(fixed, 5 + TOOL_NAMES.length);
  assert.ok(MAX_SLASH_ITEMS - fixed >= 2);
  assert.equal(items.at(-1).key, `skill:id-${MAX_SLASH_ITEMS - fixed - 1}`);
});

test("the menu shows at most MAX_SLASH_ITEMS commands", () => {
  const many = Array.from({ length: 30 }, (_, index) => ({ ...SKILL, installation_id: `id-${index}`, id: `skill-${index}` }));
  const items = slashItems("/", { skills: many });
  assert.equal(items.length, MAX_SLASH_ITEMS);
  assert.deepEqual(names(items).slice(0, 6), ["file", "system", "preset fast", "preset balanced", "preset deep", "time"]);
  assert.equal(slashItems("/skill-2", { skills: many }).length, 11);
});

test("slashItems combines parsing, built-ins and skills", () => {
  assert.deepEqual(names(slashItems("/pre", { preset: "deep" })), ["preset fast", "preset balanced", "preset deep"]);
  assert.match(slashItems("/preset d", { preset: "deep" })[0].description, /\(đang dùng\)$/);
  assert.deepEqual(names(slashItems("/dep", { skills: [SKILL] })), ["deploy-notes"]);
  // A slash at the start of an ordinary message (a path, for example) matches nothing, so no menu opens.
  assert.deepEqual(slashItems("/home/user/notes.txt"), []);
  assert.deepEqual(slashItems("xin chào"), []);
  assert.deepEqual(slashItems("/time\nmấy giờ"), []);
  assert.deepEqual(names(slashItems("/file")), ["file"]);
  assert.deepEqual(names(slashItems("/FILE")), ["file"]);
  assert.deepEqual(slashItems("/"), slashItems("/", {}));
});

test("the highlight follows the same command when the list changes", () => {
  const before = slashItems("/");
  const after = slashItems("/", { skills: [SKILL] });
  assert.equal(pickActive(after, before[3].key), 3);
  assert.equal(pickActive(slashItems("/p"), "preset:deep"), 2);
  assert.equal(pickActive(slashItems("/t"), "preset:deep"), 0);
  assert.equal(pickActive(slashItems("/t"), undefined), 0);
  assert.equal(pickActive([], "file"), -1);
});

test("arrow keys wrap around the list", () => {
  assert.equal(moveActive(0, 1, 3), 1);
  assert.equal(moveActive(2, 1, 3), 0);
  assert.equal(moveActive(0, -1, 3), 2);
  assert.equal(moveActive(-1, 1, 3), 0);
  assert.equal(moveActive(-1, -1, 3), 2);
  assert.equal(moveActive(5, 1, 3), 0);
  assert.equal(moveActive(0, 1, 1), 0);
  assert.equal(moveActive(0, 1, 0), -1);
});

test("Enter selects while the menu is open, IME composition is left alone", () => {
  assert.equal(slashKey({ key: "Enter" }), "select");
  // Every Enter picks a command while the menu is open, so a modifier never sends "/file" as text.
  for (const modifier of ["shiftKey", "ctrlKey", "metaKey", "altKey"]) assert.equal(slashKey({ key: "Enter", [modifier]: true }), "select", modifier);
  assert.equal(slashKey({ key: "Enter", isComposing: true }), null);
  assert.equal(slashKey({ key: "Enter", keyCode: 229 }), null);
  assert.equal(slashKey({ key: "ArrowDown" }), "next");
  assert.equal(slashKey({ key: "ArrowUp" }), "previous");
  assert.equal(slashKey({ key: "ArrowDown", shiftKey: true }), null);
  assert.equal(slashKey({ key: "ArrowUp", altKey: true }), null);
  assert.equal(slashKey({ key: "ArrowDown", isComposing: true }), null);
  for (const key of ["Tab", "Escape", "a", "/", "Home", "End"]) assert.equal(slashKey({ key }), null, key);
  assert.equal(slashKey(null), null);
  assert.equal(slashKey(undefined), null);
});

test("/time shows Asia/Ho_Chi_Minh time with the Vietnamese weekday", () => {
  const text = timeText(new Date("2026-11-30T07:05:00Z"));
  assert.match(text, /^Bây giờ là 14:05, thứ Hai 2026-11-30 \(Asia\/Ho_Chi_Minh, /);
  assert.ok(text.includes(SLASH_TIME_ZONE));
  assert.match(text, /máy chủ\.$/);
  assert.match(timeText(new Date("2026-11-29T05:00:00Z")), /12:00, Chủ nhật 2026-11-29/);
});

test("/time rolls the date at local midnight and the new year", () => {
  assert.match(timeText(new Date("2026-11-30T16:59:00Z")), /23:59, thứ Hai 2026-11-30/);
  assert.match(timeText(new Date("2026-11-30T17:00:00Z")), /00:00, thứ Ba 2026-12-01/);
  assert.match(timeText(new Date("2026-12-31T17:30:00Z")), /00:30, thứ Sáu 2027-01-01/);
  assert.match(timeText(new Date("2026-12-31T16:59:59.999Z")), /23:59, thứ Năm 2026-12-31/);
});

test("/time refuses anything but a valid Date", () => {
  for (const value of [new Date("not a date"), Date.now(), "2026-11-30", null, undefined, {}]) {
    assert.throws(() => timeText(value), TypeError, String(value));
  }
});

const CHAT_TOOLS = { enabled: true, tools: { search: true, fetch: true, time: true, calc: true, read: true, kb: true, docx: true, xlsx: false, md: true, csv: true, convert: true, "edit-docx": true, image: false } };

test("phase 1 tools join the menu after the built-ins and before skills", () => {
  const items = slashItems("/", { tools: CHAT_TOOLS, skills: [SKILL] });
  // The server runs /time, so the device-clock /time gives way to the tool.
  // With /pdf and /pptx (ADR-209) built-ins and tools fill 20 rows; MAX_SLASH_ITEMS keeps room for skills.
  assert.deepEqual(names(items), ["file", "system", "preset fast", "preset balanced", "preset deep", "search", "fetch", "time", "calc", "read", "kb", "docx", "xlsx", "md", "csv", "pdf", "pptx", "convert", "edit-docx", "image", "deploy-notes"]);
  assert.ok(items.length <= MAX_SLASH_ITEMS);
  assert.deepEqual(names(slashItems("/dep", { tools: CHAT_TOOLS, skills: [SKILL] })), ["deploy-notes"]);
  assert.equal(items.find((item) => item.name === "time").action.type, "tool");
  assert.equal(items.find((item) => item.name === "xlsx").disabled, true);
  assert.deepEqual(names(slashItems("/edit", { tools: CHAT_TOOLS })), ["edit-docx"]);
  assert.deepEqual(names(slashItems("/ed", { tools: CHAT_TOOLS })), ["edit-docx", "preset balanced"]);
  assert.deepEqual(names(slashItems("/s", { tools: CHAT_TOOLS })), ["system", "search"]);
  assert.deepEqual(names(slashItems("/c", { tools: CHAT_TOOLS })), ["calc", "csv", "convert"]);
  assert.deepEqual(names(slashItems("/k", { tools: CHAT_TOOLS })), ["kb"]);
  // /image is listed but disabled until the server's image backend is ready.
  // "/im" also matches inside "time"; prefix matches come first.
  const image = slashItems("/im", { tools: CHAT_TOOLS });
  assert.deepEqual(names(image), ["image", "time"]);
  assert.equal(image[0].disabled, true);
  assert.match(image[0].description, /tạo artifact mới · máy chủ chưa bật$/);
  const ready = slashItems("/image", { tools: { ...CHAT_TOOLS, tools: { ...CHAT_TOOLS.tools, image: true } } });
  assert.equal(ready[0].disabled, false);
  assert.deepEqual(ready[0].action, { type: "tool", name: "image", template: "/image " });
  assert.deepEqual(slashItems("/search giá", { tools: CHAT_TOOLS }), []);
});

test("without server tools the menu keeps the device-clock /time and lists no tool", () => {
  for (const tools of [null, { enabled: false, tools: CHAT_TOOLS.tools }]) {
    const items = slashItems("/", { tools });
    assert.deepEqual(names(items), ["file", "system", "preset fast", "preset balanced", "preset deep", "time"]);
    assert.deepEqual(items.at(-1).action, { type: "time" });
  }
  // Tools enabled but /time not available: the local one stays beside the disabled tool entry.
  const items = slashItems("/ti", { tools: { enabled: true, tools: { time: false } } });
  assert.deepEqual(items.map((item) => [item.key, Boolean(item.disabled)]), [["time", false], ["tool:time", true]]);
});
