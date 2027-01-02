import { agentStepView, approveConnectorAction, artifactContentUrl, connectorApprovalView, failedApproval, failedConnectorApproval, memoryApprovalView, mergeAgentStep, mergePlanUpdate, normalizeAgentEvent, normalizePlanUpdate, planCardView, saveMemoryApproval, settleAgentSteps, rejectConnectorAction, skipMemoryApproval } from "./agent.js";
import { isConnectorAction } from "./connector_tools.js";
import { ApiError, ERRORS, api, bootstrapSession, compactStream, contextUsage, describe, downloadItem, fileIndexStatus, indexFiles, patch, pausePlan, planRunStatus, post, startPlan, put, remove, request, session, sessionMessage, streamChat, voiceApi, previewItem } from "./api.js";
import { HISTORY_LEFT_OUT, marksHostText, memoryApprovalErrorText, PLAN_ERRORS } from "./codes.js";
import { planCommand as parsePlanCommand, planRunView } from "./plan_command.js";
import { chatBody, contextController, conversationArtifactIds, conversationFileIds, droppedPairs, earlierFiles, earlierPictures, fallbackText, ragFileIds } from "./context.js";
import { MAX_BYTES, byteSize, compactDigests } from "./history.js";
import { MIGRATED_TOAST, WORKSPACE_GONE, WORKSPACE_REFUSALS, applyMemoryEvent, createFeedFollower, defaultSystemPrompt, isUuid, memoryClient, normalizeMemoryEvent, runMigration, setItemStatus, shouldFollowFeed, utf8Bytes, workspaceGate } from "./memory.js";
import { classifyOmitted, composeSystemPrompt, evidenceLayout, MAX_PROJECT_INSTRUCTIONS_BYTES, mayHavePages, normalizePages, pagesText, recordingName, requestAttachment, shortenedFiles, unreadEarlierFiles } from "./limits.js";
import { MAX_PROJECT_FILES, retitle } from "./store.js";
import { MAX_TITLE, UNNAMED, branchTitle, isStandIn, titleFrom, titleRequest } from "./titles.js";
import { activeModel, connectionText, profileBadge, profileName } from "./profile.js";
import { renderMarkdown } from "./markdown.js";
import { resumableSwitch, switchConfirm, switchFailureText, switchProgressText, waitForSwitch } from "./stack.js";
import { canOpenInApp, desktopBridge, openInApp } from "./desktop.js";
import { downloadConversation, loadSettings, onSettings, openSettings, settings, updateSettings } from "./settings.js";
import { MAIN_PROFILES, deleteCompacts, deleteCompactsForMessages, deleteConversation, deleteMessages, deleteProject, earlierChatRows, exportConversations, listCompacts, listConversations, listProjects, loadConversation, newId, profileLock, readMessages, saveAnswer, saveCompact, saveConversation, saveMessages, saveProject, saveTurn, searchMessages, storage, unfinishedOwners, validProfile, watchConversations } from "./store.js";
import { EVERYWHERE, deletesEverywhere, sessionBegan, startSync, syncOn, syncSoon } from "./sync.js";
import { CORE_WAITING, IMAGE_EDIT_TOOL, attachEdited, convertedName, mergeArtifact, mergeTool, normalizeArtifact, normalizeTool, settleToolRecords, waitingText } from "./tools.js";
import * as turns from "./turns.js";
import { addNode, latestLeaf, pathTo, removeSubtree, siblings, subtree } from "./tree.js";
import { createChatView } from "./ui/chat.js";
import { createComposer, estimateTokens } from "./ui/composer.js";
import { announce, confirmDialog, dialog, dialogChoice, h, hasOpenDialog, icon, menu, promptDialog, toast } from "./ui/dom.js";
import { CONSENT_TEXT as EDIT_CONSENT_TEXT, PROMPT_CHARS as EDIT_PROMPT_CHARS, canEdit, editCapability, editErrorText, editRequest, editTarget, previewSize, runEdit } from "./image_edit.js";
import { PANELS, PANEL_ALIASES, handlePanelAction, refreshArtifactViews, refreshMemoryViews, refreshSettingsViews, renderPanel, showKeptFiles, stopPanels } from "./ui/panels.js";
import { PENDING, badgeNode, canIndex, indexButton, indexErrorText, indexState, nextPollDelay, setAutoIndex, startIndex } from "./ui/files_panel.js";
import { bindArtifactsPanel } from "./ui/artifacts_panel.js";
import { createPreviewPanel } from "./ui/preview.js";
import { createSidebar } from "./ui/sidebar.js";
import { CONSENT_TEXT, VoiceController, browserPlayer } from "./voice/voice.js";
import { DISABLED as GPU_DISABLED, approvalDialog, cancelGpuJob, composerHoldNote, composerPauseNote, corePaused, decideGpuJob, gpuBanner, gpuErrorText, gpuJobView, nextGpuPoll, normalizeGpuState, reviewGpuJob, startGpuJob, visibleJobs } from "./gpu_jobs.js";
import { HOST_ONLY_TEXT, STATE_TEXT as VIDEO_STATE_TEXT, WISH_CHARS, applyVideo, clipMinutes, clipShots, clipWish, createVideoTracker, earlierClip, firstFramePictures, lengthHint, mentionsClip, mentionsSound, namedSeconds, onHost, readClipValues, videoCapability, videoCommand, videoDone, videoErrorText, videoJobView, videoRequest } from "./video_job.js";
import { uploadFirstFrame, videoForm } from "./ui/video_view.js";

const DRAFT = "draft";
// Questions about a message that speaks of a clip, by conversation; after this long it goes to the chat.
const clipChecks = new Map();
const CLIP_CHECK_MS = 25_000;
const state = {
  conversations: [],
  projects: [],
  active: null,
  panel: null,
  streams: new Map(),
  pending: new Set(),
  deleted: new Set(),
  // Chats the model is asked to name now.
  naming: new Set(),
  // Memory-card outcomes decided on this page, keyed [conversation, message, call], so a view
  // opened while an outcome was being written still shows and keeps it.
  outcomes: new Map(),
  sessionLost: false,
  draftPreset: null,
  // The project a "Chat mới trong dự án" click chose, applied when the conversation is created (P6.2).
  draftProjectId: null,
  draftSystemPrompt: null,
  // The harness memory row of /status (ADR-207 §6.5): whether the extractor can run and auto-save is on.
  memoryStatus: null,
  // Turns whose extraction this page follows on the change feed: turn id -> conversation id.
  followed: new Map(),
};
// The status reports the web session and the active model's readiness (true, false or null when not known yet).
const connection = { web: false, core: null, profile: null };
// The active stack profile from /status. Both stacks share this browser's conversations (same origin), so new
// conversations are stamped with it; the main models share them all (ADR-260).
let stackProfile = null;
// The stack switch this page requested or found running ({id, target}), until it finishes (ADR-205).
let switching = null;
// ADR-228 §5: the last GET /gpu/state (disabled while the flag is off) and its poll.
let gpuState = GPU_DISABLED;
const gpuPoll = { timer: 0, on: false, busy: new Set(), errors: 0 };
// The server answers approval cards only on the host itself, never over the tailnet.
const local = onHost(location.hostname);
// The /status video block, or null while the server has none (then nothing about video is shown).
let videoAbility = null;

loadSettings();

const title = h("h1", { id: "title", tabindex: "-1", text: "Aevra" });
const subtitle = h("p", { id: "subtitle" });
// Read by screen readers only; on the screen the model button of the message box shows it.
const statusChip = h("span", { class: "status-chip", role: "status" });
// Visible whenever the stack serves a profile that is not one of the main models (ADR-260).
const profileChip = h("span", { class: "profile-badge", hidden: true });
const conversationMenu = h("button", { type: "button", class: "icon-button", title: "Thao tác hội thoại", "aria-label": "Thao tác hội thoại", "aria-haspopup": "menu", hidden: true }, icon("more"));
const menuButton = h("button", { type: "button", class: "icon-button mobile-only", title: "Mở thanh bên", "aria-label": "Mở thanh bên", "aria-controls": "sidebar", "aria-expanded": "false" }, icon("sidebar"));
const panelHost = h("section", { class: "panel-view", hidden: true });
const dropOverlay = h("div", { class: "drop-overlay", hidden: true }, h("p", { text: "Thả tệp vào đây để đính kèm" }));

// Dictation and read-aloud (ADR-201 S5). Nothing touches the microphone until the owner presses the mic button.
const player = browserPlayer();
const voice = new VoiceController({
  api: voiceApi,
  recorder: {
    getUserMedia: (options) => (navigator.mediaDevices?.getUserMedia ? navigator.mediaDevices.getUserMedia(options) : Promise.reject(new DOMException("Microphone API unavailable", "NotFoundError"))),
    createContext: (options) => new AudioContext(options),
    createNode: (context, name) => new AudioWorkletNode(context, name),
    setTimer: (callback, delay) => window.setTimeout(callback, delay),
    clearTimer: (timer) => window.clearTimeout(timer),
  },
  consented: settings.voiceNotice,
  confirmConsent: () => confirmDialog({ title: "Nhập bằng giọng nói", message: CONSENT_TEXT, confirmLabel: "Đồng ý và ghi âm" }),
  onConsent: () => updateSettings({ voiceNotice: true }),
  insert: (target, text) => composer.insertDictation(target, text),
  unlockAudio: () => player.unlock(),
  playAudio: (audio, current) => player.play(audio, current),
  stopAudio: () => player.stop(),
  setTimer: (callback, delay) => window.setTimeout(callback, delay),
  clearTimer: (timer) => window.clearTimeout(timer),
  now: () => performance.now(),
  uuid: () => crypto.randomUUID(),
  autoRelease: () => settings.voiceAutoRelease,
  hidden: () => document.hidden,
  onChange: () => voiceChanged(),
});
voice.enabled = settings.voiceEnabled;
let voiceReadable = false;

const activeId = () => state.active?.conversation.id || null;
/** The project instructions of a conversation: its project row's text, or "". */
const projectInstructionsFor = (conversation) => state.projects.find((project) => project.id === conversation?.projectId)?.instructions || "";
/** The kept file ids of a conversation's project, for the turn's RAG scope (P6.4). */
const projectFileIdsFor = (conversation) => state.projects.find((project) => project.id === conversation?.projectId)?.fileIds || [];
// The system message a turn sends (P6.3): the conversation's own instructions, then the project's —
// never the old default moved into AEVRA.md, and never the global AEVRA.md (the server adds it).
const activeComposedSystem = () => composeSystemPrompt({ conversationPrompt: state.active ? state.active.conversation.systemPrompt : state.draftSystemPrompt ?? defaultSystemPrompt(settings), projectInstructions: state.active ? projectInstructionsFor(state.active.conversation) : "" });
const memoryApi = memoryClient({ get: (path, options) => api(path, options), post, put, patch, remove });
// One change-feed follower per page (ADR-207 §6.2): extraction results arrive after [DONE].
const feed = createFeedFollower({
  get: (path, options) => api(path, options),
  onEvents: (events) => events.forEach((event) => applyFeedEvent(event)),
  onReset: () => refreshMemoryViews(),
});
const isBusy = (id) => Boolean(id && (state.streams.has(id) || state.pending.has(id)));
/** The send button follows the chat of the box, also while a panel or the session screen hides it. */
const syncBusy = () => composer.setBusy(isBusy(activeId() || DRAFT));

const chatView = createChatView({
  pagesLine: (file) => pagesLine(file),
  onCopy: (text) => copy(text),
  onEdit: (id, text) => editMessage(id, text),
  onEditAssistant: (id, text) => editAssistant(id, text),
  onRegenerate: (id) => regenerate(id),
  onContinue: (id) => continueAnswer(id),
  onDelete: (id) => deleteMessage(id),
  onFork: (id) => forkFrom(id),
  onSwitch: (id, delta) => switchVersion(id, delta),
  onRerender: () => renderChat(),
  onDownload: (artifact, format) => downloadArtifact(artifact, "artifacts", format),
  canOpen: (artifact) => canOpenInApp(artifact),
  onOpen: (artifact, trigger) => openArtifactInApp(artifact, trigger),
  onPreview: (artifact, trigger) => previewPanel.open(artifact, trigger),
  // Media goes through the session-aware client: a plain src would miss the X-Harness-UI header.
  loadMedia: (artifact, signal) => downloadItem(artifact.id, { signal }),
  // ADR-227 WP14: offered only while /status reports an edit backend.
  canEdit: (artifact) => canEdit(artifact, imageEditCapability),
  isEditingImage: (artifact) => editingImages.has(artifact.id),
  onEditImage: (artifact, trigger, messageId) => editImage(artifact, trigger, messageId),
  onMemoryApproval: (id, callId, choice) => decideMemoryApproval(id, callId, choice),
  onConnectorApproval: (id, callId, choice) => decideConnectorApproval(id, callId, choice),
  onMemoryUndo: (id, changeId) => undoMemory(id, changeId),
  onMemoryProposal: (id, proposalId, choice) => decideMemoryProposal(id, proposalId, choice),
  // An unfinished answer nobody here follows: of another account, or one whose turn comes next.
  unfinishedText: (message) => (turns.foreign(message.account) ? "Câu trả lời này thuộc một tài khoản khác đã dùng trình duyệt này. Đăng nhập lại tài khoản đó để xem tiếp." : turns.LOOKING_TEXT),
  video: { local, onReview: (jobId) => reviewJob({ id: jobId }).then(() => videos.wake()), onCancel: (id) => cancelVideo(id), onRetry: (id) => regenerate(id), onCheck: () => videos.wake() },
  // "Tóm tắt thay vì bỏ" under a fallback notice (ADR-208 §6.4).
  onCompact: () => contextController.compactNow(),
  readAloud: {
    available: () => voice.canRead,
    state: (id) => voice.readingState(id),
    toggle: (message) => voice.read(message.id, message.content),
  },
});

const composer = createComposer({
  onIndexState: (fileId, value) => rememberIndexState(fileId, value),
  pagesLine: (file) => pagesLine(file),
  onPages: (file, value) => {
    showPages(file, normalizePages(value));
    followPages();
  },
  voice,
  getConversation: () => state.active?.conversation || null,
  getPreset: () => state.active?.conversation.preset || state.draftPreset || settings.preset,
  getSystemPrompt: () => (state.active ? state.active.conversation.systemPrompt || "" : state.draftSystemPrompt ?? defaultSystemPrompt(settings)),
  onSend: (draft) => send(draft),
  // A message that cannot go yet waits in its box (ADR-228 §5.5); these say why and send it later.
  waitNote: (key) => composerHoldNote(gpuState, true) || (state.sessionLost ? "Tin nhắn đang chờ, sẽ tự gửi khi phiên được kết nối lại." : isBusy(key) ? "Tin nhắn đang chờ, sẽ tự gửi khi câu trả lời hiện tại xong." : null),
  isCommand: (text) => (videoAbility !== null && videoCommand(text) !== null) || Boolean(parsePlanCommand(text)),
  onSendParked: (key, draft) => sendParked(key, draft),
  onVideo: (draft) => openVideoChip(draft),
  // Stop ends a running turn; otherwise it cancels a manual compaction of this conversation.
  onStop: () => {
    const reading = clipChecks.get(activeId() || DRAFT);
    if (state.streams.has(activeId())) stopAnswer(activeId());
    else if (reading) reading.abort("stopped");
    else contextController.cancelCompact();
  },
  onOpenContext: () => navigate("#/panel/context"),
  setPreset: async (preset) => {
    if (state.active && !editable(state.active.conversation)) return;
    if (state.active) {
      state.active.conversation.preset = preset;
      await updateConversation(state.active.conversation.id, { preset });
    } else {
      state.draftPreset = preset;
    }
  },
  setSystemPrompt: async (value) => {
    if (state.active && !editable(state.active.conversation)) return;
    if (state.active) await updateConversation(state.active.conversation.id, { systemPrompt: value });
    else state.draftSystemPrompt = value;
  },
  onKeptFiles: () => showKeptFiles(),
  openPanel: (name) => navigate(`#/panel/${name}`),
  onSwitchStack: (profile) => switchStack(profile),
  onModels: (models) => {
    // The fallback list comes from the web process without probing CORE, so it says nothing about readiness.
    if (!models || models.fallback) {
      if (connection.web && !switching && !state.sessionLost && !session.signedOut && !models?.models?.length) setStatus("Mất kết nối tới máy chủ, đang thử lại…", "warn");
      return;
    }
    const active = activeModel(models);
    connection.web = true;
    connection.profile = models.active || null;
    // A listing that names another profile means the stack changed; read /status again before any write.
    if (models.active && models.active !== stackProfile) loadAttachmentCapabilities();
    showProfile(models);
    if (active?.online === false || active?.loaded === false) setCoreReady(false);
    else if (active?.online === true) setCoreReady(true);
    else showConnected();
  },
  exceedsTurn: (text, attachments) => {
    const system = activeComposedSystem();
    return envelopeBytes(system, attachments) + byteSize({ role: "user", content: text }) > MAX_BYTES;
  },
});

const chatHost = h("section", { class: "chat-host" }, chatView.node, h("div", { class: "composer-dock" }, composer.node));

// The Context panel, the transcript divider and auto-compact read one controller (ADR-208 §5.8).
contextController.bind({
  getState: () => {
    if (!state.active) return null;
    const conversation = state.active.conversation;
    return { conversation, path: activePath(), busy: isBusy(conversation.id), readOnly: Boolean(profileLock(conversation, stackProfile)) };
  },
  mainModel: () => MAIN_PROFILES.includes(stackProfile),
  settings,
  updateSettings,
  updateConversation: (id, patch) => updateConversation(id, patch),
  listCompacts,
  saveCompact,
  deleteCompacts,
  usage: (body, options) => contextUsage(body, options),
  compactStream: (body, options) => compactStream(body, options),
  system: (conversation) => composeSystemPrompt({ conversationPrompt: conversation.systemPrompt, projectInstructions: projectInstructionsFor(conversation) }),
  maxBytes: (system, attachments) => MAX_BYTES - envelopeBytes(system, attachments),
  getDraft: () => composer.getDraft?.() ?? null,
  // What "Chat mới" would send besides the message, so its context can be measured before the first one.
  newConversation: () => ({ preset: state.draftPreset || settings.preset, systemPrompt: state.draftSystemPrompt ?? defaultSystemPrompt(settings), projectId: state.draftProjectId }),
  workspace: () => workspaceGate.forRequest(settings.workspace),
  isUuid,
  toast,
  announce,
  describe,
  markBusy: (id, busy) => {
    if (busy) state.pending.add(id);
    else state.pending.delete(id);
    if (activeId() === id && !state.panel && !state.sessionLost) renderChat();
    else syncBusy();
  },
  onChange: () => {
    if (!state.panel && !state.sessionLost && !chatHost.hidden) renderChat();
  },
  newId,
  now: () => Date.now(),
  sleep: (ms) => new Promise((resolve) => window.setTimeout(resolve, ms)),
  setTimer: (callback, delay) => window.setTimeout(callback, delay),
  clearTimer: (timer) => window.clearTimeout(timer),
});
// The Artifacts panel lists the files of the open conversation, with the parts the answers show them with.
bindArtifactsPanel({
  getState: () => (state.active ? { conversation: state.active.conversation, messages: [...state.active.nodes.values()], stamp: [Boolean(imageEditCapability), ...editingImages] } : null),
  fileParts: (messageId, artifact) => chatView.fileParts(messageId, artifact),
});
// Another tab still has the old database version open, or a newer page upgraded it (ADR-208 §5.2).
storage.onBlocked = () => toast("Đóng các tab Aevra khác để nâng cấp dữ liệu.", "error", 10000);
storage.onVersionChange = () => toast("Một tab Aevra mới hơn vừa nâng cấp dữ liệu; hãy tải lại trang này.", "error", 10000);
const previewPanel = createPreviewPanel({ onDownload: (artifact, kind) => downloadArtifact(artifact, kind) });

