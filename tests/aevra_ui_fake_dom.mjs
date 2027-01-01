// Minimal DOM for the Aevra view tests (context panel, summary view, chat divider, settings):
// element trees with text, attributes, listeners, focus and the few selectors the views use.
// Import it before any Aevra module; it installs globals once per test process.

export class FakeEl {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.parent = null;
    this.dataset = {};
    this.attrs = {};
    this.listeners = {};
    this.className = "";
    this.ownText = "";
    this.style = {};
    // Element properties h() sets directly, with the browser's defaults.
    this.disabled = false;
    this.hidden = false;
    this.checked = false;
    this.selected = false;
    this.open = false;
    this.value = "";
    this.scrollTop = 0;
    this.scrollHeight = 0;
    this.clientHeight = 0;
    const el = this;
    this.classList = {
      add(name) { if (!el.classes().includes(name)) el.className = [...el.classes(), name].join(" "); },
      remove(name) { el.className = el.classes().filter((item) => item !== name).join(" "); },
      toggle(name, force) { const on = force ?? !el.classes().includes(name); if (on) this.add(name); else this.remove(name); return on; },
      contains(name) { return el.classes().includes(name); },
    };
  }
  classes() { return String(this.className || this.attrs.class || "").split(/\s+/).filter(Boolean); }
  set textContent(value) { this.ownText = String(value); this.children = []; }
  get textContent() { return this.ownText + this.children.map((child) => (typeof child === "string" ? child : child.textContent ?? child.text ?? "")).join(""); }
  set innerHTML(value) { this.textContent = value; this.rawHtml = String(value); }
  get innerHTML() { return this.rawHtml ?? this.textContent; }
  setAttribute(key, value) { this.attrs[key] = String(value); if (key === "id") this.id = String(value); }
  getAttribute(key) { return this.attrs[key] ?? null; }
  hasAttribute(key) { return Object.hasOwn(this.attrs, key); }
  removeAttribute(key) { delete this.attrs[key]; }
  append(...children) { children.forEach((child) => { if (child && typeof child === "object") child.parent = this; this.children.push(child); }); }
  appendChild(child) { this.append(child); return child; }
  before() {}
  replaceWith() {}
  replaceChildren(...children) {
    if (this.children.some((child) => child.contains?.(document.activeElement))) document.activeElement = document.body;
    this.children.forEach((child) => { if (child && typeof child === "object") child.parent = null; });
    this.children = [];
    this.append(...children);
  }
  addEventListener(event, handler) { (this.listeners[event] ||= []).push(handler); }
  removeEventListener() {}
  dispatch(event, extra = {}) { (this.listeners[event] || []).forEach((handler) => handler({ target: this, currentTarget: this, preventDefault() {}, stopPropagation() {}, ...extra })); }
  contains(node) {
    for (let cursor = node; cursor; cursor = cursor.parent) if (cursor === this) return true;
    return false;
  }
  closest(selector) {
    for (let cursor = this; cursor instanceof FakeEl; cursor = cursor.parent) if (matches(cursor, selector)) return cursor;
    return null;
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  querySelectorAll(selector) {
    const out = [];
    const walk = (node) => (node.children || []).forEach((child) => {
      if (child instanceof FakeEl) {
        if (matches(child, selector)) out.push(child);
        walk(child);
      }
    });
    walk(this);
    return out;
  }
  focus() { document.activeElement = this; }
  click() { if (!this.disabled) this.dispatch("click"); }
  remove() {}
  setSelectionRange() {}
  getBoundingClientRect() { return { left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 }; }
  get offsetWidth() { return 0; }
  get offsetHeight() { return 0; }
  get isConnected() { return true; }
}

// Compound selectors without combinators: tag, #id, .class, [attr], [attr="v"] and :not([disabled]).
function matches(node, selector) {
  let rest = selector.trim();
  if (rest.endsWith(":not([disabled])")) {
    if (node.disabled) return false;
    rest = rest.slice(0, -":not([disabled])".length);
  }
  const parts = rest.match(/(^[a-z][\w-]*)|#[\w-]+|\.[\w-]+|\[[^\]]+\]/gi) || [];
  return parts.every((part) => {
    if (part.startsWith("#")) return node.id === part.slice(1);
    if (part.startsWith(".")) return node.classes().includes(part.slice(1));
    if (part.startsWith("[")) {
      const [, key, value] = /^\[([\w-]+)(?:=["']?([^"'\]]*)["']?)?\]$/.exec(part) || [];
      if (!key) return false;
      const actual = key.startsWith("data-")
        ? node.dataset[key.slice(5).replace(/-(\w)/g, (_, letter) => letter.toUpperCase())] ?? node.attrs[key]
        : node.attrs[key] ?? (key in node && node[key] !== false && node[key] !== "" ? String(node[key]) : undefined);
      return value === undefined ? actual !== undefined : actual === value;
    }
    return node.tagName === part.toUpperCase();
  });
}

export function find(node, predicate, out = []) {
  if (!node || typeof node !== "object") return out;
  if (node instanceof FakeEl && predicate(node)) out.push(node);
  (node.children || []).forEach((child) => find(child, predicate, out));
  return out;
}

export const byClass = (root, name) => find(root, (node) => node.classes().includes(name));
export const byTag = (root, tag) => find(root, (node) => node.tagName === tag.toUpperCase());
export const byText = (root, tag, pattern) => byTag(root, tag).filter((node) => pattern.test(node.textContent));

if (!globalThis.__aevraFakeDom) {
  globalThis.__aevraFakeDom = true;
  globalThis.window = globalThis;
  globalThis.addEventListener = () => {};
  globalThis.Node = FakeEl;
  globalThis.document = {
    body: new FakeEl("body"),
    documentElement: new FakeEl("html"),
    createElement: (tag) => new FakeEl(tag),
    createElementNS: (_, tag) => new FakeEl(tag),
    createTextNode: (text) => ({ text: String(text) }),
    addEventListener() {},
    getElementById: () => null,
    querySelector: () => null,
    activeElement: null,
  };
  globalThis.document.activeElement = globalThis.document.body;
  const storage = new Map();
  globalThis.localStorage = { getItem: (key) => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, String(value)), removeItem: (key) => storage.delete(key) };
  globalThis.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
  globalThis.indexedDB = { open() { throw new Error("indexeddb_unavailable"); } };
  globalThis.CSS = { escape: (value) => value };
  globalThis.requestAnimationFrame = (callback) => setTimeout(callback, 0);
  globalThis.fetch = async () => new Response("{}", { status: 200, headers: { "Content-Type": "application/json" } });
}
