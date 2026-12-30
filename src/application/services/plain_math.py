"""Turn the LaTeX a model writes into plain characters: "$E = \\gamma mc^2$" is "E = γmc²".

The chat page does the same in ``static/aevra/plain_math.js``; this one is for the texts of the
files, where "$\\rightarrow$" was printed as it stood.
"""

import re

SYMBOLS = {
    **dict(
        zip(
            "alpha beta gamma delta epsilon varepsilon zeta eta theta vartheta iota kappa lambda "
            "mu nu xi pi rho sigma tau phi varphi chi psi omega Gamma Delta Theta Lambda Xi Pi "
            "Sigma Phi Psi Omega hbar ell".split(),
            "αβγδεεζηθθικλμνξπρστφφχψωΓΔΘΛΞΠΣΦΨΩħℓ",
            strict=True,
        )
    ),
    **dict(
        zip(
            "rightarrow to longrightarrow leftarrow gets leftrightarrow Rightarrow implies "
            "Leftarrow Leftrightarrow iff uparrow downarrow mapsto rightleftharpoons times cdot "
            "div pm mp le leq leqslant ge geq geqslant ne neq approx equiv sim simeq propto ll "
            "gg infty partial nabla sum prod int iint oint in notin subset subseteq supset cup "
            "cap emptyset varnothing forall exists neg land wedge lor vee perp parallel angle "
            "triangle circ degree ldots dots cdots therefore because star ast bullet prime mid "
            "checkmark".split(),
            "→→→←←↔⇒⇒⇐⇔⇔↑↓↦⇌×·÷±∓≤≤≤≥≥≥≠≠≈≡~≃∝≪≫∞∂∇∑∏∫∬∮∈∉⊂⊆⊃∪∩∅∅∀∃¬∧∧∨∨⊥∥∠△°°………∴∵⋆*•′|✓",
            strict=True,
        )
    ),
    "quad": " ",
    "qquad": " ",
}
NAMES = frozenset(
    "sin cos tan cot log ln lg exp lim max min det gcd arcsin arccos arctan mod".split()
)
SKIPPED = frozenset(
    "left right big Big bigg Bigg displaystyle textstyle limits nolimits".split()
)
RAISED = dict(zip("0123456789+-=()ni°′", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿⁱ°′", strict=True))
LOWERED = dict(
    zip("0123456789+-=()aeijkmnopstx", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑᵢⱼₖₘₙₒₚₛₜₓ", strict=True)
)
GROUP = r"\{((?:[^{}]|\{[^{}]*\})*)\}"
FRACTION = re.compile(rf"\\[dt]?frac\s*{GROUP}\s*{GROUP}")
ROOT = re.compile(rf"\\sqrt\s*(?:\[([^\]]*)\])?\s*{GROUP}")
WORDS = re.compile(
    r"\\(?:text|mathrm|mathbf|mathit|mathbb|mathcal|operatorname|textbf|textit|boxed|vec|bar|"
    rf"hat|overline|underline)\*?\s*{GROUP}"
)
SCRIPT = re.compile(rf"([\^_])\s*(?:{GROUP}|(\\[A-Za-z]+|[^\s{{}}\\]))")
COMMAND = re.compile(r"\\([A-Za-z]+)( (?=[^\W\d_]|\\))?")
WHOLE = re.compile(
    r"\\?[^\W_][\w.,]*(?:[\^_](?:\{\w+\}|\w))*|√?\([^()]*(?:\([^()]*\)[^()]*)*\)"
)
# "$5 and $10" is money: a formula has a sign of LaTeX or arithmetic, or is one letter, and its
# dollar signs touch it.
FORMULAS = re.compile(
    r"\$\$([^$]+)\$\$|\\\[(.+?)\\\](?!\()|\\\((.+?)\\\)"
    r"|(?<![\\$\w])\$(?=\S)([^$\n]+?)(?<=\S)\$(?![\d$])",
    re.DOTALL,
)
FORMULA = re.compile(r"[\\^_=<>+]|^[A-Za-z]'?$")
# "\rightarrow" written without the dollar signs.
BARE_ARROW = re.compile(
    r"\\(?:right|left|Right|Left|leftright|up|down)arrow\b|\\(?:times|cdot)\b"
)
MOST_ROUNDS = 40


def _whole(text):
    text = text.strip()
    return text if WHOLE.fullmatch(text) else f"({text})"


def _symbols(text):
    def symbol(match):
        name, space = match[1], match[2] or ""
        if name in SYMBOLS:
            sign = SYMBOLS[name]
            # "\Delta t" is one quantity; around "\times" the space stays.
            return sign if sign.isalpha() else sign + space
        if name in SKIPPED:
            return ""
        return f"{name} " if name in NAMES else name + space

    text = COMMAND.sub(symbol, text)
    text = re.sub(r"\\[,;:! ]", " ", text)
    return re.sub(r"\\([{}%$#&_|])", r"\1", text)


def _script(mark, text):
    value = _symbols(text).strip()
    table = RAISED if mark == "^" else LOWERED
    if all(character in table for character in value):
        return "".join(table[character] for character in value)
    plain = len(value) == 1 or (mark == "_" and value.isalnum())
    # Private characters, so that the next round does not read them as marks again.
    return ("\ue003" if mark == "^" else "\ue004") + (value if plain else f"({value})")


def _until(text, change):
    for _ in range(MOST_ROUNDS):
        changed = change(text)
        if changed == text:
            break
        text = changed
    return text


def plain_formula(source):
    """One formula, without its dollar signs, in plain characters."""
    text = re.sub(r"\\(?:begin|end)\{[^}]*\}", " ", source)
    text = text.replace("\\\\", "; ").replace("&", "")

    def shapes(value):
        value = WORDS.sub(lambda match: match[1], value)
        value = ROOT.sub(
            lambda match: (
                f"{_script('^', match[1]) if match[1] else ''}√{_whole(match[2])}"
            ),
            value,
        )
        return FRACTION.sub(
            lambda match: f"{_whole(match[1])}/{_whole(match[2])}", value
        )

    text = _until(text, shapes)
    text = _until(
        text,
        lambda value: SCRIPT.sub(
            lambda match: _script(
                match[1], match[2] if match[2] is not None else match[3]
            ),
            value,
        ),
    )
    text = _symbols(text).replace("\ue003", "^").replace("\ue004", "_")
    return " ".join(re.sub(r"[{}]", "", text).split())


def with_plain_math(text):
    """``text`` with its formulas in plain characters; a text without one comes back as it is."""
    if not isinstance(text, str) or ("$" not in text and "\\" not in text):
        return text

    def formula(match):
        source = next(part for part in match.groups() if part is not None)
        if match[4] is not None and not FORMULA.search(source):
            return match[0]
        return plain_formula(source)

    text = FORMULAS.sub(formula, text)
    return BARE_ARROW.sub(lambda match: SYMBOLS[match[0][1:]], text)
