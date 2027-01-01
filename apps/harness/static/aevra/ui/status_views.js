/** Server status views for Settings: running models with the stack switch, capabilities and chat services. */
import { ERRORS, api, describe, request } from "../api.js";
import { serviceRows } from "../capabilities.js";
import { NO_TOOLS_TEXT, modelNote, profileBadge, profileName } from "../profile.js";
import { UNKNOWN_SWITCH, canSwitch, recentFailure, switchBusy, switchBusyText, switchFailureText, switchFooter } from "../stack.js";
import { videoCapability, videoErrorText } from "../video_job.js";
import { h } from "./dom.js";

export const SERVICE_FLAGS_NOTE = "Cấu hình của các dịch vụ nằm trong ~/.config/aevra/stacks/common.env và áp dụng khi khởi động lại stack.";
export const LOADING_TEXT = "Đang tải…";

export async function loadModels() {
  try {
    return await api("/models");
  } catch (error) {
    if (error.code === "session_required") throw error;
    const fallback = await request("/v1/models").catch(() => null);
    const id = fallback?.data?.[0]?.id;
    // The web process names the model but not its profile, so the fallback claims neither.
    return id ? { active: null, fallback: true, models: [{ profile: null, id, status: "", selectable: true, loaded: null, online: null, reason: "" }] } : { active: null, fallback: true, models: [] };
  }
}

/** GET /stack/switch: whether the host switcher is installed and the last switch's state (ADR-205). */
export async function loadSwitch() {
  try {
    return await api("/stack/switch");
  } catch (error) {
    if (error.code === "session_required") throw error;
    return UNKNOWN_SWITCH;
  }
}

function statusRow(tone, label, detail, ...extra) {
  return h("li", { class: "status-row" }, h("span", { class: `dot ${tone}`, "aria-hidden": "true" }), label, detail ? h("span", { class: "muted", text: detail }) : null, ...extra);
}

function capabilityRow(label, enabled, detail = "") {
  return statusRow(enabled ? "on" : "off", h("span", { text: label }), `${enabled ? "bật" : "tắt"}${detail ? ` · ${detail}` : ""}`);
}

function group(title, ...children) {
  return h("section", { class: "settings-group", "aria-label": title }, h("h3", { text: title }), ...children);
}

function list(label, rows, emptyText) {
  return rows.length ? h("ul", { class: "statuses", "aria-label": label }, rows) : h("p", { class: "muted", text: emptyText });
}

/** The switch line under the model list: progress, a recent failure that still matters, or nothing. */
export function switchLine(info, active) {
  if (switchBusy(info)) return h("p", { role: "status", text: switchBusyText(info) });
  if (recentFailure(info, active)) return h("p", { class: "error", text: switchFailureText(info.code) });
  return null;
}

/** One row per served model; a switch button only where the host switcher can start that profile. */
export function modelRows(models, switcher, onSwitch) {
  return (models?.models || []).map((model) => {
    const note = modelNote(model, models.active, switcher);
    const parts = [model.profile, model.status, model.loaded === true ? "đang chạy" : model.online === false ? `${profileName(model.profile)} không phản hồi` : "", note].filter(Boolean);
    const action = onSwitch && canSwitch(switcher, models.active, model.profile)
      ? h("button", { type: "button", class: "secondary", dataset: { profile: model.profile }, text: `Chuyển sang ${profileName(model.profile)}`, on: { click: () => onSwitch(model.profile) } })
      : null;
    return statusRow(model.online && model.loaded ? "on" : "off", h("code", { text: model.id }), parts.join(" · "), action);
  });
}

function profileLine(status) {
  const badge = profileBadge(status);
  return h("p", {}, "Profile đang chạy: ", h("strong", { text: profileName(status.profile) }),
    badge ? [" ", h("span", { class: "badge", text: badge.label })] : null,
    status.tools_authorized === false ? ` · ${NO_TOOLS_TEXT}` : null);
}

