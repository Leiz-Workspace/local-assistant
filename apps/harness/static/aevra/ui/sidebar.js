/** Collapsible sidebar: projects, conversations, search, workspace tools, settings and session. */
import { searchKey, titleMatches } from "../history.js";
import { settings } from "../settings.js";
import { chatTrees } from "../tree.js";
import { MOD_KEY, h, icon, menu } from "./dom.js";

const KEY = "aevra-sidebar";
// The chats whose branches are folded away, on this device.
const FOLDED = "aevra-folded-branches";
// The text of the chats is searched after a short pause in typing, from this many characters.
const TEXT_SEARCH_DELAY_MS = 250;
const TEXT_SEARCH_CHARS = 2;
const TOOLS = [["artifacts", "Artifacts", "file"], ["context", "Context", "context"], ["memory", "Memory", "memory"], ["skills", "Skills", "skills"], ["connectors", "Plugins", "plug"]];

/** The sidebar marks the project whose page route is open. */
const projectHash = (id) => `#/project/${id}`;

export function isMobile() {
  return window.matchMedia("(max-width: 767px)").matches;
}

export function createSidebar(handlers) {
  let expanded = true;
  try { expanded = localStorage.getItem(KEY) !== "collapsed"; } catch { expanded = true; }
  let query = "";
  let pendingFocusId = null;
  let searching = false;
  // The search in the text of the chats: the ids found so far, and the controller while it runs.
  let found = new Set();
  let reading = null;
  let readTimer = 0;
  let model = { conversations: [], projects: [], activeId: null, panel: null, streamingIds: new Set() };
  let mobile = isMobile();
  let folded = new Set();
  try { folded = new Set([].concat(JSON.parse(localStorage.getItem(FOLDED)) ?? [])); } catch { /* unreadable counts as none */ }
  // The open chat whose place in its tree was last unfolded.
  let revealed = null;

  const toggleButton = h("button", { type: "button", class: "icon-button", on: { click: () => toggle() } }, icon("sidebar"));
  const logo = h("button", { type: "button", class: "brand", on: { click: () => {
    if (!isOpen()) {
      toggle(true);
      return;
    }
    handlers.onNewChat();
    if (isMobile()) toggle(false);
  } } }, h("img", { src: "/aevra/brand/icon-192.png", alt: "" }), h("strong", { class: "label", text: "Aevra" }));
  const search = h("input", { type: "search", class: "sidebar-search", placeholder: "Tìm hội thoại…", "aria-label": "Tìm hội thoại", hidden: true, on: { input: () => { query = search.value.trim(); searchTexts(); renderList(); }, keydown: (event) => {
    if (event.key !== "Escape") return;
    // Escape closes only the search; on mobile the overlay stays open.
    event.stopPropagation();
    closeSearch();
    searchButton.focus();
  } } });
  const listHost = h("div", { class: "conversation-list" });
  // The Projects section sits above the conversation list; hidden entirely when there are no projects yet.
  const projectsHost = h("div", { class: "project-list" });
  // On mobile the overlay closes first, so a dialog opened by the button returns focus to a reachable control.
  const navButton = (name, label, glyph, onClick, extra = {}, closesOverlay = true) => h("button", { type: "button", class: "nav", title: label, "aria-label": label, on: { click: () => { if (closesOverlay && isMobile()) toggle(false); onClick(); } }, ...extra }, icon(glyph), h("span", { class: "label", text: label }));
  const newChat = navButton("new", "Chat mới", "plus", () => handlers.onNewChat(), { title: `Chat mới (${MOD_KEY}+Shift+O)` });
  const newProject = navButton("new-project", "Dự án mới", "folder", () => handlers.onProjectNew?.(), { title: "Dự án mới" });
  const searchButton = navButton("search", "Tìm kiếm", "search", () => openSearch(), { title: `Tìm kiếm (${MOD_KEY}+K)` }, false);
  const tools = TOOLS.map(([name, label, glyph]) => navButton(name, label, glyph, () => handlers.onPanel(name), { dataset: { panel: name } }));
  const status = h("span", { class: "status-line label" });
  const settingsButton = navButton("settings", "Cài đặt", "settings", () => handlers.onSettings());
  const logoutButton = navButton("logout", "Đăng xuất", "logout", () => handlers.onLogout());
  const node = h("aside", { class: "sidebar", id: "sidebar", "aria-label": "Thanh bên" },
    h("div", { class: "sidebar-head" }, logo, toggleButton),
    h("nav", { class: "nav-list", "aria-label": "Hội thoại" }, newChat, newProject, searchButton),
    search,
    projectsHost,
    listHost,
    h("nav", { class: "nav-list tools", "aria-label": "Công cụ workspace" }, h("p", { class: "nav-heading label", text: "Workspace" }), tools),
    h("div", { class: "sidebar-foot" }, settingsButton, logoutButton, status));
  const backdrop = h("div", { class: "sidebar-backdrop", hidden: true, on: { click: () => toggle(false) } });

  // "Luôn mở sidebar trên desktop" pins the sidebar open there; the saved rail state is left untouched.
  const pinnedOpen = () => settings.alwaysShowSidebar && !isMobile();
  const isOpen = () => expanded || pinnedOpen();

  function apply() {
    const open = isOpen();
    // A hidden mobile overlay must not be reachable by Tab or assistive tech.
    node.inert = isMobile() && !open;
    document.body.classList.toggle("sidebar-collapsed", !open);
    document.body.classList.toggle("sidebar-open", open);
    backdrop.hidden = !(open && isMobile());
    toggleButton.hidden = pinnedOpen();
    toggleButton.setAttribute("aria-expanded", String(open));
    toggleButton.setAttribute("aria-label", open ? "Thu gọn thanh bên" : "Mở thanh bên");
    toggleButton.title = open ? `Thu gọn thanh bên (${MOD_KEY}+B)` : `Mở thanh bên (${MOD_KEY}+B)`;
    logo.setAttribute("aria-label", open ? "Chat mới" : "Mở thanh bên");
    logo.title = open ? "Aevra" : "Mở thanh bên";
    if (!open) closeSearch();
  }

  function toggle(force) {
    if (pinnedOpen()) {
      apply();
      return;
    }
    expanded = typeof force === "boolean" ? force : !expanded;
    if (!isMobile()) {
      try { localStorage.setItem(KEY, expanded ? "expanded" : "collapsed"); } catch { /* storage may be unavailable */ }
    }
    apply();
    if (isMobile()) {
      handlers.onOverlay?.(expanded);
      if (expanded) newChat.focus();
    }
  }

  function openSearch() {
    toggle(true);
    searching = true;
    search.hidden = false;
    search.focus();
  }

  /** Look for the query in the text of the chats whose title lacks it, newest first; a new query replaces the run. */
  function searchTexts() {
    reading?.abort();
    window.clearTimeout(readTimer);
    reading = null;
    found = new Set();
    if (!handlers.searchMessages || searchKey(query).length < TEXT_SEARCH_CHARS) return;
    const run = reading = new AbortController();
    readTimer = window.setTimeout(async () => {
      let drawn = 0;
      const others = model.conversations.filter((conversation) => !titleMatches(conversation.title, query)).map((conversation) => conversation.id);
      try {
        for await (const id of handlers.searchMessages(query, others, run.signal)) {
          if (run.signal.aborted) return;
          found.add(id);
          // A common word matches most chats: the list is not drawn again for each of them.
          if (Date.now() - drawn < TEXT_SEARCH_DELAY_MS) continue;
          drawn = Date.now();
          renderList();
        }
      } catch { /* storage failed: the matches found so far stay */ }
      if (reading !== run) return;
      reading = null;
      renderList();
    }, TEXT_SEARCH_DELAY_MS);
  }

  function closeSearch() {
    searching = false;
    query = "";
    searchTexts();
    search.value = "";
    search.hidden = true;
    renderList();
  }

  function fold(ids, away) {
    ids.forEach((id) => (away ? folded.add(id) : folded.delete(id)));
    const known = new Set(model.conversations.map((conversation) => conversation.id));
    folded = new Set([...folded].filter((id) => known.has(id)));
    try { localStorage.setItem(FOLDED, JSON.stringify([...folded])); } catch { /* storage may be unavailable */ }
  }

  /** Unfold the chats above the open one when it was just opened; folding them again afterwards holds. */
  function reveal() {
    const chats = new Map(model.conversations.map((conversation) => [conversation.id, conversation]));
    if (model.activeId === revealed || (model.activeId && !chats.has(model.activeId))) return;
    revealed = model.activeId;
    const above = new Set();
    for (let id = chats.get(revealed)?.forkedFrom; chats.has(id) && !above.has(id); id = chats.get(id).forkedFrom) above.add(id);
    if ([...above].some((id) => folded.has(id))) fold([...above], false);
  }

  /** A chat with the ones branched off it below. */
  function treeRow({ conversation, branches }) {
    if (!branches.length) return row(conversation);
    const open = !folded.has(conversation.id);
    const toggleBranches = h("button", { type: "button", class: "icon-button small branch-toggle", title: open ? "Thu gọn các nhánh" : `Hiện ${branches.length} nhánh`, "aria-label": `${branches.length} nhánh của ${conversation.title}`, "aria-expanded": String(open), on: { click: () => {
      fold([conversation.id], open);
      renderList();
    } } }, icon(open ? "chevronDown" : "chevronRight"));
    return h("li", { class: "conversation-tree" }, row(conversation, toggleBranches), open ? h("ul", { class: "branches", "aria-label": `Nhánh của ${conversation.title}` }, branches.map(treeRow)) : null);
  }

  /** The row of one chat: an item of the list, or the head of its tree when it has a `branchToggle`. */
  function row(conversation, branchToggle = null) {
    const active = conversation.id === model.activeId && !model.panel;
    const streaming = model.streamingIds.has(conversation.id);
    const more = h("button", { type: "button", class: "icon-button small row-more", title: "Thao tác", "aria-label": `Thao tác với ${conversation.title}`, "aria-haspopup": "menu", on: { click: (event) => {
      event.stopPropagation();
      menu(more, [
        { label: conversation.pinned ? "Bỏ ghim" : "Ghim", icon: "pin", onSelect: () => { pendingFocusId = conversation.id; handlers.onPin(conversation); } },
        { label: "Đổi tên", icon: "edit", onSelect: () => { pendingFocusId = conversation.id; handlers.onRename(conversation); } },
        { label: "Chuyển vào dự án…", icon: "folder", disabled: !(model.projects || []).length, hint: (model.projects || []).length ? null : "Chưa có dự án nào", onSelect: () => handlers.onMoveToProject?.(conversation) },
        { label: "Xuất JSON", icon: "download", onSelect: () => handlers.onExport(conversation) },
        { separator: true },
        { label: "Xóa", icon: "trash", danger: true, onSelect: () => handlers.onDelete(conversation) },
      ], { placement: "bottom" });
    } } }, icon("more"));
    return h(branchToggle ? "div" : "li", { class: `conversation${active ? " active" : ""}${branchToggle ? " has-branches" : ""}`, dataset: { id: conversation.id } },
      h("button", { type: "button", class: "conversation-open", "aria-current": active ? "page" : null, title: conversation.title, on: { click: () => { handlers.onOpen(conversation.id); if (isMobile()) toggle(false); } } },
        streaming ? h("span", { class: "spinner", role: "img", "aria-label": "Đang trả lời" }) : null,
        h("span", { class: "conversation-title", text: conversation.title })),
      branchToggle,
      streaming ? h("button", { type: "button", class: "icon-button small", title: "Dừng câu trả lời", "aria-label": `Dừng câu trả lời trong ${conversation.title}`, on: { click: (event) => { event.stopPropagation(); handlers.onStop(conversation.id); } } }, icon("stop")) : null,
      more);
  }

  function projectRow(project) {
    const active = (globalThis.location?.hash ?? "") === projectHash(project.id);
    const more = h("button", { type: "button", class: "icon-button small row-more", title: "Thao tác", "aria-label": `Thao tác với dự án ${project.name}`, "aria-haspopup": "menu", on: { click: (event) => {
      event.stopPropagation();
      menu(more, [
        { label: "Đổi tên", icon: "edit", onSelect: () => handlers.onProjectRename?.(project) },
        { separator: true },
        { label: "Xóa dự án", icon: "trash", danger: true, onSelect: () => handlers.onProjectDelete?.(project) },
      ], { placement: "bottom" });
    } } }, icon("more"));
    return h("li", { class: `project${active ? " active" : ""}`, dataset: { projectId: project.id } },
      h("button", { type: "button", class: "conversation-open", "aria-current": active ? "page" : null, title: project.name, on: { click: () => { handlers.onProjectOpen?.(project.id); if (isMobile()) toggle(false); } } },
        icon("folder"),
        h("span", { class: "conversation-title", text: project.name })),
      more);
  }

  function renderProjects() {
    // A project of another profile is still shown; its page opens read-only like a locked chat.
    const groups = [];
    if (model.projects.length || !model.conversations.length) groups.push(h("p", { class: "nav-heading", text: "Dự án" }));
    if (model.projects.length) groups.push(h("ul", {}, model.projects.map(projectRow)));
    if (searching && query) {
      // While searching, only projects whose name matches stay visible.
      const matched = model.projects.filter((project) => titleMatches(project.name, query));
      if (model.projects.length && !matched.length) groups.length = 0;
      else if (matched.length && matched.length < model.projects.length) groups.splice(1, groups.length - 1, h("ul", {}, matched.map(projectRow)));
    }
    projectsHost.replaceChildren(...groups);
  }

  function renderList() {
    renderProjects();
    const items = model.conversations.filter((conversation) => titleMatches(conversation.title, query));
    // What a search finds stands on its own: the chat above it may not match.
    const trees = searching && query ? items.map((conversation) => ({ conversation, branches: [] })) : chatTrees(items);
    const pinned = trees.filter(({ conversation }) => conversation.pinned);
    const recent = trees.filter(({ conversation }) => !conversation.pinned);
    const inText = query ? model.conversations.filter((conversation) => found.has(conversation.id) && !items.includes(conversation)) : [];
    const groups = [];
    if (searching && query) groups.push(h("p", { class: "nav-heading", text: items.length || inText.length ? "Kết quả tìm kiếm" : reading ? "Đang tìm trong nội dung…" : "Không tìm thấy hội thoại" }));
    if (pinned.length) groups.push(h("p", { class: "nav-heading", text: "Đã ghim" }), h("ul", {}, pinned.map(treeRow)));
    if (recent.length) groups.push(h("p", { class: "nav-heading", text: searching && query ? "" : "Gần đây" }), h("ul", {}, recent.map(treeRow)));
    if (inText.length) groups.push(h("p", { class: "nav-heading", text: "Có trong nội dung" }), h("ul", {}, inText.map((conversation) => row(conversation))));
    if (!model.conversations.length) groups.push(h("p", { class: "muted empty-list", text: "Chưa có hội thoại nào." }));
    const focusedRow = listHost.contains(document.activeElement) ? document.activeElement.closest(".conversation") : null;
    const focusedId = focusedRow?.dataset.id;
    const focusedControl = ["row-more", "branch-toggle"].find((name) => document.activeElement?.classList.contains(name));
    const pendingMenu = pendingFocusId;
    listHost.replaceChildren(...groups);
    // Re-rendering replaces the rows; keep keyboard focus on the same conversation and control.
    const restoreId = focusedId || pendingMenu;
    if (restoreId) {
      const rowNode = [...listHost.querySelectorAll(".conversation")].find((item) => item.dataset.id === restoreId);
      if (rowNode && (focusedId || document.activeElement === document.body)) (rowNode.querySelector(focusedControl ? `.${focusedControl}` : pendingMenu ? ".row-more" : ".conversation-open") || rowNode.querySelector(".conversation-open"))?.focus();
      pendingFocusId = null;
    }
    tools.forEach((button) => {
      const current = button.dataset.panel === model.panel;
      button.classList.toggle("active", current);
      if (current) button.setAttribute("aria-current", "page");
      else button.removeAttribute("aria-current");
    });
  }

  window.addEventListener("resize", () => {
    const now = isMobile();
    if (now !== mobile) {
      mobile = now;
      if (now) expanded = false;
      else {
        try { expanded = localStorage.getItem(KEY) !== "collapsed"; } catch { expanded = true; }
      }
      handlers.onOverlay?.(false);
    }
    apply();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && isMobile() && expanded && !document.querySelector(".overlay, .popover")) {
      event.preventDefault();
      toggle(false);
    }
  });
  if (mobile) expanded = false;
  apply();

  return {
    node,
    backdrop,
    toggle,
    openSearch,
    apply,
    render(next) {
      model = { ...model, ...next };
      reveal();
      renderList();
    },
    setStatus(text, tone = "ok") {
      status.textContent = text;
      status.dataset.tone = tone;
    },
  };
}