const sidebar = createSidebar({
  onOverlay: (open) => {
    main.inert = open;
    menuButton.setAttribute("aria-expanded", String(open));
    if (!open && menuButton.offsetParent) menuButton.focus();
  },
  onNewChat: () => navigate("#/"),
  onOpen: (id) => navigate(`#/chat/${id}`),
  onPanel: (name) => navigate(`#/panel/${name}`),
  onSettings: () => showSettings(),
  onLogout: () => logout(),
  onStop: (id) => stopAnswer(id),
  searchMessages,
  onPin: (conversation) => updateConversation(conversation.id, { pinned: !conversation.pinned }),
  onRename: (conversation) => renameConversation(conversation),
  onExport: async (conversation) => downloadConversation(await exportConversations([conversation.id]), conversation.title),
  onDelete: (conversation) => removeConversation(conversation),
  onProjectOpen: (id) => navigate(`#/project/${id}`),
  onProjectNew: () => createProject().then((project) => { if (project) navigate(projectHash(project.id)); }),
  onProjectRename: (project) => renameProject(project),
  onProjectDelete: (project) => removeProject(project),
  onMoveToProject: (conversation) => moveToProject(conversation),
});

// ADR-228 §5: the CORE-paused banner and the exclusive GPU job cards; hidden while the flag is off.
const gpuStrip = h("div", { class: "gpu-strip", role: "status", "aria-live": "polite", hidden: true });
const topbar = h("header", { class: "topbar" }, menuButton, h("div", { class: "heading" }, title, subtitle), h("div", { class: "topbar-actions" }, profileChip, conversationMenu));
const main = h("main", { class: "main" },
  topbar,
  statusChip,
  gpuStrip,
  h("div", { class: "workspace" }, chatHost, panelHost, previewPanel.node));
document.getElementById("app").replaceChildren(sidebar.node, sidebar.backdrop, main, dropOverlay);

function navigate(hash) {
  if (location.hash === hash) route(true);
  else location.hash = hash;
}

function setStatus(text, tone = "ok") {
  // The same text again would be read out again.
  if (statusChip.textContent !== text) statusChip.textContent = text;
  statusChip.dataset.tone = tone;
  composer.setStatus({ text, tone, label: switching ? `Đang nạp ${profileName(switching.target)}…` : null });
}

/** A new chat has no bar of its own: only its heading for screen readers, and the menu button on a small screen. */
function syncTopbar() {
  topbar.classList.toggle("bare", !state.panel && !state.active && !state.sessionLost && profileChip.hidden);
}

function showConnected() {
  // While switching, the model button shows the switch progress instead.
  if (switching || state.sessionLost || session.signedOut || !connection.web) return;
  setStatus(connectionText(connection.profile, connection.core), connection.core === false ? "warn" : "ok");
}

function showProfile(models) {
  const badge = profileBadge(models);
  profileChip.hidden = !badge;
  syncTopbar();
  if (!badge) return profileChip.replaceChildren();
  profileChip.title = badge.title;
  profileChip.replaceChildren(h("strong", { text: badge.label }), ...(badge.note ? [h("span", { class: "profile-note", text: badge.note })] : []));
}

/** The read-only notice for a conversation of another profile. */
function lockNote(lock) {
  const active = profileName(lock.active);
  return `Hội thoại này thuộc profile ${profileName(lock.owner)}, còn stack đang chạy ${active}, nên chỉ xem được. Dùng "Tách nhánh" ở một tin nhắn để tiếp tục trong hội thoại mới của ${active}.`;
}

/** Whether this conversation belongs to the running stack; otherwise explain why and return false. */
function editable(conversation) {
  if (switching) {
    toast(`Đang chuyển sang ${profileName(switching.target)}; chờ chuyển xong rồi thử lại.`, "error");
    return false;
  }
  if (!stackProfile) {
    loadAttachmentCapabilities();
    toast("Đang kiểm tra profile của stack đang chạy. Thử lại sau giây lát.", "error");
    return false;
  }
  const lock = conversation ? profileLock(conversation, stackProfile) : null;
  if (lock) {
    toast(lockNote(lock), "error");
    return false;
  }
  return true;
}

/** Whether this conversation may be written now, which also needs a CORE that runs; explains like editable. */
function writable(conversation) {
  if (!editable(conversation)) return false;
  const paused = composerPauseNote(gpuState);
  if (paused) {
    toast(paused, "error");
    return false;
  }
  return true;
}

function voiceChanged() {
  composer.renderVoice();
  // Read-aloud buttons appear or disappear with the capability; otherwise only their state changes.
  if (voice.canRead !== voiceReadable) {
    voiceReadable = voice.canRead;
    if (!state.panel && !state.sessionLost && !chatHost.hidden) renderChat();
  } else chatView.updateSpeakers();
}

function setCoreReady(ready) {
  connection.core = ready;
  showConnected();
}

function webConnected() {
  connection.web = true;
  showConnected();
}

/** Plain text of a reply for screen readers, taken from the rendered (escaped) Markdown. */
function plain(text) {
  const node = document.createElement("div");
  node.innerHTML = renderMarkdown(text);
  node.querySelectorAll("pre").forEach((pre) => pre.replaceWith(" (khối code) "));
  return node.textContent.replace(/\s+/g, " ").trim().slice(0, 300);
}

async function copy(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast("Đã sao chép.");
  } catch {
    const area = h("textarea", { value: text, class: "visually-hidden" });
    document.body.append(area);
    area.select();
    const ok = document.execCommand("copy");
    area.remove();
    toast(ok ? "Đã sao chép." : "Không sao chép được.", ok ? "info" : "error");
  }
}

/** Read the lists again and draw them. A failed read keeps the lists shown and gives false: it stops nothing else. */
async function refreshConversations() {
  let read = true;
  try {
    [state.conversations, state.projects] = await Promise.all([listConversations(), listProjects()]);
  } catch {
    read = false;
  }
  // The session screen shows no conversation, so none is highlighted until the user reconnects.
  sidebar.render({ conversations: state.conversations, projects: state.projects, activeId: state.sessionLost ? null : activeId(), panel: state.panel, streamingIds: new Set(state.streams.keys()) });
  refreshArtifactViews();
  return read;
}

/** Store the conversation the "Chat mới" page describes; the page may be showing something else. */
async function createConversation() {
  const now = Date.now();
  if (!stackProfile) throw new ApiError("profile_unknown", 409);
  // The old default system message is copied only until it reached the global AEVRA.md (ADR-207).
  const conversation = { id: newId(), title: UNNAMED, createdAt: now, updatedAt: now, currNode: null, pinned: false, preset: state.draftPreset || settings.preset, systemPrompt: state.draftSystemPrompt ?? defaultSystemPrompt(settings), profile: stackProfile };
  // A "Chat mới trong dự án" click stamps the project before the first message exists (P6.2).
  if (state.draftProjectId && state.projects.some((project) => project.id === state.draftProjectId)) conversation.projectId = state.draftProjectId;
  await saveConversation(conversation);
  // Known from now on, also when the list cannot be read again.
  state.conversations = [conversation, ...state.conversations];
  const { draftPreset, draftSystemPrompt, draftProjectId } = state;
  Object.assign(state, { draftPreset: null, draftSystemPrompt: null, draftProjectId: null });
  // `fresh`, until its first turn is stored: what "Chat mới" gets back when that fails.
  return { conversation, nodes: new Map(), fresh: { draftPreset, draftSystemPrompt, draftProjectId } };
}

/** Take back a chat whose first turn could not be stored: its box is the one of "Chat mới" again. */
async function dropFresh({ conversation: { id }, fresh }) {
  state.conversations = state.conversations.filter((item) => item.id !== id);
  for (const [name, value] of Object.entries(fresh)) state[name] ??= value;
  composer.rekeyDraft(id, DRAFT);
  if (activeId() === id) {
    state.active = null;
    if (!state.panel) history.replaceState(null, "", "#/");
  }
  await deleteConversation(id).catch(() => {});
}

async function ensureConversation() {
  if (state.active) return state.active;
  state.active = await createConversation();
  const { conversation } = state.active;
  // Anything typed while the new chat is being created now belongs to it.
  composer.rekeyDraft(DRAFT, conversation.id);
  // A message that waited may go while a panel is shown; the address then stays the panel's.
  if (!state.panel) history.replaceState(null, "", `#/chat/${conversation.id}`);
  await refreshConversations();
  return state.active;
}

/** Merge a patch into the stored conversation and every in-memory copy of it. */
async function updateConversation(id, patch) {
  for (const copyOf of [state.active, state.streams.get(id)?.active]) {
    if (copyOf?.conversation.id === id) Object.assign(copyOf.conversation, patch);
  }
  const stored = await loadConversation(id);
  if (!stored) return;
  const merged = { ...stored.conversation, ...patch };
  // A patch of undefined removes the field (leaving a project) instead of storing undefined.
  for (const [key, value] of Object.entries(patch)) if (value === undefined) delete merged[key];
  await saveConversation(merged);
  await refreshConversations();
  if (!state.sessionLost) renderHeader();
}

async function renameConversation(conversation) {
  const value = await promptDialog({ title: "Đổi tên hội thoại", label: "Tên hội thoại", value: conversation.title, maxLength: MAX_TITLE });
  if (value?.trim()) await updateConversation(conversation.id, { title: value.trim().slice(0, MAX_TITLE) });
}

/**
 * Have the running model, whichever stack serves it, name a chat that still goes by the first words of its
 * question (ADR-261). Without an answer the words stay and the next answer asks again; a name typed or a chat
 * deleted meanwhile wins.
 */
async function nameChat({ conversation, nodes }) {
  const { id, title: words } = conversation;
  if (state.naming.has(id) || state.deleted.has(id) || !isStandIn(conversation, nodes)) return;
  const origin = state.conversations.find((item) => item.id === conversation.forkedFrom)?.title;
  const body = titleRequest(conversation, nodes, origin);
  if (!body) return;
  state.naming.add(id);
  try {
    const { title: answer } = await post("/titles", body);
    const named = typeof answer === "string" ? answer.trim().slice(0, MAX_TITLE) : "";
    if (!named || state.deleted.has(id) || !await retitle(id, words, named)) return;
    for (const copyOf of [state.active, state.streams.get(id)?.active, { conversation }]) {
      if (copyOf?.conversation.id === id && copyOf.conversation.title === words) copyOf.conversation.title = named;
    }
    syncSoon();
    await refreshConversations();
    if (!state.sessionLost) renderHeader();
  } catch { /* the first words stay until the next answer */ } finally {
    state.naming.delete(id);
  }
}

/** End the answer being written in a chat. Its row says so first; then the server, if it keeps the answer, is told. */
const stopAnswer = (id) => state.streams.get(id)?.controller.abort();

/** Chats about to be deleted: their answers end, and the server drops what it keeps of them. Awaited before the rows go. */
async function forget(...ids) {
  ids.forEach((id) => {
    state.deleted.add(id);
    stopAnswer(id);
  });
  turns.forget(ids, await unfinishedOwners(ids).catch(() => []));
}

/** The kept files of the messages of one chat: "files/<id>" for a sent one, "artifacts/<id>" for a made one. */
function filesOf(messages) {
  return messages.flatMap((message) => [...(message.attachments || []).map((file) => file.fileId && `files/${file.fileId}`), ...(message.artifacts || []).map((file) => file.id && `artifacts/${file.id}`)]).filter(Boolean);
}

/** The files the server still keeps that only this chat uses; none when that cannot be told for certain. */
async function filesOnlyOf(id) {
  const own = new Set(filesOf((await loadConversation(id))?.messages || []));
  if (!own.size) return [];
  for (const other of await listConversations()) {
    if (other.id !== id) for (const file of filesOf((await loadConversation(other.id))?.messages || [])) own.delete(file);
  }
  const elsewhere = [...(await listProjects()).flatMap((project) => project.fileIds || []), ...composer.keptElsewhere(id)];
  for (const file of elsewhere) own.delete(`files/${file}`);
  if (!own.size) return [];
  const kept = await Promise.all(["files", "artifacts"].map(async (kind) => (await api(`/${kind}`, { cache: "no-store" })).items.map((item) => `${kind}/${item.id}`)));
  return kept.flat().filter((file) => own.has(file));
}

/** Ask before a chat is deleted: null for no, else the files that go with it. */
async function askRemoval(conversation) {
  let files = [];
  const tick = h("input", { type: "checkbox" });
  const offer = h("div", {});
  // The question does not wait for the look into every other chat; without an answer nothing is offered.
  filesOnlyOf(conversation.id).then((found) => {
    files = found;
    if (!files.length) return;
    offer.replaceChildren(
      h("label", { class: "checkbox-row" }, tick, h("span", { text: `Xóa cả ${files.length} tệp chỉ dùng trong hội thoại này` })),
      // Projects and unsent messages are never stored on the server, whatever the switch says.
      h("p", { class: "muted", text: "Chỉ tính các hội thoại và dự án trên trình duyệt này. Trình duyệt khác có thể vẫn đang dùng tệp đó." }));
  }).catch(() => {});
  const agreed = await dialog({
    title: "Xóa hội thoại",
    body: h("div", {}, h("p", { id: "remove-chat", text: deletesEverywhere(conversation) ? `Xóa "${conversation.title}" ${EVERYWHERE}` : `Xóa "${conversation.title}" khỏi thiết bị này? Không thể hoàn tác.` }), offer),
    describedBy: "remove-chat",
    actions: [{ label: "Hủy", value: false, role: "cancel" }, { label: "Xóa", value: true, tone: "danger", submit: true }],
    // A deletion starts on the safe choice.
    initialFocus: "[data-role='cancel']",
  });
  if (agreed !== true) return null;
  return tick.checked ? files : [];
}

async function removeConversation(conversation) {
  const files = await askRemoval(conversation);
  if (!files) return;
  await forget(conversation.id);
  composer.dropDraft(conversation.id);
  chatView.discardEdit(conversation.id);
  await deleteConversation(conversation.id);
  syncSoon();
  let left = 0;
  for (const file of files) await remove(`/${file}`).catch((error) => { if (error?.status !== 404) left += 1; });
  toast(files.length ? `Đã xóa hội thoại và ${files.length - left} tệp.` : "Đã xóa hội thoại.");
  if (left) toast(`Chưa xóa được ${left} tệp. Bạn có thể xóa ở nút +, mục Tệp đã gửi.`, "error");
  const wasActive = activeId() === conversation.id;
  if (wasActive) state.active = null;
  await refreshConversations();
  // From a panel, stay on the panel; only the chat view moves to a new chat.
  if (wasActive && !state.panel) navigate("#/");
  // The deleted row held focus; keep the keyboard on the page heading instead of the body.
  else if (!document.activeElement || document.activeElement === document.body) title.focus();
}

// --- Projects (P6.2) -------------------------------------------------------------------------------

/** The project page route of a project id. */
const projectHash = (id) => `#/project/${id}`;

function activeProjectId() {
  const [, kind, value] = (location.hash || "#/").split("/");
  return kind === "project" ? value : null;
}

async function createProject() {
  const value = await promptDialog({ title: "Dự án mới", label: "Tên dự án", value: "", maxLength: 120 });
  const name = value?.trim();
  if (!name) return null;
  const project = { id: newId(), name: name.slice(0, 120), createdAt: Date.now() };
  await saveProject(project);
  await refreshConversations();
  toast(`Đã tạo dự án "${project.name}".`);
  return project;
}

async function renameProject(project) {
  const value = await promptDialog({ title: "Đổi tên dự án", label: "Tên dự án", value: project.name, maxLength: 120 });
  if (value?.trim()) {
    await saveProject({ ...project, name: value.trim().slice(0, 120) });
    await refreshConversations();
    // The open project page holds the row too; an old one would bring the old name back.
    if (activeProjectId() === project.id) await route(true);
  }
}

/**
 * Delete a project after asking what happens to its conversations: move them out (the default) or
 * delete every conversation in it. The project row itself always goes.
 */
async function removeProject(project) {
  const members = state.conversations.filter((conversation) => conversation.projectId === project.id);
  const choice = await dialogChoice({
    title: "Xóa dự án",
    message: members.length
      ? `Xóa dự án "${project.name}"? ${members.length} hội thoại trong dự án sẽ được chuyển ra ngoài hoặc xóa luôn${deletesEverywhere() ? ", cả trên máy chủ và các máy khác của bạn" : ""}.`
      : `Xóa dự án "${project.name}" khỏi thiết bị này?`,
    actions: members.length
      ? [{ label: "Chuyển ra ngoài", value: "keep", role: "cancel" }, { label: "Xóa hội thoại", value: "delete", tone: "danger" }, { label: "Hủy", value: null }]
      : [{ label: "Hủy", value: null, role: "cancel" }, { label: "Xóa", value: "delete", tone: "danger", submit: true }],
  });
  if (choice === null) return;
  if (choice === "delete") await forget(...members.map((conversation) => conversation.id));
  for (const conversation of members) {
    if (choice === "delete") {
      composer.dropDraft(conversation.id);
      chatView.discardEdit(conversation.id);
      await deleteConversation(conversation.id);
      if (activeId() === conversation.id) state.active = null;
    } else {
      await updateConversation(conversation.id, { projectId: undefined });
    }
  }
  if (choice === "delete") toast(`Đã xóa dự án và ${members.length} hội thoại.`);
  await deleteProject(project.id);
  await refreshConversations();
  if (activeProjectId() === project.id) navigate("#/");
  else renderHeader();
}

