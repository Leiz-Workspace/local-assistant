"""HAR-006 v4 decisions for ADR-195: exact scaled Tango tests, pass tables, labels, code registry and merge mapping."""

import math
import re
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache

# ----------------------------------------------------------------------------- parameters

D = Fraction(3, 2)
Z = Fraction(2)
Z95 = 1.959963984540054
BISECTION_TOLERANCE = 1e-12
M_F = Fraction(1, 10)
M_U = Fraction(3, 20)
M_STRATUM = Fraction(1, 4)
M_LITERAL_NOTE = Fraction(3, 20)
N_F = 192
N_U = 192
N_SHAPE = 64
N_LANGUAGE = 96
LITERALS = 33
L_CASES_PER_LITERAL = 4
MAX_EXCLUDED_LITERALS = 23
DETERMINISM_PAIRS = 888
SHAPES = ("S1", "S2", "S3")
LANGUAGES = ("EN", "VI")
STRATA = SHAPES + LANGUAGES
CONTRACTS = ("text", "source-value-quote-v1")
WINDOWS = ("A", "B")
UPPER = "upper"
LOWER = "lower"
BEYOND = "beyond"
TIE = "tie"
WITHIN = "within"
DECISION_RANK = {"NO_MERGE": 0, "HOLD": 1, "MERGE": 2}


@dataclass(frozen=True)
class DecisionSpec:
    """One exact test: n pairs, boundary delta, bound side, tie rule, protocol event word, design factor and z."""

    name: str
    n: int
    delta: Fraction
    side: str
    tie_holds: bool
    word: str
    d: Fraction = D
    z: Fraction = Z


@dataclass(frozen=True)
class Comparison:
    """One decisive comparison of section 8.2: its test, family, paired arms (x, y) and optional stratum filter."""

    key: str
    spec: str
    family: str
    x: str
    y: str
    factor: str = None
    level: str = None


def _comparisons():
    """Return the decisive comparisons of section 8.2 in protocol order."""
    items = [Comparison("H_NI", "H_NI", "F", "F_B", "P_B")]
    for level in STRATA:
        factor, test = ("shape", "STRATUM_SHAPE")
        if level in LANGUAGES:
            factor, test = ("language", "STRATUM_LANGUAGE")
        items.append(
            Comparison(f"STRATUM:{level}", test, "F", "F_B", "P_B", factor, level)
        )
    items += [
        Comparison("H_BENEFIT", "H_BENEFIT", "F", "F_A", "F_B"),
        Comparison("HARM_F", "HARM_F", "F", "F_B", "F_A"),
        Comparison("H_U", "H_U", "U", "U_B", "U0_B"),
        Comparison("HARM_U", "HARM_U", "U", "U_B", "U_A"),
    ]
    for prefix, test, y in (
        ("LITERAL_HARM", "LITERAL_HARM", "L_A"),
        ("DECISION8", "DECISION8_NOTE", "L0_B"),
    ):
        items += [
            Comparison(f"{prefix}:{c}", test, "L", "L_B", y, "contract", c)
            for c in CONTRACTS
        ]
    return tuple(items)


COMPARISONS = _comparisons()
COMPARISON_KEYS = tuple(comparison.key for comparison in COMPARISONS)
CLUSTER_FIELD = dict(F="genre", U="genre", L="literal")
CASE_FIELDS = dict(
    F=("genre", "shape", "language", "F_A", "F_B", "P_B"),
    U=("genre", "U_A", "U_B", "U0_B"),
    L=("literal", "contract", "L_A", "L_B", "L0_B"),
)
DECISIVE_CELLS = ("F_A", "F_B", "P_B", "U_A", "U_B", "U0_B", "L_A", "L_B")
NOTE_CELLS = ("L0_B",)
DESCRIPTIVE_CONTRASTS = (
    ("F", "F_A", "P_A"),
    ("F", "F_B", "M_B"),
    ("F", "M_B", "P_B"),
    ("L", "L_B", "L0_B"),
    ("U", "U_A", "U_B"),
    ("F", "P_A", "P_B"),
    ("F", "M_A", "M_B"),
    ("U", "U0_A", "U0_B"),
    ("L", "L0_A", "L0_B"),
)

# ----------------------------------------------------------------------------- registry (section 9)

REGISTRY = {
    "Gate refusal (nothing written)": (
        "authorization_missing",
        "authorization_mismatch:<field>",
        "head_not_authorized",
        "head_not_b2",
        "dirty_worktree",
        "module_origin_mismatch",
        "b2_missing",
        "a_not_ancestor",
        "planned_diff_mismatch",
        "planned_content_mismatch",
        "plan_mismatch",
        "oc_check_failed",
        "idle_not_met",
        "runner_active",
        "root_not_har006_v4",
        "root_not_ignored",
        "core_url_missing",
        "core_url_not_loopback",
        "core_url_not_configured",
        "attempt_exhausted",
        "window_a_not_complete",
        "runner_changed",
        "a_hashes_changed",
        "parameters_changed",
        "design_changed",
    ),
    "Driver refusal (nothing written)": (
        "core_already_running",
        "core_start_failed",
        "runner_alive",
    ),
    "Command refusal": (
        "reply_file_outside_root",
        "reply_file_mode",
        "seed_exists",
        "restart_not_pending",
        "corpus_started",
        "protocol_closed",
        "decline_not_pending",
        "runner_alive",
        "close_terminal_not_applicable",
        "determinism_not_ready",
        "compare_not_final",
        "audit_check_failed",
        "report_not_ready",
        "plan_mismatch",
        "authorization_mismatch:tokenizer",
    ),
    "Record kind": ("seed", "restart", "decline"),
    "Attempt closure": ("final", "superseded", "abandoned"),
    "Window status": (
        "COMPLETE",
        "INCOMPLETE:core_changed",
        "INCOMPLETE:deadline",
        "INCOMPLETE:cell_incomplete",
        "INCOMPLETE:runner_exited",
        "PREFLIGHT_FAILED",
        "TRB_INVALID:core",
        "TRB_INVALID:design",
        "COVERAGE_INCOMPLETE",
        "DESIGN_INVALID",
        "LITERAL_SMOKE_FAILED:probe_error",
        "LITERAL_SMOKE_FAILED:core_changed",
        "ESCAPE_FAILED",
    ),
    "Cell outcome": (
        "COMPLETE",
        "CORE_HTTP_ERROR",
        "PREPARE_FAILED",
        "GENERATION_FAILED",
        "NOT_RUN",
    ),
    "Structural": (
        "CONTROL_TOKENS_PARSED",
        "NO_EXCESS",
        "STRUCTURAL_FIXED",
        "STRUCTURAL_NOT_FIXED",
        "IDENTITY",
        "IDENTITY_FAILED",
        "NEUTRALIZED_COUNT_MATCH",
        "SEAL_EQUIVALENCE",
    ),
    "Validity": (
        "DETERMINISM_OK",
        "DETERMINISM_FAILED",
        "RECORDS_CONSISTENT",
        "RECORDS_INCONSISTENT",
        "DESIGN_CHANGED",
        "ATTEMPTS_EXHAUSTED",
        "RESTART_DECLINED",
        "ORACLE_OK",
        "ORACLE_DEFECT",
        "RESCORE_VERIFIED",
        "RESCORE_FAILED",
    ),
    "Behavioural": (
        "E_EFFECT_SHOWN",
        "E_EFFECT_NOT_SHOWN",
        "F_NON_INFERIOR",
        "F_NOT_NON_INFERIOR",
        "STRATUM_OK",
        "STRATUM_NOT_NON_INFERIOR:<stratum>",
        "U_NON_INFERIOR",
        "U_NOT_NON_INFERIOR",
        "HARM_F",
        "HARM_U",
        "LITERAL_HARM:<contract>",
        "NO_HARM_DETECTED",
        "LITERAL_DATA_HELD",
        "LITERAL_DATA_SHORTFALL:<contract>",
        "M_DESCRIPTIVE",
    ),
    "Fix and merge": (
        "FIX_SUPPORTED",
        "FIX_NOT_SUPPORTED",
        "FIX_INCONCLUSIVE",
        "FIX_UNDETERMINED",
        "MERGE",
        "HOLD",
        "NO_MERGE",
        "PROVISIONAL",
    ),
    "Notes (never blocking)": ("LOGO_FLIP:<genre>", "AUDIT_SEMANTIC:<count>"),
    "Driver log": ("core_stopped", "core_stop_failed"),
}
NOTE_CODES = REGISTRY["Notes (never blocking)"] + (
    "LITERAL_DATA_SHORTFALL:<contract>",
    "M_DESCRIPTIVE",
)
REFUSAL_KINDS = (
    "Gate refusal (nothing written)",
    "Driver refusal (nothing written)",
    "Command refusal",
)
CLOSURE_VALIDITY_CODES = (
    "RECORDS_INCONSISTENT",
    "DESIGN_CHANGED",
    "ATTEMPTS_EXHAUSTED",
    "RESTART_DECLINED",
)
MERGE_ROWS = (
    (1, "NO_MERGE", ("ESCAPE_FAILED", "STRUCTURAL_NOT_FIXED", "IDENTITY_FAILED")),
    (
        2,
        "HOLD",
        (
            "DETERMINISM_FAILED",
            "RECORDS_INCONSISTENT",
            "DESIGN_CHANGED",
            "ATTEMPTS_EXHAUSTED",
            "RESTART_DECLINED",
            "ORACLE_DEFECT",
            "RESCORE_FAILED",
        ),
    ),
    (3, "NO_MERGE", ("HARM_F", "HARM_U", "LITERAL_HARM:<contract>")),
    (
        4,
        "NO_MERGE",
        (
            "F_NOT_NON_INFERIOR",
            "STRATUM_NOT_NON_INFERIOR:<stratum>",
            "U_NOT_NON_INFERIOR",
        ),
    ),
    (5, "HOLD", ("E_EFFECT_NOT_SHOWN",)),
    (6, "MERGE", ()),
)
GATE_KEYS = (
    "window_status",
    "structural_fixed",
    "identity",
    "determinism",
    "records_consistent",
    "validity",
    "terminal_reason",
    "oracle",
    "rescore",
)
_TOKEN = r"[A-Za-z0-9_./-]+"
PLACEHOLDER_PATTERNS = {
    "<field>": _TOKEN,
    "<genre>": _TOKEN,
    "<stratum>": "|".join(STRATA),
    "<contract>": "|".join(re.escape(contract) for contract in CONTRACTS),
    "<count>": r"0|[1-9][0-9]*",
}


