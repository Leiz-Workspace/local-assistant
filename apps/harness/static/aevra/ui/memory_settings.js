/** Settings › Bộ nhớ (ADR-262): the two switches, the summary, the reset and the state of the store. */
import { api, describe } from "../api.js";
import { serviceReason } from "../capabilities.js";
import { memoryApprovalErrorText } from "../codes.js";
import { liveMemoryStatus, summaryMeta } from "../memory.js";
import { announce, confirmDialog, h } from "./dom.js";
import { client } from "./instructions_view.js";
import { memoryPanelChanged } from "./memory_panel.js";

const SUMMARY_POLL_MS = 3000;
const SUMMARY_POLLS = 20;
const running = (summary) => summary?.state === "queued" || summary?.state === "running";

/** The section's content; `onChange()` runs after every change of the store. */
export function memorySettingsView({ onChange = memoryPanelChanged } = {}) {
  const host = h("div", { class: "memory-settings", tabindex: "-1" });
  const state = { data: null, status: {}, message: "", tone: "muted", busy: false, polling: false };

  const load = async () => {
    try {
      const [data, status] = await Promise.all([client.load(), api("/status").catch(() => ({}))]);
      Object.assign(state, { data, status });
    } catch (error) {
      if (error?.code === "session_required") return;
      host.replaceChildren(h("p", { class: "error", role: "alert", text: `Không tải được bộ nhớ: ${describe(error)}` }), h("div", { class: "button-row" }, h("button", { type: "button", class: "secondary", text: "Thử lại", on: { click: load } })));
      return;
    }
    draw();
    poll();
  };

  const say = (text, tone = "muted") => {
    Object.assign(state, { message: text, tone });
    if (text) announce(text);
  };

  const act = async (run, success) => {
    if (state.busy) return;
    state.busy = true;
    draw();
    try {
      await run();
      say(success);
    } catch (error) {
      if (error?.code === "session_required") return;
      say(memoryApprovalErrorText(error, describe), "error");
    } finally {
      state.busy = false;
    }
    await load();
    onChange();
  };

  /** While a summary is queued or running, reload every few seconds (bounded) as long as it is shown. */
  const poll = async () => {
    if (state.polling || !running(state.data?.summary)) return;
    state.polling = true;
    try {
      for (let index = 0; index < SUMMARY_POLLS && running(state.data?.summary); index += 1) {
        await new Promise((resolve) => window.setTimeout(resolve, SUMMARY_POLL_MS));
        if (!host.isConnected) return;
        if (!state.busy) await load();
      }
    } finally {
      state.polling = false;
    }
  };

  const toggle = (key, label, hint) => {
    const { settings } = state.data;
    const input = h("input", { type: "checkbox", checked: settings[key], disabled: state.busy, dataset: { focus: key }, on: { change: () => act(() => client.setSettings({ ...settings, [key]: input.checked }), `Đã ${input.checked ? "bật" : "tắt"} ${label}.`) } });
    return h("label", { class: "toggle" }, input, h("span", {}, h("span", { text: label }), h("small", { text: hint })));
  };

  const reset = async () => {
    if (!await confirmDialog({ title: "Xóa toàn bộ bộ nhớ", message: "Xóa mọi ghi nhớ, tóm tắt, lịch sử hoàn tác và đề xuất đang chờ? Không thể hoàn tác. Cài đặt Dùng bộ nhớ và Tự lưu được giữ nguyên.", confirmLabel: "Xóa toàn bộ", danger: true })) return;
    await act(() => client.reset(), "Đã xóa toàn bộ bộ nhớ.");
  };

  function content() {
    const { data, status, message, tone, busy } = state;
    const service = serviceReason("memory_service", status.memory_service);
    const diagnostic = h("p", { class: "muted memory-diagnostic", text: `Dịch vụ memory PostgreSQL (API/CLI): ${service?.text || "máy chủ không báo trạng thái"}` });
    if (!data.enabled) return [h("p", { class: "muted", text: "Máy chủ này chưa bật bộ nhớ của Aevra (thiếu thư mục trạng thái), nên Aevra chưa ghi nhớ được gì." }), diagnostic];
    const row = status.memory ? serviceReason("memory", liveMemoryStatus(status.memory, data)) : null;
    const { summary } = data;
    return [
      row ? h("p", { class: "status-row" }, h("span", { class: `dot ${row.tone}`, "aria-hidden": "true" }), h("span", { class: "muted", text: row.text })) : null,
      toggle("use_memory", "Dùng bộ nhớ", "Aevra đọc các ghi nhớ này trong mọi cuộc trò chuyện"),
      toggle("auto_save", "Tự lưu", data.autoSaveAvailable ? "Aevra tự ghi nhớ điều bạn nói về bản thân; bạn có thể hoàn tác" : "Aevra tự ghi nhớ điều bạn nói về bản thân (model đang chạy không tự ghi được); bạn có thể hoàn tác"),
      h("section", { class: "settings-group", "aria-label": "Tóm tắt bộ nhớ" },
        h("h3", { text: "Tóm tắt bộ nhớ" }),
        h("p", { class: "muted", text: "Chỉ dùng khi bộ nhớ quá dài để gửi hết vào chat." }),
        summary.text ? h("p", { class: "memory-summary-text", text: summary.text }) : null,
        h("p", { class: "muted", role: "status", text: summaryMeta(summary, data.entries.length) }),
        h("div", { class: "button-row" }, h("button", { type: "button", class: "secondary", dataset: { focus: "summary-regenerate" }, disabled: !data.autoSaveAvailable || running(summary) || busy, text: "Tạo lại tóm tắt", on: { click: () => act(() => client.regenerateSummary(), "Đang tạo lại tóm tắt bộ nhớ.") } })),
        data.autoSaveAvailable ? null : h("p", { class: "muted", text: "Model đang chạy không tạo được tóm tắt." })),
      message ? h("p", { class: tone === "error" ? "error" : "result", role: tone === "error" ? "alert" : "status", text: message }) : null,
      h("div", { class: "button-row" }, h("button", { type: "button", class: "danger", dataset: { focus: "reset" }, disabled: busy || (!data.entries.length && !data.proposals.length && !summary.text), text: "Xóa toàn bộ bộ nhớ", on: { click: reset } })),
      diagnostic,
    ].filter(Boolean);
  }

  function draw() {
    const focused = host.contains?.(document.activeElement) ? document.activeElement?.dataset?.focus : null;
    host.replaceChildren(...content());
    if (focused) (host.querySelector?.(`[data-focus="${focused}"]:not([disabled])`) || host).focus?.();
  }

  host.replaceChildren(h("p", { class: "muted", role: "status", text: "Đang tải…" }));
  host.ready = load();
  return host;
}
