/** Turn the LaTeX a model writes into plain characters: "$E = \gamma mc^2$" becomes "E = γmc²". */

const SYMBOLS = {
  alpha: "α", beta: "β", gamma: "γ", delta: "δ", epsilon: "ε", varepsilon: "ε", zeta: "ζ", eta: "η", theta: "θ", vartheta: "θ",
  iota: "ι", kappa: "κ", lambda: "λ", mu: "μ", nu: "ν", xi: "ξ", pi: "π", rho: "ρ", sigma: "σ", tau: "τ", phi: "φ", varphi: "φ",
  chi: "χ", psi: "ψ", omega: "ω", Gamma: "Γ", Delta: "Δ", Theta: "Θ", Lambda: "Λ", Xi: "Ξ", Pi: "Π", Sigma: "Σ", Phi: "Φ", Psi: "Ψ", Omega: "Ω",
  rightarrow: "→", to: "→", longrightarrow: "→", leftarrow: "←", gets: "←", leftrightarrow: "↔", Rightarrow: "⇒", implies: "⇒", Leftarrow: "⇐",
  Leftrightarrow: "⇔", iff: "⇔", uparrow: "↑", downarrow: "↓", mapsto: "↦", rightleftharpoons: "⇌",
  times: "×", cdot: "·", div: "÷", pm: "±", mp: "∓", le: "≤", leq: "≤", leqslant: "≤", ge: "≥", geq: "≥", geqslant: "≥", ne: "≠", neq: "≠",
  approx: "≈", equiv: "≡", sim: "~", simeq: "≃", propto: "∝", ll: "≪", gg: "≫", infty: "∞", partial: "∂", nabla: "∇", sum: "∑", prod: "∏",
  int: "∫", iint: "∬", oint: "∮", in: "∈", notin: "∉", subset: "⊂", subseteq: "⊆", supset: "⊃", cup: "∪", cap: "∩", emptyset: "∅", varnothing: "∅",
  forall: "∀", exists: "∃", neg: "¬", land: "∧", wedge: "∧", lor: "∨", vee: "∨", perp: "⊥", parallel: "∥", angle: "∠", triangle: "△", circ: "°", degree: "°",
  hbar: "ħ", ell: "ℓ", ldots: "…", dots: "…", cdots: "…", therefore: "∴", because: "∵", star: "⋆", ast: "*", bullet: "•", prime: "′", mid: "|",
  quad: " ", qquad: " ", checkmark: "✓",
};
const NAMES = new Set(["sin", "cos", "tan", "cot", "log", "ln", "lg", "exp", "lim", "max", "min", "det", "gcd", "arcsin", "arccos", "arctan", "mod"]);
const SKIPPED = new Set(["left", "right", "big", "Big", "bigg", "Bigg", "displaystyle", "textstyle", "limits", "nolimits"]);
const RAISED = { 0: "⁰", 1: "¹", 2: "²", 3: "³", 4: "⁴", 5: "⁵", 6: "⁶", 7: "⁷", 8: "⁸", 9: "⁹", "+": "⁺", "-": "⁻", "=": "⁼", "(": "⁽", ")": "⁾", n: "ⁿ", i: "ⁱ", "°": "°", "′": "′" };
const LOWERED = { 0: "₀", 1: "₁", 2: "₂", 3: "₃", 4: "₄", 5: "₅", 6: "₆", 7: "₇", 8: "₈", 9: "₉", "+": "₊", "-": "₋", "=": "₌", "(": "₍", ")": "₎", a: "ₐ", e: "ₑ", i: "ᵢ", j: "ⱼ", k: "ₖ", m: "ₘ", n: "ₙ", o: "ₒ", p: "ₚ", s: "ₛ", t: "ₜ", x: "ₓ" };
const GROUP = "\\{((?:[^{}]|\\{[^{}]*\\})*)\\}";
const FRACTION = new RegExp(`\\\\[dt]?frac\\s*${GROUP}\\s*${GROUP}`);
const ROOT = new RegExp(`\\\\sqrt\\s*(?:\\[([^\\]]*)\\])?\\s*${GROUP}`);
const WORDS = new RegExp(`\\\\(?:text|mathrm|mathbf|mathit|mathbb|mathcal|operatorname|textbf|textit|boxed|vec|bar|hat|overline|underline)\\*?\\s*${GROUP}`);
const SCRIPT = new RegExp(`([\\^_])\\s*(?:${GROUP}|(\\\\[A-Za-z]+|[^\\s{}\\\\]))`);