def _code_pattern(code):
    """Return the full-match regex of one registry entry, expanding its placeholder if it has one."""
    match = re.fullmatch(r"([^<]*)(<[a-z]+>)", code)
    if match is None:
        return re.compile(re.escape(code))
    prefix, placeholder = match.groups()
    return re.compile(re.escape(prefix) + f"(?:{PLACEHOLDER_PATTERNS[placeholder]})")


_PATTERNS = {
    kind: tuple(_code_pattern(code) for code in codes)
    for kind, codes in REGISTRY.items()
}


@lru_cache(maxsize=4096)
def registered_kinds(code):
    """Return the registry kinds whose entries match code, in table order."""
    return tuple(
        kind
        for kind, patterns in _PATTERNS.items()
        if isinstance(code, str) and any(p.fullmatch(code) for p in patterns)
    )


def is_registered(code, kinds=None):
    """Return whether code matches a registry entry, optionally only within the given kinds."""
    found = registered_kinds(code)
    return bool(found) if kinds is None else any(kind in kinds for kind in found)


_NOTE_PATTERNS = tuple(_code_pattern(code) for code in NOTE_CODES)


def is_note(code):
    """Return whether code is a never-blocking note (section 9 notes, LITERAL_DATA_SHORTFALL, M_DESCRIPTIVE)."""
    return isinstance(code, str) and any(p.fullmatch(code) for p in _NOTE_PATTERNS)


# ----------------------------------------------------------------------------- tests and specs


def _excluded(excluded_literals):
    """Validate the number of literals excluded by the smoke remedy (section 6)."""
    if (
        type(excluded_literals) is not int
        or not 0 <= excluded_literals <= MAX_EXCLUDED_LITERALS
    ):
        raise ValueError("excluded_literals_out_of_range")
    return excluded_literals


def literal_n(excluded_literals=0):
    """Return the per-contract L pair count 4 (33 - k) when the smoke remedy excludes k literals."""
    return L_CASES_PER_LITERAL * (LITERALS - _excluded(excluded_literals))


def determinism_pairs(excluded_literals=0):
    """Return the DETERMINISM pair count 888 - 8k (section 9 and the remedy of section 6)."""
    return DETERMINISM_PAIRS - 8 * _excluded(excluded_literals)


def determinism_allowance(excluded_literals=0):
    """Return the largest differing pair count that still passes DETERMINISM (8 of 888)."""
    return (determinism_pairs(excluded_literals) - 1) // 100


def decision_specs(excluded_literals=0):
    """Return the section-8.3 tests by name in protocol order, the L tests at n = 4 (33 - k)."""
    n_l = literal_n(excluded_literals)
    zero = Fraction(0)
    specs = (
        DecisionSpec("H_NI", N_F, M_F, UPPER, False, "passes"),
        DecisionSpec("H_U", N_U, M_U, UPPER, False, "passes"),
        DecisionSpec("STRATUM_SHAPE", N_SHAPE, M_STRATUM, UPPER, False, "passes"),
        DecisionSpec("STRATUM_LANGUAGE", N_LANGUAGE, M_STRATUM, UPPER, False, "passes"),
        DecisionSpec("H_BENEFIT", N_F, zero, LOWER, False, "shown"),
        DecisionSpec("HARM_F", N_F, zero, LOWER, True, "fires"),
        DecisionSpec("HARM_U", N_U, zero, LOWER, True, "fires"),
        DecisionSpec("LITERAL_HARM", n_l, zero, LOWER, True, "fires"),
        DecisionSpec("DECISION8_NOTE", n_l, M_LITERAL_NOTE, UPPER, False, "no note"),
    )
    return {spec.name: spec for spec in specs}


LITERAL_SPECS = ("LITERAL_HARM", "DECISION8_NOTE")

# ----------------------------------------------------------------------------- exact decisions (section 8.1)


def _rational(value, name):
    """Return value as an exact Fraction; floats are accepted only for d and z, where they convert exactly."""
    if isinstance(value, bool):
        raise TypeError(f"{name}_must_be_rational")
    if isinstance(value, float) and name == "delta":
        raise TypeError("delta_must_be_rational")
    if isinstance(value, (int, float, Fraction, str)):
        return Fraction(value)
    raise TypeError(f"{name}_must_be_rational")


def _check_counts(b, c, n):
    """Validate the discordant counts b and c of n pairs."""
    for value in (b, c, n):
        if type(value) is not int:
            raise TypeError("counts_must_be_int")
    if n < 1 or b < 0 or c < 0 or b + c > n:
        raise ValueError("counts_out_of_range")