/** The project page: the project's conversations in the panel host, with a new-chat-in-project button. */
async function showProject(id) {
  const project = state.projects.find((item) => item.id === id);
  if (!project) {
    navigate("#/");
    return;
  }
  state.panel = `project:${id}`;
  chatHost.hidden = true;
  panelHost.hidden = false;
  renderHeader();
  sidebar.render({ panel: state.panel });
  const members = state.conversations.filter((conversation) => conversation.projectId === id);
  const open = (conversation) => {
    const button = h("button", { type: "button", class: "conversation-open", title: conversation.title, on: { click: () => navigate(`#/chat/${conversation.id}`) } },
      h("span", { class: "conversation-title", text: conversation.title }));
    return h("li", { class: "conversation", dataset: { id: conversation.id } }, button);
  };
  const rows = members.length
    ? h("ul", { class: "project-conversations" }, members.map(open))
    : h("p", { class: "muted empty-list", text: "Chưa có hội thoại nào trong dự án này." });
  const bytes = utf8Bytes(project.instructions || "");
  const files = Array.isArray(project.fileIds) ? project.fileIds : [];
  const fileNames = files.map((id) => indexFileNames.get(id) || id.slice(0, 8));
  panelHost.replaceChildren(
    h("div", { class: "panel-card" },
      h("header", { class: "panel-head" },
        h("div", {}, h("h2", { text: project.name }), h("p", { class: "muted", text: `${members.length} hội thoại` })),
        h("div", { class: "button-row" },
          h("button", { type: "button", class: "secondary", on: { click: () => editProjectInstructions(project) } }, "Hướng dẫn dự án"),
          h("button", { type: "button", class: "primary", on: { click: () => newChatInProject(project) } }, "Chat mới trong dự án"))),
      project.instructions?.trim() ? h("p", { class: "muted", text: `Hướng dẫn dự án: ${bytes} byte, ghép vào system message của mọi hội thoại trong dự án.` }) : null,
      h("div", { class: "project-files" },
        h("h3", { text: `Tệp của dự án (${files.length}/${MAX_PROJECT_FILES})` }),
        h("p", { class: "muted", text: "Tệp đã giữ trong chat được gán vào dự án sẽ được tra cứu cùng lượt hỏi của mọi hội thoại trong dự án." }),
        files.length ? h("ul", { class: "project-file-list" }, files.map((id, position) => h("li", {},
          h("span", { text: fileNames[position] }),
          // A project file shows its index state here, with Index or "Thử lại" (ADR-221 §4.3).
          indexStates.has(id) ? badgeNode(indexStates.get(id)) : null,
          indexStates.has(id) ? indexButton(id, fileNames[position], indexStates.get(id), () => indexProjectFile(id, fileNames[position])) : null,
          h("button", { type: "button", class: "icon-button small", title: "Bỏ tệp khỏi dự án", "aria-label": `Bỏ ${fileNames[position]} khỏi dự án`, on: { click: () => removeProjectFile(project, id) } }, icon("close"))))) : h("p", { class: "muted empty-list", text: "Chưa có tệp nào được gán vào dự án." }),
        h("button", { type: "button", class: "secondary", on: { click: () => assignProjectFile(project) }, disabled: files.length >= MAX_PROJECT_FILES }, "Gán tệp đã giữ")),
      rows));
  announce(`Đã mở dự án ${project.name}`);
  if (files.some((id) => !indexStates.has(id))) learnProjectFileStates(project.id);
}

/** Read the kept files' states once when a project page shows a file whose state is unknown. */
async function learnProjectFileStates(projectId) {
  let listing;
  try {
    listing = await indexFiles();
  } catch {
    return;
  }
  let learned = false;
  for (const file of Array.isArray(listing?.files) ? listing.files : []) {
    indexFileNames.set(file.file_id, file.name);
    if (!indexStates.has(file.file_id)) {
      rememberIndexState(file.file_id, file.state);
      learned = true;
    }
  }
  if (learned && activeProjectId() === projectId) await route(true);
}

/** Start indexing one project file; its badge follows the polled state. */
async function indexProjectFile(fileId, name) {
  try {
    const value = await startIndex(fileId);
    rememberIndexState(fileId, value);
    composer.setIndexState(fileId, value);
  } catch (error) {
    if (error?.code !== "session_required") toast(`${name}: ${indexErrorText(error)}`, "error");
    return;
  }
  if (activeProjectId()) await route(true);
}

/** Pick one of the owner's kept files to add to the project's RAG scope (P6.4). */
async function assignProjectFile(project) {
  let listing;
  try {
    listing = await indexFiles();
  } catch (error) {
    toast(describe(error), "error");
    return;
  }
  const kept = (Array.isArray(listing?.files) ? listing.files : []).filter((file) => !(project.fileIds || []).includes(file.file_id));
  if (!kept.length) {
    toast("Không còn tệp đã giữ nào để gán; tải tệp lên trong chat trước.", "info");
    return;
  }
  for (const file of kept) {
    indexFileNames.set(file.file_id, file.name);
    rememberIndexState(file.file_id, file.state);
  }
  const chosen = await dialogChoice({
    title: "Gán tệp vào dự án",
    message: `Chọn tệp đã giữ cho dự án "${project.name}" (tối đa ${MAX_PROJECT_FILES} tệp).`,
    actions: kept.slice(0, 12).map((file) => ({ label: file.name, value: file.file_id })),
  });
  if (chosen === null) return;
  const fileIds = [...(project.fileIds || []), chosen].slice(0, MAX_PROJECT_FILES);
  await saveProject({ ...project, fileIds });
  // A project file is meant to be searched: start its index now if it has none yet.
  let started = false;
  if (canIndex(indexStates.get(chosen))) {
    try {
      rememberIndexState(chosen, await startIndex(chosen));
      started = true;
    } catch (error) {
      if (error?.code !== "session_required") toast(indexErrorText(error), "error");
    }
  }
  await refreshConversations();
  if (activeProjectId() === project.id) await route(true);
  toast(started ? "Đã gán tệp vào dự án và bắt đầu index." : "Đã gán tệp vào dự án.");
}

/** Remove one file from a project's RAG scope (P6.4). */
async function removeProjectFile(project, fileId) {
  const fileIds = (project.fileIds || []).filter((id) => id !== fileId);
  await saveProject({ ...project, fileIds });
  await refreshConversations();
  if (activeProjectId() === project.id) await route(true);
  toast("Đã bỏ tệp khỏi dự án.");
}

/** Edit a project's instructions: the text joins the system message of every conversation in it (P6.3). */
async function editProjectInstructions(project) {
  const value = await promptDialog({ title: `Hướng dẫn cho dự án "${project.name}"`, label: `Ghép sau system message của hội thoại, trước AEVRA.md toàn cục (tối đa ${MAX_PROJECT_INSTRUCTIONS_BYTES / 1024} KB)`, value: project.instructions || "", multiline: true, maxLength: MAX_PROJECT_INSTRUCTIONS_BYTES });
  if (value === null) return;
  await saveProject({ ...project, instructions: value });
  await refreshConversations();
  if (activeProjectId() === project.id) await route(true);
  toast(value.trim() ? "Đã lưu hướng dẫn dự án." : "Đã xóa hướng dẫn dự án.");
}

/** Start a conversation that belongs to the project from its first message. */
async function newChatInProject(project) {
  state.draftProjectId = project.id;
  navigate("#/");
}

function showSettings(section) {
  openSettings({
    section,
    switchStack: (profile) => switchStack(profile),
    // The composer offers /search and /fetch from /status.
    onServerSettings: () => checkStatus(),
    voice: {
      describe: () => (voice.capabilities ? `Stack này đã bật giọng nói${voice.resident ? " và đang giữ nó trên GPU" : ""}.` : "Stack này chưa bật giọng nói (ASSISTANT_VOICE_ENABLED=0, hoặc máy chủ khởi động thiếu VRAM)."),
      release: voice.capabilities ? () => voice.release("owner") : null,
    },
    onBeforeDeleteAll: async () => {
      await forget(...new Set([...state.conversations.map((conversation) => conversation.id), ...state.streams.keys()]));
      state.active = null;
      state.draftPreset = null;
      state.draftSystemPrompt = null;
      composer.clearDrafts();
      chatView.discardEdit();
      if (location.hash.startsWith("#/chat/")) history.replaceState(null, "", "#/");
    },
    onDataChanged: () => {
      syncSoon();
      return refreshConversations().then(() => route(true));
    },
  });
}

function activePath() {
  return state.active ? pathTo(state.active.nodes, state.active.conversation.currNode) : [];
}

function renderHeader() {
  syncTopbar();
  const projectId = activeProjectId();
  if (state.panel?.startsWith("project:")) {
    const project = state.projects.find((item) => item.id === projectId);
    title.textContent = project ? project.name : "Dự án";
    subtitle.textContent = "Dự án · Aevra";
    conversationMenu.hidden = true;
    return;
  }
  if (state.panel) {
    const [name, description] = PANELS[state.panel];
    title.textContent = name;
    subtitle.textContent = description;
    conversationMenu.hidden = true;
    return;
  }
  title.textContent = state.active?.conversation.title || "Chat mới";
  subtitle.textContent = "";
  conversationMenu.hidden = !state.active;
}

function renderChat({ reveal = false } = {}) {
  const path = activePath();
  const id = activeId();
  const stream = id ? state.streams.get(id) : null;
  const lock = state.active ? profileLock(state.active.conversation, stackProfile) : null;
  contextController.sync();
  chatView.render({ conversation: state.active?.conversation || null, nodes: state.active?.nodes || new Map(), path, streamingId: stream?.messageId || null, busy: isBusy(id), locked: Boolean(lock), reveal, compact: contextController.compactView() });
  composer.setReadOnly(lock ? lockNote(lock) : null);
  const lastAssistant = [...path].reverse().find((message) => message.role === "assistant" && message.context);
  // A stopped answer has no usage frame; estimate its tokens because it is sent as history.
  const usage = lastAssistant?.usage || (lastAssistant ? { completion_tokens: estimateTokens(lastAssistant.content) } : null);
  composer.useDraft(id || DRAFT);
  composer.setContext(lastAssistant?.context ? { ...lastAssistant.context, usage } : null, estimateTokens(path.map((message) => message.content).join("")));
  // Server numbers when the last turn carried them (ADR-208 §6.5); otherwise the composer estimates.
  // A measurement of the chat as it is now is newer and holds the last answer.
  const measured = contextController.freshUsage();
  composer.setUsage?.(measured || lastAssistant?.context?.usage || null, { completionTokens: measured ? 0 : usage?.completion_tokens || 0 });
  syncBusy();
  composer.refresh();
  renderHeader();
  followPages();
}

function showChat({ reveal = false } = {}) {
  // The Memory panel may have changed Tự lưu; re-read it so the feed follows turns correctly.
  if (state.panel === "memory") loadAttachmentCapabilities();
  stopPanels();
  contextController.setPanelOpen(false);
  state.panel = null;
  panelHost.hidden = true;
  chatHost.hidden = false;
  renderChat({ reveal });
}

/** Bytes the request needs besides the history pairs: system message, attachments and envelope. */
function envelopeBytes(system, attachments) {
  return (system ? byteSize({ role: "system", content: system }) : 0) + (attachments.length ? byteSize(attachments.map(({ name, content }) => ({ name, content }))) : 0) + 2048;
}

function tooLarge(system, attachments, text) {
  if (envelopeBytes(system, attachments) + byteSize({ role: "user", content: text }) <= MAX_BYTES) return false;
  toast("Tin nhắn, system message và tệp đính kèm quá lớn cho một lượt (tổng tối đa khoảng 230 KB).", "error");
  return true;
}

/** Save one stored artifact through the session-aware client; the browser names the file as the server did. */
async function downloadArtifact(artifact, kind = "artifacts", format = "") {
  if (format) toast(`Đang chuyển ${artifact.name} sang ${format.toUpperCase()}…`);
  try {
    const blob = await downloadItem(artifact.id, { kind, format });
    const url = URL.createObjectURL(blob);
    const name = format ? convertedName(artifact.name, format, blob.type) : artifact.name;
    const link = h("a", { href: url, download: name });
    document.body.append(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 60000);
  } catch (error) {
    if (error?.code !== "session_required") toast(describe(error), "error");
  }
}

/** Desktop app only: the shell saves a private copy and opens it with the default application. */
async function openArtifactInApp(artifact, trigger) {
  if (trigger) trigger.disabled = true;
  try {
    await openInApp(artifact);
    toast(`Đã mở ${artifact.name}. Đây là bản sao tạm; dùng Tải về để lưu bản giữ lại.`);
  } catch (error) {
    toast(describe(error), "error");
  } finally {
    if (trigger?.isConnected) trigger.disabled = false;
  }
}

/** A stopped or failed stream leaves no tool or agent step running; the waiting notice is never stored. */
function settleTools(assistant) {
  delete assistant.waiting;
  delete assistant.reconnecting;
  delete assistant.account;
  if (Array.isArray(assistant.agentSteps)) assistant.agentSteps = settleAgentSteps(assistant.agentSteps, { stopped: assistant.status === "stopped", code: assistant.error });
  // The answer has ended, so no step of it runs any more.
  if (assistant.plan?.state === "running") assistant.plan = { ...assistant.plan, state: "cancelled" };
  if (!Array.isArray(assistant.tools)) return;
  assistant.tools = settleToolRecords(assistant.tools, { stopped: assistant.status === "stopped", code: assistant.error });
}

async function persistAfterStream(active, assistant) {
  const { conversation } = active;
  if (state.deleted.has(conversation.id)) return false;
  const stored = await loadConversation(conversation.id);
  if (!stored) return false;
  // Keep fields changed elsewhere (title, pin, preset) and own only the tree position.
  Object.assign(conversation, { ...stored.conversation, currNode: conversation.currNode, updatedAt: Date.now() });
  await saveTurn(conversation, [assistant]);
  return true;
}

/** Store a finished answer, on a second try if need be; one that stays only on the page is told. */
async function keepAnswer(active, assistant) {
  try {
    await persistAfterStream(active, assistant).catch(() => pause(300).then(() => persistAfterStream(active, assistant)));
  } catch {
    toast(notKept(active), "error", 10000);
  }
}

const notKept = ({ conversation }) => `Không lưu được câu trả lời trong "${conversation.title}" trên thiết bị này; hãy sao chép nó trước khi rời trang.`;

const CORE_ANSWER_WAITING = "Model đang tạm dừng cho tác vụ GPU; câu trả lời sẽ tự chạy khi model chạy lại.";
// How often a server that says "paused" while its GPU state says "running" is asked again.
const CORE_PAUSED_TRIES = 5;

/** Whether an answer did or wrote something; a wait alone is nothing. */
const begun = (answer) => Boolean(answer.content || answer.reasoning || [answer.tools, answer.agentSteps, answer.artifacts].some((list) => list?.length));

/**
 * One server call of a turn. CORE may be paused after the page last looked (ADR-228 §5.5): the turn then
 * waits for it, as a message in the box does, and the call is made again. Stop ends the waiting, and a
 * turn that already did or wrote something is not run twice.
 */
async function whenCoreRuns(call, assistant, signal, redraw) {
  for (let tries = 1; ; tries += 1) {
    try {
      return await call();
    } catch (error) {
      if (error?.code !== "core_paused" || !gpuPoll.on || tries > CORE_PAUSED_TRIES || begun(assistant)) throw error;
    }
    assistant.waiting = CORE_ANSWER_WAITING;
    redraw();
    refreshGpu();
    do {
      await pause(1000);
      if (signal.aborted) throw new DOMException("Aborted", "AbortError");
      // A real pause may last as long as it takes.
      if (corePaused(gpuState)) tries = 1;
    } while (corePaused(gpuState) || state.sessionLost);
  }
}

/** What the request of an answer carries besides its history; the same each time, so its notes can be told later too. */
function carried({ conversation, nodes }, assistant) {
  const user = nodes.get(assistant.parent);
  const path = pathTo(nodes, user.id);
  const attachments = (user.attachments || []).map(requestAttachment);
  // Pictures of earlier turns, only when this turn attaches nothing (ADR-201 §2.3).
  const pictures = earlierPictures(path);
  const system = composeSystemPrompt({ conversationPrompt: conversation.systemPrompt, projectInstructions: projectInstructionsFor(conversation) });
  // Files of earlier turns, in the room these leave.
  const files = earlierFiles(path, MAX_BYTES - envelopeBytes(system, [...attachments, ...pictures]));
  return { user, path, attachments, pictures, system, files };
}

// Everything the frames of an answer put on its row, besides its text.
const WRITTEN = ["tools", "agentSteps", "artifacts", "plan", "memory", "context", "usage", "earlierChats", "unthought", "thoughtCut", "historyLeftOut", "hostNotice", "waiting"];

