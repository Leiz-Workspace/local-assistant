/**
 * The icons of the Plugins page: small multi-colour drawings on a 32x32 grid, built as SVG nodes with
 * presentation attributes only (no external file, no HTML text, no inline style), so the strict CSP
 * holds. Each icon is a list of [tag, attributes]; names are fixed, and an unknown one shows
 * the plain plug tile.
 */
const SVG = "http://www.w3.org/2000/svg";

const path = (fill, d, extra = {}) => ["path", { fill, d, ...extra }];
const line = (d, extra = {}) => ["path", { fill: "none", stroke: "#fff", "stroke-width": 2, "stroke-linecap": "round", "stroke-linejoin": "round", d, ...extra }];
const dot = (cx, cy, r, fill = "#fff") => ["circle", { cx, cy, r, fill }];
/** A rounded colour tile for Aevra's own abilities; the glyph on it is white. */
const tile = (fill, ...glyph) => [["rect", { x: 2, y: 2, width: 28, height: 28, rx: 7.5, fill }], ...glyph];
/** A Google editor page: a sheet of paper with its top right corner folded. */
const page = (fill, fold, ...glyph) => [path(fill, "M8.5 2H19l8 8v17.5a2.5 2.5 0 0 1-2.5 2.5h-16A2.5 2.5 0 0 1 6 27.5v-23A2.5 2.5 0 0 1 8.5 2Z"), path(fold, "M19 2l8 8h-6a2 2 0 0 1-2-2Z"), ...glyph];
/** An Office file: a page in three shades with the letter on a darker square in front. */
const office = (shades, square, letter) => [
  ["rect", { x: 9, y: 3, width: 21, height: 26, rx: 2.4, fill: shades[2] }],
  path(shades[0], "M11.4 3h16.2A2.4 2.4 0 0 1 30 5.4v6.3H9V5.4A2.4 2.4 0 0 1 11.4 3Z"),
  path(shades[1], "M9 11.7h21v8.6H9Z"),
  ["rect", { x: 2, y: 8.5, width: 15, height: 15, rx: 2, fill: square }],
  line(letter, { "stroke-width": 1.9 }),
];