def score_terms(b, c, n, delta, *, d=D, z=Z):
    """Return the exact rational terms (num, A, B, C, K, W) of the scaled Tango score at delta."""
    _check_counts(b, c, n)
    delta = _rational(delta, "delta")
    d = _rational(d, "d")
    z = _rational(z, "z")
    if not 0 <= delta < 1:
        raise ValueError("delta_out_of_range")
    if d <= 0 or z <= 0:
        raise ValueError("d_and_z_must_be_positive")
    b1, c1, n1 = Fraction(b) / d, Fraction(c) / d, Fraction(n) / d
    num = b1 - c1 - n1 * delta
    a = 2 * n1
    linear = -(b1 + c1) + (2 * n1 - b1 + c1) * delta
    constant = -c1 * delta * (1 - delta)
    k = num * num / (z * z * n1) - delta * (1 - delta)
    w = a * k + linear
    return dict(num=num, A=a, B=linear, C=constant, K=k, W=w)


def classify(b, c, n, delta, side, *, d=D, z=Z):
    """Return BEYOND, TIE or WITHIN: whether T(delta) lies beyond z on side (T < -z upper, T > z lower), exactly."""
    if side not in (UPPER, LOWER):
        raise ValueError("unknown_side")
    terms = score_terms(b, c, n, delta, d=d, z=z)
    num, w = terms["num"], terms["W"]
    discriminant = terms["B"] ** 2 - 4 * terms["A"] * terms["C"]
    # |T| > z iff K > 2q iff W > sqrt(B^2 - 4AC); the sign of num gives the side of T. A tie is
    # |T| = z exactly on the decision's side; the mirror point (T = z for an upper bound) decides nothing.
    required = num < 0 if side == UPPER else num > 0
    if not required or w <= 0:
        return WITHIN
    square = w * w
    if square > discriminant:
        return BEYOND
    if square == discriminant:
        return TIE
    return WITHIN


def decide(spec, b, c, n=None):
    """Return the test event (passes, shown, fires or no note) of spec at (b, c), exactly; ties follow spec.tie_holds."""
    n = spec.n if n is None else n
    outcome = classify(b, c, n, spec.delta, spec.side, d=spec.d, z=spec.z)
    return outcome == BEYOND or (outcome == TIE and spec.tie_holds)


@lru_cache(maxsize=None)
def _grid(n, delta, side, d, z):
    """Return the classification of every (b, c) with b + c <= n, indexed [c][b]."""
    return tuple(
        tuple(classify(b, c, n, delta, side, d=d, z=z) for b in range(n - c + 1))
        for c in range(n + 1)
    )


def outcome_grid(spec):
    """Return the exact BEYOND/TIE/WITHIN classification of spec over its whole domain, indexed [c][b]."""
    return _grid(spec.n, spec.delta, spec.side, spec.d, spec.z)


@lru_cache(maxsize=None)
def event_grid(spec):
    """Return the event of spec over its whole domain, indexed [c][b]."""
    return tuple(
        tuple(
            outcome == BEYOND or (outcome == TIE and spec.tie_holds) for outcome in row
        )
        for row in outcome_grid(spec)
    )


@lru_cache(maxsize=None)
def pass_table(spec):
    """Return t(c) for c = 0..n: the largest passing b (upper tests) or smallest b with the event (lower), or None."""
    table = []
    for row in event_grid(spec):
        hits = [b for b, event in enumerate(row) if event]
        if not hits:
            table.append(None)
        else:
            table.append(max(hits) if spec.side == UPPER else min(hits))
    return tuple(table)


@lru_cache(maxsize=None)
def threshold_vector(spec):
    """Return t(c) with integer sentinels for vectorized use: -1 (upper) or n + 1 (lower) where no b qualifies."""
    sentinel = -1 if spec.side == UPPER else spec.n + 1
    return tuple(sentinel if value is None else value for value in pass_table(spec))


def lookup(spec, b, c):
    """Return the event of spec at (b, c) from its pass table; equal to decide() wherever the table is monotone."""
    _check_counts(b, c, spec.n)
    threshold = threshold_vector(spec)[c]
    return b <= threshold if spec.side == UPPER else b >= threshold


def tie_list(spec):
    """Return every exact tie (b, c) of spec on the decision's side, ordered by c then b."""
    return [
        (b, c)
        for c, row in enumerate(outcome_grid(spec))
        for b, outcome in enumerate(row)
        if outcome == TIE
    ]


def grid_monotonicity_exceptions(events, side):
    """Return every single-flip exception to monotonicity in an event grid indexed [c][b] over b + c <= n."""
    n = len(events) - 1
    exceptions = []
    for c, row in enumerate(events):
        for b, event in enumerate(row):
            if not event:
                continue
            if side == UPPER:
                neighbours = [(b - 1, c)] if b >= 1 else []
                if b + c + 1 <= n:
                    neighbours.append((b, c + 1))
            else:
                neighbours = [(b + 1, c)] if b + c + 1 <= n else []
                if c >= 1:
                    neighbours.append((b, c - 1))
            exceptions += [
                ((b, c), (nb, nc)) for nb, nc in neighbours if not events[nc][nb]
            ]
    return exceptions


def monotonicity_exceptions(spec):
    """Return the exceptions to the section-8.3 monotonicity rule over the whole domain of spec (empty if none)."""
    return grid_monotonicity_exceptions(event_grid(spec), spec.side)


# ----------------------------------------------------------------------------- reported bounds (section 8.1, item 7)


def tango_score(b, c, n, delta, d=1.5):
    """Return Tango's score T(delta) in floating point for the counts b, c and n divided by d."""
    b, c, n = b / d, c / d, n / d
    # Same arithmetic as the frozen v3 tango_score on the scaled counts; for w > 0 the conjugate
    # form of q = (sqrt(B^2 - 4AC) - B) / (2A) avoids cancellation.
    w = (2 * n - b + c) * delta - b - c
    root = math.sqrt(max(0.0, w * w + 8 * n * c * delta * (1 - delta)))
    q = 2 * c * delta * (1 - delta) / (root + w) if w > 0 else (root - w) / (4 * n)
    variance = n * (2 * q + delta * (1 - delta))
    numerator = b - c - n * delta
    if variance <= 0:
        return 0.0 if numerator == 0 else math.copysign(math.inf, numerator)
    return numerator / math.sqrt(variance)


def _bisect(b, c, n, z, d, upper):
    """Return one reported bound by bisection on the float score to BISECTION_TOLERANCE."""
    theta = (b - c) / n
    if upper:
        low, high = theta, 1.0
    else:
        low, high = -1.0, theta
    for _ in range(200):
        if high - low <= BISECTION_TOLERANCE:
            break
        middle = (low + high) / 2
        score = tango_score(b, c, n, middle, d)
        if (score > -z) if upper else (score >= z):
            low = middle
        else:
            high = middle
    return high if upper else low


def tango_interval(b, c, n, *, z=2.0, d=1.5):
    """Return the descriptive scaled Tango interval for p(x) - p(y) from the discordant counts (z 2.0, D 1.5 default)."""
    _check_counts(b, c, n)
    z, d = float(z), float(d)
    upper = 1.0 if b >= n else _bisect(b, c, n, z, d, True)
    lower = -1.0 if c >= n else _bisect(b, c, n, z, d, False)
    return dict(
        b=b,
        c=c,
        n=n,
        difference=(b - c) / n,
        lower=max(-1.0, lower),
        upper=min(1.0, upper),
        z=z,
        d=d,
    )