/** What each frame of an answer does to its row and to the page; `seen` collects what its end needs. */
function frameHandlers(active, assistant, seen, redraw) {
  const { conversation } = active;
  const say = (text) => {
    if (!text || state.active !== active) return;
    // Frames that come again are not read out again.
    const before = seen.again.indexOf(text);
    if (before >= 0) return void seen.again.splice(before, 1);
    seen.said.push(text);
    announce(text);
  };
  // Why nothing comes just now, or "" when it comes again.
  const setLine = (text) => {
    if ((assistant.reconnecting || "") === text) return;
    if (text) assistant.reconnecting = text;
    else delete assistant.reconnecting;
    redraw();
    if (text && text !== turns.LOOKING_TEXT && state.active === active) announce(text);
  };
  return {
    // Every stream of a kept answer starts here (ADR-259): what an earlier one wrote goes.
    onBegin: () => {
      seen.memory = assistant.memory || seen.memory;
      seen.again = [...seen.said];
      Object.assign(seen, { told: null, first: 0 });
      Object.assign(assistant, { content: "", reasoning: "" });
      WRITTEN.forEach((name) => delete assistant[name]);
      redraw();
    },
    onLine: setLine,
    onStatus: (payload) => {
      const text = waitingText(payload);
      // Shown also under text that is there already; the next attempt takes both away.
      if (text === CORE_WAITING) return setLine(text);
      // The server repeats "thinking" to keep the stream open: nothing changed on the page.
      if (text && text === assistant.waiting) return;
      if (text) assistant.waiting = text;
      else if (["looked", "thought", "read_page"].includes(payload?.state)) {
        delete assistant.waiting;
        // Balanced or Deep whose thinking gave nothing usable: the message says so (ADR-250).
        if (payload.state === "thought" && payload.used === false) assistant.unthought = true;
        if (payload.state === "thought" && payload.cut === true) assistant.thoughtCut = true;
      }
      else return;
      redraw();
    },
    onTool: (payload) => {
      const record = normalizeTool(payload);
      if (!record) return;
      assistant.tools = mergeTool(assistant.tools, record);
      delete assistant.waiting;
      redraw();
      if (record.state !== "running") say(record.state === "done" ? `Công cụ /${record.name} đã chạy xong.` : `Công cụ /${record.name} lỗi: ${describe({ code: record.code || "tool_failed" })}`);
    },
    onAgent: (event, payload) => {
      const record = normalizeAgentEvent(event, payload);
      if (!record) return;
      assistant.agentSteps = mergeAgentStep(assistant.agentSteps, record);
      const step = assistant.agentSteps.find((item) => item.call_id === record.call_id && item.tool === record.tool);
      const key = JSON.stringify([conversation.id, assistant.id, record.call_id]);
      const decided = state.outcomes.get(key);
      // The frames of an answer may come again after its card was decided here: the decision stays.
      if (step?.approval && decided?.request_id === record.approval?.request_id) step.approval = { ...decided };
      // A connector approval card lives only in this page (never stored): keep it with the page's card
      // states so a view reopened from the device after a panel or another conversation still shows it.
      else if (record.approval?.kind === "connector_action") state.outcomes.set(key, { ...record.approval });
      delete assistant.waiting;
      redraw();
      if (step) say(agentStepView(step, (code) => ERRORS[code]).text);
    },
    onPlan: (payload) => {
      const record = normalizePlanUpdate(payload);
      if (!record) return;
      assistant.plan = mergePlanUpdate(assistant.plan, record);
      delete assistant.waiting;
      redraw();
      say(planCardView(assistant.plan)?.text);
    },
    onNotice: (payload) => {
      if (payload?.code === HISTORY_LEFT_OUT) {
        assistant.historyLeftOut = true;
        redraw();
        return;
      }
      // ADR-222 §10: the notice text itself arrives as answer text; this marks the message.
      if (!marksHostText(payload)) return;
      assistant.hostNotice = payload.code;
      redraw();
    },
    onMemory: (payload) => {
      const event = normalizeMemoryEvent(payload);
      if (!event) return;
      assistant.memory = applyMemoryEvent(assistant.memory, event);
      // What the user already decided about it stays when the frames come again.
      for (const item of seen.memory?.items || []) if (!["saved", "pending"].includes(item.status)) assistant.memory = setItemStatus(assistant.memory, item.change_id ?? item.proposal_id, item.status, item.code);
      redraw();
      refreshMemoryViews();
      if (state.active === active) announceMemory(event);
    },
    onArtifact: (payload) => {
      const record = normalizeArtifact(payload);
      if (!record) return;
      assistant.artifacts = mergeArtifact(assistant.artifacts, record);
      redraw();
      refreshArtifactViews();
      say(`Đã tạo tệp ${record.name}.`);
    },
    onContext: (context) => {
      seen.told = context;
      // One without a count of tokens comes with an answer the host wrote: the last count stays the shown one.
      const counted = Number.isFinite(context?.input_tokens);
      if (counted) assistant.context = context;
      const chats = earlierChatRows(context?.earlier_chats);
      if (chats.length) assistant.earlierChats = chats;
      if (counted && state.active === active) {
        composer.setContext(context);
        composer.setUsage?.(context?.usage || null, { completionTokens: 0 });
      }
      // The context frame comes once the request is admitted: it is no longer waiting.
      if (assistant.waiting) {
        delete assistant.waiting;
        redraw();
      }
    },
    onDelta: ({ content, reasoning }) => {
      if ((content || reasoning) && !seen.first) seen.first = performance.now();
      assistant.content += content;
      assistant.reasoning += reasoning;
      if (state.active === active && !state.panel) chatView.updateStreaming();
    },
    onContextUsage: (usage) => {
      if (!assistant.context || !usage || typeof usage !== "object") return;
      assistant.context = { ...assistant.context, usage };
      if (state.active === active) composer.setUsage?.(usage, { completionTokens: assistant.usage?.completion_tokens || 0 });
    },
    onUsage: (usage) => { assistant.usage = usage; },
  };
}

/** The end of an answer that came completely. */
function completeAnswer(active, assistant, { user, attachments, files }, seen) {
  const { conversation } = active;
  if (assistant.content.trim()) {
    assistant.status = "done";
    setCoreReady(true);
    if (state.active === active) announce(`Aevra trả lời: ${plain(assistant.content)}`);
    // Duplicates whose first copy was included reached the model once; the rest were left out.
    // A tool or agent turn's latest result is evidence slot 0; the server fails the turn rather
    // than drop it, and an agent turn's older results follow the attachments.
    const { omitted, duplicates, names } = classifyOmitted(seen.told, attachments, { ...evidenceLayout(assistant), earlierFiles: files.length > 0 });
    if (omitted) assistant.omitted = omitted;
    if (names.length) assistant.omittedNames = names;
    if (duplicates) assistant.duplicates = duplicates;
    const shortened = shortenedFiles(seen.told, attachments, evidenceLayout(assistant));
    if (shortened.length) assistant.shortened = shortened;
    const unread = unreadEarlierFiles(seen.told, files);
    if (unread.length) assistant.earlierUnread = unread;
    // ADR-203 §15: the step before this answer was cut while it wrote text, so the answer was
    // written anew from the steps shown, if any.
    if (seen.told?.agent_decision === "incomplete") assistant.undecided = true;
    // Pairs the server left out to fit (compact fallback or the legacy window), once per turn (ADR-208 §5.6).
    const dropped = droppedPairs(seen.told);
    if (dropped && state.active === active) toast(fallbackText(dropped));
    // Aevra may save what the user said about themselves after the turn (ADR-207 §7.2).
    if (shouldFollowFeed(state.memoryStatus, user.content)) followTurn(conversation.id, assistant.id);
  } else {
    assistant.status = "error";
    assistant.error = "empty_answer";
  }
}

// Unfinished answers the server did not have when this page asked. They show as interrupted and are not asked
// about again, unless the server names them after all; the device keeps them unfinished, for another stack.
const gone = new Set();

/** Whether `one` is only a beginning of `other`, two states of the same answer: nothing longer, something shorter. */
function beginningOf(one, other) {
  const texts = ["content", "reasoning"].map((name) => [one[name] || "", other[name] || ""]);
  const pairs = [...texts, ...["tools", "agentSteps", "artifacts"].map((name) => [one[name] || [], other[name] || []])];
  return texts.every(([part, all]) => all.startsWith(part)) && pairs.every(([part, all]) => part.length <= all.length) && pairs.some(([part, all]) => part.length < all.length);
}

/**
 * Take over what the server has of an answer that is being stopped while its frames did not come here: its chat
 * is not on the screen, or the connection is lost. True when it was complete. What is here stays when nothing
 * comes, or only a beginning of it.
 */
async function lastLook(turn, assistant, handlers) {
  const names = ["content", "reasoning", ...WRITTEN];
  const before = Object.fromEntries(names.map((name) => [name, assistant[name]]));
  const complete = await turns.lastLook(turn, handlers);
  if (complete || (begun(assistant) && !beginningOf(assistant, before))) return complete;
  names.forEach((name) => {
    if (before[name] === undefined) delete assistant[name];
    else assistant[name] = before[name];
  });
  return false;
}

/**
 * Show what the device has of an answer whose stream ended without one: another tab may have stored its end.
 * Otherwise it is shown as interrupted, and only shown: the server of another stack may still have it.
 */
async function takeStored(active, assistantId) {
  const { conversation, nodes } = active;
  const read = await readConversation(conversation.id);
  if (!read) {
    if (state.active !== active) return;
    state.active = null;
    if (!state.panel && !state.sessionLost) navigate("#/");
    return;
  }
  // The same objects, which the page and other answers of this chat hold.
  const shown = new Map(nodes);
  nodes.clear();
  read.nodes.forEach((message, id) => {
    const before = shown.get(id);
    // An answer this page knows to be over stays so, whatever the device still says of it.
    const over = id !== assistantId && message.status === "streaming" && before && before.status !== "streaming";
    nodes.set(id, over ? Object.assign(before, { parent: message.parent, children: message.children }) : message);
  });
  Object.assign(conversation, read.conversation);
  const message = nodes.get(assistantId);
  if (message?.status === "streaming") interrupted(message);
}

/** Store `row`, an answer the server keeps. False when another tab stored its end first, or it was deleted there. */
async function keepFollowed(active, row) {
  const { conversation } = active;
  const store = async () => {
    const stored = await loadConversation(conversation.id);
    if (!stored) return false;
    Object.assign(conversation, { ...stored.conversation, currNode: conversation.currNode });
    return saveAnswer({ ...stored.conversation, updatedAt: Date.now() }, row);
  };
  return store().catch(() => pause(300).then(store));
}

/**
 * Write one answer: `call` gets what it needs and resolves when the answer is complete. However that ends, the
 * row, the page and the server are brought together here, the same way for a new answer and a followed one.
 */
async function writeAnswer(active, assistantId, call) {
  const { conversation, nodes } = active;
  const assistant = nodes.get(assistantId);
  const input = carried(active, assistant);
  const controller = new AbortController();
  const turn = { id: assistant.id, chat: conversation.id, account: assistant.account || null, kept: false, seen: false, links: 0 };
  let over;
  state.streams.set(conversation.id, { controller, messageId: assistant.id, active, over: new Promise((resolve) => { over = resolve; }) });
  state.pending.delete(conversation.id);
  const started = performance.now();
  const seen = { told: null, first: 0, said: [], again: [], memory: null };
  const redraw = () => { if (state.active === active && !state.panel) renderChat(); };
  const handlers = frameHandlers(active, assistant, seen, redraw);
  // How it ends: "store" it, keep a "part" that another stack may still finish, "look" at what the device has,
  // or "leave" it to its account.
  let end = "store";
  try {
    sidebar.render({ streamingIds: new Set(state.streams.keys()) });
    if (state.active === active && !state.panel) renderChat({ reveal: true });
    await call({ assistant, input, turn, controller, redraw, handlers });
    completeAnswer(active, assistant, input, seen);
  } catch (error) {
    if (error?.name === "AbortError") {
      const late = (turn.kept || turn.followed) && !turn.live && !state.deleted.has(conversation.id);
      if (late && await lastLook(turn, assistant, handlers)) completeAnswer(active, assistant, input, seen);
      else {
        assistant.status = "stopped";
        if (state.active === active) announce("Đã dừng câu trả lời.");
      }
    } else if (error?.code === turns.OTHER) end = "leave";
    else if (error?.code === turns.GONE) {
      // What the last look at the server did not name goes the same way, all at once.
      if (turn.followed) nodes.forEach((message, id) => { if (message.status === "streaming" && turns.lacks(id) && !turns.foreign(message.account)) gone.add(id); });
      gone.add(assistantId);
      // Only what was already on the page is worth storing.
      end = turn.seen && begun(assistant) ? "part" : "look";
      assistant.status = "error";
      assistant.error = "incomplete_completion";
    } else {
      assistant.status = "error";
      assistant.error = error?.code || "inference_unavailable";
      if (assistant.error === "inference_unavailable") setCoreReady(false);
      if (WORKSPACE_REFUSALS.has(assistant.error)) forgetWorkspace(settings.workspace);
      if (assistant.error !== "session_required" && state.active === active) announce(describe(error));
    }
  } finally {
    const ended = performance.now();
    // An answer whose frames came again says nothing about how long it took.
    if (turn.links > 1 || turn.followed) delete assistant.timing;
    else assistant.timing = { totalMs: ended - started, firstTokenMs: seen.first ? seen.first - started : null, generationMs: seen.first ? ended - seen.first : null };
    const wasStopped = assistant.status === "stopped";
    if (end === "leave") ["waiting", "reconnecting"].forEach((name) => delete assistant[name]);
    else settleTools(assistant);
    // Busy until the answer is stored: a reader of the device would still find the empty one.
    if (end === "store" && !turn.account && !turn.followed) await keepAnswer(active, assistant);
    else if (end !== "leave" && !state.deleted.has(conversation.id)) {
      try {
        const { error: _error, ...part } = { ...assistant, status: "streaming", account: turn.account };
        const stored = end !== "look" && await keepFollowed(active, end === "part" ? part : assistant);
        if (!stored) await takeStored(active, assistantId);
        // The server may drop it once it is stored here, by whichever tab.
        if (turn.kept && end === "store" && !wasStopped) turns.received(turn);
      } catch {
        if (end !== "look") toast(notKept(active), "error", 10000);
      }
    }
    // Only now: another tab that sees the answer end finds the row stopped.
    over(wasStopped && (turn.sent || turn.followed) ? turns.stop(turn) : null);
    state.streams.delete(conversation.id);
    syncSoon();
    forgetNoPages(nodes);
    await refreshConversations();
    if (state.active === active && !state.panel && !state.sessionLost) renderChat();
    else syncBusy();
    contextController.turnEnded();
    if (nodes.get(assistantId)?.status === "done") nameChat(active);
    // Not measured at the start of a page that found this chat busy.
    if (turn.followed) learnTools();
    // Another unfinished answer of this chat comes next, also when the chat is not on the screen. One left to
    // its account is passed over: who is logged in now is known by then.
    if (!state.deleted.has(conversation.id)) followUnfinished(activeId() === conversation.id ? state.active : active);
  }
}

/** Ask the question of an answer. */
function askServer(active) {
  const { conversation } = active;
  return async ({ assistant, input, turn, controller, redraw, handlers }) => {
    const { user, path, attachments, pictures, system, files } = input;
    // The applicable summary, and auto-compact first when the request is over the threshold (ADR-208 §5.5).
    const prepared = await whenCoreRuns(() => contextController.prepareSend({
      conversation,
      path,
      system,
      maxBytes: MAX_BYTES - envelopeBytes(system, [...attachments, ...pictures, ...files]),
      attachments,
      earlierFiles: files,
      skill: user.skill,
      signal: controller.signal,
      abort: controller,
      onWaiting: (text) => {
        assistant.waiting = text;
        redraw();
      },
      onStatus: (payload) => {
        const text = waitingText(payload);
        if (!text) return;
        assistant.waiting = text;
        redraw();
      },
    }), assistant, controller.signal, redraw);
    if (assistant.waiting) {
      delete assistant.waiting;
      redraw();
    }
    const { request } = prepared;
    if (!request) throw new ApiError("request_limit", 413);
    if (request.droppedPairs > 0) toast(`Đã bỏ ${request.droppedPairs} cặp hỏi/đáp cũ nhất khỏi ngữ cảnh gửi model để vừa giới hạn.`);
    // Correlation for memory changes (ADR-207 §6.4); the workspace only once GET /instructions accepted it.
    const body = chatBody(request, {
      preset: conversation.preset || settings.preset,
      strategy: settings.strategy,
      threshold: prepared.threshold,
      attachments,
      skill: user.skill,
      conversationId: conversation.id,
      turnId: assistant.id,
      workspace: workspaceGate.forRequest(settings.workspace),
      isUuid,
      // Earlier indexed attachments and this turn's cut ones may be searched (ADR-209 §10.3),
      // then the conversation's project files (P6.4); the server validates ownership and state.
      ragFileIds: ragFileIds(path, user.attachments || [], (id) => indexStates.get(id) || null),
      projectFileIds: projectFileIdsFor(conversation),
      // Earlier kept uploads on this branch, for code.run's working directory (ADR-222).
      conversationFileIds: conversationFileIds(path),
      // Files earlier answers created on this branch, for a follow-up edit (ADR-222 §14).
      conversationArtifactIds: conversationArtifactIds(path),
      earlierPictures: pictures,
      earlierFiles: files,
      earlierChats: syncOn(),
    });
    // The server keeps an answer for the account that asked, named on its row so that a reload finds it again.
    turn.account = isUuid(turn.id) && isUuid(turn.chat) ? await turns.accountNow() : null;
    if ((assistant.account || null) !== turn.account) {
      if (turn.account) assistant.account = turn.account;
      else delete assistant.account;
      await saveMessages([assistant]).catch(() => {});
    }
    if (controller.signal.aborted) throw new DOMException("Aborted", "AbortError");
    // Learn the feed cursor before the turn runs, so its extraction event is never behind it.
    if (shouldFollowFeed(state.memoryStatus, user.content)) feed.prime();
    turn.sent = true;
    let again = turn.followed;
    await whenCoreRuns(async () => {
      // Another tab may ask it again too: what ended there is not asked once more.
      if (again && (await readMessages([turn.id])).get(turn.id)?.status !== "streaming") throw new ApiError(turns.GONE, 404);
      again = true;
      await turns.follow(turn, { body, signal: controller.signal, ...handlers });
    }, assistant, controller.signal, redraw);
  };
}

const generate = (active, assistantId) => writeAnswer(active, assistantId, askServer(active));

/** Go on with an unfinished answer of an earlier page, another tab or a lost session. */
function followAnswer(active, assistantId) {
  return writeAnswer(active, assistantId, async (work) => {
    const { assistant, input, turn, controller, handlers } = work;
    turn.followed = true;
    handlers.onLine(turns.LOOKING_TEXT);
    if (shouldFollowFeed(state.memoryStatus, input.user.content)) feed.prime();
    try {
      await turns.follow(turn, { signal: controller.signal, ...handlers });
    } catch (error) {
      // It met a paused CORE before it did anything: asked again once CORE runs, as by the page that sent it.
      if (error?.code !== "core_paused" || begun(assistant)) throw error;
      // Right after a reload the page may not know yet which stack runs.
      if (!stackProfile) {
        loadAttachmentCapabilities();
        await statusLoad;
      }
      if (!gpuPoll.on || profileLock(active.conversation, stackProfile)) throw error;
      await askServer(active)(work);
    }
  });
}

/** How an answer shows whose writing ended with a closed page or a crash: as stopped, never as still written. */
function interrupted(message) {
  message.status = message.content ? "stopped" : "error";
  if (!message.content) message.error = "incomplete_completion";
}

/** Follow the newest unfinished answer of a chat, unless the server is known not to have it. */
function followUnfinished(active) {
  const id = active?.conversation.id;
  const rows = [...(active?.nodes.values() || [])].filter((message) => message.status === "streaming" && message.id !== state.streams.get(id)?.messageId);
  if (turns.known() === null) return rows.forEach(interrupted);
  // One whose question is gone cannot go on either.
  rows.filter((message) => gone.has(message.id) || !active.nodes.has(message.parent)).forEach(interrupted);
  const own = rows.filter((message) => message.status === "streaming" && !turns.foreign(message.account)).sort((one, other) => one.createdAt - other.createdAt);
  if (own.length && !isBusy(id) && !state.sessionLost) followAnswer(active, own.at(-1).id);
}

/** An unfinished answer of this device that the server still has, in a chat nobody has opened yet. */
async function resumeTurn(id, chat) {
  gone.delete(id);
  if (isBusy(chat) || state.deleted.has(chat)) return;
  const active = activeId() === chat ? state.active : await readConversation(chat);
  const message = active?.nodes.get(id);
  if (!message?.parent || isBusy(chat) || (activeId() === chat && state.active !== active)) return;
  // It may have been shown as interrupted while another stack was running.
  message.status = "streaming";
  delete message.error;
  followAnswer(active, id);
}

/** The /plan command runs straight against the plan lifecycle API (P7 7.2), never through the model. */
async function runPlanCommand(command) {
  if (command.start) {
    if (command.invalid) throw new ApiError("invalid_plan", 422);
    if (!isUuid(settings.workspace)) throw new ApiError("invalid_workspace_id", 422);
    const result = await startPlan(settings.workspace, command.plan);
    toast(planRunView({ ...result, total_steps: command.plan.steps.length }, null, { planErrors: PLAN_ERRORS, describe }), "info");
    return;
  }
  if (command.pause) {
    await pausePlan(command.runId);
    toast(`Đã yêu cầu tạm dừng plan run ${command.runId} giữa các bước.`, "info");
    return;
  }
  toast(planRunView(await planRunStatus(command.runId), null, { planErrors: PLAN_ERRORS, describe }), "info");
}

