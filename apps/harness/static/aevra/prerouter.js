/**
 * Deterministic pre-router (plan §3.1 deliverable 9): fixed rules over the draft that only suggest a
 * /tool command as a chip. Nothing here runs a tool or sends text; the owner picks a chip or not.
 * No DOM, unit-tested in Node.
 */
import { TOOL_NAMES, commandTool } from "./tools.js";

// Rule identifiers in evaluation order; route_hints.py accepts exactly these.
export const ROUTE_RULES = Object.freeze(["url", "attachment_edit", "create_word", "create_excel", "create_image", "date_question", "kb_documents", "search_keyword", "create_music"]);
export const MAX_SUGGESTIONS = 3;
// Longer drafts get no suggestion, so the rules stay cheap on every keystroke.
export const MAX_ROUTE_TEXT = 4000;
// The server refuses a tool argument longer than this.
export const MAX_ARGUMENT = 2048;
const SEARCH_QUERY_CHARS = 256;
// The server refuses a query over 512 UTF-8 bytes; keep a margin.
export const SEARCH_QUERY_BYTES = 500;
const LABEL_CHARS = 48;

const LETTER = "\\p{L}\\p{N}";
const words = (source) => new RegExp(`(?<![${LETTER}])(?:${source})(?![${LETTER}])`, "u");

const URL_TEXT = /(?:https?:\/\/|(?<![\p{L}\p{N}@.\/])www\.)[^\s<>"'`]+/iu;
// "giá" (price) but not "giá trị" (value) or "đánh giá" (review).
const SEARCH = words("tìm|search|mới nhất|(?<!đánh )giá(?! trị)");
const DATE = words("hôm nay là ngày|hôm nay ngày|ngày hôm nay|ngày mấy|ngày bao nhiêu|thứ mấy|mấy giờ|bây giờ là|what time|what day|today'?s date|what is the date|what's the date");
// Questions about the owner's own uploads: "tài liệu đã tải lên", "trong tệp", "in my files".
const KB = words("(?:tài liệu|tệp|file)(?: [\\p{L}]+){0,2} đã (?:tải lên|upload|index)|trong (?:các |những )?(?:tệp|tài liệu|file)(?: đã tải lên)?|in my (?:files|documents|uploads)|uploaded (?:files|documents)");
const EDIT = words("sửa|chỉnh|chỉnh sửa|edit");
const CREATE = "(?:tạo|create|make)";
const WORD_TARGET = "(?:word|docx)";
const EXCEL_TARGET = "(?:excel|xlsx|bảng tính)";
const near = (target, verb = CREATE) => new RegExp(`(?<![${LETTER}])${verb}(?![${LETTER}])[^\\n]{0,40}?(?<![${LETTER}])${target}(?![${LETTER}])`, "u");
const CREATE_WORD = near(WORD_TARGET);
const CREATE_EXCEL = near(EXCEL_TARGET);
// Words that may stand between a verb and its object: "tạo cho tôi một bức ảnh", "make me a picture".
const FILLER = "(?:một|1|cái|bức|tấm|vài|mấy|những|các|cho|tôi|mình|em|giúp|hộ|giùm|dùm|a|an|the|some|me|us|one|new)";
// The target is the verb's object: only filler words may stand between them, so "tạo file Word có
// hình ảnh minh họa" does not make "hình ảnh" the thing being created.
const object = (target, verb, filler = FILLER) => new RegExp(`(?<![${LETTER}])${verb}(?![${LETTER}])(?:\\s+${filler}(?![${LETTER}])){0,4}\\s+${target}(?![${LETTER}])`, "u");
// "tạo ảnh", "vẽ con mèo", "generate an image"; not "ảnh hưởng" (influence), "hình thức" (form),
// "tranh luận" (debate) or drawing a chart or diagram, which is a document task.
const IMAGE_TARGET = "(?:hình ảnh|ảnh(?! hưởng)|hình(?! thức| như)|tranh(?! luận| chấp| cãi| thủ| cử| giành)|image|picture|illustration)";
const CREATE_IMAGE = object(IMAGE_TARGET, "(?:tạo|create|make|generate)");
// Creating a document, slide deck or table whose content may mention pictures: no /image chip then.
const DOCUMENT_TARGET = "(?:slides?|trình chiếu|powerpoint|pptx|báo cáo|tài liệu|văn bản|bảng|document|report|presentation|spreadsheet|table)";
const CREATE_DOCUMENT = object(DOCUMENT_TARGET, "(?:tạo|create|make|generate|soạn|viết|write)", `(?:${FILLER}|file|tệp|bài|bản|bộ)`);
// "tạo bài hát", "sáng tác một bản nhạc", "make some background music"; not "nhạc sĩ" (composer),
// "nhạc cụ" (instrument) or a music video.
const MUSIC_TARGET = "(?:(?:bài|bản|đoạn|khúc) (?:hát|nhạc)|bài ca(?! dao)|ca khúc|nhạc(?! sĩ| sỹ| cụ| viện| công| trưởng| kịch| lý)|(?:background |instrumental )?music(?! videos?| players?| playlists?| apps?)|songs?|instrumental|jingle)";
const CREATE_MUSIC = object(MUSIC_TARGET, "(?:tạo|create|make|generate|sáng tác|soạn|viết|làm|write|compose)");
// With this many lines after the first one, the server takes them as the owner's own lyrics.
const LYRIC_LINES = 3;
const DRAW = words("vẽ|draw|sketch|paint");
const CHART = words("biểu đồ|đồ thị|sơ đồ|lưu đồ|bảng|chart|graph|diagram|plot|table|flowchart");

// Smart punctuation (macOS, iOS, many mobile keyboards) types U+2019/U+2018 for an apostrophe.
function normalized(text) {
  return text.normalize("NFC").toLowerCase().replace(/[\u2018\u2019]/g, "'");
}

/** The first URL in the text with trailing sentence punctuation removed, or null. */
export function firstUrl(text) {
  const match = URL_TEXT.exec(text);
  if (!match) return null;
  let url = match[0].replace(/[.,;:!?'"»”’]+$/u, "");
  // A closing bracket belongs to the URL only when the URL opened one.
  while (/[)\]}]$/.test(url)) {
    const close = url.at(-1);
    const open = { ")": "(", "]": "[", "}": "{" }[close];
    if (url.split(open).length >= url.split(close).length) break;
    url = url.slice(0, -1);
  }
  return url.length > 8 && url.length <= MAX_ARGUMENT ? url : null;
}