const ICONS = Object.freeze({
  // Google services.
  gmail: [
    path("#4285f4", "M3 12.2l5.8 4.3V26H5a2 2 0 0 1-2-2Z"),
    path("#34a853", "M29 12.2l-5.8 4.3V26H27a2 2 0 0 0 2-2Z"),
    path("#c5221f", "M3 12.2V9.4C3 6.7 6 5.3 8.1 6.9l.7.5v9.1Z"),
    path("#fbbc04", "M29 12.2V9.4c0-2.7-3-4.1-5.1-2.5l-.7.5v9.1Z"),
    path("#ea4335", "M8.8 7.4 16 12.8l7.2-5.4v9.1L16 21.9l-7.2-5.4Z"),
  ],
  calendar: [
    path("#fff", "M9 9h14v14H9Z"),
    path("#4285f4", "M6 3h17v6H9v14H3V6a3 3 0 0 1 3-3Z"),
    path("#1967d2", "M23 3h3a3 3 0 0 1 3 3v3h-6Z"),
    path("#fbbc04", "M23 9h6v14h-6Z"),
    path("#34a853", "M9 23h14v6H9Z"),
    path("#188038", "M3 23h6v6H6a3 3 0 0 1-3-3Z"),
    path("#ea4335", "M23 23h6l-6 6Z"),
    line("M11.5 13.7c.5-1 1.3-1.4 2.2-1.4 1.2 0 2 .7 2 1.7s-.8 1.7-1.9 1.7c1.3 0 2.2.8 2.2 1.9 0 1.2-1 2-2.3 2-1.1 0-2-.5-2.4-1.5M18.6 13.6l1.9-1.3v7.2", { stroke: "#1a73e8", "stroke-width": 1.5 }),
  ],
  drive: [
    path("#00832d", "M11.6 4h8.8L16 11.6Z"),
    path("#00ac47", "M11.6 4 16 11.6l-4.8 8.4H1.9c0-.6.2-1.2.5-1.7L10.2 4.9c.3-.5.8-.9 1.4-.9Z"),
    path("#ffba00", "M20.4 4c.6 0 1.1.4 1.4.9l7.8 13.4c.3.5.5 1.1.5 1.7h-9.3L16 11.6Z"),
    path("#0066da", "M1.9 20h9.3l-4.6 8c-.5-.3-1-.7-1.3-1.2l-2.9-5.1c-.3-.5-.5-1.1-.5-1.7Z"),
    path("#2684fc", "M11.2 20h9.6l4.6 8c-.5.3-1.1.4-1.7.4H8.3c-.6 0-1.2-.1-1.7-.4Z"),
    path("#ea4335", "M20.8 20h9.3c0 .6-.2 1.2-.5 1.7l-2.9 5.1c-.3.5-.8.9-1.3 1.2Z"),
  ],
  docs: page("#4285f4", "#a8c7fa", line("M11 15.5h10.5M11 19.5h10.5M11 23.5h6.5")),
  sheets: page("#17a05d", "#9bd7b8", line("M11 14.5h11v10H11ZM11 19.5h11M16.5 14.5v10", { "stroke-width": 1.8 })),
  slides: page("#f5b912", "#fde293", ["rect", { x: 10.5, y: 14.5, width: 12, height: 9.5, rx: 1, fill: "#fff" }], ["rect", { x: 12.7, y: 16.7, width: 7.6, height: 5.1, fill: "#f5b912" }]),
  // MCP servers on this machine.
  git: [
    ["rect", { x: 5.8, y: 5.8, width: 20.4, height: 20.4, rx: 3, fill: "#f05133", transform: "rotate(45 16 16)" }],
    line("M12.8 9.6 16 12.8M16 12.8v9M16 13.8l4 4", { "stroke-width": 1.9 }),
    dot(16, 12.6, 2.1), dot(16, 21.8, 2.1), dot(20.3, 17.6, 2.1),
  ],
  folder: [
    path("#e09a1f", "M4.5 6h7.3c.7 0 1.3.3 1.8.8L15.4 9H27.5A2.5 2.5 0 0 1 30 11.5V24H2V8.5A2.5 2.5 0 0 1 4.5 6Z"),
    path("#ffca57", "M2 13.5A1.5 1.5 0 0 1 3.5 12h25a1.5 1.5 0 0 1 1.5 1.5v11a2.5 2.5 0 0 1-2.5 2.5h-23A2.5 2.5 0 0 1 2 24.5Z"),
  ],
  mcp: tile("#5b6478", line("M12.5 7.5v4.5M19.5 7.5v4.5M9.5 12h13v2.5a6.5 6.5 0 0 1-13 0ZM16 21v4")),
  // Files Aevra makes and reads.
  word: office(["#41a5ee", "#2b7cd3", "#1b5cb8"], "#123f8c", "M5.3 12.5l1.9 7 2.3-6.5 2.3 6.5 1.9-7"),
  excel: office(["#33c481", "#21a366", "#158048"], "#0b5a30", "M6.4 12.3l6.2 7.4M12.6 12.3l-6.2 7.4"),
  powerpoint: office(["#ff8f6b", "#ed6c47", "#cf4520"], "#a32f12", "M7.3 19.8v-7.5h2.9a2.35 2.35 0 0 1 0 4.7H7.3"),
  pdf: [
    path("#d3d9e4", "M8.5 2H20l7 7v18.5a2.5 2.5 0 0 1-2.5 2.5h-16A2.5 2.5 0 0 1 6 27.5v-23A2.5 2.5 0 0 1 8.5 2Z"),
    path("#a3abbd", "M20 2l7 7h-5a2 2 0 0 1-2-2Z"),
    ["rect", { x: 2, y: 13, width: 28, height: 11.5, rx: 2.5, fill: "#d93025" }],
    line("M6.5 21.7v-6h2a1.8 1.8 0 0 1 0 3.6h-2M13.7 15.7v6h1.3a2.6 2.6 0 0 0 2.6-2.6v-.8a2.6 2.6 0 0 0-2.6-2.6ZM21.3 21.7v-6h3.7M21.3 18.8h3", { "stroke-width": 1.5 }),
  ],
  read: tile("#4b7bb5", line("M10.5 7.5h7.5l4 4v5M18 7.5v4h4M10.5 7.5v17h5"), ["circle", { cx: 19.5, cy: 20.5, r: 3.2, fill: "none", stroke: "#fff", "stroke-width": 2 }], line("M22 23l2.3 2.3")),
  convert: tile("#3c8d5a", line("M9 13.5a7.5 7.5 0 0 1 13.2-2.5M22.7 7.8V12h-4.2M23 18.5a7.5 7.5 0 0 1-13.2 2.5M9.3 24.2V20h4.2")),
  // Everything else Aevra does on this machine.
  web: tile("#1a7fb8", ["circle", { cx: 16, cy: 16, r: 8.5, fill: "none", stroke: "#fff", "stroke-width": 1.9 }], line("M7.5 16h17M16 7.5c5 5 5 12 0 17M16 7.5c-5 5-5 12 0 17", { "stroke-width": 1.9 })),
  knowledge: tile("#8a5a2b", line("M8 9.5c3-1 5.5-.7 8 1 2.5-1.7 5-2 8-1v13c-3-1-5.5-.7-8 1-2.5-1.7-5-2-8-1ZM16 10.5v13", { "stroke-width": 1.9 })),
  memory: tile("#6b5bd2", line("M10 8.5h12a1.5 1.5 0 0 1 1.5 1.5v14L16 20l-7.5 4V10A1.5 1.5 0 0 1 10 8.5ZM12.5 13h7M12.5 16.5h4.5")),
  code: tile("#3d4559", line("M12 11l-5 5 5 5M20 11l5 5-5 5M17.7 9.5l-3.4 13")),
  picture: tile("#8b4fd1", ["rect", { x: 7.5, y: 8.5, width: 17, height: 15, rx: 2.5, fill: "none", stroke: "#fff", "stroke-width": 1.9 }], dot(12.5, 13.3, 1.7), line("M8 21l4.5-4 3 2.7 4-4.2 5 5")),
  music: tile("#d6457f", line("M13 21.5v-11l10-2v11"), ["ellipse", { cx: 10.7, cy: 21.7, rx: 2.8, ry: 2.3, fill: "#fff" }], ["ellipse", { cx: 20.7, cy: 19.7, rx: 2.8, ry: 2.3, fill: "#fff" }]),
  video: tile("#d9622b", ["rect", { x: 6.5, y: 10, width: 13, height: 12, rx: 2.5, fill: "#fff" }], path("#fff", "M21 14.8l4-2.6c.5-.3 1 0 1 .5v6.6c0 .5-.5.8-1 .5l-4-2.6Z")),
  voice: tile("#1f9a8a", ["rect", { x: 12.8, y: 6.5, width: 6.4, height: 11.5, rx: 3.2, fill: "#fff" }], line("M9.3 15.5a6.7 6.7 0 0 0 13.4 0M16 22.2v3.3")),
  skill: tile("#c93a3a", path("#fff", "M17.7 6.5 9.3 17.2c-.3.4 0 .9.4.9h5.2l-1 7c-.1.6.6.9 1 .4l8.1-10.6c.3-.4 0-.9-.4-.9h-5l1-7.1c.1-.6-.6-.9-.9-.4Z")),
});

