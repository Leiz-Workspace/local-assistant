/** Device-local preferences and the settings dialog. */
import { MAX_PASTE_THRESHOLD, parsePasteThreshold } from "./limits.js";
import { describe } from "./api.js";
import { panelErrorText } from "./codes.js";
import { EVERYWHERE, deletesEverywhere, disableSync, enableSync, onSyncStatus, syncOn, syncText } from "./sync.js";
import { confirmDialog, dialog, dialogChoice, h, toast } from "./ui/dom.js";
import { instructionsSettingsView } from "./ui/instructions_view.js";
import { ownerSettingsView } from "./ui/owner_settings.js";
import { modelStatusView, serverStatusView } from "./ui/status_views.js";
import { deleteAll, exportConversations, importConversations, listConversations, storage } from "./store.js";
import { LANE_LABEL } from "./voice/voice.js";
import { AUTO_COMPACT, DEFAULT_AUTO_COMPACT, DEFAULTS, HISTORY, PRESETS, STRATEGIES, THEMES, UUID, sanitize } from "./preferences.js";

export { AUTO_COMPACT, HISTORY, PRESETS, STRATEGIES, THEMES };
const KEY = "aevra-settings";

export const settings = { ...DEFAULTS };
const listeners = new Set();

export function loadSettings() {
  let raw = {};
  try {
    raw = JSON.parse(localStorage.getItem(KEY) || "null") || JSON.parse(localStorage.getItem("aevra-prefs") || "{}") || {};
  } catch {
    raw = {};
  }
  Object.assign(settings, sanitize(raw));
  applyTheme();
}

export function updateSettings(patch) {
  Object.assign(settings, sanitize({ ...settings, ...patch }));
  try { localStorage.setItem(KEY, JSON.stringify(settings)); } catch { /* storage may be unavailable */ }
  applyTheme();
  listeners.forEach((listener) => listener(settings));
}

export function onSettings(listener) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function isUuid(value) {
  return UUID.test(value);
}

const media = window.matchMedia("(prefers-color-scheme: light)");
media.addEventListener?.("change", () => applyTheme());

function applyTheme() {
  const light = settings.theme === "light" || (settings.theme === "system" && media.matches);
  document.documentElement.dataset.theme = light ? "light" : "dark";
}

export function labelOf(list, value) {
  return (list.find(([key]) => key === value) || [value, value])[1];
}

function select(list, value, onChange) {
  const node = h("select", { on: { change: () => onChange(node.value) } }, list.map(([key, label]) => h("option", { value: key, text: label, selected: key === value })));
  return node;
}

function toggle(label, value, onChange, hint) {
  const input = h("input", { type: "checkbox", checked: value, on: { change: () => onChange(input.checked) } });
  return h("label", { class: "toggle" }, input, h("span", {}, h("span", { text: label }), hint ? h("small", { text: hint }) : null));
}

function field(label, control, hint) {
  return h("label", { class: "field" }, h("span", { text: label }), control, hint ? h("small", { class: "muted", text: hint }) : null);
}

function download(name, data) {
  const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: "application/json" }));
  const link = h("a", { href: url, download: name });
  document.body.append(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 2000);
}

export async function exportAll() {
  const conversations = await listConversations();
  const data = await exportConversations(conversations.map((conversation) => conversation.id));
  download(`aevra-conversations-${new Date().toISOString().slice(0, 10)}.json`, data);
  toast(`Đã xuất ${data.conversations.length} hội thoại.`);
}

export function downloadConversation(data, title) {
  const safe = String(title || "hoi-thoai").replace(/[^\p{L}\p{N}_-]+/gu, "-").slice(0, 40) || "hoi-thoai";
  download(`aevra-${safe}.json`, data);
}