function shorten(text, max) {
  return text.length > max ? `${text.slice(0, max - 1)}…` : text;
}

function oneLine(text) {
  return text.replace(/\s+/g, " ").trim();
}

const utf8 = new TextEncoder();

/** A search query from the draft: one line, cut at a word boundary to SEARCH_QUERY_CHARS and SEARCH_QUERY_BYTES. */
export function searchQuery(text) {
  const line = oneLine(text);
  // The server counts UTF-8 bytes; Vietnamese letters take two or three each.
  let cut = "";
  let bytes = 0;
  for (const character of line) {
    const size = utf8.encode(character).length;
    if (cut.length >= SEARCH_QUERY_CHARS || bytes + size > SEARCH_QUERY_BYTES) break;
    cut += character;
    bytes += size;
  }
  if (cut === line) return line;
  const space = cut.lastIndexOf(" ");
  return space > cut.length / 2 ? cut.slice(0, space) : cut;
}

const KEPT_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** The /music draft: one line, or the request line followed by the owner's lyrics line by line. */
function musicCommand(draft) {
  const [head, ...rest] = draft.split(/\r?\n/);
  if (rest.filter((line) => line.trim()).length < LYRIC_LINES) return `/music ${oneLine(draft)}`;
  return `/music ${oneLine(head)}\n${rest.join("\n")}`;
}

/** The draft's .docx attachments as { name, id }; id is the kept upload's UUID or null. */
function docxAttachments(attachments) {
  return (Array.isArray(attachments) ? attachments : [])
    .map((item) => (typeof item === "string" ? { name: item, id: null } : { name: item?.name, id: KEPT_ID.test(item?.fileId || "") ? item.fileId.toLowerCase() : null }))
    .filter(({ name }) => typeof name === "string" && /\.docx$/i.test(name));
}

/**
 * Suggest up to MAX_SUGGESTIONS /tool commands for a draft.
 * available: a Set of tool names the server can run now (from /status), or null when tools are off.
 * Returns { rules, suggestions: [{ tool, rule, command, label }] }; command is the full draft text the chip puts back.
 */
