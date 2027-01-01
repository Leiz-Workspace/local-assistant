"""Turn the LaTeX a model writes into plain characters, like the web page's plain_math.js."""

import re

SYMBOLS = dict(
    pair.split("=", 1)
    for pair in (
        "alpha=α beta=β gamma=γ delta=δ epsilon=ε theta=θ lambda=λ mu=μ pi=π rho=ρ sigma=σ tau=τ "
        "phi=φ omega=ω Gamma=Γ Delta=Δ Theta=Θ Lambda=Λ Pi=Π Sigma=Σ Phi=Φ Omega=Ω rightarrow=→ "
        "to=→ leftarrow=← leftrightarrow=↔ Rightarrow=⇒ implies=⇒ Leftrightarrow=⇔ iff=⇔ times=× "
        "cdot=· div=÷ pm=± mp=∓ le=≤ leq=≤ ge=≥ geq=≥ ne=≠ neq=≠ approx=≈ equiv=≡ sim=~ infty=∞ "
        "partial=∂ nabla=∇ sum=∑ prod=∏ int=∫ in=∈ notin=∉ subset=⊂ subseteq=⊆ cup=∪ cap=∩ "
        "emptyset=∅ forall=∀ exists=∃ neg=¬ land=∧ lor=∨ perp=⊥ angle=∠ circ=° degree=° ldots=… "
        "dots=… cdots=… therefore=∴ ast=* bullet=• prime=′ mid=|"
    ).split()
)
SKIPPED = {"left", "right", "big", "Big", "displaystyle", "textstyle", "limits"}
RAISED = str.maketrans("0123456789+-=()ni", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿⁱ")
LOWERED = str.maketrans("0123456789+-=()aeijkmnopstx", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑᵢⱼₖₘₙₒₚₛₜₓ")
GROUP = r"\{((?:[^{}]|\{[^{}]*\})*)\}"
FRACTION = re.compile(rf"\\[dt]?frac\s*{GROUP}\s*{GROUP}")
ROOT = re.compile(rf"\\sqrt\s*{GROUP}")
WORDS = re.compile(
    rf"\\(?:text|mathrm|mathbf|mathit|operatorname|textbf|boxed|vec|bar|overline)\*?\s*{GROUP}"
)
SCRIPT = re.compile(rf"([\^_])\s*(?:{GROUP}|([^\s{{}}\\]))")
# "$5 and $10" is money: a formula has a sign of LaTeX or arithmetic, or is one letter.
DOLLARS = re.compile(
    r"\$\$([^$]+)\$\$|\\\[((?s:.+?))\\\](?!\()|\\\((.+?)\\\)"
    r"|(?<![\\$\w])\$(?=\S)([^$\n]+?)(?<=\S)\$(?![\d$])"
)
# A code span keeps its dollar signs and backslashes; an escaped backtick starts none.
CODE = re.compile(r"(?<!\\)\\`|(`+).+?\1(?!`)|<?https?://[^\s<>]+")
IS_FORMULA = re.compile(r"[\\^_=<>+]|^[A-Za-z]$|\d\s*[-*/]\s*\d|^-?[\d.,]+%?$")
ROUNDS = 20


def whole(text):
    """A part of a fraction or root, in brackets unless it is one number or word."""
    text = text.strip()
    return text if re.fullmatch(r"[\w.,√]+|\([^()]*\)", text) else f"({text})"


def script(match):
    """A raised or lowered part as small characters when all of them exist."""
    mark, value = match[1], match[2] if match[2] is not None else match[3]
    table = RAISED if mark == "^" else LOWERED
    if all(ord(char) in table for char in value):
        return value.translate(table)
    return ("^" if mark == "^" else "\ue004") + (
        f"({value})" if len(value) > 1 else value
    )


def command(match):
    """One \\name: its symbol, nothing for layout commands, else the name."""
    return SYMBOLS.get(match[1]) or ("" if match[1] in SKIPPED else match[1])


def repeated(pattern, replacement, text):
    """Replace from the inside out, a bounded number of times."""
    for _ in range(ROUNDS):
        text, count = pattern.subn(replacement, text)
        if not count:
            break
    return text


def plain_formula(source):
    """One formula without its dollar signs as plain text."""
    text = repeated(WORDS, r"\1", source.replace("\\\\", "; ").replace("&", ""))
    text = repeated(ROOT, lambda m: "√" + whole(m[1]), text)
    text = repeated(FRACTION, lambda m: f"{whole(m[1])}/{whole(m[2])}", text)
    text = re.sub(r"\\([A-Za-z]+)", command, text)
    text = re.sub(r"\\[,;:! ]", " ", SCRIPT.sub(script, text))
    text = re.sub(r"\\([{}%$#&_|])", r"\1", text).replace("\ue004", "_")
    return re.sub(r"\s+", " ", re.sub(r"[{}]", "", text)).strip()


def plain_math(text):
    """A paragraph with every formula in it made plain; code, money and other text stay."""
    parts, last = [], 0
    for match in CODE.finditer(text):
        parts += [without_math(text[last : match.start()]), match[0]]
        last = match.end()
    return "".join([*parts, without_math(text[last:])])


def without_math(text):
    """A text without code in it, its formulas made plain."""

    def one(match):
        """The plain form of one delimited formula, or the text as it was."""
        body = next(part for part in match.groups() if part is not None)
        if match[4] is not None and not IS_FORMULA.search(body):
            return match[0]
        return plain_formula(body)

    return DOLLARS.sub(one, text)