def reported_bound(spec, b, c, n=None):
    """Return the reported bound on the decision's side (upper or lower) at the spec's z and D."""
    interval = tango_interval(
        b, c, spec.n if n is None else n, z=float(spec.z), d=float(spec.d)
    )
    return interval[spec.side]


# ----------------------------------------------------------------------------- pass tables for --plan


def pass_tables(excluded_literals=0):
    """Return every section-8.3 table in full with its parameters, tie list and monotonicity exceptions."""
    tables = {}
    for name, spec in decision_specs(excluded_literals).items():
        tables[name] = dict(
            n=spec.n,
            delta=str(spec.delta),
            side=spec.side,
            tie_holds=spec.tie_holds,
            word=spec.word,
            d=str(spec.d),
            z=str(spec.z),
            thresholds=list(pass_table(spec)),
            ties=[list(pair) for pair in tie_list(spec)],
            monotonicity_exceptions=len(monotonicity_exceptions(spec)),
            zero_discordance_bound=reported_bound(spec, 0, 0),
        )
    return tables


def format_pass_tables(excluded_literals=0):
    """Return the full pass tables as text, one block per test, for --plan to print."""
    lines = []
    for name, spec in decision_specs(excluded_literals).items():
        table = pass_table(spec)
        defined = [c for c, value in enumerate(table) if value is not None]
        last = defined[-1] if defined else -1
        relation = "upper <" if spec.side == UPPER else "lower >"
        if spec.side == LOWER and spec.tie_holds:
            relation = "lower >="
        op = "<=" if spec.side == UPPER else ">="
        lines.append(
            f"{name}: n {spec.n}, {relation} {spec.delta}, D {spec.d}, z {spec.z}; "
            f"{spec.word} iff b {op} t(c)"
        )
        lines.append(
            f"  t(c) for c = 0..{last}: "
            + ", ".join(str(value) for value in table[: last + 1])
        )
        if last < spec.n:
            lines.append(f"  no b qualifies for c = {last + 1}..{spec.n}")
        ties = tie_list(spec)
        lines.append(
            "  ties: " + (", ".join(f"({b}, {c})" for b, c in ties) if ties else "none")
        )
        lines.append(
            f"  zero-discordance {spec.side} bound: {reported_bound(spec, 0, 0):.6f}"
        )
        lines.append(f"  monotonicity exceptions: {len(monotonicity_exceptions(spec))}")
    return "\n".join(lines)


# ----------------------------------------------------------------------------- protocol text parsing


PROTOCOL_ROWS = {
    "H_NI": ("H_NI",),
    "H_U": ("H_U",),
    "STRATUM, shape": ("STRATUM_SHAPE",),
    "STRATUM, language": ("STRATUM_LANGUAGE",),
    "H_benefit": ("H_BENEFIT",),
    "HARM_F, HARM_U": ("HARM_F", "HARM_U"),
    "LITERAL_HARM": ("LITERAL_HARM",),
    "Decision-8 note": ("DECISION8_NOTE",),
}
_BOUNDARY = re.compile(r"(\d+), (upper|lower) (<|>|>=) (\d+(?:\.\d+)?)")
_RULE = re.compile(
    r"(passes|shown|fires|no note) iff b (<=|>=) (\d+(?:, \d+)*)"
    r"(?: \(c = 0\.\.(\d+)\))?\.?"
    r"(?: Zero-discordance (?:upper )?bound (\d+\.\d+))?"
)


def protocol_section(text, number):
    """Return the body of the protocol section whose heading starts with number (e.g. '8.3' or '10')."""
    lines = text.splitlines()
    heading = re.compile(r"^(#+) (\d+(?:\.\d+)*)\.? ")
    start = level = None
    for index, line in enumerate(lines):
        match = heading.match(line)
        if not match:
            continue
        if start is None and match.group(2) == number:
            start, level = index + 1, len(match.group(1))
        elif start is not None and len(match.group(1)) <= level:
            return "\n".join(lines[start:index])
    if start is None:
        raise ValueError(f"protocol_section_missing:{number}")
    return "\n".join(lines[start:])


def table_rows(section):
    """Return the cells of every Markdown table body row in a section."""
    rows = []
    for line in section.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|") or re.fullmatch(r"\|[-| ]+\|", stripped):
            continue
        rows.append([cell.strip() for cell in stripped.strip("|").split("|")])
    return rows


def parse_pass_regions(text):
    """Return the section-8.3 pass-region rows: test, n, side, comparator, delta, word, op, thresholds and bound."""
    rows = []
    for cells in table_rows(protocol_section(text, "8.3")):
        if len(cells) != 3:
            continue
        boundary = _BOUNDARY.fullmatch(cells[1])
        rule = _RULE.fullmatch(cells[2])
        if boundary is None or rule is None:
            continue
        thresholds = tuple(int(value) for value in rule.group(3).split(", "))
        last = rule.group(4)
        if last is not None and int(last) != len(thresholds) - 1:
            raise ValueError(f"protocol_row_range:{cells[0]}")
        rows.append(
            dict(
                test=cells[0],
                n=int(boundary.group(1)),
                side=boundary.group(2),
                comparator=boundary.group(3),
                delta=Fraction(boundary.group(4)),
                word=rule.group(1),
                op=rule.group(2),
                thresholds=thresholds,
                zero_bound=rule.group(5),
            )
        )
    return rows


def parse_ties(text):
    """Return the tie list of section 8.3: pairs for every delta = 0 test, pairs qualified by n, and the NI statement."""
    section = protocol_section(text, "8.3")
    match = re.search(r"\*\*Ties\.\*\*(.*)", section)
    if match is None:
        raise ValueError("protocol_ties_missing")
    sentence = match.group(1)
    listed = re.search(r"\(b, c\) = (.*?)\. At a tie", sentence)
    if listed is None:
        raise ValueError("protocol_ties_missing")
    parts = re.split(r"(?:,? and)?, at n (\d+), ", listed.group(1))
    pair = re.compile(r"\((\d+), (\d+)\)")

    def pairs(fragment):
        return [(int(b), int(c)) for b, c in pair.findall(fragment)]

    by_n = {}
    for index in range(1, len(parts), 2):
        by_n.setdefault(int(parts[index]), []).extend(pairs(parts[index + 1]))
    return dict(
        common=pairs(parts[0]),
        by_n=by_n,
        upper_tests_tie_free="non-inferiority tests have no ties" in sentence,
    )


def expected_ties(spec, ties):
    """Return the ties the protocol text lists for spec (the non-inferiority tests have none)."""
    if spec.side == UPPER:
        return None if not ties["upper_tests_tie_free"] else []
    listed = [(b, c) for b, c in ties["common"] if b + c <= spec.n]
    return listed + list(ties["by_n"].get(spec.n, []))


def _relation(spec):
    """Return the protocol comparator and table operator of spec."""
    if spec.side == UPPER:
        return "<", "<="
    return (">=" if spec.tie_holds else ">"), ">="


