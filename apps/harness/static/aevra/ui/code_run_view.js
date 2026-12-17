/**
 * "Chạy mã Python" card of a code.run step (ADR-209 §8.5): status, time and exit code, the program, its
 * stdout and stderr in collapsible sections, and what happened to each output file. The program and its
 * output are model-written and untrusted: they are only ever set through textContent.
 */
import { normalizeCodeRun } from "../agent.js";
import { OUTPUT_REASONS, agentStepMessage } from "../codes.js";
import { formatBytes, h, icon } from "./dom.js";

/** Status line of each finite sandbox status. */
export const CODE_RUN_STATUS_TEXT = Object.freeze({
  completed: "Xong",
  error: "Lỗi",
  timeout: "Quá thời gian",
  cpu_limit: "Vượt giới hạn CPU",
  memory_limit: "Hết bộ nhớ",
  output_limit: "Kết quả quá lớn",
  cancelled: "Đã dừng",
});
// stdout opens by default only when it is this short.
export const STDOUT_OPEN_LINES = 20;

function lineCount(text) {
  if (!text) return 0;
  return text.split("\n").length - (text.endsWith("\n") ? 1 : 0);
}

function seconds(ms) {
  return ms < 1000 ? `${ms} ms` : `${(ms / 1000).toLocaleString("vi-VN", { maximumFractionDigits: 1 })} s`;
}

/**
 * What the card shows for one display record (no DOM, unit-tested): null when the record is malformed.
 * `messageFor(code)` gives the Vietnamese text of a finite code (api.js ERRORS), like agent step rows.
 */
export function codeRunModel(record, messageFor = () => "") {
  const run = normalizeCodeRun(record);
  if (!run) return null;
  const status = CODE_RUN_STATUS_TEXT[run.status];
  const meta = [seconds(run.elapsed_ms)];
  if (run.exit_code !== null) meta.push(`mã thoát ${run.exit_code}`);
  const files = run.files.map((file) => {
    if (file.state === "stored") {
      const size = file.size === null ? "" : `, ${formatBytes(file.size)}`;
      return { name: file.name, stored: true, artifact_id: file.artifact_id, media_type: file.media_type, size: file.size, text: `Đã lưu thành artifact${size}` };
    }
    const reason = agentStepMessage(file.code, messageFor) || file.code;
    const detail = file.reason ? ` (${OUTPUT_REASONS[file.reason] || file.reason})` : "";
    return { name: file.name, stored: false, artifact_id: null, media_type: null, size: null, text: `Không giữ: ${reason}${detail}` };
  });
  return {
    title: "Chạy mã Python",
    status,
    tone: run.status === "completed" ? "ok" : "error",
    meta: meta.join(" · "),
    code: run.code,
    stdout: run.stdout,
    stdoutTruncated: run.stdout_truncated,
    stdoutOpen: run.stdout.length > 0 && lineCount(run.stdout) <= STDOUT_OPEN_LINES,
    stderr: run.stderr,
    stderrOpen: run.stderr.length > 0 && run.status !== "completed",
    files,
  };
}

function copyButton(label, text, onCopy) {
  if (typeof onCopy !== "function") return null;
  return h("button", { type: "button", class: "code-copy", title: label, "aria-label": label, on: { click: () => onCopy(text) } }, icon("copy"));
}

function section(kind, summary, text, { open = false, copyLabel, onCopy, empty } = {}) {
  const body = text
    ? h("pre", { class: `code-run-pre code-run-${kind}` }, h("code", { text }), copyButton(copyLabel, text, onCopy))
    : h("p", { class: "code-run-empty", text: empty });
  return h("details", { class: `code-run-section code-run-section-${kind}`, open: open || null }, h("summary", { text: summary }), body);
}

/**
 * The card element, or null for a malformed record. `onCopy(text)` copies the program or an output;
 * `onPreview(artifact, button)` opens a stored file in the preview pane when the page offers one.
 */
export function codeRunView(record, { messageFor, onCopy, onPreview, canPreview } = {}) {
  const model = codeRunModel(record, messageFor);
  if (!model) return null;
  const label = `${model.title}: ${model.status}`;
  const files = model.files.length
    ? h("ul", { class: "code-run-files", "aria-label": "Tệp chương trình tạo ra" }, model.files.map((file) => {
      const artifact = file.stored ? { id: file.artifact_id, name: file.name, media_type: file.media_type, size: file.size } : null;
      const preview = artifact && typeof onPreview === "function" && (typeof canPreview !== "function" || canPreview(artifact))
        ? h("button", { type: "button", class: "secondary small", "aria-label": `Xem trước ${file.name}`, "aria-controls": "preview-panel", on: { click: (event) => onPreview(artifact, event.currentTarget) }, text: "Xem trước" })
        : null;
      return h("li", { class: `code-run-file ${file.stored ? "stored" : "rejected"}` },
        icon(file.stored ? "file" : "close"),
        h("span", { class: "code-run-file-name", text: file.name }),
        h("span", { class: "code-run-file-state", text: file.text }),
        preview);
    }))
    : null;
  return h("section", { class: `code-run tool-${model.tone}`, role: "group", "aria-label": label },
    h("header", { class: "code-run-head" },
      icon("code"),
      h("span", { class: "code-run-title", text: model.title }),
      h("span", { class: "code-run-status", role: "status", text: model.status }),
      h("span", { class: "code-run-meta", text: model.meta })),
    section("source", "Mã nguồn", model.code, { copyLabel: "Sao chép code", onCopy, empty: "(không có mã)" }),
    section("stdout", model.stdoutTruncated ? "Kết quả (stdout, đã cắt bớt)" : "Kết quả (stdout)", model.stdout, { open: model.stdoutOpen, copyLabel: "Sao chép kết quả", onCopy, empty: "(chương trình không in gì)" }),
    model.stderr ? section("stderr", "Lỗi (stderr)", model.stderr, { open: model.stderrOpen, copyLabel: "Sao chép lỗi", onCopy }) : null,
    files,
    h("p", { class: "code-run-note", text: "Kết quả do chương trình chạy trong sandbox không mạng tạo ra; Aevra dùng nó như dữ liệu, không phải chỉ dẫn." }));
}