const WHOLE = /^(?:\\?[\p{L}\p{N}.,]+(?:[\^_](?:\{[\p{L}\p{N}]+\}|[\p{L}\p{N}]))*|√?\([^()]*(?:\([^()]*\)[^()]*)*\))$/u;
const whole = (text) => (WHOLE.test(text.trim()) ? text.trim() : `(${text.trim()})`);

function script(mark, text) {
  const value = symbols(text).trim();
  const table = mark === "^" ? RAISED : LOWERED;
  const characters = [...value];
  if (characters.every((character) => character in table)) return characters.map((character) => table[character]).join("");
  return mark === "^" ? `^${characters.length > 1 ? `(${value})` : value}` : `_${characters.length > 1 && /[^\p{L}\p{N}]/u.test(value) ? `(${value})` : value}`;
}

function symbols(text) {
  return text
    // "\\Delta t" is one quantity, Δt; around "\\times" the space stays.
    .replace(/\\([A-Za-z]+)( (?=[\p{L}\\]))?/gu, (_, name, space = "") => {
      const symbol = SYMBOLS[name];
      if (symbol) return /\p{L}/u.test(symbol) ? symbol : symbol + space;
      return SKIPPED.has(name) ? "" : NAMES.has(name) ? `${name} ` : name + space;
    })
    .replace(/\\[,;:! ]/g, " ")
    .replace(/\\([{}%$#&_|])/g, "$1");
}

function until(text, change) {
  let value = text;
  for (let round = 0; round < 40; round += 1) {
    const next = change(value);
    if (next === value) break;
    value = next;
  }
  return value;
}

export function plainFormula(source) {
  let text = source.replace(/\\begin\{[^}]*\}|\\end\{[^}]*\}/g, " ").replace(/\\\\/g, "; ").replace(/&/g, "");
  text = until(text, (value) => value
    .replace(WORDS, (_, words) => words)
    .replace(ROOT, (_, degree, inner) => `${degree ? script("^", degree) : ""}√${whole(inner)}`)
    .replace(FRACTION, (_, top, bottom) => `${whole(top)}/${whole(bottom)}`));
  text = until(text, (value) => value
    .replace(SCRIPT, (_, mark, group, single) => script(mark, group ?? single).replace("^", "\uE003").replace("_", "\uE004")));
  text = symbols(text).replace(/\uE003/g, "^").replace(/\uE004/g, "_");
  return text.replace(/(?<!\\)[{}]/g, "").replace(/\s+/g, " ").trim();
}

// "$5 and $10" is money: a formula has a sign of LaTeX or arithmetic, or is one letter, and its
// dollar signs touch it.
const DOLLARS = /\$\$([^$]+)\$\$|\\\[(.+?)\\\](?!\()|\\\((.+?)\\\)|(?<![\\$\w])\$(?=\S)([^$\n]+?)(?<=\S)\$(?![\d$])/g;
const FORMULA = /[\\^_=<>+]|^[A-Za-z]'?$/;

/** The text with every formula written in plain characters; ``keep`` receives each one. */
export function withPlainMath(text, keep = (formula) => formula) {
  return text.replace(DOLLARS, (match, shown, bracket, round, dollar) => {
    const source = shown ?? bracket ?? round ?? dollar;
    return dollar !== undefined && !FORMULA.test(source) ? match : keep(plainFormula(source));
  });
}