export function suggestTools(text, { attachments = [], available = null } = {}) {
  const empty = { rules: [], suggestions: [] };
  if (!(available instanceof Set) || !available.size || typeof text !== "string") return empty;
  const draft = text.trim();
  if (!draft || draft.length > MAX_ROUTE_TEXT || draft.startsWith("/")) return empty;
  const lower = normalized(draft);
  const rules = [];
  const suggestions = [];
  const offer = (rule, tool, command, label) => {
    if (!rules.includes(rule)) rules.push(rule);
    if (!available.has(tool) || suggestions.some((item) => item.tool === tool && item.command === command)) return;
    // The command's first line is the argument the server checks: no control characters, bounded length.
    const head = command.split("\n", 1)[0];
    if (head.length > MAX_ARGUMENT + tool.length + 2 || /[\u0000-\u0009\u000b-\u001f\u007f-\u009f]/.test(head)) return;
    suggestions.push({ tool, rule, command, label: shorten(label, LABEL_CHARS) });
  };

  const url = firstUrl(draft);
  if (url) offer("url", "fetch", `/fetch ${url}\n${draft}`, `/fetch ${url.replace(/^https?:\/\//i, "")}`);
  // Explicitly suggest the two-step path for Vietnamese/English "search then open/read" requests.
  const chain = /(?:tìm|search|find|tra cứu)[^\n]{0,80}(?:rồi|sau đó|then|and then|mở|open|đọc|read)/iu.test(draft);
  if (chain && available.has("search") && available.has("fetch") && url === null) {
    offer("search_keyword", "search", `/search ${searchQuery(draft)}`, "/search: tìm trước, mở nguồn sau");
  }

  const docx = docxAttachments(attachments);
  if (docx.length && EDIT.test(lower)) {
    if (docx.length === 1) offer("attachment_edit", "edit-docx", `/edit-docx ${draft}`, `/edit-docx ${docx[0].name}`);
    else {
      // The kept file's id names exactly this upload; a quoted name is the fallback.
      for (const { name, id } of docx.slice(0, 2)) {
        if (id) offer("attachment_edit", "edit-docx", `/edit-docx ${id} ${draft}`, `/edit-docx ${name}`);
        else if (!name.includes("\"")) offer("attachment_edit", "edit-docx", `/edit-docx "${name}" ${draft}`, `/edit-docx ${name}`);
      }
    }
  }
  const createWord = CREATE_WORD.test(lower);
  const createExcel = CREATE_EXCEL.test(lower);
  if (createWord) offer("create_word", "docx", `/docx ${draft}`, "/docx: tạo tệp Word");
  if (createExcel) offer("create_excel", "xlsx", `/xlsx ${draft}`, "/xlsx: tạo bảng tính Excel");
  // An attached file is this turn's subject ("tạo ảnh từ tệp này" means reading it), so no chip then.
  const noFiles = !(Array.isArray(attachments) && attachments.length);
  // A picture asked for inside a document ("tạo file Word có hình ảnh minh họa") belongs to that document.
  const documentTask = createWord || createExcel || CREATE_DOCUMENT.test(lower);
  if (noFiles && !documentTask && (CREATE_IMAGE.test(lower) || (DRAW.test(lower) && !CHART.test(lower)))) offer("create_image", "image", `/image ${oneLine(draft)}`, "/image: tạo ảnh");
  if (DATE.test(lower)) offer("date_question", "time", `/time\n${draft}`, "/time: ngày giờ máy chủ");
  // An attached file is already evidence for this turn; /kb is for files uploaded earlier.
  // A question about the owner's own documents goes to /kb first and is not sent to web search.
  const kb = !(Array.isArray(attachments) && attachments.length) && KB.test(lower);
  if (kb) {
    const query = searchQuery(draft);
    const rest = query === oneLine(draft) && !draft.includes("\n") ? "" : `\n${draft}`;
    offer("kb_documents", "kb", `/kb ${query}${rest}`, "/kb: tra tài liệu đã index");
  }
  if (SEARCH.test(lower) && !(kb && available.has("kb"))) {
    const query = searchQuery(draft);
    const rest = query === oneLine(draft) && !draft.includes("\n") ? "" : `\n${draft}`;
    offer("search_keyword", "search", `/search ${query}${rest}`, `/search ${query}`);
  }
  if (noFiles && !documentTask && CREATE_MUSIC.test(lower)) offer("create_music", "music", musicCommand(draft), "/music: tạo bài nhạc");
  return { rules, suggestions: suggestions.slice(0, MAX_SUGGESTIONS) };
}

/** The content-free body for POST /route-hints, or null when there is nothing to report. */
export function routeHint(event, route, { text = "", attachments = 0 } = {}) {
  if (!["accepted", "dismissed", "sent"].includes(event)) return null;
  const rules = (route?.rules || []).filter((rule) => ROUTE_RULES.includes(rule));
  const tools = [...new Set((route?.suggestions || []).map((item) => item.tool).filter((tool) => TOOL_NAMES.includes(tool)))].slice(0, MAX_SUGGESTIONS);
  const chosen = event === "dismissed" ? null : commandTool(text);
  const count = Number.isInteger(attachments) ? Math.min(4, Math.max(0, attachments)) : 0;
  return { event, rules, tools, chosen, attachments: count };
}