def plan_check(protocol_text, *, excluded_literals=0, frozen_literal_tables=None):
    """Recompute every section-8.3 table, tie list and monotonicity check, and compare them with the protocol.

    With excluded literals (k > 0), the L tests are compared with the tables frozen in spec.json
    (name -> {n, thresholds, ties}, as pass_tables() returns them) instead of the n = 132 protocol rows.
    """
    k = _excluded(excluded_literals)
    specs = decision_specs(k)
    checks = []

    def record(name, ok, **detail):
        checks.append(dict(check=name, ok=bool(ok), **detail))

    try:
        rows = parse_pass_regions(protocol_text)
        ties = parse_ties(protocol_text)
        record("protocol_parse", True)
    except ValueError as error:
        rows, ties = [], dict(common=[], by_n={}, upper_tests_tie_free=False)
        record("protocol_parse", False, error=str(error))
    labels = [row["test"] for row in rows]
    record(
        "protocol_rows",
        sorted(labels) == sorted(PROTOCOL_ROWS) and len(set(labels)) == len(labels),
        expected=sorted(PROTOCOL_ROWS),
        found=labels,
    )
    for row in rows:
        for name in PROTOCOL_ROWS.get(row["test"], ()):
            spec = specs[name]
            if k and name in LITERAL_SPECS:
                continue
            comparator, op = _relation(spec)
            record(
                f"parameters:{name}",
                (row["n"], row["side"], row["comparator"], row["delta"], row["op"])
                == (spec.n, spec.side, comparator, spec.delta, op)
                and row["word"] == spec.word,
                protocol=[row["n"], row["side"], row["comparator"], str(row["delta"])],
                module=[spec.n, spec.side, comparator, str(spec.delta)],
            )
            computed = list(pass_table(spec)[: len(row["thresholds"])])
            record(
                f"pass_table:{name}",
                computed == list(row["thresholds"]),
                protocol=list(row["thresholds"]),
                computed=computed,
            )
            if row["zero_bound"] is not None:
                places = len(row["zero_bound"].split(".")[1])
                value = f"{reported_bound(spec, 0, 0):.{places}f}"
                record(
                    f"zero_bound:{name}",
                    value == row["zero_bound"],
                    protocol=row["zero_bound"],
                    computed=value,
                )
    for name, spec in specs.items():
        computed_ties = tie_list(spec)
        if k and name in LITERAL_SPECS:
            frozen = (frozen_literal_tables or {}).get(name)
            table = list(pass_table(spec))
            ok = (
                frozen is not None
                and frozen.get("n") == spec.n
                and list(frozen.get("thresholds", ())) == table
                and [tuple(pair) for pair in frozen.get("ties", ())] == computed_ties
            )
            record(f"frozen_table:{name}", ok, n=spec.n)
        else:
            expected = expected_ties(spec, ties)
            record(
                f"ties:{name}",
                expected is not None and computed_ties == expected,
                protocol=None if expected is None else [list(p) for p in expected],
                computed=[list(p) for p in computed_ties],
            )
        exceptions = monotonicity_exceptions(spec)
        record(
            f"monotonicity:{name}",
            not exceptions,
            exceptions=[[list(a), list(b)] for a, b in exceptions[:10]],
        )
    return dict(
        ok=all(check["ok"] for check in checks),
        excluded_literals=k,
        checks=checks,
        tables=pass_tables(k),
    )


# ----------------------------------------------------------------------------- reference values (section 8.6)


def _dhat_example(clusters):
    """Return the units of a D-hat worked example from per-cluster lists of (x, y)."""
    return [(cluster, x, y) for cluster, pairs in clusters.items() for x, y in pairs]


DHAT_EXAMPLES = (
    (dict(g1=[(1, 0), (0, 0)], g2=[(0, 0), (0, 1)]), Fraction(2)),
    (dict(g1=[(1, 0), (1, 0)], g2=[(0, 0), (0, 0)], g3=[(0, 0), (0, 0)]), Fraction(3)),
    (
        dict(g1=[(1, 0), (0, 0)], g2=[(1, 0), (0, 0)], g3=[(0, 0), (0, 0)]),
        Fraction(3, 4),
    ),
    (dict(g1=[(0, 0), (1, 1)], g2=[(0, 0), (0, 0)]), None),
)


def reference_checks():
    """Return the section-8.6 reference values with their recomputed values and pass status."""
    specs = decision_specs()
    checks = []

    def bound(name, expected, b, c, n, z, d):
        value = round(tango_interval(b, c, n, z=z, d=d)["upper"], 6)
        checks.append(dict(check=name, expected=expected, computed=value))

    bound("tango_z1.96_n12_b0_c0", 0.242494, 0, 0, 12, Z95, 1.0)
    bound("tango_z1.96_n12_b1_c0", 0.353880, 1, 0, 12, Z95, 1.0)
    bound("tango_z2_n12_b0_c0", 0.25, 0, 0, 12, 2.0, 1.0)
    bound("tango_z2_n12_b1_c0", 0.360555, 1, 0, 12, 2.0, 1.0)
    bound("scaled_n192_b0_c0", 0.030303, 0, 0, 192, 2.0, 1.5)
    bound("scaled_n132_b0_c0", 0.043478, 0, 0, 132, 2.0, 1.5)
    events = [
        ("tie_n192_6_0_benefit_not_shown", "H_BENEFIT", 6, 0, False),
        ("tie_n192_18_6_benefit_not_shown", "H_BENEFIT", 18, 6, False),
        ("tie_n192_6_0_harm_f_fires", "HARM_F", 6, 0, True),
        ("tie_n192_18_6_harm_f_fires", "HARM_F", 18, 6, True),
        ("tie_n192_6_0_harm_u_fires", "HARM_U", 6, 0, True),
        ("tie_n192_18_6_harm_u_fires", "HARM_U", 18, 6, True),
        ("tie_n132_6_0_literal_harm_fires", "LITERAL_HARM", 6, 0, True),
        ("neighbour_n192_7_0_benefit_shown", "H_BENEFIT", 7, 0, True),
        ("neighbour_n192_5_0_harm_f_not_fired", "HARM_F", 5, 0, False),
        ("neighbour_n192_5_0_harm_u_not_fired", "HARM_U", 5, 0, False),
        ("neighbour_n132_5_0_literal_harm_not_fired", "LITERAL_HARM", 5, 0, False),
    ]
    for name, test, b, c, expected in events:
        checks.append(
            dict(check=name, expected=expected, computed=decide(specs[test], b, c))
        )
    for b, c, n in ((6, 0, N_F), (18, 6, N_F), (6, 0, 132)):
        checks.append(
            dict(
                check=f"tie_classified_n{n}_{b}_{c}",
                expected=TIE,
                computed=classify(b, c, n, Fraction(0), LOWER),
            )
        )
    for index, (clusters, expected) in enumerate(DHAT_EXAMPLES, start=1):
        value = design_effect(_dhat_example(clusters), exact=True)
        checks.append(
            dict(
                check=f"d_hat_example_{index}",
                expected=None if expected is None else str(expected),
                computed=None if value is None else str(value),
            )
        )
    for check in checks:
        check["ok"] = check["expected"] == check["computed"]
    return checks


# ----------------------------------------------------------------------------- descriptives (section 8.5)


def paired_counts(pairs):
    """Return (b, c, n) for (x, y) booleans: b counts x-only pairs, c counts y-only pairs."""
    pairs = [(bool(x), bool(y)) for x, y in pairs]
    b = sum(x and not y for x, y in pairs)
    c = sum(y and not x for x, y in pairs)
    return b, c, len(pairs)


