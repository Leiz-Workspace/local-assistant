/** Settings › Hướng dẫn tùy chỉnh: the global AEVRA.md editor and the active workspace's AEVRA.md preview (ADR-207). */
import { api, describe, patch, post, put, remove } from "../api.js";
import { MAX_INSTRUCTIONS_BYTES, WORKSPACE_GONE, WORKSPACE_REFUSALS, globalInstructionsText, isUuid, memoryClient, utf8Bytes, workspaceGate, workspaceInstructionsText } from "../memory.js";
import { announce, confirmDialog, h } from "./dom.js";

export const client = memoryClient({ get: (path, options) => api(path, options), post, put, patch, remove });

export const CHANGED_TEXT = "Tệp đã được sửa ở nơi khác; tải lại?";
export const CLI_EDIT = "aevra instructions edit";

/**
 * GET /instructions for the global file and, when one is set, the default workspace. A workspace the
 * server no longer knows is marked refused for this page's session and the global file is read alone;
 * `workspaceGone` then tells the caller to show WORKSPACE_GONE.
 */
export async function loadInstructions(workspaceId) {
  const workspace = isUuid(workspaceId) && !workspaceGate.refused(workspaceId) ? workspaceId : null;
  if (!workspace) return { ...(await client.instructions()), workspaceGone: isUuid(workspaceId) && workspaceGate.refused(workspaceId) };
  try {
    const result = await client.instructions(workspace);
    workspaceGate.mark(workspace, true);
    return { ...result, workspaceGone: false };
  } catch (error) {
    if (!WORKSPACE_REFUSALS.has(error?.code)) throw error;
    workspaceGate.mark(workspace, false);
    return { ...(await client.instructions()), workspaceGone: true };
  }
}

const MIGRATION_NOTES = {
  conflict: "System message mặc định cũ (trong trình duyệt) khác với AEVRA.md hiện có nên chưa được chuyển. Bạn có thể thêm nó vào cuối hướng dẫn rồi bấm Lưu.",
  too_large: "System message mặc định cũ dài hơn 8192 byte nên chưa chuyển được. Nội dung đã được điền vào ô bên dưới; hãy rút gọn rồi bấm Lưu.",
};

/**
 * The section's content. `migration` is preferences.instructionsMigration and `systemPrompt` the old
 * default system message; `onMigrationResolved("done")` runs once a save contains that text.
 */