/**
 * The chat model cannot film. A message that speaks of a clip is first read by the server: a request for
 * one opens the form, filled in; anything else, also after a failure, goes to the chat as it is. A
 * `command`, from /video or the chip, always opens the form; `earlier` fills what its reading leaves
 * open. `parent` belongs to an edited question, whose text `holds` finds in its own editor.
 */
async function checkClip({ key, text, attachments, command = null, earlier = {}, parent = null, draft = true, holds = () => composer.holds({ text, attachments }) }) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort("late"), CLIP_CHECK_MS);
  clipChecks.set(key, controller);
  state.pending.add(key);
  composer.setBusy(true);
  let wish = null;
  let lost = false;
  try {
    const asked = command === null ? text : `Tạo video: ${command}`;
    wish = clipWish(await post("/generations/wish", { text: asked.slice(0, WISH_CHARS) }, { signal: controller.signal }));
  } catch (error) {
    lost = error?.code === "session_required";
  } finally {
    clearTimeout(timer);
    clipChecks.delete(key);
    state.pending.delete(key);
    // The chat may have been drawn meanwhile, with its editor and buttons switched off.
    if ((activeId() || DRAFT) === key && !state.panel && !state.sessionLost) renderChat();
    else syncBusy();
  }
  if (controller.signal.reason === "stopped") return;
  // A message that was sent goes on waiting, for the session or as one of a chat that is not open.
  const wait = (plain) => { if (command === null) composer.hold(key, { text, attachments }, plain); };
  if (lost) return wait(false);
  const values = readClipValues({ text, wish, command, earlier });
  if ((activeId() || DRAFT) !== key) {
    // Another chat is open by now: the message still goes by itself, or says why not; a command only tells.
    wait(!values);
    if (command !== null) toast("Khung tạo video không mở vì bạn đã chuyển hội thoại; mô tả vẫn nằm ở hội thoại đó.", "info", 8000);
    return;
  }
  // Edited meanwhile: the draft stays for the user to send.
  if (command === null && !holds()) toast("Bạn vừa sửa tin nhắn nên nó chưa được gửi; bấm Gửi để gửi.", "info", 8000);
  if (!holds()) return;
  if (values) openVideoForm({ ...values, attachments, parent, draft, onPlain: command === null ? () => composer.sendPlain({ text, attachments }) : null });
  else composer.sendPlain({ text, attachments });
}

/** Whether a description says how the clip is to sound, on a host that can follow it. */
const namesSound = (text) => Boolean(videoAbility?.effects) && mentionsSound(text);

/** The form for a /video command; the server reads the description first when it names a time or sounds. */
function openVideoCommand({ command, earlier = {}, ...asked }) {
  if (videoAbility.available && !isBusy(asked.key) && (namedSeconds(command) !== null || namesSound(command))) checkClip({ command, earlier, ...asked });
  else openVideoForm({ ...earlier, prompt: command, attachments: asked.attachments, parent: asked.parent, draft: asked.draft });
}

/** The form for the composer's chip; sounds, and a time that is not surely the length, are read as for /video. */
function openVideoChip({ text, attachments, ...wish }) {
  if (wish.seconds === null || namesSound(wish.prompt)) openVideoCommand({ key: activeId() || DRAFT, text, command: wish.prompt, earlier: wish, attachments, draft: true });
  else openVideoForm({ ...wish, attachments, draft: true });
}

function send({ text, attachments, skill, plain = false }) {
  const key = activeId() || DRAFT;
  if (isBusy(key) || state.sessionLost) return false;
  const description = videoAbility ? videoCommand(text) : null;
  if (description !== null) {
    // The draft stays until the server accepts the job.
    openVideoCommand({ key, text, command: description, attachments, draft: true });
    return false;
  }
  if (!plain && !skill && videoAbility?.available && mentionsClip(text)) {
    if (!state.pending.has(key)) checkClip({ key, text, attachments });
    return false;
  }
  const planCommand = parsePlanCommand(text);
  if (planCommand) {
    if (state.pending.has(key)) return false;
    state.pending.add(key);
    composer.setBusy(true);
    runPlanCommand(planCommand)
      .catch((error) => {
        composer.putBack(key, { text, attachments, skill });
        toast(planRunView(null, error, { planErrors: PLAN_ERRORS, describe }), "error");
      })
      .finally(() => {
        state.pending.delete(key);
        syncBusy();
      });
    return true;
  }
  if (!writable(state.active?.conversation || null)) return false;
  if (tooLarge(activeComposedSystem(), attachments, text)) return false;
  ask(key, ensureConversation, { text, attachments, skill });
  return true;
}

/** The row of an answer that is still to be written. */
function answerNode(convId, parent, createdAt = Date.now()) {
  return { id: newId(), convId, parent, children: [], role: "assistant", content: "", reasoning: "", status: "streaming", ...(turns.known() && isUuid(convId) ? { account: turns.known() } : {}), createdAt };
}

/**
 * Add rows to a chat and show the last one: on the device and in memory, or, when this throws, in neither.
 * False when the chat was deleted meanwhile; then nothing of it is written back.
 */
async function storeTurn(active, rows, { title = null } = {}) {
  const { conversation, nodes } = active;
  const before = conversation.currNode;
  const named = title && conversation.title === UNNAMED ? titleFrom(title) : null;
  rows.forEach((row) => addNode(nodes, row));
  conversation.currNode = rows.at(-1).id;
  if (named) conversation.title = named;
  try {
    await saveTurn(conversation, rows.map(({ id }) => nodes.get(id)));
  } catch (error) {
    for (const { id, parent } of rows) {
      nodes.delete(id);
      const above = nodes.get(parent);
      if (above) above.children = above.children.filter((child) => child !== id);
    }
    conversation.currNode = before;
    if (named && conversation.title === named) conversation.title = UNNAMED;
    throw error;
  }
  delete active.fresh;
  if (!state.deleted.has(conversation.id)) return true;
  await deleteMessages(rows.map(({ id }) => id)).catch(() => {});
  await deleteConversation(conversation.id).catch(() => {});
  return false;
}

/**
 * The one way a turn starts (ADR-228 §5.5): the rows `make` builds are stored in the chat `open` gives and
 * the last of them is answered, or nothing of the turn is left, `back` returns its text to a box, and one
 * toast, `failed` with the name of the chat, says so.
 */
async function startTurn(key, { open, make, title, back = null, failed }) {
  state.pending.add(key);
  syncBusy();
  let active = null;
  let answer = null;
  let undone = false;
  try {
    active = await open();
    if (active && !state.deleted.has(active.conversation.id)) {
      state.pending.add(active.conversation.id);
      const rows = make(active.conversation);
      if (await storeTurn(active, rows, { title })) answer = rows.at(-1).id;
    }
  } catch (error) {
    const id = active?.conversation.id;
    if (!state.deleted.has(id)) {
      undone = true;
      const home = active?.fresh ? DRAFT : id || key;
      const name = home === DRAFT ? "Chat mới" : state.conversations.find((item) => item.id === home)?.title || active?.conversation.title;
      const dropped = active?.fresh ? dropFresh(active) : null;
      back?.(home);
      await dropped;
      toast(`${failed(name)} ${turnError(error)}`, "error", 8000);
    }
  }
  if (answer) await refreshConversations();
  if (answer && !state.deleted.has(active.conversation.id)) {
    // The user may have opened this chat meanwhile: show the copy that gets the answer.
    if (activeId() === active.conversation.id) state.active = active;
    state.pending.delete(key);
    return generate(active, answer);
  }
  if (!undone && back) toast(WAITING_CHAT_GONE);
  state.pending.delete(key);
  if (active) state.pending.delete(active.conversation.id);
  await refreshConversations();
  if (!state.panel && !state.sessionLost && !chatHost.hidden) renderChat();
  else syncBusy();
}

/** Ask a question at the end of the chat `open` gives. */
function ask(key, open, asked) {
  startTurn(key, {
    open,
    title: asked.text,
    make: ({ id, currNode }) => {
      const question = { id: newId(), convId: id, parent: currNode, children: [], role: "user", content: asked.text, attachments: asked.attachments, skill: asked.skill, createdAt: Date.now() };
      return [question, answerNode(id, question.id, question.createdAt + 1)];
    },
    back: (home) => composer.putBack(home, asked),
    failed: (name) => `Chưa gửi được tin nhắn trong "${name}"; nó đã được đặt lại vào khung soạn.`,
  });
}

const DEVICE_REFUSED = "Trình duyệt không lưu được dữ liệu trên thiết bị này; có thể đã hết chỗ trống.";
/** Why a turn failed: what the server said, or else the storage of the device. */
const turnError = (error) => error instanceof ApiError ? describe(error) : DEVICE_REFUSED;
const WAITING_CHAT_GONE = "Đã bỏ tin nhắn chưa gửi vì hội thoại của nó đã bị xóa.";

/** Send the message that waited in a chat which is not open; false leaves it in that chat's box. */
function sendParked(key, { text, attachments, skill, plain }) {
  const conversation = key === DRAFT ? null : state.conversations.find((item) => item.id === key);
  if (conversation === undefined) {
    toast(WAITING_CHAT_GONE);
    return true;
  }
  if (!writable(conversation)) return false;
  // What may be a request for a clip is read, and its form filled in, with the chat on the screen.
  if (!plain && !skill && videoAbility?.available && mentionsClip(text)) {
    toast(`Tin nhắn chờ trong "${conversation?.title || "Chat mới"}" có thể là yêu cầu tạo video nên chưa gửi; hãy mở hội thoại đó và bấm Gửi.`, "info", 8000);
    return false;
  }
  const system = composeSystemPrompt({ conversationPrompt: conversation ? conversation.systemPrompt : state.draftSystemPrompt ?? defaultSystemPrompt(settings), projectInstructions: projectInstructionsFor(conversation) });
  if (tooLarge(system, attachments, text)) return false;
  ask(key, conversation ? () => readConversation(key) : createConversation, { text, attachments, skill });
  return true;
}

const CONTINUE_TEXT = "Viết tiếp câu trả lời trên, từ đúng chỗ dừng.";

/** "Viết tiếp" under a cut answer: a normal message with the files of its question, whose text is not sent again otherwise. */
function continueAnswer(assistantId) {
  const active = state.active;
  if (!active || active.conversation.currNode !== assistantId) return;
  const question = active.nodes.get(active.nodes.get(assistantId)?.parent);
  if (question) send({ text: CONTINUE_TEXT, attachments: [...(question.attachments || [])], skill: null, plain: true });
}

async function regenerate(assistantId) {
  const active = state.active;
  if (!active || isBusy(active.conversation.id) || !writable(active.conversation)) return;
  const { conversation, nodes } = active;
  const old = nodes.get(assistantId);
  const user = old?.parent ? nodes.get(old.parent) : null;
  if (!user) return;
  if (old.video) {
    const prompt = videoCommand(user.content) ?? user.content;
    openVideoForm({ ...old.video, prompt, lengthHint: lengthHint(prompt, old.video.seconds), attachments: user.attachments, parent: user.parent });
    return;
  }
  if (pausedNow() || tooLarge(composeSystemPrompt({ conversationPrompt: conversation.systemPrompt, projectInstructions: projectInstructionsFor(conversation) }), user.attachments || [], user.content)) return;
  startTurn(conversation.id, {
    open: () => active,
    make: () => [answerNode(conversation.id, user.id)],
    failed: (name) => `Chưa tạo lại được câu trả lời trong "${name}"; câu trả lời cũ vẫn còn.`,
  });
}

/** Says that nothing can be written again while CORE is paused, before the shown answer is replaced. */
function pausedNow() {
  const note = composerPauseNote(gpuState);
  if (note) toast(note, "info", 8000);
  return Boolean(note);
}

/** Edit a user turn into a sibling branch and regenerate; returns false when the edit is refused. */
function editMessage(userId, text) {
  const active = state.active;
  if (!active || isBusy(active.conversation.id) || !writable(active.conversation)) return false;
  const { conversation, nodes } = active;
  const original = nodes.get(userId);
  if (!original) return false;
  const description = videoAbility ? videoCommand(text) : null;
  if (description !== null) {
    const earlier = earlierClip(original.children.map((id) => nodes.get(id)?.video).filter(Boolean));
    openVideoCommand({ key: conversation.id, text, command: description, earlier, attachments: original.attachments, parent: original.parent, draft: false, holds: () => chatView.holdsEdit(userId, text) });
    return false;
  }
  if (pausedNow() || tooLarge(composeSystemPrompt({ conversationPrompt: conversation.systemPrompt, projectInstructions: projectInstructionsFor(conversation) }), original.attachments || [], text)) return false;
  startTurn(conversation.id, {
    open: () => active,
    make: () => {
      const question = { ...original, id: newId(), children: [], content: text, createdAt: Date.now() };
      return [question, answerNode(conversation.id, question.id, question.createdAt + 1)];
    },
    // Another open edit is not overwritten: the text then goes to the box of the chat.
    back: () => { if (!chatView.reopenEdit(original, text)) composer.putBack(conversation.id, { text, attachments: original.attachments, skill: original.skill }); },
    failed: (name) => `Chưa gửi được bản sửa trong "${name}"; nó đã được đặt lại để bạn gửi lại.`,
  });
  return true;
}

// Session API for the propose-mode memory card: POST /memory/proposals/{id}/accept or /reject (ADR-207).
const approvalClient = { post };

/**
 * Lưu / Bỏ qua on a propose-mode memory card (ADR-207 §8). The proposal id and fact live only in this page;
 * the stored message keeps just the final outcome (store.js storableMessage), so a reload never replays it.
 */
async function decideMemoryApproval(id, callId, choice) {
  const active = state.active;
  const message = active?.nodes.get(id);
  const step = Array.isArray(message?.agentSteps) ? message.agentSteps.find((item) => item?.call_id === callId && item.tool === "memory.remember") : null;
  const approval = step?.approval;
  const view = memoryApprovalView(step);
  if (!approval || !view?.buttons || view.busy) return;
  const card = { request_id: approval.request_id, text: approval.text };
  // Reopening the conversation loads a new node map from the device, so "still shown" means
  // the same conversation is open, not the same map.
  const conversationId = active.conversation.id;
  const shown = () => state.active?.conversation.id === conversationId;
  const redraw = () => { if (shown() && !state.panel) renderChat(); };
  const key = JSON.stringify([conversationId, id, callId]);
  const twinIn = (message) => Array.isArray(message?.agentSteps) ? message.agentSteps.find((item) => item?.call_id === callId && item.tool === "memory.remember") : null;
  // A state the card passes through (busy, back to pending) also reaches a view reopened
  // meanwhile, so it never offers the buttons twice or stays busy.
  const publish = (approval) => {
    state.outcomes.set(key, approval);
    for (const view of [state.active, state.streams.get(conversationId)?.active]) {
      const twin = twinIn(view?.nodes.get(id));
      if (twin && twin !== step) twin.approval = { ...approval };
    }
  };
  step.approval = { ...card, status: "busy" };
  publish(step.approval);
  redraw();
  try {
    const outcome = choice === "save" ? await saveMemoryApproval(approvalClient, card) : await skipMemoryApproval(approvalClient, card);
    step.approval = { ...card, status: outcome };
    if (shown()) announce(outcome === "saved" ? "Đã lưu vào bộ nhớ." : "Đã bỏ qua, không lưu vào bộ nhớ.");
    refreshMemoryViews();
  } catch (error) {
    if (error?.code === "session_required") {
      step.approval = { ...card, status: "pending" };
      publish(step.approval);
      redraw();
      return;
    }
    step.approval = failedApproval(card, error, (failure) => memoryApprovalErrorText(failure, describe));
    if (shown()) announce(step.approval.message);
  }
  // While the request was in flight the owner may have deleted the message or the
  // conversation, or reopened it and changed it there. Only the card's outcome is written,
  // onto the message as it is now: the open view's copy, or else the device's copy, never
  // the copy this card was drawn from. A message that no longer exists is not written back.
  if (state.deleted.has(conversationId)) return;
  // Live copies held in memory: the open view, and a view still streaming a later turn.
  const views = () => [shown() ? state.active : null, state.streams.get(conversationId)?.active].filter(Boolean);
  let live = views().map((view) => view.nodes.get(id)).find(Boolean) || null;
  if (!live) {
    const stored = await loadConversation(conversationId).catch(() => null);
    // The conversation may have been opened while the device copy was read.
    live = views().map((view) => view.nodes.get(id)).find(Boolean) || stored?.messages.find((item) => item.id === id) || null;
  }
  if (!live || !twinIn(live) || state.deleted.has(conversationId)) return;
  const outcome = { ...step.approval };
  state.outcomes.set(key, outcome);
  // Every live copy of the message gets the outcome, so a later save from any of them keeps it.
  for (const copy of new Set([live, ...views().map((view) => view.nodes.get(id)).filter(Boolean)])) {
    const twin = twinIn(copy);
    if (twin && twin !== step) twin.approval = { ...outcome };
  }
  await saveMessages([live]).catch(() => toast("Không lưu được kết quả ghi nhớ trên thiết bị này.", "error"));
  redraw();
}

/**
 * Duyệt / Từ chối on a connector approval card (ADR-213 §18). The pending id and preview live only in this
 * page; the server runs exactly the call it stored, once. The stored message keeps only the outcome and
 * the result text (agent.js storableStep), so a reload never replays the approval.
 */
async function decideConnectorApproval(id, callId, choice) {
  const active = state.active;
  const message = active?.nodes.get(id);
  const twinIn = (message) => Array.isArray(message?.agentSteps) ? message.agentSteps.find((item) => item?.call_id === callId && isConnectorAction(item.tool)) : null;
  const step = twinIn(message);
  const approval = step?.approval;
  const view = connectorApprovalView(step);
  if (!approval || !view?.buttons || view.busy) return;
  const card = { request_id: approval.request_id, kind: "connector_action", preview: approval.preview, tainted: approval.tainted === true, ...(approval.sent === true ? { sent: true } : {}) };
  const conversationId = active.conversation.id;
  const shown = () => state.active?.conversation.id === conversationId;
  const redraw = () => { if (shown() && !state.panel) renderChat(); };
  const key = JSON.stringify([conversationId, id, callId]);
  const publish = (value) => {
    state.outcomes.set(key, value);
    for (const view of [state.active, state.streams.get(conversationId)?.active]) {
      const twin = twinIn(view?.nodes.get(id));
      if (twin && twin !== step) twin.approval = { ...value };
    }
  };
  step.approval = { ...card, status: "busy" };
  publish(step.approval);
  redraw();
  try {
    const outcome = choice === "approve" ? await approveConnectorAction(approvalClient, card, conversationId) : await rejectConnectorAction(approvalClient, card, conversationId);
    step.approval = { ...card, ...outcome };
    if (shown()) announce(outcome.status === "approved" ? "Đã duyệt và thực hiện xong." : outcome.status === "rejected" ? "Đã từ chối, không có gì được thực hiện." : "Thao tác đã duyệt nhưng không thành công.");
  } catch (error) {
    if (error?.code === "session_required") {
      step.approval = { ...card, status: "pending" };
      publish(step.approval);
      redraw();
      return;
    }
    step.approval = failedConnectorApproval(card, error, (failure) => memoryApprovalErrorText(failure, describe), { approving: choice === "approve" });
    if (shown()) announce(connectorApprovalView(step).line);
  }
  // Every state, the error ones included, reaches the page's card map: a view reopened later shows the same card.
  state.outcomes.set(key, { ...step.approval });
  if (state.deleted.has(conversationId)) return;
  const views = () => [shown() ? state.active : null, state.streams.get(conversationId)?.active].filter(Boolean);
  let live = views().map((view) => view.nodes.get(id)).find(Boolean) || null;
  if (!live) {
    const stored = await loadConversation(conversationId).catch(() => null);
    live = views().map((view) => view.nodes.get(id)).find(Boolean) || stored?.messages.find((item) => item.id === id) || null;
  }
  if (!live || !twinIn(live) || state.deleted.has(conversationId)) return;
  const outcome = { ...step.approval };
  state.outcomes.set(key, outcome);
  for (const copy of new Set([live, ...views().map((view) => view.nodes.get(id)).filter(Boolean)])) {
    const twin = twinIn(copy);
    if (twin && twin !== step) twin.approval = { ...outcome };
  }
  await saveMessages([live]).catch(() => toast("Không lưu được kết quả duyệt trên thiết bị này.", "error"));
  redraw();
}