/** Rows of the stack's own capabilities from /status. */
export function capabilityRows(status) {
  const planning = status.planning || {};
  const planningDetail = planning.enabled === true
    ? `tối đa ${planning.max_steps ?? 6} bước · ${planning.max_subagents ?? 3} sub-agent`
    : `tắt · ${planning.reason || "not_wired"}`;
  const rag = status.rag || {};
  const ragDetail = rag.ready === true
    ? `index ${rag.indexing ? "bật" : "tắt"} · tìm ${rag.search ? "bật" : "tắt"}`
    : (Array.isArray(rag.reasons) && rag.reasons.length ? rag.reasons.slice(0, 3).join(", ") : "not_wired");
  const imageDetail = status.image_capability?.chat === true ? "Tạo ảnh trên máy · /image trong chat" : (status.image_capability?.reason || (status.image_generation ? "configured" : "not_configured"));
  const musicReason = status.music_capability?.reason || "";
  const musicDetail = status.music_capability?.chat === true ? "Tạo nhạc trên máy · /music trong chat" : ERRORS[musicReason] || musicReason;
  // Older servers do not send the video block; its reasons have their own texts.
  const video = videoCapability(status);
  const videoDetail = !video ? "" : video.available ? "Tạo video trên máy, mỗi video cần bạn duyệt · /video trong chat" : videoErrorText(video.reason, ERRORS);
  return [
    capabilityRow("Workspace tools (chỉ đọc)", status.workspace_tools, status.tools_authorized === false ? NO_TOOLS_TEXT : ""),
    capabilityRow("Tạo ảnh", status.image_generation, imageDetail),
    // Older servers do not report music at all.
    ...(status.music_generation === undefined ? [] : [capabilityRow("Tạo nhạc", status.music_generation, musicDetail)]),
    capabilityRow("Tạo video", status.video_generation, videoDetail),
    capabilityRow("Tự chọn tool", status.autonomous_tool_selection),
    capabilityRow("RAG tài liệu (index + knowledge.search)", rag.ready === true, ragDetail),
    capabilityRow("Lập kế hoạch bounded", planning.enabled === true, planningDetail),
    capabilityRow("Làm tiếp câu trả lời sau khi gián đoạn", status.durable_resume),
  ];
}

/** Rows of the chat services from /status, each saying why chat can or cannot use it (QW4); MCP has its own panel. */
export function serviceListRows(status) {
  return serviceRows(status).filter((row) => row.name !== "mcp").map(({ label, tone, text }) => statusRow(tone, h("span", { text: label }), text));
}

/**
 * A container that shows a loading line, then the nodes `load(reload)` returns, or the error with a
 * retry button. Writes after the container left the dialog land in a detached node and are harmless.
 * `node.ready` settles when the current load finishes.
 */
export function asyncView(load) {
  // tabindex -1 lets focus return here when a reload removes the button that held it.
  const host = h("div", { class: "status-view", tabindex: "-1" });
  const run = () => {
    const hadFocus = Boolean(host.contains?.(document.activeElement));
    host.setAttribute("aria-busy", "true");
    host.replaceChildren(h("p", { class: "muted", role: "status", text: LOADING_TEXT }));
    host.ready = (async () => {
      try {
        host.replaceChildren(...await load(run));
      } catch (error) {
        // A lost session is handled by the session overlay.
        if (error?.code === "session_required") host.replaceChildren();
        else host.replaceChildren(h("p", { class: "error", role: "alert", text: `Không tải được trạng thái máy chủ: ${describe(error)}` }), h("div", { class: "button-row" }, h("button", { type: "button", class: "secondary", text: "Thử lại", on: { click: run } })));
      } finally {
        host.removeAttribute("aria-busy");
        if (hadFocus && (!document.activeElement || document.activeElement === document.body)) host.focus();
      }
    })();
    return host.ready;
  };
  run();
  return host;
}

/** Settings › Model và context: the profile that runs, its models and the stack switch. */
export function modelStatusView({ switchStack = null } = {}) {
  return asyncView(async (reload) => {
    const [status, models, switcher] = await Promise.all([api("/status"), loadModels(), loadSwitch()]);
    // After a switch ran (finished or failed), show what the server runs now; a cancel keeps the view and its focus.
    const onSwitch = switchStack ? async (profile) => {
      let ran = true;
      try {
        ran = (await switchStack(profile)) !== false;
      } finally {
        if (ran) reload();
      }
    } : null;
    return [group("Model đang chạy",
      profileLine(status),
      list("Model của máy chủ", modelRows(models, switcher, onSwitch), "Không đọc được danh sách model."),
      switchLine(switcher, models.active ?? status.profile),
      h("p", { class: "muted", text: switchFooter(switcher) }))];
  });
}

/** Settings › Năng lực máy chủ: stack capabilities and the services chat can call. */
export function serverStatusView() {
  return asyncView(async () => {
    const status = await api("/status");
    return [
      group("Tính năng của stack", list("Tính năng của stack", capabilityRows(status), "Máy chủ không báo tính năng nào.")),
      group("Dịch vụ cho chat", list("Dịch vụ cho chat", serviceListRows(status), "Máy chủ không báo dịch vụ nào."), h("p", { class: "muted", text: SERVICE_FLAGS_NOTE })),
    ];
  });
}