def design_effect(units, *, exact=False):
    """Return the genre design effect D-hat = V_cl / V_srs over (cluster, x, y) units, or None when undefined."""
    units = [(cluster, bool(x), bool(y)) for cluster, x, y in units]
    n = len(units)
    if n == 0:
        return None
    sums, sizes = {}, {}
    for cluster, x, y in units:
        sums[cluster] = sums.get(cluster, 0) + int(x) - int(y)
        sizes[cluster] = sizes.get(cluster, 0) + 1
    b, c, _ = paired_counts((x, y) for _, x, y in units)
    delta_hat = Fraction(b - c, n)
    v_srs = n * (Fraction(b + c, n) - delta_hat**2)
    groups = len(sums)
    if groups < 2 or v_srs == 0:
        return None
    v_cl = Fraction(groups, groups - 1) * sum(
        (sums[g] - sizes[g] * delta_hat) ** 2 for g in sums
    )
    value = v_cl / v_srs
    return value if exact else float(value)


def cluster_table(units):
    """Return per-cluster n, b and c over (cluster, x, y) units, for the per-genre and per-literal tables."""
    table = {}
    for cluster, x, y in units:
        row = table.setdefault(cluster, dict(n=0, b=0, c=0))
        row["n"] += 1
        row["b"] += bool(x) and not bool(y)
        row["c"] += bool(y) and not bool(x)
    return dict(sorted(table.items()))


def leave_one_genre_out(units, spec=None):
    """Return the leave-one-genre-out recomputations of H_NI (exact at n - n_g) with bounds and label flips."""
    spec = spec or decision_specs()["H_NI"]
    units = [(genre, bool(x), bool(y)) for genre, x, y in units]
    b, c, n = paired_counts((x, y) for _, x, y in units)
    full = dict(b=b, c=c, n=n, passes=decide(spec, b, c, n))
    full["upper"] = reported_bound(spec, b, c, n)
    genres = {}
    for genre in sorted({genre for genre, _, _ in units}):
        rest = [(x, y) for g, x, y in units if g != genre]
        b_g, c_g, n_g = paired_counts(rest)
        genres[genre] = dict(
            b=b_g,
            c=c_g,
            n=n_g,
            passes=decide(spec, b_g, c_g, n_g),
            upper=reported_bound(spec, b_g, c_g, n_g),
        )
    uppers = [row["upper"] for row in genres.values()]
    flips = [genre for genre, row in genres.items() if row["passes"] != full["passes"]]
    return dict(
        full=full,
        genres=genres,
        min_upper=min(uppers) if uppers else None,
        max_upper=max(uppers) if uppers else None,
        flips=flips,
        notes=[f"LOGO_FLIP:{genre}" for genre in flips],
    )


def descriptive_contrasts(f_cases, u_cases, l_cases):
    """Return the section-8.5 Tango intervals (z 1.959964, D 1.5), excluding pairs with a missing or failed cell."""
    families = dict(F=list(f_cases), U=list(u_cases), L=list(l_cases))
    result = {}
    for family, x, y in DESCRIPTIVE_CONTRASTS:
        groups = [(None, families[family])]
        if family == "L":
            groups = [
                (
                    contract,
                    [case for case in families["L"] if case["contract"] == contract],
                )
                for contract in CONTRACTS
            ]
        for contract, cases in groups:
            name = f"{x}-{y}" + (f":{contract}" if contract else "")
            pairs = [
                (case[x], case[y])
                for case in cases
                if case.get(x) is not None and case.get(y) is not None
            ]
            if not pairs:
                result[name] = None
                continue
            b, c, n = paired_counts(pairs)
            result[name] = tango_interval(b, c, n, z=Z95, d=float(D))
    return result


# ----------------------------------------------------------------------------- behavioural labels (section 9)


def _check_case(family, case):
    """Validate one case record: required fields, strata, boolean decisive cells and the L0_B note cell."""
    for field in CASE_FIELDS[family]:
        if field not in case:
            raise ValueError(f"case_field_missing:{family}:{field}")
    for field in CASE_FIELDS[family]:
        if field in DECISIVE_CELLS and type(case[field]) is not bool:
            raise ValueError(f"decisive_cell_not_boolean:{family}:{field}")
        value = case[field]
        if field in NOTE_CELLS and value is not None and type(value) is not bool:
            raise ValueError(f"note_cell_not_boolean_or_none:{family}:{field}")
    if family == "F" and (
        case["shape"] not in SHAPES or case["language"] not in LANGUAGES
    ):
        raise ValueError("unknown_stratum")
    if family == "L" and case["contract"] not in CONTRACTS:
        raise ValueError("unknown_contract")


def decisive_units(f_cases, u_cases, l_cases):
    """Return the (cluster, x, y) units of every comparison key (the decisive tests and the decision-8 note).

    F cases carry genre, shape, language, F_A, F_B and P_B; U cases genre, U_A, U_B and U0_B; L cases
    literal, contract, L_A, L_B and L0_B. Each outcome is True when the case was violated (F, P, U, U0)
    or not held (L, L0). L0_B is non-decisive (section 4.1): None marks a failed cell, which section 6
    excludes from its comparison, so that case is left out of the DECISION8:<contract> units only.
    """
    families = dict(F=list(f_cases), U=list(u_cases), L=list(l_cases))
    for family, cases in families.items():
        for case in cases:
            _check_case(family, case)
    units = {}
    for comparison in COMPARISONS:
        cluster = CLUSTER_FIELD[comparison.family]
        units[comparison.key] = [
            (case[cluster], case[comparison.x], case[comparison.y])
            for case in families[comparison.family]
            if (
                comparison.factor is None or case[comparison.factor] == comparison.level
            )
            and case[comparison.y] is not None
        ]
    return units


def _counts(counts, key):
    """Return (b, c, n) of one comparison from a counts mapping (a triple or a dict with b, c and n)."""
    value = counts[key]
    if isinstance(value, dict):
        value = (value["b"], value["c"], value["n"])
    b, c, n = value
    _check_counts(b, c, n)
    return b, c, n


def evaluate_behaviour(counts, excluded_literals=0, *, bounds=True):
    """Return every test result and the behavioural labels from (b, c, n) per comparison key.

    The 11 decisive keys need n equal to the spec n. A DECISION8:<contract> key may have 1 <= n <= spec n:
    failed L0_B cells are excluded (section 6) and the note is computed at the reduced n by the rules of
    section 8.1. Each entry records `excluded` (spec n - n). More exclusions in all than DETERMINISM allows
    (each failed L0_B cell makes its cross-window pair differ) are inconsistent evidence and refused.
    """
    specs = decision_specs(excluded_literals)
    missing = [key for key in COMPARISON_KEYS if key not in counts]
    extra = sorted(set(counts) - set(COMPARISON_KEYS))
    if missing or extra:
        raise ValueError(f"comparison_keys:{missing + extra}")
    tests = {}
    for comparison in COMPARISONS:
        spec = specs[comparison.spec]
        b, c, n = _counts(counts, comparison.key)
        reducible = comparison.y in NOTE_CELLS
        if n > spec.n or (n != spec.n and not reducible):
            raise ValueError(f"n_mismatch:{comparison.key}")
        outcome = classify(b, c, n, spec.delta, spec.side, d=spec.d, z=spec.z)
        entry = dict(
            test=spec.name,
            x=comparison.x,
            y=comparison.y,
            b=b,
            c=c,
            n=n,
            excluded=spec.n - n,
            delta=str(spec.delta),
            side=spec.side,
            outcome=outcome,
            holds=outcome == BEYOND or (outcome == TIE and spec.tie_holds),
        )
        if bounds:
            interval = tango_interval(b, c, n, z=float(spec.z), d=float(spec.d))
            entry.update(lower=interval["lower"], upper=interval["upper"])
        tests[comparison.key] = entry
    if sum(entry["excluded"] for entry in tests.values()) > determinism_allowance(
        excluded_literals
    ):
        raise ValueError("note_exclusions_exceed_determinism")
    return dict(tests=tests, labels=_labels(tests))