/** Put the memory- and connector-card outcomes decided on this page onto a conversation's freshly loaded nodes. */
function applyOutcomes(conversationId, nodes) {
  for (const [key, outcome] of state.outcomes) {
    const [owner, id, callId] = JSON.parse(key);
    if (owner !== conversationId) continue;
    const step = nodes.get(id)?.agentSteps?.find?.((item) => item?.call_id === callId && (item.tool === "memory.remember" || isConnectorAction(item.tool)));
    if (step) step.approval = { ...outcome };
  }
}

/** Tell a screen reader what an `event: memory` frame or feed event changed. */
function announceMemory(event) {
  if (event.type === "saved") announce(`Đã cập nhật bộ nhớ: ${event.ops.map((op) => op.text).join("; ")}`);
  else if (event.type === "proposed") announce(`Aevra muốn ghi nhớ: ${event.ops.map((op) => op.text).join("; ")}. Cần bạn xác nhận.`);
}

/** Follow a completed turn on the change feed until its extraction finishes (bounded polls). */
function followTurn(conversationId, turnId) {
  state.followed.set(turnId, conversationId);
  while (state.followed.size > 32) state.followed.delete(state.followed.keys().next().value);
  feed.follow(turnId);
}

/** The in-memory copies of one message: the open view and a view still streaming in that conversation. */
function liveCopies(conversationId, messageId) {
  const views = [state.active, state.streams.get(conversationId)?.active].filter((view) => view?.conversation.id === conversationId);
  return [...new Set(views.map((view) => view.nodes.get(messageId)).filter(Boolean))];
}

/**
 * Change one message's memory record (chip and proposal state) in every live copy, or in the device copy
 * when the conversation is not open (only when `load` is set), then persist it. A message still streaming
 * is saved when its stream ends.
 */
async function updateMemoryRecord(conversationId, messageId, change, options) {
  return updateMessage(conversationId, messageId, (message) => { message.memory = change(message.memory); }, { ...options, failure: "Không lưu được trạng thái bộ nhớ trên thiết bị này." });
}

/**
 * Change one stored message in every live copy, save it and redraw; false when it no longer exists or
 * `change` returns false. With `stored`, a message another tab deleted meanwhile is not written back.
 */
async function updateMessage(conversationId, messageId, change, { load = false, stored: mustExist = false, failure } = {}) {
  if (!conversationId || state.deleted.has(conversationId)) return false;
  let copies = liveCopies(conversationId, messageId);
  if (!copies.length && load) {
    const stored = await loadConversation(conversationId).catch(() => null);
    copies = liveCopies(conversationId, messageId);
    if (!copies.length) {
      const message = stored?.messages.find((item) => item.id === messageId);
      if (message) copies = [message];
    }
  }
  if (!copies.length || state.deleted.has(conversationId)) return false;
  const streaming = () => state.streams.get(conversationId)?.messageId === messageId;
  if (mustExist && !streaming()) {
    const row = await loadConversation(conversationId).catch(() => null);
    if (!row?.messages.some((item) => item.id === messageId) || state.deleted.has(conversationId)) return false;
  }
  if (copies.map((copy) => change(copy)).includes(false)) return false;
  if (!streaming()) {
    await saveMessages([copies[0]]).catch(() => toast(failure, "error"));
  }
  if (state.active?.conversation.id === conversationId && !state.panel && !state.sessionLost) renderChat();
  refreshArtifactViews();
  return true;
}

/** One change-feed event: attach it to its answer (the chip or card) and refresh an open Memory panel. */
async function applyFeedEvent(event) {
  refreshMemoryViews();
  if (!event.turn_id) return;
  const followed = state.followed.get(event.turn_id);
  const conversationId = followed || event.conversation_id;
  if (event.type === "extraction") state.followed.delete(event.turn_id);
  const changed = await updateMemoryRecord(conversationId, event.turn_id, (record) => applyMemoryEvent(record, event), { load: Boolean(followed) });
  if (changed && state.active?.conversation.id === conversationId) announceMemory(event);
}

/** Hoàn tác on a "Đã cập nhật bộ nhớ" chip: POST /memory/changes/{id}/undo. */
async function undoMemory(messageId, changeId) {
  const conversationId = activeId();
  if (!conversationId) return;
  await updateMemoryRecord(conversationId, messageId, (record) => setItemStatus(record, changeId, "busy"));
  try {
    await memoryApi.undo(changeId);
    await updateMemoryRecord(conversationId, messageId, (record) => setItemStatus(record, changeId, "undone"));
    announce("Đã hoàn tác cập nhật bộ nhớ.");
    refreshMemoryViews();
  } catch (error) {
    const lost = error?.code === "session_required";
    await updateMemoryRecord(conversationId, messageId, (record) => setItemStatus(record, changeId, lost ? "saved" : "error", lost ? null : error?.code || "request_failed"));
    if (!lost) announce(memoryApprovalErrorText(error, describe));
  }
}

/** Lưu / Bỏ qua on an "Aevra muốn ghi nhớ" card: accept or reject the proposal. */
async function decideMemoryProposal(messageId, proposalId, choice) {
  const conversationId = activeId();
  if (!conversationId) return;
  await updateMemoryRecord(conversationId, messageId, (record) => setItemStatus(record, proposalId, "busy"));
  try {
    if (choice === "accept") await memoryApi.accept(proposalId);
    else await memoryApi.reject(proposalId);
    const outcome = choice === "accept" ? "accepted" : "rejected";
    await updateMemoryRecord(conversationId, messageId, (record) => setItemStatus(record, proposalId, outcome));
    announce(outcome === "accepted" ? "Đã lưu vào bộ nhớ." : "Đã bỏ qua, không lưu vào bộ nhớ.");
    refreshMemoryViews();
  } catch (error) {
    const lost = error?.code === "session_required";
    // A rejected proposal that is already gone needs nothing more.
    const gone = choice === "reject" && error?.code === "memory_proposal_not_found";
    await updateMemoryRecord(conversationId, messageId, (record) => setItemStatus(record, proposalId, gone ? "rejected" : lost ? "pending" : "error", gone || lost ? null : error?.code || "request_failed"));
    if (!lost && !gone) announce(memoryApprovalErrorText(error, describe));
  }
}

/** A default workspace the server no longer knows is dropped for this page's session. */
function forgetWorkspace(id) {
  if (!isUuid(id) || workspaceGate.refused(id)) return;
  workspaceGate.mark(id, false);
  toast(WORKSPACE_GONE, "error", 8000);
}

/** Check the default workspace once (GET /instructions?workspace_id=) before chat sends it. */
async function checkWorkspace() {
  const id = settings.workspace;
  if (!isUuid(id) || workspaceGate.known(id) || session.signedOut || state.sessionLost) return;
  try {
    await memoryApi.instructions(id);
    workspaceGate.mark(id, true);
  } catch (error) {
    if (WORKSPACE_REFUSALS.has(error?.code)) forgetWorkspace(id);
  }
}

/** Move the old default system message into AEVRA.md once (ADR-207 §8); failures retry at the next boot. */
async function migrateInstructions() {
  if (session.signedOut || state.sessionLost) return;
  const outcome = await runMigration(memoryApi, settings);
  if (!outcome) return;
  updateSettings({ instructionsMigration: outcome.state });
  if (outcome.moved) toast(`${MIGRATED_TOAST}.`, "info", 6000);
  else if (outcome.state !== "done") toast("System message mặc định cũ chưa chuyển được sang Hướng dẫn tùy chỉnh; xem Cài đặt › Hướng dẫn tùy chỉnh.", "info", 8000);
}

/** Replace an answer's text locally; returns false when the edit is refused. */
function editAssistant(id, text) {
  const active = state.active;
  if (!active || isBusy(active.conversation.id) || !writable(active.conversation)) return false;
  const message = active.nodes.get(id);
  if (!message) return false;
  message.content = text;
  message.edited = true;
  if (message.status === "error") message.status = "done";
  saveMessages([message]).catch(() => toast("Không lưu được bản sửa trên thiết bị này.", "error")).finally(() => {
    // A summary covering this answer no longer matches it; the controller drops it with a notice.
    contextController.reload({ records: false });
    if (state.active === active && !state.panel) renderChat();
  });
  return true;
}

async function deleteMessage(id) {
  const active = state.active;
  if (!active || isBusy(active.conversation.id) || !writable(active.conversation)) return;
  const { conversation, nodes } = active;
  const announced = subtree(nodes, id);
  const count = announced.length;
  if (!await confirmDialog({ title: "Xóa tin nhắn", message: count > 1 ? `Xóa tin nhắn này và ${count - 1} tin nhắn sau nó trong nhánh? Không thể hoàn tác.` : "Xóa tin nhắn này? Không thể hoàn tác.", confirmLabel: count > 1 ? `Xóa ${count} tin nhắn` : "Xóa", danger: true })) return;
  // A message that waited may have gone while the dialog was open: only what it named is deleted.
  if (state.active !== active || isBusy(conversation.id) || subtree(nodes, id).join() !== announced.join()) {
    toast("Hội thoại vừa có thay đổi nên chưa xóa gì; hãy bấm Xóa lại nếu vẫn muốn xóa.", "error", 8000);
    return;
  }
  // Nothing is added to the chat until the deletion is done.
  state.pending.add(conversation.id);
  try {
    await deleteMessages(announced);
    const { next } = removeSubtree(nodes, id);
    conversation.currNode = next;
    // A summary whose boundary was deleted goes with it (ADR-208 §5.3).
    await deleteCompactsForMessages(announced, conversation.id).catch(() => []);
    contextController.reload();
    await updateConversation(conversation.id, { currNode: next, updatedAt: Date.now() });
  } catch (error) {
    toast(`Chưa xóa xong tin nhắn. ${turnError(error)}`, "error", 8000);
  } finally {
    state.pending.delete(conversation.id);
    renderChat();
  }
}

/** Copy a branch into a new conversation of the active profile; this is the only write a read-only conversation allows. */
async function forkFrom(id) {
  const active = state.active;
  if (!active || !writable(null)) return;
  const target = active.nodes.get(id);
  const draft = target?.role === "user" ? target.content : "";
  const path = target?.role === "user" ? pathTo(active.nodes, target.parent) : pathTo(active.nodes, id);
  const now = Date.now();
  const conversation = { ...active.conversation, id: newId(), title: branchTitle(active.conversation.title), createdAt: now, updatedAt: now, pinned: false, profile: stackProfile };
  if (!path.length && !draft) return;
  const ids = new Map(path.map((message) => [message.id, newId()]));
  const messages = path.map((message, index) => ({ ...message, id: ids.get(message.id), convId: conversation.id, parent: index ? ids.get(path[index - 1].id) : null, children: index < path.length - 1 ? [ids.get(path[index + 1].id)] : [], status: message.status === "streaming" ? "stopped" : message.status, account: undefined }));
  conversation.currNode = messages.length ? messages[messages.length - 1].id : null;
  conversation.forkedFrom = active.conversation.id;
  if (messages.length) await saveMessages(messages);
  await saveConversation(conversation);
  await forkCompact(active, path, messages, ids, conversation.id).catch(() => {});
  await refreshConversations();
  toast("Đã tách thành hội thoại mới.");
  // A fork from a question reopens it as the draft, with the same files and skill.
  if (draft) composer.seedDraft(conversation.id, { text: draft, attachments: (target.attachments || []).map((file) => ({ ...file, id: newId() })), skill: target.skill ? { ...target.skill } : null });
  navigate(`#/chat/${conversation.id}`);
}

/** Copy the summary that applies to a forked path into the fork, re-pinned to the new message ids. */
async function forkCompact(active, path, messages, ids, convId) {
  const shown = contextController.snapshot().compact;
  const view = contextController.compactView();
  if (!shown || !view || state.active !== active || !ids.has(view.boundaryId)) return;
  const record = (await listCompacts(active.conversation.id)).find((item) => item.id === shown.id);
  if (!record) return;
  const prefix = messages.slice(0, path.findIndex((message) => message.id === view.boundaryId) + 1);
  await saveCompact({ ...record, id: newId(), convId, boundaryId: ids.get(view.boundaryId), previousId: null, coveredMessages: prefix.length, ...(await compactDigests(prefix)) });
}

async function switchVersion(id, delta) {
  if (!state.active) return;
  const { conversation, nodes } = state.active;
  const ids = siblings(nodes, id);
  const target = ids[ids.indexOf(id) + delta];
  if (!target) return;
  const currNode = latestLeaf(nodes, target);
  conversation.currNode = currNode;
  await updateConversation(conversation.id, { currNode });
  renderChat();
}

/** Rebuild children from parent pointers so stale persisted lists (other tabs, imports) cannot hide branches. */
function buildNodes(messages) {
  const nodes = new Map(messages.map((message) => [message.id, { ...message, children: [] }]));
  [...nodes.values()].sort((a, b) => a.createdAt - b.createdAt).forEach((message) => {
    if (message.parent && nodes.has(message.parent) && message.parent !== message.id) nodes.get(message.parent).children.push(message.id);
    else message.parent = null;
  });
  return nodes;
}

/** A stored conversation as the page holds it, or null when it is gone. */
async function readConversation(id) {
  const loaded = await loadConversation(id);
  if (!loaded) return null;
  const nodes = buildNodes(loaded.messages);
  applyOutcomes(id, nodes);
  const conversation = { ...loaded.conversation };
  if (!nodes.has(conversation.currNode)) {
    const roots = [...nodes.values()].filter((message) => !message.parent);
    conversation.currNode = roots.length ? latestLeaf(nodes, roots[roots.length - 1].id) : null;
  } else conversation.currNode = latestLeaf(nodes, conversation.currNode); // Another device may have gone on below it.
  return { conversation, nodes };
}

async function openConversation(id) {
  const streaming = state.streams.get(id);
  if (streaming) {
    state.active = streaming.active;
    chatView.resetFollow();
    showChat();
    return;
  }
  const active = await readConversation(id);
  if (!active) {
    toast("Không tìm thấy hội thoại trên thiết bị này.", "error");
    navigate("#/");
    return;
  }
  // A message that waited here may have gone while the chat was read.
  state.active = state.streams.get(id)?.active || active;
  const { nodes } = state.active;
  // Before it is drawn, so that an answer the server may still have never shows as failed.
  followUnfinished(state.active);
  // Another tab may have asked it only after this page looked: seen once more, without holding the chat.
  if ([...nodes.keys()].some((key) => gone.has(key))) turns.check();
  chatView.resetFollow();
  showChat({ reveal: true });
  followVideos(id, nodes);
}

function showSessionRequired(message) {
  state.sessionLost = true;
  stopPages();
  // Another account may connect next.
  pageStates.clear();
  feed.stop();
  previewPanel.close({ restoreFocus: false });
  voice.shutdown("session_lost");
  stopPanels();
  contextController.setPanelOpen(false);
  state.panel = null;
  chatHost.hidden = true;
  panelHost.hidden = false;
  conversationMenu.hidden = true;
  title.textContent = "Kết nối phiên";
  subtitle.textContent = "";
  syncTopbar();
  setStatus("Chưa có phiên", "warn");
  panelHost.replaceChildren(h("article", { class: "card" },
    h("h2", { text: "Cần kết nối phiên local" }),
    h("p", { text: message }),
    h("p", { class: "muted" }, "Nếu máy chủ tắt tự tạo phiên, chạy ", h("code", { text: "aevra ui open" }), " để mở phiên bằng token của owner. Lịch sử hội thoại vẫn nằm trên thiết bị này."),
    h("p", {}, h("button", { type: "button", class: "primary", text: "Kết nối lại", on: { click: () => reconnect() } }))));
  // No conversation is open on this screen, so none is highlighted.
  sidebar.render({ panel: null, activeId: null });
}

async function reconnect() {
  session.setSignedOut(false);
  const result = await bootstrapSession();
  if (!result.ok) {
    showSessionRequired(sessionMessage(result.code));
    return;
  }
  state.sessionLost = false;
  showConnected();
  // The stack may have been switched to another profile while the session was gone.
  loadAttachmentCapabilities();
  composer.refreshModels();
  await route(true, { resume: true });
  turns.check();
  videos.wake();
  title.focus();
  migrateInstructions();
  checkWorkspace();
}

/** Nothing goes by itself any more; every message stays in its box as a draft. */
function stopWaiting() {
  clipChecks.forEach((check) => check.abort("stopped"));
  composer.cancelHeld();
}

async function logout() {
  // Free the voice group while the session cookie still works.
  if (voice.resident) await voiceApi.release().catch(() => {});
  voice.shutdown("logout");
  stopWaiting();
  session.setSignedOut(true);
  const ends = [...state.streams].map(([id, { over }]) => {
    stopAnswer(id);
    return over;
  });
  // The server takes a stop only while this session lives; before it comes a last look at the answer.
  await Promise.race([Promise.allSettled(ends), pause(turns.LAST_MS + 2000)]);
  try {
    await request("/ui/logout", { method: "POST", body: "{}" });
  } catch { /* the session may already be gone */ }
  showSessionRequired(sessionMessage(""));
}

/**
 * Ask the host switcher (aevra-shell) to stop this stack and start `target`, after the owner confirms.
 * Resolves to false when nothing was requested (busy, cancelled or refused), true after a switch ran.
 */
async function switchStack(target) {
  if (switching) {
    toast(`Đang chuyển sang ${profileName(switching.target)}; chờ chuyển xong.`, "error");
    return false;
  }
  const text = switchConfirm(stackProfile || connection.profile, target);
  if (!(await confirmDialog({ ...text, danger: true }))) return false;
  let reply;
  try {
    reply = await post("/stack/switch", { profile: target });
  } catch (error) {
    if (error.code !== "session_required") toast(describe(error), "error");
    return false;
  }
  await followSwitch(reply.id, target);
  return true;
}