export function instructionsSettingsView({ workspaceId = "", migration = "", systemPrompt = "", onMigrationResolved = () => {} } = {}) {
  const host = h("div", { class: "instructions-view", tabindex: "-1" });
  let loaded = null;
  let migrationState = migration;

  const load = async () => {
    const hadFocus = host.contains?.(document.activeElement);
    host.setAttribute("aria-busy", "true");
    host.replaceChildren(h("p", { class: "muted", role: "status", text: "Đang tải…" }));
    try {
      loaded = await loadInstructions(workspaceId);
      host.replaceChildren(...content());
    } catch (error) {
      if (error?.code === "session_required") host.replaceChildren();
      else host.replaceChildren(h("p", { class: "error", role: "alert", text: `Không tải được AEVRA.md: ${describe(error)}` }), h("div", { class: "button-row" }, h("button", { type: "button", class: "secondary", text: "Thử lại", on: { click: () => load() } })));
    } finally {
      host.removeAttribute("aria-busy");
      if (hadFocus && (!document.activeElement || document.activeElement === document.body)) host.focus();
    }
  };

  function content() {
    const global = loaded.global;
    const prefill = migrationState === "too_large" && global && !global.text.trim() ? systemPrompt : "";
    const area = h("textarea", {
      class: "instructions-editor",
      id: "instructions-editor",
      rows: 14,
      spellcheck: false,
      "aria-describedby": "instructions-counter instructions-status",
      value: prefill || global?.text || "",
      disabled: global?.state === "unsafe_permissions" || global?.state === "unreadable",
    });
    const counter = h("small", { id: "instructions-counter", class: "muted" });
    const result = h("p", { class: "result", role: "status" });
    const save = h("button", { type: "submit", class: "primary", text: "Lưu" });
    const conflict = h("div", { class: "instructions-conflict", hidden: true },
      h("p", { class: "error", role: "alert", text: CHANGED_TEXT }),
      h("div", { class: "button-row" }, h("button", { type: "button", class: "secondary", text: "Tải lại", on: { click: async () => {
        if (area.value !== (global?.text || "") && !await confirmDialog({ title: "Tải lại AEVRA.md", message: "Bỏ nội dung bạn đang sửa và tải bản trên máy chủ?", confirmLabel: "Tải lại", danger: true })) return;
        await load();
        host.querySelector("#instructions-editor")?.focus();
      } } })));
    const count = () => {
      const bytes = utf8Bytes(area.value);
      const over = bytes > MAX_INSTRUCTIONS_BYTES;
      counter.textContent = `${bytes} / ${MAX_INSTRUCTIONS_BYTES} byte${over ? " · vượt giới hạn, hãy rút gọn" : ""}`;
      counter.className = over ? "error" : "muted";
      save.disabled = over || area.disabled;
    };
    area.addEventListener("input", count);
    count();
    const form = h("form", { class: "instructions-form", on: { submit: async (event) => {
      event.preventDefault();
      if (save.disabled) return;
      save.disabled = true;
      result.textContent = "Đang lưu…";
      conflict.hidden = true;
      try {
        const saved = await client.putInstructions(area.value, loaded.global?.sha256);
        loaded = { ...loaded, global: saved || loaded.global };
        result.textContent = area.value ? "Đã lưu AEVRA.md." : "Đã xóa AEVRA.md (hướng dẫn trống).";
        announce(result.textContent);
        status.textContent = globalInstructionsText(loaded.global);
        if ((migrationState === "conflict" || migrationState === "too_large") && systemPrompt.trim() && area.value.includes(systemPrompt.trim())) {
          migrationState = "done";
          notice.replaceChildren();
          onMigrationResolved("done");
        }
      } catch (error) {
        if (error?.code === "session_required") return;
        if (error?.code === "instructions_changed") {
          result.textContent = "";
          conflict.hidden = false;
        } else {
          result.textContent = describe(error);
        }
        announce(error?.code === "instructions_changed" ? CHANGED_TEXT : describe(error));
      } finally {
        count();
      }
    } } },
    h("label", { class: "field", for: "instructions-editor" }, h("span", { text: "AEVRA.md toàn cục" })),
    area,
    counter,
    h("div", { class: "button-row" }, save),
    result,
    conflict);
    const status = h("p", { id: "instructions-status", class: global?.state === "ok" || global?.state === "absent" ? "muted" : "error", text: globalInstructionsText(global) });
    const notice = h("div", { class: "instructions-notice" }, migrationNotice(area, count));
    return [
      h("p", { class: "muted", text: "Quy tắc bạn viết cho Aevra, áp dụng trong mọi cuộc trò chuyện (giống CLAUDE.md). Khác với bộ nhớ: bộ nhớ là điều Aevra ghi nhớ về bạn, còn hướng dẫn là điều bạn yêu cầu Aevra luôn làm." }),
      notice,
      status,
      form,
      h("p", { class: "muted instructions-path" }, "Sửa trực tiếp: ", h("code", { text: global?.path || "AEVRA.md trong thư mục trạng thái" }), " hoặc ", h("code", { text: CLI_EDIT })),
      loaded.migrated_from_browser && migrationState === "done" ? h("p", { class: "muted", text: "Đã chuyển System message mặc định cũ sang đây." }) : null,
      workspacePreview(),
    ].filter(Boolean);
  }

  function migrationNotice(area, count) {
    const text = MIGRATION_NOTES[migrationState];
    if (!text || !systemPrompt.trim()) return null;
    const append = migrationState === "conflict"
      ? h("button", { type: "button", class: "secondary", text: "Thêm vào cuối hướng dẫn", on: { click: () => {
        // Appended to the editor only; nothing is saved until Lưu.
        area.value = area.value.trim() ? `${area.value.replace(/\s+$/, "")}\n\n${systemPrompt.trim()}\n` : `${systemPrompt.trim()}\n`;
        count();
        area.focus();
        announce("Đã thêm system message cũ vào cuối hướng dẫn; bấm Lưu để lưu.");
      } } })
      : null;
    return h("div", { class: "note-box", role: "note" }, h("p", { class: "note", text }), append ? h("div", { class: "button-row" }, append) : null);
  }

  function workspacePreview() {
    if (loaded.workspaceGone) return h("p", { class: "note", text: WORKSPACE_GONE });
    const view = loaded.workspace;
    if (!view) return null;
    const title = `AEVRA.md của workspace ${view.name || view.workspace_id.slice(0, 8)}`;
    return h("section", { class: "settings-group", "aria-label": title },
      h("h3", { text: title }),
      h("p", { class: view.state === "unsafe" || view.state === "unavailable" ? "error" : "muted", text: workspaceInstructionsText(view) }),
      view.state === "ok" && view.text ? h("pre", { class: "raw instructions-preview", tabindex: "0", "aria-label": title, text: view.text }) : null,
      view.path ? h("p", { class: "muted" }, "Tệp: ", h("code", { text: view.path })) : null,
      h("p", { class: "muted", text: "Chỉ xem ở đây. Sửa tệp AEVRA.md ở thư mục gốc của workspace; Aevra đọc nó khi chat dùng workspace này." }));
  }

  host.ready = load();
  return host;
}