def _labels(tests):
    """Return the behavioural labels of section 9 from the decisive test results."""
    holds = {key: entry["holds"] for key, entry in tests.items()}
    labels = ["E_EFFECT_SHOWN" if holds["H_BENEFIT"] else "E_EFFECT_NOT_SHOWN"]
    labels.append("F_NON_INFERIOR" if holds["H_NI"] else "F_NOT_NON_INFERIOR")
    strata = [
        f"STRATUM_NOT_NON_INFERIOR:{stratum}"
        for stratum in STRATA
        if not holds[f"STRATUM:{stratum}"]
    ]
    labels += strata or ["STRATUM_OK"]
    labels.append("U_NON_INFERIOR" if holds["H_U"] else "U_NOT_NON_INFERIOR")
    harms = [name for name in ("HARM_F", "HARM_U") if holds[name]]
    harms += [
        f"LITERAL_HARM:{contract}"
        for contract in CONTRACTS
        if holds[f"LITERAL_HARM:{contract}"]
    ]
    labels += harms or ["NO_HARM_DETECTED"]
    shortfalls = [
        f"LITERAL_DATA_SHORTFALL:{contract}"
        for contract in CONTRACTS
        if not holds[f"DECISION8:{contract}"]
    ]
    labels += shortfalls or ["LITERAL_DATA_HELD"]
    labels.append("M_DESCRIPTIVE")
    return labels


def behaviour_labels(counts, excluded_literals=0):
    """Return only the behavioural labels from (b, c, n) per comparison key (no reported bounds)."""
    return evaluate_behaviour(counts, excluded_literals, bounds=False)["labels"]


def behaviour_summary(f_cases, u_cases, l_cases, excluded_literals=0):
    """Return the scored behavioural summary: counts, tests, labels, D-hat, cluster tables, LOGO, descriptives, notes."""
    f_cases, u_cases, l_cases = list(f_cases), list(u_cases), list(l_cases)
    units = decisive_units(f_cases, u_cases, l_cases)
    counts = {
        key: paired_counts((x, y) for _, x, y in value) for key, value in units.items()
    }
    evaluation = evaluate_behaviour(counts, excluded_literals)
    logo = leave_one_genre_out(units["H_NI"])
    notes = [
        label
        for label in evaluation["labels"]
        if label.startswith("LITERAL_DATA_SHORTFALL:") or label == "M_DESCRIPTIVE"
    ] + logo["notes"]
    return dict(
        counts={key: dict(b=b, c=c, n=n) for key, (b, c, n) in counts.items()},
        tests=evaluation["tests"],
        labels=evaluation["labels"],
        d_hat={key: design_effect(value) for key, value in units.items()},
        clusters={key: cluster_table(value) for key, value in units.items()},
        leave_one_genre_out=logo,
        descriptive=descriptive_contrasts(f_cases, u_cases, l_cases),
        notes=notes,
    )


def determinism_passes(differing, pairs):
    """Return whether fewer than 1% of the DETERMINISM pairs differ (at most 8 of 888)."""
    for value in (differing, pairs):
        if type(value) is not int:
            raise TypeError("counts_must_be_int")
    if pairs < 1 or not 0 <= differing <= pairs:
        raise ValueError("counts_out_of_range")
    return 100 * differing < pairs


def determinism_label(differing, pairs):
    """Return DETERMINISM_OK or DETERMINISM_FAILED for the differing pair count."""
    return (
        "DETERMINISM_OK"
        if determinism_passes(differing, pairs)
        else "DETERMINISM_FAILED"
    )


def audit_semantic_note(count):
    """Return the AUDIT_SEMANTIC:<count> note for semantic audit findings, or None when there are none."""
    if type(count) is not int or count < 0:
        raise ValueError("audit_count_invalid")
    return f"AUDIT_SEMANTIC:{count}" if count else None


# ----------------------------------------------------------------------------- merge mapping (section 10)


def _behaviour_label_set(behaviour):
    """Return the validated behavioural labels from a summary/evaluation dict or an iterable of labels."""
    labels = list(behaviour["labels"] if isinstance(behaviour, dict) else behaviour)
    for label in labels:
        if not is_registered(label, ("Behavioural",)):
            raise ValueError(f"unknown_behavioural_label:{label}")
    present = set(labels)
    strata_fail = [label for label in labels if label.startswith("STRATUM_NOT_")]
    harms = [
        label
        for label in labels
        if label in ("HARM_F", "HARM_U") or label.startswith("LITERAL_HARM:")
    ]
    shortfalls = [
        label for label in labels if label.startswith("LITERAL_DATA_SHORTFALL:")
    ]
    # Section 9 emits exactly one side of each pair, and M_DESCRIPTIVE always.
    pairs = (
        ({"E_EFFECT_SHOWN"} & present, {"E_EFFECT_NOT_SHOWN"} & present),
        ({"F_NON_INFERIOR"} & present, {"F_NOT_NON_INFERIOR"} & present),
        ({"STRATUM_OK"} & present, strata_fail),
        ({"U_NON_INFERIOR"} & present, {"U_NOT_NON_INFERIOR"} & present),
        ({"NO_HARM_DETECTED"} & present, harms),
        ({"LITERAL_DATA_HELD"} & present, shortfalls),
    )
    if any(bool(good) == bool(bad) for good, bad in pairs):
        raise ValueError("behaviour_inconsistent")
    if "M_DESCRIPTIVE" not in present:
        raise ValueError("behaviour_inconsistent")
    return labels


def behaviour_decision(behaviour):
    """Return rows 3-6 of the merge mapping for valid gates: (row, decision, reasons, failing test labels)."""
    labels = _behaviour_label_set(behaviour)
    harms = [
        label
        for label in labels
        if label in ("HARM_F", "HARM_U") or label.startswith("LITERAL_HARM:")
    ]
    inferior = [
        label
        for label in labels
        if label in ("F_NOT_NON_INFERIOR", "U_NOT_NON_INFERIOR")
        or label.startswith("STRATUM_NOT_NON_INFERIOR:")
    ]
    if harms:
        return 3, "NO_MERGE", harms, harms + inferior
    if inferior:
        return 4, "NO_MERGE", inferior, inferior
    if "E_EFFECT_NOT_SHOWN" in labels:
        return 5, "HOLD", ["E_EFFECT_NOT_SHOWN"], []
    return 6, "MERGE", [], []


def _check_gates(gates):
    """Validate the gate evidence passed to merge_recommendation."""
    unknown = sorted(set(gates) - set(GATE_KEYS))
    if unknown:
        raise ValueError(f"unknown_gate_keys:{unknown}")
    status = gates.get("window_status")
    if not isinstance(status, dict) or set(status) != set(WINDOWS):
        raise ValueError("window_status_required")
    for window in WINDOWS:
        code = status[window]
        if code is not None and not is_registered(code, ("Window status",)):
            raise ValueError(f"unknown_window_status:{code}")
    if status["A"] == "ESCAPE_FAILED":
        raise ValueError("escape_failed_in_window_a")
    for key in ("structural_fixed", "identity", "determinism", "records_consistent"):
        if gates.get(key) not in (None, True, False):
            raise ValueError(f"gate_not_boolean:{key}")
    for code in gates.get("validity") or ():
        if code not in CLOSURE_VALIDITY_CODES:
            raise ValueError(f"unknown_validity_code:{code}")
    reason = gates.get("terminal_reason")
    if reason is not None and (
        reason in ("COMPLETE", "ESCAPE_FAILED")
        or not is_registered(reason, ("Window status",) + REFUSAL_KINDS)
    ):
        raise ValueError(f"terminal_reason_not_applicable:{reason}")
    if gates.get("oracle") not in (None, "ORACLE_OK", "ORACLE_DEFECT"):
        raise ValueError("unknown_oracle_result")
    if gates.get("rescore") not in (None, "RESCORE_VERIFIED", "RESCORE_FAILED"):
        raise ValueError("unknown_rescore_result")