/** Show progress until the switch finishes, then reconnect to the new stack or report the failure. */
async function followSwitch(id, target) {
  switching = { id, target };
  announce(switchProgressText(target));
  const result = await waitForSwitch({
    id,
    target,
    health: async () => (await fetch("/healthz", { cache: "no-store", credentials: "same-origin" })).ok,
    getState: () => api("/stack/switch"),
    getProfile: async () => (await api("/status"))?.profile ?? null,
    sleep: (ms) => new Promise((resolve) => window.setTimeout(resolve, ms)),
    now: () => Date.now(),
    onPhase: (phase) => setStatus(switchProgressText(target, phase), "warn"),
  });
  switching = null;
  if (result.ok) {
    toast(`Đã chuyển sang ${profileName(target)}.`);
    announce(`Đã chuyển sang ${profileName(target)}.`);
    await reconnect();
    return;
  }
  toast(switchFailureText(result.code), "error", 10000);
  announce(switchFailureText(result.code));
  // The previous stack may be back, or nothing runs now; read whatever answers.
  showConnected();
  loadAttachmentCapabilities();
  composer.refreshModels();
  if (state.panel && !state.sessionLost) renderPanel(state.panel, panelHost);
  checkStatus();
}

/**
 * Resume the progress view when this page loads while a switch is still running. A running state
 * the server marks stale (no request or processing file, started over 30 minutes ago) is a
 * leftover of a handler that never finished, so it does not block chat.
 */
async function resumeSwitch() {
  const info = await api("/stack/switch").catch(() => null);
  if (!switching && resumableSwitch(info)) await followSwitch(info.id, info.profile);
}

async function showPanel(name) {
  if (Object.hasOwn(PANEL_ALIASES, name)) {
    name = PANEL_ALIASES[name];
    history.replaceState(null, "", `#/panel/${name}`);
  }
  if (!PANELS[name]) {
    navigate("#/");
    return;
  }
  state.panel = name;
  chatHost.hidden = true;
  panelHost.hidden = false;
  renderHeader();
  sidebar.render({ panel: name });
  announce(`Đã mở ${PANELS[name][0]}`);
  // The Context panel shows the open conversation's usage, measured when it opens (ADR-208 §5.8).
  contextController.sync();
  contextController.setPanelOpen(name === "context");
  await renderPanel(name, panelHost);
}

async function route(force = false, { resume = false } = {}) {
  // A logout or a lost session holds until "Kết nối lại", whatever the route.
  if (session.signedOut) {
    showSessionRequired(sessionMessage(""));
    return;
  }
  if (state.sessionLost && !resume) return;
  const [, kind, value] = (location.hash || "#/").split("/");
  // The preview belongs to the open conversation's chat view.
  if (kind !== "chat" || value !== activeId() || state.panel) previewPanel.close({ restoreFocus: false });
  if (kind === "panel") {
    await showPanel(value);
  } else if (kind === "project" && value) {
    await showProject(value);
  } else if (kind === "chat" && value) {
    if (force || activeId() !== value || state.panel || chatHost.hidden) await openConversation(value);
    composer.focus();
  } else {
    // The new chat keeps its own preset and system message until it becomes a conversation.
    state.active = null;
    chatView.resetFollow();
    showChat();
    composer.focus();
  }
  sidebar.render({ activeId: activeId(), panel: state.panel });
  turns.moved();
}

panelHost.addEventListener("click", (event) => {
  const button = event.target.closest("button[data-action]");
  if (button && state.panel) handlePanelAction(button, panelHost, { openSettings: (section) => showSettings(section || "model") });
});

conversationMenu.addEventListener("click", () => {
  const conversation = state.active?.conversation;
  if (!conversation) return;
  menu(conversationMenu, conversationMenuItems(conversation), { placement: "bottom" });
});

/** The conversation actions both the topbar menu and the sidebar row menu offer. */
function conversationMenuItems(conversation) {
  return [
    { label: "Đổi tên", icon: "edit", onSelect: () => renameConversation(conversation) },
    { label: conversation.pinned ? "Bỏ ghim" : "Ghim", icon: "pin", onSelect: () => updateConversation(conversation.id, { pinned: !conversation.pinned }) },
    { label: "Chuyển vào dự án…", icon: "folder", disabled: !state.projects.length, hint: state.projects.length ? null : "Chưa có dự án nào", onSelect: () => moveToProject(conversation) },
    { label: "Xuất JSON", icon: "download", onSelect: async () => downloadConversation(await exportConversations([conversation.id]), conversation.title) },
    { separator: true },
    { label: "Xóa hội thoại", icon: "trash", danger: true, onSelect: () => removeConversation(conversation) },
  ];
}

/** Pick a project for a conversation; a conversation already inside leaves it (P6.2). */
async function moveToProject(conversation) {
  const actions = state.projects.map((project) => ({
    label: project.id === conversation.projectId ? `Rời khỏi "${project.name}"` : project.name,
    value: project.id,
    checked: project.id === conversation.projectId,
  }));
  const chosen = await dialogChoice({ title: "Chuyển vào dự án", message: `Chọn dự án cho "${conversation.title}" — chọn dự án đang chứa để đưa ra ngoài.`, actions });
  if (chosen === null) return;
  const project = state.projects.find((item) => item.id === chosen);
  // Picking the current project moves the conversation out; otherwise it joins the picked one.
  const same = conversation.projectId === chosen;
  await updateConversation(conversation.id, { projectId: same ? undefined : chosen });
  toast(same ? "Đã chuyển hội thoại ra khỏi dự án." : `Đã chuyển vào dự án "${project?.name}".`);
  // The project page lists its members; keep it current when the move is visible there.
  if (state.panel?.startsWith("project:")) await route(true);
}
menuButton.addEventListener("click", () => sidebar.toggle(true));

// Escape, a hidden tab and leaving the page stop recording and release the microphone at once.
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && !event.defaultPrevented && !hasOpenDialog() && voice.handleKey(event)) event.preventDefault();
});
document.addEventListener("visibilitychange", () => voice.onVisibility(document.hidden));
window.addEventListener("pagehide", () => {
  voice.pageExit();
  // A page kept by the browser and shown again sends nothing by itself.
  stopWaiting();
});

// Messages that wait are only in the memory of the page, so leaving it is asked first. A browser asks by
// itself; the desktop app shows nothing and just stays open, so there the page asks.
let askingToLeave = false;
window.addEventListener("beforeunload", (event) => {
  if (!composer.heldKeys().length && !clipChecks.size) return;
  event.preventDefault();
  event.returnValue = true;
  if (!desktopBridge() || askingToLeave) return;
  askingToLeave = true;
  confirmDialog({ title: "Đóng Aevra", message: "Có tin nhắn đang chờ gửi. Đóng bây giờ thì tin nhắn đó không được gửi và mất.", confirmLabel: "Đóng", danger: true })
    .then((leave) => {
      askingToLeave = false;
      if (!leave) return;
      stopWaiting();
      window.close();
    });
});

document.addEventListener("keydown", (event) => {
  const modifier = event.ctrlKey || event.metaKey;
  if (!modifier || hasOpenDialog()) return;
  const key = event.key.toLowerCase();
  if (key === "b" && !event.shiftKey) {
    event.preventDefault();
    sidebar.toggle();
  } else if (key === "k" && !event.shiftKey) {
    event.preventDefault();
    sidebar.openSearch();
  } else if (key === "o" && event.shiftKey) {
    event.preventDefault();
    navigate("#/");
  }
});

let dragDepth = 0;
const hasFiles = (event) => [...(event.dataTransfer?.types || [])].includes("Files");
document.addEventListener("dragenter", (event) => {
  if (!hasFiles(event) || chatHost.hidden || hasOpenDialog()) return;
  dragDepth += 1;
  dropOverlay.hidden = false;
});
// Without this the browser opens a file dropped anywhere outside the composer and unloads Aevra.
document.addEventListener("dragover", (event) => {
  if (hasFiles(event)) event.preventDefault();
});
document.addEventListener("dragleave", () => {
  dragDepth = Math.max(0, dragDepth - 1);
  if (!dragDepth) dropOverlay.hidden = true;
});
document.addEventListener("drop", (event) => {
  dragDepth = 0;
  dropOverlay.hidden = true;
  if (!hasFiles(event)) return;
  event.preventDefault();
  if (hasOpenDialog() || chatHost.hidden || !main.contains(event.target)) {
    if (event.dataTransfer?.files?.length) toast("Chỉ thả tệp vào khung chat.", "error");
    return;
  }
  if (event.dataTransfer?.files?.length) composer.addFiles([...event.dataTransfer.files]);
});

// Last known index state of kept files (ADR-209 §10.2-10.3): it decides the RAG scope of a turn and
// the chip badges. Pending files are polled with a 2 s -> 30 s backoff that stops when every file
// is settled or the page is hidden, and resumes when it is shown again.
const indexStates = new Map();
const indexPoll = { timer: 0, delay: 0, loaded: false };

function rememberIndexState(fileId, value) {
  if (!fileId) return;
  indexStates.set(fileId, indexState(value));
  if (PENDING.has(indexStates.get(fileId))) scheduleIndexPoll();
}

function scheduleIndexPoll() {
  if (indexPoll.timer || document.hidden) return;
  const pending = [...indexStates].filter(([, value]) => PENDING.has(value));
  if (!pending.length) {
    indexPoll.delay = 0;
    return;
  }
  indexPoll.delay = nextPollDelay(indexPoll.delay);
  indexPoll.timer = setTimeout(pollIndexStates, indexPoll.delay);
}

async function pollIndexStates() {
  indexPoll.timer = 0;
  if (document.hidden) return;
  const pending = [...indexStates].filter(([, value]) => PENDING.has(value)).map(([id]) => id);
  let changed = false;
  for (const fileId of pending) {
    try {
      const row = await fileIndexStatus(fileId);
      const value = indexState(row?.state);
      if (value !== indexStates.get(fileId)) {
        indexStates.set(fileId, value);
        composer.setIndexState(fileId, value);
        changed = true;
      }
    } catch (error) {
      if (error?.code === "session_required") return;
      // A refused id (removed file) stops being polled.
      if (error?.status === 404 || error?.status === 422) indexStates.set(fileId, "unindexed");
    }
  }
  // A project page shows the badges of its files; redraw it when one of them changed.
  const project = activeProjectId();
  if (changed && project && pending.some((id) => (state.projects.find((item) => item.id === project)?.fileIds || []).includes(id))) await route(true);
  scheduleIndexPoll();
}

/** Learn the states of kept files once per page load, so a reload keeps earlier files in scope. */
function loadIndexStates(rag) {
  if (indexPoll.loaded || !rag?.indexing) return;
  indexPoll.loaded = true;
  indexFiles().then((listing) => {
    for (const file of Array.isArray(listing?.files) ? listing.files : []) {
      indexFileNames.set(file.file_id, file.name);
      if (!indexStates.has(file.file_id)) rememberIndexState(file.file_id, file.state);
    }
  }).catch(() => { indexPoll.loaded = false; });
}

// Display names of the owner's kept files, for the project page's file list (P6.4).
const indexFileNames = new Map();

// How many scanned pages of a kept file are read (null: nothing to tell), for the lines on the chips and
// under the sent messages. Files still being read are asked about, with the backoff of the index states.
const MAX_PAGE_FILES = 10;
const pageStates = new Map();
const pagePoll = { timer: 0, delay: 0, control: null, chat: null, files: [] };

/** The line that tells how many pages of one file are read; showPages changes it in place. */
function pagesLine(file) {
  if (!mayHavePages(file)) return null;
  const text = pagesText(file.name, pageStates.get(file.fileId));
  return h("small", { class: "file-pages", dataset: { pages: file.fileId }, text, hidden: !text });
}

/** Record one file's counts, update its lines and let a message go that waited for them. Screen readers hear only the end of the reading. */
function showPages(file, pages) {
  const before = pageStates.get(file.fileId);
  pageStates.set(file.fileId, pages);
  const text = pagesText(file.name, pages);
  for (const line of chatHost.querySelectorAll("[data-pages]")) {
    if (line.dataset.pages !== file.fileId) continue;
    line.textContent = text;
    line.hidden = !text;
  }
  if (before && pages?.state === "done" && text) announce(`${recordingName(file.name) || file.name}: ${text}`);
  composer.setPages(file.fileId, pages);
}

/** A turn may have the server look into a file it knew no pages of: ask about those of its chat anew. */
function forgetNoPages(nodes) {
  for (const { fileId } of [...nodes.values()].flatMap((message) => message.attachments || [])) {
    if (pageStates.get(fileId) === null) pageStates.delete(fileId);
  }
}

/** The files to ask about: on the composer and in the open chat, newest first, not known to be done. */
function pageFiles() {
  if (state.sessionLost) return [];
  // Nobody sees the lines while the page is hidden, but a message may wait for a recording.
  const seen = document.hidden || state.panel ? [] : [...composer.attached(), ...[...activePath()].reverse().flatMap((message) => message.attachments || [])];
  const files = new Map();
  for (const file of [...composer.awaited(), ...seen]) {
    const pages = pageStates.get(file.fileId);
    if (mayHavePages(file) && pages !== null && pages?.state !== "done" && !files.has(file.fileId)) files.set(file.fileId, file);
  }
  return [...files.values()].slice(0, MAX_PAGE_FILES);
}

function stopPages() {
  clearTimeout(pagePoll.timer);
  pagePoll.control?.abort();
  Object.assign(pagePoll, { timer: 0, delay: 0, control: null, files: [] });
}

/** Ask on, or stop; another chat or a new file starts again at the shortest wait. */
function followPages() {
  const files = pageFiles();
  const fresh = pagePoll.chat !== activeId() || files.some((file) => !pagePoll.files.includes(file.fileId));
  if (fresh || !files.length) stopPages();
  pagePoll.chat = activeId();
  pagePoll.files = files.map((file) => file.fileId);
  if (!files.length || pagePoll.timer || pagePoll.control) return;
  pagePoll.delay = nextPollDelay(pagePoll.delay);
  pagePoll.timer = setTimeout(pollPages, pagePoll.delay);
}

async function pollPages() {
  pagePoll.timer = 0;
  const control = new AbortController();
  pagePoll.control = control;
  let changed = false;
  for (const file of pageFiles()) {
    let pages = null;
    try {
      pages = normalizePages(await api(`/files/${file.fileId}/pages`, { cache: "no-store", signal: control.signal }));
    } catch (error) {
      if (control.signal.aborted) return;
      // No connection or a busy server: ask again later. Any other refusal means there is nothing to
      // follow: the file is gone or has no scans, or this key may not ask.
      if (!(error?.status >= 400 && error.status < 500) || error.status === 429) break;
    }
    if (control.signal.aborted) return;
    changed ||= JSON.stringify(pages) !== JSON.stringify(pageStates.get(file.fileId));
    showPages(file, pages);
  }
  pagePoll.control = null;
  if (changed) pagePoll.delay = 0;
  followPages();
}

document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    stopPages();
    clearTimeout(indexPoll.timer);
    indexPoll.timer = 0;
  } else {
    indexPoll.delay = 0;
    scheduleIndexPoll();
  }
  followPages();
});

// --- exclusive GPU jobs (ADR-228 §5) ------------------------------------------------------------
const gpuClient = { get: (path) => api(path, { cache: "no-store" }), post };

function startGpuPoll() {
  if (gpuPoll.on) return;
  gpuPoll.on = true;
  refreshGpu();
}

function stopGpuPoll() {
  gpuPoll.on = false;
  clearTimeout(gpuPoll.timer);
  gpuPoll.timer = 0;
  applyGpuState(GPU_DISABLED);
}

async function refreshGpu() {
  clearTimeout(gpuPoll.timer);
  gpuPoll.timer = 0;
  if (!gpuPoll.on) return;
  let next = GPU_DISABLED;
  try {
    next = normalizeGpuState(await api("/gpu/state", { cache: "no-store" }));
    gpuPoll.errors = 0;
  } catch {
    gpuPoll.errors = Math.min(gpuPoll.errors + 1, 5);
    // Keep the last known state: a paused CORE must not unlock the composer on a failed poll.
    next = gpuState;
  }
  if (!gpuPoll.on) return;
  applyGpuState(next);
  clearTimeout(gpuPoll.timer);
  // A server that does not answer is asked less and less often, at least every 60 seconds.
  gpuPoll.timer = window.setTimeout(refreshGpu, gpuPoll.errors ? Math.min(60000, 2500 * 2 ** gpuPoll.errors) : nextGpuPoll(gpuState) || 5000);
}

function applyGpuState(next) {
  const wasPaused = corePaused(gpuState);
  gpuState = next;
  renderGpu();
  composer.setPause(composerHoldNote(gpuState));
  if (wasPaused !== corePaused(gpuState)) {
    // The composer note and the voice button follow the pause.
    if (!state.panel && !state.sessionLost && !chatHost.hidden) renderChat();
    composer.sendHeld();
  }
}

function renderGpu() {
  const banner = gpuBanner(gpuState, stackProfile || "core");
  const cards = gpuState.enabled ? visibleJobs(gpuState) : [];
  gpuStrip.hidden = !banner && !cards.length;
  const nodes = [];
  if (banner) nodes.push(h("p", { class: "gpu-banner", dataset: { tone: banner.tone }, text: banner.text }));
  for (const job of cards) {
    const view = gpuJobView(job);
    const busy = gpuPoll.busy.has(job.id);
    const buttons = [];
    // Over the tailnet these buttons would only answer 403.
    if (!local && view.review) buttons.push(h("span", { class: "muted", text: HOST_ONLY_TEXT }));
    if (local && view.review) buttons.push(h("button", { type: "button", class: "primary", disabled: busy, text: "Xem và duyệt", on: { click: () => reviewJob(job) } }));
    if (local && view.start) buttons.push(h("button", { type: "button", class: "secondary", disabled: busy, text: "Chạy ngay", on: { click: () => gpuAction(job, () => startGpuJob(gpuClient, job)) } }));
    if (local && view.cancel) buttons.push(h("button", { type: "button", class: "danger", disabled: busy, text: view.review ? "Bỏ" : "Hủy tác vụ", on: { click: () => cancelJob(job) } }));
    nodes.push(h("div", { class: "gpu-job", dataset: { tone: view.tone } }, h("strong", { text: view.title }), h("span", { text: view.line }), ...(buttons.length ? [h("span", { class: "gpu-job-actions" }, ...buttons)] : [])));
  }
  gpuStrip.replaceChildren(...nodes);
}

async function gpuAction(job, action) {
  if (gpuPoll.busy.has(job.id)) return;
  gpuPoll.busy.add(job.id);
  renderGpu();
  try {
    await action();
  } catch (error) {
    toast(error?.code ? gpuErrorText(error.code) : describe(error), "error");
  } finally {
    gpuPoll.busy.delete(job.id);
    refreshGpu();
  }
}

