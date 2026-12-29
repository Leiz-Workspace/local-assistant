/** Settings › Internet và tệp: the two switches kept on the server for the whole installation. */
import { api, describe, put } from "../api.js";
import { h, toast } from "./dom.js";
import { asyncView } from "./status_views.js";

export const OWNER_SETTINGS = [
  ["internet", "Cho Aevra ra mạng", "Khi tắt, Aevra không tìm web, không mở trang và không tra cứu khi soạn tệp; ứng dụng dùng API key cũng vậy. Kết nối Google không bị ảnh hưởng."],
  ["keep_uploads", "Giữ tệp đã tải lên", "Khi tắt, tệp mới chỉ dùng trong lượt gửi, lượt sau không đọc, sửa hay tìm lại được. Tệp đã giữ trước đó không bị xóa."],
];
export const NOT_OWNER_TEXT = "Chỉ chủ máy đổi được hai mục này, trên trang Aevra mở ngay tại máy chủ.";

/** The two rows; a change is saved at once, and a refused one puts the box back. */
export function ownerSettingsView({ onSaved = () => {} } = {}) {
  return asyncView(async () => {
    let saved = await api("/settings");
    const inputs = {};
    const show = () => OWNER_SETTINGS.forEach(([key]) => {
      inputs[key].checked = saved[key] === true;
      inputs[key].disabled = saved.editable !== true;
    });
    const change = async (key) => {
      // Only the box that was touched: another window may have changed the other one meanwhile.
      const wanted = { [key]: inputs[key].checked };
      const focused = document.activeElement === inputs[key];
      OWNER_SETTINGS.forEach(([name]) => { inputs[name].disabled = true; });
      let stored = false;
      try {
        saved = await put("/settings", wanted);
        stored = true;
        toast("Đã lưu.");
      } catch (error) {
        // A lost session is handled by the session overlay.
        if (error?.code !== "session_required") toast(describe(error), "error");
      }
      show();
      if (focused) inputs[key].focus();
      if (stored) onSaved();
    };
    const rows = OWNER_SETTINGS.map(([key, label, hint]) => {
      inputs[key] = h("input", { type: "checkbox", on: { change: () => change(key) } });
      return h("label", { class: "toggle" }, inputs[key], h("span", {}, h("span", { text: label }), h("small", { text: hint })));
    });
    show();
    return saved.editable === true ? rows : [...rows, h("p", { class: "muted", text: NOT_OWNER_TEXT })];
  });
}