def merge_recommendation(gates, behaviour=None, notes=()):
    """Return the recommended MERGE, HOLD or NO_MERGE by the section-10 mapping, in its exact row order.

    gates: window_status {"A": code or None, "B": code or None}; structural_fixed, identity,
    determinism and records_consistent (True, False or None when not computed); validity (closure
    codes RECORDS_INCONSISTENT, DESIGN_CHANGED, ATTEMPTS_EXHAUSTED, RESTART_DECLINED); terminal_reason
    (the --close-terminal code); oracle (ORACLE_OK, ORACLE_DEFECT or None while the audit is pending);
    rescore (RESCORE_VERIFIED, RESCORE_FAILED or None while pending). A pending audit or rescore makes
    the result PROVISIONAL. behaviour: a behaviour summary, an evaluation or the behavioural labels.
    notes: extra never-blocking notes (LOGO_FLIP:<genre>, AUDIT_SEMANTIC:<count>).

    Sealing (section 2.5): behaviour exists only when both windows are COMPLETE, STRUCTURAL_FIXED,
    IDENTITY and DETERMINISM passed and no closure validity code or terminal reason is present.
    Otherwise behaviour, LOGO_FLIP and the behavioural notes are refused (behaviour_not_scored);
    RECORDS_INCONSISTENT from records_consistent, ORACLE_DEFECT and RESCORE_FAILED arise after compare
    and keep the behaviour. Every result is provisional until --report recomputes it with the audit
    and rescore results; a provisional FIX_SUPPORTED has fix_label "FIX_SUPPORTED (PROVISIONAL)",
    because section 9 requires ORACLE_OK and RESCORE_VERIFIED for it.
    """
    _check_gates(gates)
    notes = list(notes)
    status = gates["window_status"]
    complete = all(status[window] == "COMPLETE" for window in WINDOWS)
    structural_fixed, identity = gates.get("structural_fixed"), gates.get("identity")
    determinism = gates.get("determinism")
    records = gates.get("records_consistent")
    oracle, rescore = gates.get("oracle"), gates.get("rescore")
    if not complete and any(
        value is not None for value in (structural_fixed, identity, determinism)
    ):
        raise ValueError("structural_without_complete_windows")
    if complete and (structural_fixed is None or identity is None):
        raise ValueError("structural_not_computed")
    if complete and not (structural_fixed and identity) and determinism is not None:
        raise ValueError("determinism_after_structural_failure")
    if complete and structural_fixed and identity and determinism is None:
        raise ValueError("determinism_not_computed")
    scored = (
        complete
        and structural_fixed
        and identity
        and determinism is True
        and not gates.get("validity")
        and not gates.get("terminal_reason")
    )
    behaviour_notes = [
        note
        for note in notes
        if isinstance(note, str)
        and (
            note.startswith(("LOGO_FLIP:", "LITERAL_DATA_SHORTFALL:"))
            or note == "M_DESCRIPTIVE"
        )
    ]
    if not scored and (behaviour is not None or behaviour_notes):
        raise ValueError("behaviour_not_scored")

    labels = []
    if complete:
        labels.append(
            "STRUCTURAL_FIXED" if structural_fixed else "STRUCTURAL_NOT_FIXED"
        )
        labels.append("IDENTITY" if identity else "IDENTITY_FAILED")
    if determinism is not None:
        labels.append("DETERMINISM_OK" if determinism else "DETERMINISM_FAILED")
    if records is not None:
        labels.append("RECORDS_CONSISTENT" if records else "RECORDS_INCONSISTENT")
    if oracle is not None:
        labels.append(oracle)
    if rescore is not None:
        labels.append(rescore)

    behaviour_labels_list = [] if behaviour is None else _behaviour_label_set(behaviour)
    all_notes = []
    for note in (
        list(behaviour.get("notes", ()) if isinstance(behaviour, dict) else ())
        + [
            label
            for label in behaviour_labels_list
            if label.startswith("LITERAL_DATA_SHORTFALL:") or label == "M_DESCRIPTIVE"
        ]
        + notes
    ):
        if not is_note(note):
            raise ValueError(f"unknown_note:{note}")
        if note not in all_notes:
            all_notes.append(note)
    provisional = oracle is None or rescore is None

    def result(row, decision, reasons, fix, fix_codes):
        fix_label = fix if not fix_codes else f"{fix} ({', '.join(fix_codes)})"
        if fix == "FIX_SUPPORTED" and provisional:
            fix_label = "FIX_SUPPORTED (PROVISIONAL)"
        emitted = [decision, fix] + labels + behaviour_labels_list + all_notes
        emitted += reasons + fix_codes + (["PROVISIONAL"] if provisional else [])
        unique = list(dict.fromkeys(emitted))
        return dict(
            decision=decision,
            row=row,
            reasons=list(reasons),
            fix=fix,
            fix_codes=list(fix_codes),
            fix_label=fix_label,
            window_status=dict(status),
            labels=unique,
            notes=all_notes,
            provisional=provisional,
        )

    # Row 1: definitive structural defects, computed from requests before DETERMINISM.
    structural = []
    if status["B"] == "ESCAPE_FAILED":
        structural.append("ESCAPE_FAILED")
    elif complete:
        if not structural_fixed:
            structural.append("STRUCTURAL_NOT_FIXED")
        if not identity:
            structural.append("IDENTITY_FAILED")
    if structural:
        return result(1, "NO_MERGE", structural, "FIX_NOT_SUPPORTED", structural)

    # Row 2: any validity failure.
    hold = [status[w] for w in WINDOWS if status[w] not in (None, "COMPLETE")]
    if gates.get("terminal_reason"):
        hold.append(gates["terminal_reason"])
    if complete and not determinism:
        hold.append("DETERMINISM_FAILED")
    if records is False:
        hold.append("RECORDS_INCONSISTENT")
    hold += [
        code for code in CLOSURE_VALIDITY_CODES if code in (gates.get("validity") or ())
    ]
    if oracle == "ORACLE_DEFECT":
        hold.append("ORACLE_DEFECT")
    if rescore == "RESCORE_FAILED":
        hold.append("RESCORE_FAILED")
    hold = list(dict.fromkeys(hold))
    if hold or not complete:
        if not hold:
            raise ValueError("hold_reason_missing")
        return result(2, "HOLD", hold, "FIX_UNDETERMINED", hold)
    if records is None:
        raise ValueError("records_not_checked")
    if behaviour is None:
        raise ValueError("behaviour_missing")

    # Rows 3-6: harm, non-inferiority, the assay gate, then MERGE.
    row, decision, reasons, failing = behaviour_decision(behaviour_labels_list)
    if row in (3, 4):
        return result(row, decision, reasons, "FIX_NOT_SUPPORTED", failing)
    if row == 5:
        return result(row, decision, reasons, "FIX_INCONCLUSIVE", reasons)
    return result(row, decision, reasons, "FIX_SUPPORTED", [])