function reviewJob(job) {
  return gpuAction(job, async () => {
    const review = await reviewGpuJob(gpuClient, job);
    // Closing the dialog is a no, as before.
    const choice = await dialogChoice(approvalDialog(review)) || "reject";
    await decideGpuJob(gpuClient, job, review, choice);
    announce({ now: "Đã đồng ý; tác vụ GPU vào hàng chờ.", quiet: "Đã đồng ý; tác vụ GPU chờ lúc không ai dùng Aevra.", reject: "Đã từ chối; không có gì chạy." }[choice]);
  });
}

function cancelJob(job) {
  return gpuAction(job, async () => {
    await cancelGpuJob(gpuClient, job);
    announce("Đã gửi yêu cầu hủy; model sẽ chạy lại khi worker dừng.");
  });
}

// Image edit (ADR-227 WP14): null until /status carries an available image_edit block.
let imageEditCapability = null;
const editingImages = new Set();
const pause = (ms) => new Promise((resolve) => window.setTimeout(resolve, ms));

/**
 * The picture's upright size: a kept upload has no content route, so its preview tells; an artifact is
 * read from the same-origin content route. Null when unknown.
 */
async function imageNaturalSize(artifact) {
  if (artifact.kind === "files") {
    return previewSize(() => previewItem(artifact.id, { kind: "files" }), pause);
  }
  return new Promise((resolve) => {
    const url = artifactContentUrl(artifact.id);
    if (!url) return resolve(null);
    const image = new Image();
    image.decoding = "async";
    image.onload = () => resolve(image.naturalWidth && image.naturalHeight ? { width: image.naturalWidth, height: image.naturalHeight } : null);
    image.onerror = () => resolve(null);
    image.src = url;
  });
}

/** "Sửa ảnh": ask for the change and the consent card, start one image_edit job and follow it. */
async function editImage(artifact, trigger, messageId) {
  if (!canEdit(artifact, imageEditCapability) || editingImages.has(artifact.id)) return;
  if (!writable(state.active?.conversation)) return;
  const field = h("textarea", { rows: 4, maxlength: EDIT_PROMPT_CHARS, autofocus: true, placeholder: "Ví dụ: đổi nền thành bãi biển lúc hoàng hôn, giữ nguyên người" });
  const consent = h("input", { type: "checkbox", name: "edit-consent" });
  const answer = await dialog({
    title: `Sửa ảnh ${artifact.name}`,
    body: h("div", { class: "edit-image-form" },
      h("label", { class: "field" }, h("span", { text: "Cần sửa gì (tiếng Việt hoặc tiếng Anh)" }), field),
      h("label", { class: "checkbox-row" }, consent, h("span", { text: EDIT_CONSENT_TEXT })),
      h("p", { class: "muted", text: "Ảnh gốc giữ nguyên; kết quả là một ảnh mới. Chữ viết vào ảnh, nhất là chữ tiếng Việt, thường bị sai." })),
    actions: [{ label: "Hủy", value: null, role: "cancel" }, { label: "Sửa ảnh", tone: "primary", submit: true, value: () => ({ prompt: field.value, consent: consent.checked }) }],
  });
  if (!answer) return;
  const conversationId = activeId();
  // From the Artifacts panel the answer may be another version than the one the chat shows.
  const target = state.active?.nodes.get(messageId)?.role === "assistant" ? messageId : editTarget(activePath(), messageId);
  editingImages.add(artifact.id);
  try {
    const size = await imageNaturalSize(artifact);
    if (!size) {
      toast(editErrorText("edit_size_unknown", ERRORS), "error");
      return;
    }
    const built = editRequest({ prompt: answer.prompt, references: [artifact.id], width: size.width, height: size.height, consent: answer.consent, capability: imageEditCapability });
    if (built.error) {
      toast(editErrorText(built.error, ERRORS), "error");
      return;
    }
    if (!state.panel && !state.sessionLost && !chatHost.hidden) renderChat();
    refreshArtifactViews();
    toast("Đang sửa ảnh, thường mất khoảng nửa phút đến một phút.", "info", 6000);
    const client = { post, get: (path) => api(path, { cache: "no-store" }) };
    const view = await runEdit(client, built.body, { sleep: pause, onState: (step) => announce(step.text) });
    if (view.state === "succeeded" && view.artifactId) {
      const record = { id: view.artifactId, name: view.name, size: view.size, media_type: "image/png", tool: IMAGE_EDIT_TOOL, created_at: null };
      // Kept under the answer, so the new picture can be found, downloaded and edited again later.
      const kept = target && await updateMessage(conversationId, target, (message) => attachEdited(message, record), { load: true, stored: true, failure: "Không lưu được ảnh đã sửa vào hội thoại trên thiết bị này." });
      toast(kept ? "Đã sửa xong; ảnh mới nằm dưới câu trả lời." : "Đã sửa xong, nhưng không gắn được vào câu trả lời; hãy tải ảnh về từ khung xem trước.", "info");
      if (!kept || activeId() === conversationId) previewPanel.open(record, trigger);
    } else if (view.state === "failed") {
      toast(editErrorText(view.code, ERRORS), "error", 8000);
    }
  } catch (error) {
    toast(error?.code ? editErrorText(error.code, ERRORS) : describe(error), "error", 8000);
  } finally {
    editingImages.delete(artifact.id);
    if (!state.panel && !state.sessionLost && !chatHost.hidden) renderChat();
    refreshArtifactViews();
  }
}

// --- video from a description (ADR-227 §17) -------------------------------------------------------
const videos = createVideoTracker({
  client: { get: (path) => api(path, { cache: "no-store" }), post },
  apply: async ({ conversationId, messageId }, view) => {
    let before = null;
    const kept = await updateMessage(conversationId, messageId, (message) => {
      before = message.video?.state;
      return applyVideo(message, view, attachEdited);
    }, { load: true, stored: true, failure: "Không lưu được trạng thái video trên thiết bị này." });
    if (kept && view.state && view.state !== before) {
      if (activeId() === conversationId) announce(VIDEO_STATE_TEXT[view.state]);
      // The approval card and the pause banner should follow the job at once.
      if (gpuPoll.on) refreshGpu();
    }
    return kept;
  },
  storage: localStorage,
  setTimer: (callback, delay) => window.setTimeout(callback, delay),
  clearTimer: (timer) => window.clearTimeout(timer),
  asleep: () => state.sessionLost || session.signedOut,
});

/** Follow the unfinished jobs of an opened conversation; one already followed is left alone. */
function followVideos(conversationId, nodes) {
  for (const message of nodes.values()) {
    if (message.video && !videoDone(message.video)) videos.follow({ conversationId, messageId: message.id, jobId: message.video.id });
  }
}

async function cancelVideo(messageId) {
  try {
    await videos.cancel(messageId);
  } catch (error) {
    if (error?.code !== "session_required") toast(`Chưa hủy được. ${error?.code ? videoErrorText(error.code, ERRORS) : describe(error)}`, "error", 8000);
  }
}

const VIDEO_BUSY = "Đợi câu trả lời hiện tại xong rồi tạo video.";

/**
 * The /video form. The clip becomes a question and an answer of the chat only after the server took the
 * job. `parent` is set when an earlier question is asked again, `draft` when the composer's draft asks.
 */
async function openVideoForm({ attachments = [], parent = null, draft = false, picture = null, fromPicture = false, onPlain = null, ...values }) {
  const capability = videoAbility;
  if (!capability?.available) {
    toast(videoErrorText(capability?.reason ?? "video_generation_disabled", ERRORS), "error");
    return;
  }
  const active = state.active;
  const key = activeId() || DRAFT;
  if (isBusy(key)) {
    toast(VIDEO_BUSY, "error");
    return;
  }
  if (state.sessionLost || !writable(active?.conversation || null)) return;
  let pictures = firstFramePictures(activePath(), attachments);
  if (picture && !pictures.some((item) => item.id === picture.id)) pictures = [{ ...picture, file: null }, ...pictures];
  // A picture attached to this very message, or the newest one of "this picture", starts the clip.
  const first = picture?.id ?? pictures.find((item) => item.file)?.id ?? (fromPicture ? pictures[0]?.id : null) ?? null;
  let filled = { ...values, pictureId: first };
  let error = fromPicture && !first ? "Chưa có ảnh nào trong hội thoại; hãy tải ảnh bạn muốn làm thành video." : null;
  let answer = null;
  let request = null;
  while (!request) {
    const uploads = new AbortController();
    const form = videoForm({ capability, values: filled, pictures, local, error, upload: (file) => uploadFirstFrame(file, uploads.signal), measure: imageNaturalSize });
    answer = await dialog({
      title: "Tạo video",
      body: form.node,
      actions: [{ label: "Hủy", value: null, role: "cancel" }, ...(onPlain ? [{ label: "Gửi như tin nhắn", value: "plain" }] : []), { label: "Tạo video", tone: "primary", submit: true, value: () => form.read() }],
    });
    uploads.abort();
    if (!answer) return;
    if (answer === "plain") {
      if ((activeId() || DRAFT) === key) onPlain();
      return;
    }
    const built = answer.uploading ? { error: "video_picture_pending" } : videoRequest({ ...answer, capability });
    request = built.body;
    error = built.error ? videoErrorText(built.error, ERRORS) : null;
    // A message that waited may have gone, or CORE paused, while the form was open: it stays, filled in.
    const later = (activeId() || DRAFT) !== key ? null : isBusy(key) ? VIDEO_BUSY : composerPauseNote(gpuState);
    if (request && later) {
      request = null;
      error = later;
    }
    pictures = answer.pictures;
    filled = answer;
  }
  // The dialog may have stayed open while another tab, a link or a GPU job changed the page.
  if ((activeId() || DRAFT) !== key || state.active !== active) {
    toast("Hội thoại đã đổi trong lúc bạn điền, nên chưa tạo video.", "error");
    return;
  }
  if (isBusy(key) || state.sessionLost || !writable(active?.conversation || null)) return;
  state.pending.add(key);
  composer.setBusy(true);
  let jobId = null;
  let conversationId = null;
  let made = null;
  try {
    const row = await post("/generations", request);
    const view = videoJobView(row);
    jobId = row?.id ?? null;
    if (!view || !isUuid(jobId)) throw new ApiError("generation_failed", 502);
    made = active || await ensureConversation();
    const { conversation } = made;
    conversationId = conversation.id;
    state.pending.add(conversationId);
    const now = Date.now();
    const userId = newId();
    const file = answer.picture?.file;
    const { artifact, ...shown } = view;
    const shots = answer.talk ? 1 : clipShots(capability, request.seconds);
    const question = { id: userId, convId: conversationId, parent: parent ?? (draft ? conversation.currNode : null), children: [], role: "user", content: `/video ${request.prompt}`, attachments: file ? [file] : [], skill: null, createdAt: now };
    const assistantId = newId();
    const clip = { id: assistantId, convId: conversationId, parent: userId, children: [], role: "assistant", content: "", reasoning: "", status: "done", createdAt: now + 1, video: { ...shown, id: jobId, width: request.width, height: request.height, seconds: request.seconds ?? null, ...(answer.talk ? { talk: true } : {}), ...(answer.music ? { music: true, musicKind: request.music } : {}), ...(!capability.effects ? {} : answer.effects ? { effectsKind: request.effects } : { effects: false }), ...(shots > 1 ? { shots } : {}), minutes: clipMinutes(capability, request.seconds), picture: answer.picture ? { id: answer.picture.id, name: answer.picture.name } : null } };
    if (!await storeTurn(made, [question, clip], { title: request.prompt })) {
      post(`/generations/${jobId}/cancel`, {}).catch(() => {});
      toast("Đã bỏ video vừa yêu cầu vì hội thoại của nó đã bị xóa.");
      return;
    }
    videos.follow({ conversationId, messageId: assistantId, jobId });
    chatView.discardEdit(conversationId);
    if (draft && activeId() === conversationId) composer.finishVideo(file?.fileId);
    await refreshConversations();
    announce(VIDEO_STATE_TEXT.created);
  } catch (failure) {
    // A job no message shows could not be followed or cancelled here, so it must not go on.
    if (jobId && !videos.follows(jobId)) post(`/generations/${jobId}/cancel`, {}).catch(() => {});
    if (made?.fresh) {
      await dropFresh(made);
      await refreshConversations();
    }
    if (failure?.code !== "session_required") toast(failure instanceof ApiError ? videoErrorText(failure.code, ERRORS) : `Chưa tạo video. ${DEVICE_REFUSED}`, "error", 8000);
  } finally {
    state.pending.delete(key);
    if (conversationId) state.pending.delete(conversationId);
    if (!state.panel && !state.sessionLost && !chatHost.hidden) renderChat({ reveal: Boolean(conversationId) });
    else syncBusy();
  }
}

// The composer offers PDF and image input only after /status says the server supports it.
let attachmentsKnown = false;
let statusLoad = null;
function applyStatus(status) {
  const profile = validProfile(status?.profile) ? status.profile : null;
  if (profile !== stackProfile) {
    stackProfile = profile;
    // Lock or unlock the open conversation for the profile now known.
    if (!state.panel && !state.sessionLost && !chatHost.hidden) renderChat();
  }
  attachmentsKnown = Boolean(status?.attachments);
  const edit = editCapability(status);
  if (Boolean(edit) !== Boolean(imageEditCapability)) {
    imageEditCapability = edit;
    if (!state.panel && !state.sessionLost && !chatHost.hidden) renderChat();
  } else imageEditCapability = edit;
  composer.setAttachmentCapabilities(status?.attachments || null);
  composer.setToolCapabilities(status?.chat_tools || null);
  videoAbility = videoCapability(status);
  composer.setVideoCapability(videoAbility);
  voice.setCapabilities(status?.voice || null);
  if (status?.gpu?.exclusive_jobs === true) startGpuPoll();
  else stopGpuPoll();
  state.memoryStatus = status?.memory && typeof status.memory === "object" ? status.memory : null;
  // "Thử lại" and the state check before it apply only while the server runs auto-index.
  setAutoIndex(status?.rag?.auto_index === true);
  loadIndexStates(status?.rag);
  // The ring counts the tools too; until this answer it shows an estimate without them.
  learnTools();
  // Learn whether a voice group is already resident (for example after a reload); this never loads a model.
  if (voice.available) voice.refresh();
}
function learnTools() {
  contextController.learnTools().then((learned) => {
    if (learned && !state.panel && !state.sessionLost && !chatHost.hidden) renderChat();
  }).catch(() => {});
}
function loadAttachmentCapabilities() {
  statusLoad ??= api("/status").then(applyStatus).catch(() => {}).finally(() => { statusLoad = null; });
}

session.onRequired = (message) => showSessionRequired(message);
session.onConnected = () => {
  sessionBegan();
  turns.sessionBegan();
  webConnected();
  if (!attachmentsKnown) loadAttachmentCapabilities();
};
let lastWorkspace = settings.workspace;
let lastAutoCompact = settings.autoCompact;
onSettings(() => {
  if (settings.workspace !== lastWorkspace) {
    lastWorkspace = settings.workspace;
    checkWorkspace();
  }
  // The usage trigger follows the threshold; an open Context panel measures again (ADR-208 §5.8).
  if (settings.autoCompact !== lastAutoCompact) {
    lastAutoCompact = settings.autoCompact;
    if (state.panel === "context") contextController.refreshUsage();
  }
  voice.setEnabled(settings.voiceEnabled);
  sidebar.apply();
  if (state.panel) refreshSettingsViews(state.panel, panelHost);
  else if (!state.sessionLost) renderChat();
});
window.addEventListener("hashchange", () => route());

async function checkStatus() {
  try {
    applyStatus(await api("/status"));
    webConnected();
  } catch (error) {
    if (error instanceof ApiError && error.code === "session_required") return;
    setStatus(error?.code === "network_unavailable" ? "Không kết nối được máy chủ" : `Máy chủ báo lỗi (${error?.code})`, "warn");
    if (error?.code !== "network_unavailable") toast(describe(error), "error");
  }
}

// How often the page asks whether the model can answer: while it loads, and while it runs.
const MODEL_LOADING_MS = 3000;
const MODEL_RUNNING_MS = 30000;
let modelTimer = 0;
/** Keep the model button true: it turns until the model is loaded, also after a restart nobody here asked for. */
async function followModel() {
  clearTimeout(modelTimer);
  // A hidden page asks nothing, and a switch has its own progress.
  if (!document.hidden && !switching && !state.sessionLost && !session.signedOut) await composer.refreshModels();
  clearTimeout(modelTimer);
  modelTimer = window.setTimeout(followModel, composer.modelReady() ? MODEL_RUNNING_MS : MODEL_LOADING_MS);
}
document.addEventListener("visibilitychange", () => { if (!document.hidden) followModel(); });

setStatus("Đang kết nối…", "warn");
if (!await refreshConversations()) toast("Chưa đọc được danh sách hội thoại trên thiết bị này; hãy tải lại trang.", "error", 10000);
/** Read the list again after another tab or the server changed it. */
async function chatsChanged() {
  // A message that waits in a chat deleted there goes with it.
  if (await refreshConversations()) for (const key of composer.heldKeys()) if (key !== DRAFT && !state.conversations.some((item) => item.id === key)) composer.dropDraft(key);
  // The open chat keeps its place; its title, pin and settings are written back with the next turn.
  const { conversation } = state.active || {};
  const row = conversation && !isBusy(conversation.id) && state.conversations.find((item) => item.id === conversation.id);
  if (!row) return;
  for (const name of Object.keys(conversation)) if (!Object.hasOwn(row, name)) delete conversation[name];
  Object.assign(conversation, row, { currNode: conversation.currNode });
  if (!state.panel && !state.sessionLost) renderHeader();
}

/** Chats that came from the server or went with it: the list, and the open chat unless it is being written. */
async function chatsReceived(ids) {
  // A chat deleted here that someone went on with elsewhere is a chat again.
  ids.forEach((id) => state.deleted.delete(id));
  await chatsChanged();
  const id = activeId();
  if (!ids.includes(id) || isBusy(id)) return;
  const read = await readConversation(id);
  if (activeId() !== id || isBusy(id)) return;
  state.active = read;
  if (read) followUnfinished(read);
  if (state.panel || state.sessionLost) return;
  if (!read) return navigate("#/");
  contextController.reload();
  renderChat();
}

// A conversation started or changed in another tab of this origin joins "Gần đây" without a reload.
watchConversations(chatsChanged);
turns.startTurns({
  shown: (chat) => activeId() === chat,
  ready: () => !state.sessionLost && !session.signedOut,
  rows: readMessages,
  has: async (chat) => !state.deleted.has(chat) && (await listConversations()).some((conversation) => conversation.id === chat),
  resume: resumeTurn,
});
await route(true);
checkStatus().then(() => {
  migrateInstructions();
  checkWorkspace();
  turns.check();
  startSync({ busy: () => [...state.streams.keys(), ...state.pending], kept: turns.keeps, ready: () => !state.sessionLost && !session.signedOut, onRows: chatsReceived });
});
videos.resume();
modelTimer = window.setTimeout(followModel, MODEL_LOADING_MS);
resumeSwitch();