/** Where chats are kept, and the switch that also stores them on the server (ADR-255 §2.2). */
function chatStoreFields() {
  const place = h("p", { class: "muted" });
  const line = h("p", { class: "muted", role: "status" });
  const flip = async (on) => {
    if (on) {
      const { length } = (await listConversations()).filter((chat) => chat.by === undefined);
      if (length && !await confirmDialog({ title: "Lưu hội thoại trên máy chủ", message: `Gửi ${length} hội thoại đang có lên máy chủ Aevra?`, confirmLabel: "Gửi và bật" })) return;
      await enableSync();
      return;
    }
    const choice = await dialogChoice({
      title: "Tắt lưu hội thoại trên máy chủ",
      message: "Giữ lại hay xóa bản trên máy chủ?",
      actions: [{ label: "Giữ lại", value: "keep" }, { label: "Xóa bản trên máy chủ", value: "remove", tone: "danger" }, { label: "Hủy", value: null, role: "cancel" }],
    });
    if (choice) await disableSync({ remove: choice === "remove" });
  };
  const box = toggle("Lưu hội thoại trên máy chủ Aevra", false, async (on) => {
    input.disabled = true;
    try {
      await flip(on);
    } catch (error) {
      if (error?.code !== "session_required") toast(panelErrorText(error, describe), "error");
    }
    input.disabled = false;
    draw();
  }, "Hội thoại được giữ trên máy chủ của bạn, mở được từ máy khác cùng tài khoản. Khi cần, Aevra tự xem lại hội thoại cũ để trả lời. Tắt thì hội thoại chỉ nằm trong trình duyệt này.");
  const input = box.querySelector("input");
  const draw = () => {
    // While a question is open the box shows what was asked for.
    if (!input.disabled) input.checked = syncOn();
    place.textContent = `Hội thoại được lưu trong IndexedDB của trình duyệt trên thiết bị này${syncOn() ? "" : "; không đồng bộ lên máy chủ"}.`;
    line.textContent = syncText();
    line.hidden = !line.textContent;
  };
  onSyncStatus(draw);
  draw();
  return [place, box, line];
}

/** Settings sections in navigation order; the dialog opens on "general" for an unknown name. */
export const SETTINGS_SECTIONS = [["general", "Chung"], ["display", "Hiển thị"], ["instructions", "Hướng dẫn tùy chỉnh"], ["model", "Model và context"], ["server", "Năng lực máy chủ"], ["voice", "Giọng nói"], ["workspace", "Workspace"], ["privacy", "Internet và tệp"], ["data", "Dữ liệu"], ["advanced", "Nâng cao"]];
export const AUTO_COMPACT_HINT = "Ngưỡng thấp hơn tốn ít context hơn; Aevra tóm tắt tin nhắn cũ sớm hơn";
export const AUTO_COMPACT_PENDING = "Mặc định đang Off cho tới khi đo xong độ giữ thông tin (HAR-009).";
export const ADVANCED_HINT = "Tùy chọn thí nghiệm HAR-009. Chỉ dùng khi hội thoại chưa có bản tóm tắt và tự động tóm tắt đang Off.";

/** The global auto-compact select of Model và context; a pick is remembered as the owner's choice. */
function autoCompactField() {
  const pending = DEFAULT_AUTO_COMPACT === "off" && !settings.autoCompactChosen;
  return field("Tự động tóm tắt khi đạt", select(AUTO_COMPACT, settings.autoCompact, (value) => updateSettings({ autoCompact: value, autoCompactChosen: true })), pending ? `${AUTO_COMPACT_HINT}. ${AUTO_COMPACT_PENDING}` : `${AUTO_COMPACT_HINT}. Mỗi hội thoại có thể đặt riêng trong mục Context.`);
}