/** The names pluginIcon knows, for the contact sheet and the tests. */
export const PLUGIN_ICON_NAMES = Object.freeze(Object.keys(ICONS));

function svg(viewBox, className, shapes) {
  const node = document.createElementNS(SVG, "svg");
  node.setAttribute("viewBox", viewBox);
  node.setAttribute("class", className);
  for (const [tag, attrs] of shapes) {
    const shape = document.createElementNS(SVG, tag);
    for (const [key, value] of Object.entries(attrs)) shape.setAttribute(key, String(value));
    node.append(shape);
  }
  return node;
}

/** One decorative icon; the name of the plugin always stands beside it as text. */
export function pluginIcon(name) {
  const node = svg("0 0 32 32", "plugin-icon", Object.hasOwn(ICONS, name) ? ICONS[name] : ICONS.mcp);
  node.setAttribute("aria-hidden", "true");
  return node;
}

/** The small "checked" seal; `label` says what exactly is true (read aloud and shown on hover). */
export function verifiedMark(label) {
  const node = svg("0 0 20 20", "plugin-verified", [
    ["path", { d: "M10 1.8l2 1.5 2.5-.1.7 2.4 2.1 1.4-.9 2.3.9 2.3-2.1 1.4-.7 2.4-2.5-.1-2 1.5-2-1.5-2.5.1-.7-2.4-2.1-1.4.9-2.3-.9-2.3 2.1-1.4.7-2.4 2.5.1Z", fill: "none", stroke: "currentColor", "stroke-width": 1.5, "stroke-linejoin": "round" }],
    ["path", { d: "M7.2 9.4l2 2 3.7-4", fill: "none", stroke: "currentColor", "stroke-width": 1.6, "stroke-linecap": "round", "stroke-linejoin": "round" }],
  ]);
  node.setAttribute("role", "img");
  node.setAttribute("aria-label", label);
  const title = document.createElementNS(SVG, "title");
  title.textContent = label;
  node.append(title);
  return node;
}