export async function openSettings({ onDataChanged, onBeforeDeleteAll = () => {}, section = "general", voice = null, switchStack = null, onServerSettings = () => {} }) {
  const sections = {
    general: () => [
      field("Giao diện", select(THEMES, settings.theme, (value) => updateSettings({ theme: value }))),
      toggle("Enter để gửi", settings.sendOnEnter, (value) => updateSettings({ sendOnEnter: value }), "Tắt thì dùng Ctrl/Cmd+Enter để gửi."),
      toggle("Luôn mở sidebar trên desktop", settings.alwaysShowSidebar, (value) => updateSettings({ alwaysShowSidebar: value })),
      field("Dán văn bản dài thành file (ký tự)", h("input", { type: "number", min: 0, max: MAX_PASTE_THRESHOLD, step: 1, value: settings.pasteToFile, on: { change: (event) => {
        // A blank or invalid field keeps the saved value; the field always shows what is actually saved.
        const value = parsePasteThreshold(event.target.value, settings.pasteToFile);
        event.target.value = String(value);
        updateSettings({ pasteToFile: value });
      } } }), "0 để tắt. Văn bản dán dài hơn sẽ thành tệp đính kèm."),
    ],
    display: () => [
      toggle("Hiện thống kê sau mỗi câu trả lời", settings.showStats, (value) => updateSettings({ showStats: value })),
      toggle("Hiện phần suy nghĩ của model", settings.showReasoning, (value) => updateSettings({ showReasoning: value })),
      toggle("Tự mở phần suy nghĩ", settings.expandReasoning, (value) => updateSettings({ expandReasoning: value }), "Giữ khối suy nghĩ mở sau khi trả lời xong. Khối bạn tự đóng hay mở vẫn giữ nguyên."),
      toggle("Tự cuộn theo câu trả lời", settings.autoScroll, (value) => updateSettings({ autoScroll: value })),
    ],
    // ADR-207: the global AEVRA.md replaces the old per-browser default system message.
    instructions: () => [instructionsSettingsView({
      workspaceId: settings.workspace,
      migration: settings.instructionsMigration,
      systemPrompt: settings.systemPrompt,
      onMigrationResolved: (state) => updateSettings({ instructionsMigration: state }),
    })],
    model: () => [
      modelStatusView({ switchStack }),
      field("Mức reasoning mặc định", select(PRESETS, settings.preset, (value) => updateSettings({ preset: value })), "Áp dụng cho câu trả lời; tệp Word, Excel, slide luôn soạn ở mức Fast. Mỗi hội thoại có thể đổi riêng ngay ở khung chat."),
      autoCompactField(),
      h("p", { class: "muted", text: "Quy tắc cho mọi cuộc trò chuyện nằm ở mục Hướng dẫn tùy chỉnh (AEVRA.md). Mỗi hội thoại vẫn có thể thêm system message riêng bằng nút + trong khung chat." }),
    ],
    server: () => [serverStatusView()],
    // ADR-208 §6.6: the ADR-187/189 history experiments, unchanged, away from the main context controls.
    advanced: () => [
      h("p", { class: "muted", text: ADVANCED_HINT }),
      field("Chiến lược context", select(STRATEGIES, settings.strategy, (value) => updateSettings({ strategy: value }))),
      field("Chính sách lịch sử", select(HISTORY, settings.history, (value) => updateSettings({ history: value })), "Chỉ Extractive compact lưu phần bị rút gọn vào Context."),
    ],
    voice: () => [
      h("p", { class: "muted", role: "status", text: voice?.describe() || "Chưa đọc được trạng thái giọng nói của máy chủ." }),
      toggle("Bật giọng nói", settings.voiceEnabled, (value) => updateSettings({ voiceEnabled: value }), "Nút micro để đọc chính tả vào khung soạn và nút đọc to trên mỗi câu trả lời. Văn bản nhận dạng không bao giờ tự gửi."),
      toggle("Tự tắt giọng nói sau mỗi lần dùng", settings.voiceAutoRelease, (value) => updateSettings({ voiceAutoRelease: value }), "Giải phóng GPU ngay sau khi nhận dạng hoặc đọc xong; lần sau phải chuẩn bị lại (tối đa 3 lần mỗi 10 phút). Khi tắt, máy chủ tự giải phóng sau 120 giây không dùng."),
      h("div", { class: "field" }, h("span", { text: "Lane" }), h("strong", { class: "voice-lane", text: LANE_LABEL }), h("small", { class: "muted", text: "Qwen3-ASR-0.6B trên GPU và Silero VAD v5 nhận dạng tiếng Việt; VieNeu-TTS giọng Trúc Ly đọc trên CPU. Âm thanh chỉ nằm trong RAM của máy chủ, bị xóa sau mỗi lượt và không lưu trong trình duyệt. Hội thoại bằng giọng nói chưa bật." })),
      h("div", { class: "button-row" }, h("button", { type: "button", class: "secondary", text: "Tắt giọng nói", disabled: !voice?.release, on: { click: () => voice?.release?.() } })),
    ],
    workspace: () => {
      const input = h("input", { type: "text", spellcheck: false, placeholder: "UUID của workspace", value: settings.workspace });
      const result = h("small", { class: "muted", role: "status" });
      input.addEventListener("change", () => {
        const value = input.value.trim();
        if (value && !UUID.test(value)) {
          result.textContent = "Workspace ID phải là UUID hợp lệ.";
          return;
        }
        updateSettings({ workspace: value });
        result.textContent = "Đã lưu.";
      });
      return [field("Workspace mặc định", input, "Dùng cho run, AEVRA.md và skill của workspace trong chat."), result];
    },
    privacy: () => [ownerSettingsView({ onSaved: onServerSettings })],
    data: () => {
      const file = h("input", { type: "file", accept: "application/json,.json", hidden: true, on: { change: async () => {
        const chosen = file.files?.[0];
        if (!chosen) return;
        try {
          const count = await importConversations(JSON.parse(await chosen.text()));
          toast(`Đã nhập ${count} hội thoại.`);
          onDataChanged();
        } catch (error) {
          // The import is all or nothing, so a storage failure leaves no partial conversations behind.
          toast(error?.message === "import_storage_failed"
            ? "Không ghi được vào bộ nhớ trình duyệt (có thể đã hết dung lượng). Chưa nhập hội thoại nào."
            : "Tệp không đúng định dạng xuất của Aevra.", "error");
        }
        file.value = "";
      } } });
      return [
        // A browser without a store of its own has nothing to compare with the server's.
        ...(storage.persistent ? chatStoreFields() : [h("p", { class: "muted", text: "Trình duyệt không cho dùng IndexedDB: hội thoại chỉ giữ tới khi đóng tab." })]),
        h("div", { class: "button-row" },
          h("button", { type: "button", class: "secondary", on: { click: () => exportAll() } }, "Xuất toàn bộ hội thoại"),
          h("button", { type: "button", class: "secondary", on: { click: () => file.click() } }, "Nhập hội thoại"),
          file,
          h("button", { type: "button", class: "danger", on: { click: async () => {
            if (!await confirmDialog({ title: "Xóa toàn bộ lịch sử", message: deletesEverywhere() ? `Xóa mọi hội thoại ${EVERYWHERE}` : "Xóa mọi hội thoại đã lưu trên thiết bị này? Không thể hoàn tác.", confirmLabel: "Xóa tất cả", danger: true })) return;
            await onBeforeDeleteAll();
            await deleteAll();
            toast("Đã xóa toàn bộ lịch sử.");
            onDataChanged();
          } } }, "Xóa toàn bộ lịch sử")),
        h("div", { class: "button-row" }, h("button", { type: "button", class: "secondary", on: { click: async () => {
          if (!await confirmDialog({ title: "Khôi phục mặc định", message: "Đưa mọi thiết lập về mặc định? Lịch sử hội thoại không bị xóa." })) return;
          localStorage.removeItem(KEY);
          localStorage.removeItem("aevra-prefs");
          Object.assign(settings, DEFAULTS);
          updateSettings({});
          toast("Đã khôi phục thiết lập mặc định.");
        } } }, "Khôi phục thiết lập mặc định")),
      ];
    },
  };
  const content = h("div", { class: "settings-content" });
  const nav = h("nav", { class: "settings-nav", "aria-label": "Mục cài đặt" });
  const show = (name) => {
    content.replaceChildren(...sections[name]());
    nav.querySelectorAll("button").forEach((button) => button.setAttribute("aria-current", button.dataset.section === name ? "true" : "false"));
  };
  SETTINGS_SECTIONS.forEach(([name, label]) => nav.append(h("button", { type: "button", dataset: { section: name }, text: label, on: { click: () => show(name) } })));
  show(Object.hasOwn(sections, section) ? section : "general");
  await dialog({ title: "Cài đặt", body: h("div", { class: "settings" }, nav, content), wide: true });
}
