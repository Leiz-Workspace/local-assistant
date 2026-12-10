"""The local "System One" decision layer of an O2 turn (ADR-211, P5.1): pure logic only.

The LLM (CORE) still reasons, plans and picks the concrete action; this module only turns
precomputed signals into one typed ``Decision`` about which capability group step 0 may be
offered and whether a file the turn carries is being edited, overwritten or converted. It
does no I/O, calls no model and reads no environment: the runtime
(``apps/harness/decision_runtime.py``) encodes the text and passes vectors in.

Signals are combined in the fixed, pre-registered order of ADR-211 §5: guards, regex facts,
source facts, kNN over the exemplar bank, the structural file-op rule (§6), then the LLM
router only for uncertain turns. Everything the regex heuristics offer stays offered (OR),
except the narrow structural withdrawal of creation tools under a source file op (§6.1).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace

import numpy as np

from src.application.services.capability_router import (
    ROUTE_DOCUMENT_PREFIX,
    ROUTE_IMAGE,
    ROUTE_NONE,
    ROUTE_SKILL_PREFIX,
    MAX_SKILL_ROUTES,
    Route,
    audit_group,
)

GROUP_LABELS = (
    "none",
    "image",
    "document:docx",
    "document:xlsx",
    "document:md",
    "document:csv",
    "document:pdf",
    "document:pptx",
    "compute",
    "memory",
    "convert",
    "edit_docx",
)
FILE_LABELS = ("none", "create", "convert", "edit", "overwrite")
SOURCE_FILE_OPS = frozenset({"convert", "edit", "overwrite"})
STAGES = ("regex", "knn", "skill", "router", "rule")
STATES = ("off", "loading", "ready", "unavailable")
UNAVAILABLE_REASONS = (
    "config_invalid",
    "bank_sha_mismatch",
    "artifact_mismatch",
    "memory_low",
    "import_failed",
    "load_failed",
)
SOURCE_KINDS = ("kept", "inline", "artifact")
DECISION_SECONDS = 0.25
MAX_DECISION_TOKENS = 128
HEAD_TOKENS = 64
TAIL_TOKENS = 64
DELTA_UNCERTAIN = 0.15
SKILL_DELTA_UNCERTAIN = 0.03
MAX_SOURCES = 8
MAX_SKILL_CARDS = MAX_SKILL_ROUTES
SKILL_CARD_CACHE = 128
NEAR_DUPLICATE_COSINE = 0.92
NEAR_DUPLICATE_JACCARD = 0.6
NEAR_DUPLICATE_MIN_WORDS = 4
MEMORY_FLOOR_BYTES = 1536 * 1024**2
RSS_BUDGET_MIB = 600
DECISION_P95_SECONDS = 0.05

# Exemplar bank and configuration contract (ADR-211 §7.1, interfaces §6-§7).
BANK_SCHEMA = 1
BANK_KEYS = frozenset({"schema", "version", "group_labels", "file_labels", "items"})
ITEM_KEYS = frozenset({"id", "lang", "text", "group", "file", "source", "tags"})
ITEM_ID = re.compile(r"^(vi|en)-[0-9]{4}$")
ITEM_LANGS = frozenset({"vi", "en"})
ITEM_TAGS = frozenset({"hard_negative", "unaccented", "short", "long"})
ITEM_TEXT_MIN = 3
ITEM_TEXT_MAX = 300
MAX_BANK_ITEMS = 4000
MODEL_IDS = frozenset({"e5-small-int8", "e5-base-int8"})
GRID_K = frozenset({5, 10, 15})
GRID_TEMPERATURE = frozenset({0.01, 0.02, 0.05})
CONFIG_KEYS = frozenset(
    {
        "schema",
        "version",
        "model",
        "bank",
        "knn",
        "group",
        "file",
        "skill",
        "uncertain",
        "cross_encoder",
        "calibration",
    }
)
SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")


class DecisionConfigError(ValueError):
    """A decision.json or exemplars.json that breaks the contract; carries a finite code."""

    def __init__(self, code: str = "config_invalid"):
        self.code = code if code in UNAVAILABLE_REASONS else "config_invalid"
        # The message is the code only: never a text, path or exemplar.
        super().__init__(self.code)


@dataclass(frozen=True, slots=True)
class SourceFact:
    """One file the turn carries: its lowercased suffix without the dot and its kind."""

    suffix: str
    kind: str


@dataclass(frozen=True, slots=True)
class RegexFacts:
    """The production heuristics of this turn, computed by the unchanged functions."""

    requested_create: frozenset = frozenset()
    code: bool = False
    memory: bool = False
    arithmetic: bool = False
    transform_kind: str | None = None
    transform_targets: frozenset = frozenset()
    overwrite: bool = False
    deliberate: bool = False
    short_reply: bool = False


@dataclass(frozen=True, slots=True)
class DecisionInput:
    """Everything the decision needs about one turn; never a file name or id."""

    text: str
    sources: tuple = ()
    groups: tuple = (ROUTE_NONE,)
    skill_cards: tuple = ()
    convert_targets: frozenset = frozenset()
    regex: RegexFacts = RegexFacts()


@dataclass(frozen=True, slots=True)
class HeadResult:
    """The winning label of one head with its score and margin over the runner-up."""

    label: str
    score: float
    margin: float
    second: str
    accepted: bool
    uncertain: bool


@dataclass(frozen=True, slots=True)
class Thresholds:
    k: int
    temperature: float
    group_accept: float
    group_margin: float
    file_accept: float
    file_margin: float
    skill_accept: float
    skill_margin: float


@dataclass(frozen=True, slots=True)
class DecisionConfig:
    schema: int
    version: str
    model_id: str
    max_tokens: int
    threads: int
    bank_path: str
    bank_sha256: str
    thresholds: Thresholds
    cross_encoder: bool
    sha256: str


@dataclass(frozen=True, slots=True)
class Exemplar:
    id: str
    lang: str
    text: str
    group: str
    file: str | None
    source: bool
    tags: tuple = ()


@dataclass(frozen=True, slots=True)
class ExemplarBank:
    version: str
    items: tuple
    sha256: str


@dataclass(frozen=True, slots=True)
class Decision:
    """The typed record the host maps onto the registry inputs (ADR-211 §4.1)."""

    group: str = ROUTE_NONE
    file_op: str = "none"
    targets: frozenset = frozenset()
    withheld_create: frozenset = frozenset()
    deliberate: bool = False
    confidence: float = 0.0
    margin: float = 0.0
    stage: str = "regex"
    uncertain: bool = False
    router_consulted: bool = False
    bank_sha256: str = ""

    def route(self) -> Route | None:
        """Route(group, deliberate) for capability_router.widen; None when it adds nothing."""
        if self.group == ROUTE_NONE and not self.deliberate:
            return None
        return Route(self.group, self.deliberate)


# ---------------------------------------------------------------------------------------
# Text helpers


HOST_OPEN = "[Host:"


def user_words(text: str) -> str:
    """Strip trailing [Host: ...] blocks the host appends to the user's message.

    A block is "[Host:" up to the closing "]" with no other bracket inside, at the end of
    the text after trailing whitespace. Linear in the text length: each step only looks
    back to the last "[Host:" (a backtracking regex was quadratic on long inputs).
    """
    if not isinstance(text, str):
        return ""
    end = len(text.rstrip())
    while end and text[end - 1] == "]":
        start = text.rfind(HOST_OPEN, 0, end)
        if start < 0:
            break
        body = start + len(HOST_OPEN)
        if text.find("[", body, end - 1) >= 0 or text.find("]", body, end - 1) >= 0:
            break
        end = start
        while end and text[end - 1].isspace():
            end -= 1
    return text[:end].strip()


def _fold(text: str) -> str:
    from src.application.services.transform_intent import fold

    return fold(text)


_B = r"(?<![\w.])"
_E = r"(?![\w])"
# ADR-211 §6.2, on folded text (no marks, đ -> d): exactly the enumerated phrases. Two
# deliberate narrowings for precision: "save (it) over" needs a following determiner (not
# "save over 30%"), and a bare "in place" needs an edit verb nearby (IN_PLACE_VERB) and no
# keep/leave verb ("keep the original in place" is the opposite request).
OVERWRITE_PHRASES = (
    "ghi de",
    "luu de",
    "thay the (?:file|tep|ban) (?:goc|nguon|cu|nay|dinh kem)",
    "cap nhat (?:thang|truc tiep) vao (?:file|tep)",
    "sua truc tiep (?:tren|trong) (?:file|tep)",
    # The inflections of the one verb "overwrite".
    "overwrite|overwrites|overwriting|overwritten",
    "replace the (?:original|source|existing|attached) (?:file|document)",
    "save (?:it )?over (?:the|it|this|my)",
    "write (?:it )?back to the (?:file|original)",
    "update the (?:attached|original|source) file (?:directly|in place)",
)
OVERWRITE = re.compile(
    _B
    + r"(?:(?P<in_place>in[ -]place(?! of))|"
    + "|".join(f"(?:{phrase})" for phrase in OVERWRITE_PHRASES)
    + r")"
    + _E
)
# A negation just before the phrase, in the same clause, cancels it ("đừng ghi đè file
# gốc", "do not overwrite the source"). Folded "dung" also spells "dùng" (use); the guard
# keeps precision, so that rare reading is given up.
OVERWRITE_NEGATION = re.compile(
    _B + r"(?:dung|khong|chang|don'?t|don’t|do not|does not|doesn'?t|doesn’t|never|not|"
    r"without|avoid|no need to|instead of|rather than|must not|shouldn'?t|shouldn’t)"
    + _E
)
IN_PLACE_VERB = re.compile(
    _B + r"(?:(?:edit|fix|correct|convert|format|sort)(?:s|ed|ing)?|"
    r"(?:change|update|save|replace)[sd]?|changing|updating|saving|replacing|"
    r"modify|modifies|modified|modifying|apply|applies|applied|applying|"
    r"rewrite|rewrites|rewrote|rewritten|rewriting|write|writes|wrote|written|writing|"
    r"formatted|formatting)" + _E
)
IN_PLACE_KEEP = re.compile(
    _B
    + r"(?:keep|keeps|keeping|kept|leave|leaves|leaving|left|stay|stays|remain|remains)"
    + _E
)
CLAUSE_BREAK = re.compile(r"[,.;:!?()]|" + _B + r"(?:but|nhung|ma)" + _E)
NEGATION_WORDS = 4
IN_PLACE_WORDS = 6
DELIBERATE = re.compile(
    _B + r"(?:suy nghi ky|nghi ky|can nhac ky|phan tich ky|phan tich sau|tung buoc mot|"
    r"think carefully|think hard|think it through|step by step|step-by-step|in depth|"
    r"in-depth|take your time)" + _E
)


def overwrite_intent(text: str) -> bool:
    """True when the message asks to overwrite or replace a file in place (ADR-211 §6.2).

    High precision, low recall (kNN covers recall). Definition and how-to questions are
    answered, not acted on, so they return False. The function never reads a source;
    §6.1 already requires the turn to carry one.
    """
    from src.application.services.transform_intent import HOW_TO

    if not isinstance(text, str) or not text.strip():
        return False
    folded = _fold(user_words(text))
    if HOW_TO.search(folded):
        return False
    return any(_overwrite_match(folded, match) for match in OVERWRITE.finditer(folded))


def _clause_before(folded: str, start: int, words: int) -> str:
    """The last ``words`` words before ``start`` in the same clause (bounded look-back)."""
    low = max(0, start - 32 * words)
    window = folded[low:start]
    if low and not folded[low - 1].isspace():
        # Drop the cut first word: "cannot" must not leave a "not".
        window = window.split(" ", 1)[1] if " " in window else ""
    breaks = list(CLAUSE_BREAK.finditer(window))
    if breaks:
        window = window[breaks[-1].end() :]
    return " ".join(window.split()[-words:])


def _overwrite_match(folded: str, match) -> bool:
    """One OVERWRITE match that is neither negated nor a keep/idiomatic "in place"."""
    if OVERWRITE_NEGATION.search(_clause_before(folded, match.start(), NEGATION_WORDS)):
        return False
    if match.group("in_place") is None:
        return True
    before = _clause_before(folded, match.start(), IN_PLACE_WORDS)
    return bool(IN_PLACE_VERB.search(before)) and not IN_PLACE_KEEP.search(before)


def deliberate_intent(text: str) -> bool:
    """True when the message asks to think carefully; only raises the answer preset (R12)."""
    if not isinstance(text, str) or not text.strip():
        return False
    return DELIBERATE.search(_fold(user_words(text))) is not None


def heuristics_sha256() -> str:
    """SHA-256 of the new regex heuristics (overwrite and deliberate patterns and guards).

    Recorded in the calibration report and in every p51 run's metadata, so a change to a
    heuristic after the P51H registration shows up in the result files (ADR-211 §13.6).
    """
    record = {
        "overwrite": OVERWRITE.pattern,
        "negation": OVERWRITE_NEGATION.pattern,
        "in_place_verb": IN_PLACE_VERB.pattern,
        "in_place_keep": IN_PLACE_KEEP.pattern,
        "clause_break": CLAUSE_BREAK.pattern,
        "windows": [NEGATION_WORDS, IN_PLACE_WORDS],
        "deliberate": DELIBERATE.pattern,
        "host_open": HOST_OPEN,
    }
    return hashlib.sha256(_canonical(record)).hexdigest()


def short_reply(text: str) -> bool:
    """True for a short agreeing reply ("Có, làm đi"): its meaning is in the previous turn."""
    from src.application.services import creation_intent

    if not isinstance(text, str) or not text.strip():
        return False
    return creation_intent._agrees(creation_intent._normalize(user_words(text)))


# ---------------------------------------------------------------------------------------
# Bank and configuration


def _canonical(value) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def bank_sha256(bank: dict) -> str:
    """sha256 of json.dumps(bank, ensure_ascii=False, sort_keys=True, separators=(",", ":"))."""
    return hashlib.sha256(_canonical(bank)).hexdigest()


def config_sha256(config: dict) -> str:
    """The same canonical digest over a parsed decision.json."""
    return hashlib.sha256(_canonical(config)).hexdigest()


def _parse(raw: bytes):
    try:
        if isinstance(raw, (bytes, bytearray)):
            raw = bytes(raw).decode("utf-8")
        return json.loads(raw)
    except (UnicodeDecodeError, ValueError, TypeError):
        raise DecisionConfigError("config_invalid") from None


def _exemplar(item) -> Exemplar:
    if not isinstance(item, dict) or set(item) != ITEM_KEYS:
        raise DecisionConfigError("config_invalid")
    identifier, lang, text = item["id"], item["lang"], item["text"]
    group, file, source, tags = (
        item["group"],
        item["file"],
        item["source"],
        item["tags"],
    )
    if (
        not isinstance(identifier, str)
        or not ITEM_ID.match(identifier)
        or lang not in ITEM_LANGS
        or not identifier.startswith(lang + "-")
        or not isinstance(text, str)
        or not ITEM_TEXT_MIN <= len(text) <= ITEM_TEXT_MAX
        or "[Host:" in text
        or "http://" in text
        or "https://" in text
        or group not in GROUP_LABELS
        or not isinstance(source, bool)
        or (source and file not in FILE_LABELS)
        or (not source and file is not None)
        or not isinstance(tags, list)
        or not all(isinstance(tag, str) and tag in ITEM_TAGS for tag in tags)
    ):
        raise DecisionConfigError("config_invalid")
    return Exemplar(identifier, lang, text, group, file, source, tuple(tags))


def load_bank(raw: bytes) -> ExemplarBank:
    """Parse and validate exemplars.json (interfaces §7); DecisionConfigError on any defect."""
    bank = _parse(raw)
    if (
        not isinstance(bank, dict)
        or set(bank) != BANK_KEYS
        or bank["schema"] != BANK_SCHEMA
        or not isinstance(bank["version"], str)
        or not bank["version"]
        or bank["group_labels"] != list(GROUP_LABELS)
        or bank["file_labels"] != list(FILE_LABELS)
        or not isinstance(bank["items"], list)
        or not bank["items"]
        or len(bank["items"]) > MAX_BANK_ITEMS
    ):
        raise DecisionConfigError("config_invalid")
    items = tuple(_exemplar(item) for item in bank["items"])
    if len({item.id for item in items}) != len(items):
        raise DecisionConfigError("config_invalid")
    return ExemplarBank(bank["version"], items, bank_sha256(bank))


def _unit(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DecisionConfigError("config_invalid")
    value = float(value)
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise DecisionConfigError("config_invalid")
    return value


def _keys(value, keys):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise DecisionConfigError("config_invalid")
    return value


def load_config(raw: bytes) -> DecisionConfig:
    """Parse and validate decision.json (interfaces §6); DecisionConfigError on any defect."""
    config = _parse(raw)
    if not isinstance(config, dict) or set(config) != CONFIG_KEYS:
        raise DecisionConfigError("config_invalid")
    model = _keys(config["model"], ("id", "profile", "max_tokens", "threads"))
    bank = _keys(config["bank"], ("path", "sha256"))
    knn = _keys(config["knn"], ("k", "temperature"))
    heads = {
        name: _keys(config[name], ("accept", "margin"))
        for name in ("group", "file", "skill")
    }
    uncertain = _keys(config["uncertain"], ("delta", "skill_delta"))
    cross = _keys(config["cross_encoder"], ("enabled",))
    calibration = _keys(
        config["calibration"], ("date", "sets", "report", "result_sha256")
    )
    threads = model["threads"]
    if (
        config["schema"] != 1
        or not isinstance(config["version"], str)
        or not config["version"]
        or model["id"] not in MODEL_IDS
        or model["profile"] != "configs/embedding-candidates.json"
        or model["max_tokens"] != MAX_DECISION_TOKENS
        or isinstance(threads, bool)
        or not isinstance(threads, int)
        or not 1 <= threads <= 4
        or not isinstance(bank["path"], str)
        or not bank["path"].startswith("configs/decision/")
        or ".." in bank["path"]
        or not isinstance(bank["sha256"], str)
        or not SHA256_HEX.match(bank["sha256"])
        or knn["k"] not in GRID_K
        or isinstance(knn["k"], bool)
        or knn["temperature"] not in GRID_TEMPERATURE
        or uncertain["delta"] != DELTA_UNCERTAIN
        or uncertain["skill_delta"] != SKILL_DELTA_UNCERTAIN
        or cross["enabled"] is not False
        or not isinstance(calibration["sets"], list)
    ):
        raise DecisionConfigError("config_invalid")
    thresholds = Thresholds(
        k=int(knn["k"]),
        temperature=float(knn["temperature"]),
        group_accept=_unit(heads["group"]["accept"]),
        group_margin=_unit(heads["group"]["margin"]),
        file_accept=_unit(heads["file"]["accept"]),
        file_margin=_unit(heads["file"]["margin"]),
        skill_accept=_unit(heads["skill"]["accept"]),
        skill_margin=_unit(heads["skill"]["margin"]),
    )
    return DecisionConfig(
        schema=1,
        version=config["version"],
        model_id=model["id"],
        max_tokens=MAX_DECISION_TOKENS,
        threads=threads,
        bank_path=bank["path"],
        bank_sha256=bank["sha256"],
        thresholds=thresholds,
        cross_encoder=False,
        sha256=config_sha256(config),
    )


# ---------------------------------------------------------------------------------------
# Encoding helpers and heads


def truncate_ids(ids: list[int], max_tokens: int = MAX_DECISION_TOKENS) -> list[int]:
    """Keep all ids when short, else the first HEAD_TOKENS and the last TAIL_TOKENS."""
    ids = list(ids)
    if len(ids) <= max_tokens:
        return ids
    head = max_tokens * HEAD_TOKENS // (HEAD_TOKENS + TAIL_TOKENS)
    tail = max_tokens - head
    return ids[:head] + ids[len(ids) - tail :]


def _ranked(
    scores: Mapping[str, float], order: Sequence[str]
) -> list[tuple[str, float]]:
    """Labels by score, ties broken by their first appearance among the nearest exemplars."""
    position = {label: index for index, label in enumerate(order)}
    return sorted(
        scores.items(), key=lambda item: (-item[1], position.get(item[0], len(order)))
    )


def knn_head(
    query,
    vectors,
    labels,
    allowed,
    *,
    k,
    temperature,
    accept,
    margin,
    delta=DELTA_UNCERTAIN,
) -> HeadResult:
    """Weighted kNN vote (ADR-211 §5 [3]); labels outside ``allowed`` count as "none".

    ``score(c)`` is the share of exp((cos - 1) / T) weights of the k nearest exemplars
    labelled c. A label is accepted at ``score >= accept`` and ``margin >= margin``.
    ``uncertain`` marks the best label other than "none" inside [accept - delta, accept), or
    above ``accept`` without the margin, when it was not accepted.
    """
    vectors = np.asarray(vectors, dtype=np.float32)
    if vectors.ndim != 2 or vectors.shape[0] == 0 or len(labels) != vectors.shape[0]:
        return HeadResult(ROUTE_NONE, 0.0, 0.0, "", False, False)
    query = np.asarray(query, dtype=np.float32).reshape(-1)
    cosines = vectors @ query
    count = min(int(k), cosines.shape[0])
    # Stable: equal cosines keep bank order.
    nearest = np.argsort(-cosines, kind="stable")[:count]
    weights = np.exp((cosines[nearest].astype(np.float64) - 1.0) / float(temperature))
    total = float(weights.sum())
    allowed = set(allowed)
    scores: dict[str, float] = {}
    order: list[str] = []
    for index, weight in zip(nearest, weights):
        label = labels[int(index)]
        label = label if label in allowed else ROUTE_NONE
        if label not in scores:
            order.append(label)
            scores[label] = 0.0
        scores[label] += float(weight)
    if total <= 0.0 or not math.isfinite(total):
        return HeadResult(ROUTE_NONE, 0.0, 0.0, "", False, False)
    scores = {label: value / total for label, value in scores.items()}
    ranked = _ranked(scores, order)
    top, score = ranked[0]
    second, runner = ranked[1] if len(ranked) > 1 else ("", 0.0)
    gap = score - runner
    accepted = score >= accept and gap >= margin
    uncertain = False
    best = next(((lab, val) for lab, val in ranked if lab != ROUTE_NONE), None)
    if best is not None and not (accepted and top != ROUTE_NONE):
        label, value = best
        others = max((val for lab, val in ranked if lab != label), default=0.0)
        uncertain = (accept - delta <= value < accept) or (
            value >= accept and value - others < margin
        )
    return HeadResult(top, round(score, 6), round(gap, 6), second, accepted, uncertain)


def skill_head(
    query,
    card_vectors,
    names,
    *,
    accept,
    margin,
    delta=SKILL_DELTA_UNCERTAIN,
) -> HeadResult | None:
    """Cosine to skill cards (ADR-211 §5 [3s]); None without cards.

    ``cos(top1) - cos(top2) >= margin`` needs a runner-up: a lone card is never accepted
    by this head (margin 0.0), only marked uncertain from ``accept - delta`` up, so arm h
    asks the router and arm e leaves the choice to the model's own skill.load.
    """
    if card_vectors is None or not len(names):
        return None
    card_vectors = np.asarray(card_vectors, dtype=np.float32)
    if card_vectors.ndim != 2 or card_vectors.shape[0] != len(names):
        return None
    query = np.asarray(query, dtype=np.float32).reshape(-1)
    cosines = card_vectors @ query
    order = np.argsort(-cosines, kind="stable")
    top = float(cosines[order[0]])
    if len(order) < 2:
        return HeadResult(
            names[int(order[0])], round(top, 6), 0.0, "", False, top >= accept - delta
        )
    gap = top - float(cosines[order[1]])
    accepted = top >= accept and gap >= margin
    uncertain = not accepted and (
        (accept - delta <= top < accept) or (top >= accept and gap < margin)
    )
    return HeadResult(
        names[int(order[0])],
        round(top, 6),
        round(gap, 6),
        names[int(order[1])],
        accepted,
        uncertain,
    )


def run_heads(
    query,
    inp: DecisionInput,
    *,
    group_vectors,
    group_labels,
    file_vectors,
    file_labels,
    card_vectors,
    card_names,
    thresholds: Thresholds,
):
    """Return the (group, file, skill) heads of one encoded turn (ADR-211 §5 [3], [3s]).

    The file head runs only when the turn carries a source, the skill head only for cards
    whose "skill:<name>" group is in the turn's enum (callers pass them filtered).
    """
    group = knn_head(
        query,
        group_vectors,
        group_labels,
        set(inp.groups) & set(GROUP_LABELS),
        k=thresholds.k,
        temperature=thresholds.temperature,
        accept=thresholds.group_accept,
        margin=thresholds.group_margin,
    )
    file = None
    if inp.sources:
        file = knn_head(
            query,
            file_vectors,
            file_labels,
            FILE_LABELS,
            k=thresholds.k,
            temperature=thresholds.temperature,
            accept=thresholds.file_accept,
            margin=thresholds.file_margin,
        )
    skill = skill_head(
        query,
        card_vectors,
        tuple(card_names),
        accept=thresholds.skill_accept,
        margin=thresholds.skill_margin,
    )
    return group, file, skill


def skill_cards_in(inp: DecisionInput) -> tuple[tuple[str, str], ...]:
    """The turn's skill cards whose group is in its enum, at most MAX_SKILL_CARDS."""
    groups = set(inp.groups)
    cards = [
        (name, description)
        for name, description in inp.skill_cards
        if isinstance(name, str) and name and ROUTE_SKILL_PREFIX + name in groups
    ]
    return tuple(cards[:MAX_SKILL_CARDS])


def card_text(name: str, description: str) -> str:
    """The skill card a skill head compares with: name + ": " + escaped description."""
    return f"{name}: {description}"


# ---------------------------------------------------------------------------------------
# Structural rule and combination


TARGET_WORD = re.compile(_B + r"(pdf|docx|doc|word|xlsx|excel|csv|md|markdown)" + _E)


def convert_targets_in(text: str, allowed: frozenset[str]) -> frozenset[str]:
    """Target format words of the message, read after a conversion verb when there is one,
    intersected with the allowed targets of the turn's sources (CONVERT_PAIRS)."""
    from src.application.services.transform_intent import CONVERT_VERB, TARGET_WORDS

    if not isinstance(text, str) or not text.strip():
        return frozenset()
    folded = _fold(user_words(text))
    verb = CONVERT_VERB.search(folded)
    start = verb.end() if verb is not None else 0
    found = frozenset(
        TARGET_WORDS[match.group(1)] for match in TARGET_WORD.finditer(folded, start)
    )
    return found & frozenset(allowed)


def withheld_for(
    file_op: str,
    targets: frozenset[str],
    regex: RegexFacts,
    create_tools: Mapping[str, str],
) -> frozenset[str]:
    """ADR-211 §6.1: convert -> create tools of the target kinds; edit/overwrite -> every
    requested create tool; anything else -> frozenset()."""
    if file_op == "convert":
        return frozenset(
            name for name, command in create_tools.items() if command in targets
        )
    if file_op in {"edit", "overwrite"}:
        return frozenset(
            name for name in regex.requested_create or () if name in create_tools
        )
    return frozenset()


def creation_group(group: str) -> bool:
    """True for a group that creates a new file: image or document:<kind>."""
    return group == ROUTE_IMAGE or group.startswith(ROUTE_DOCUMENT_PREFIX)


def _rule_group(file_op: str, allowed: Collection[str]) -> str:
    if file_op == "convert" and "convert" in allowed:
        return "convert"
    if file_op == "edit" and "edit_docx" in allowed:
        return "edit_docx"
    return ROUTE_NONE


def _file_op_of_group(group: str) -> str | None:
    return {"convert": "convert", "edit_docx": "edit"}.get(group)


def decide(
    inp: DecisionInput,
    *,
    group: HeadResult | None,
    file: HeadResult | None,
    skill: HeadResult | None,
    bank_sha256: str,
    create_tools: Mapping[str, str],
) -> Decision:
    """Combine the signals in the fixed order of ADR-211 §5 [4]-[6] and §6.1."""
    regex = inp.regex
    has_source = bool(inp.sources)
    allowed = set(inp.groups)
    deliberate = bool(regex.deliberate)
    if regex.short_reply:
        # [0]: the meaning of a short agreement is in the previous turn; no kNN.
        return Decision(deliberate=deliberate, stage="regex", bank_sha256=bank_sha256)
    file_op, targets = "none", frozenset()
    confidence, margin = 0.0, 0.0
    if has_source:
        if regex.overwrite:
            file_op, confidence, margin = "overwrite", 1.0, 1.0
        elif regex.transform_kind in {"convert", "edit"}:
            file_op, confidence, margin = regex.transform_kind, 1.0, 1.0
            targets = frozenset(regex.transform_targets or ())
        elif file is not None and file.accepted:
            file_op, confidence, margin = file.label, file.score, file.margin
            if file_op == "convert":
                targets = convert_targets_in(inp.text, inp.convert_targets)
    if has_source and file_op in SOURCE_FILE_OPS:
        # [4] and §6.1: the rule sets the group; never image or document:*.
        return Decision(
            group=_rule_group(file_op, allowed),
            file_op=file_op,
            targets=targets if file_op == "convert" else frozenset(),
            withheld_create=withheld_for(file_op, targets, regex, create_tools),
            deliberate=deliberate,
            confidence=confidence,
            margin=margin,
            stage="rule",
            bank_sha256=bank_sha256,
        )
    chosen, stage = ROUTE_NONE, "knn" if group is not None else "regex"
    if group is not None:
        confidence, margin = group.score, group.margin
    if (
        group is not None
        and group.accepted
        and group.label != ROUTE_NONE
        and group.label in allowed
    ):
        chosen = group.label
        implied = _file_op_of_group(chosen)
        if implied is not None:
            if not has_source:
                chosen = ROUTE_NONE
            else:
                # A kNN convert/edit group decides the file op like the router does (§6.3).
                targets = (
                    convert_targets_in(inp.text, inp.convert_targets)
                    if implied == "convert"
                    else frozenset()
                )
                return Decision(
                    group=chosen,
                    file_op=implied,
                    targets=targets,
                    withheld_create=withheld_for(implied, targets, regex, create_tools),
                    deliberate=deliberate,
                    confidence=group.score,
                    margin=group.margin,
                    stage="knn",
                    bank_sha256=bank_sha256,
                )
    elif (
        skill is not None
        and skill.accepted
        and ROUTE_SKILL_PREFIX + skill.label in allowed
    ):
        chosen, stage = ROUTE_SKILL_PREFIX + skill.label, "skill"
        confidence, margin = skill.score, skill.margin
    uncertain = chosen == ROUTE_NONE and (
        (group is not None and group.uncertain)
        or (skill is not None and skill.uncertain)
    )
    if creation_group(chosen) and file_op == "none":
        file_op = "create"
    if not has_source and not creation_group(chosen):
        file_op = "none"
    return Decision(
        group=chosen,
        file_op=file_op,
        targets=frozenset(),
        withheld_create=frozenset(),
        deliberate=deliberate,
        confidence=confidence,
        margin=margin,
        stage=stage,
        uncertain=uncertain,
        bank_sha256=bank_sha256,
    )


def apply_router(
    decision: Decision,
    route: Route | None,
    inp: DecisionInput,
    create_tools: Mapping[str, str],
) -> Decision:
    """ADR-211 §5 [7] and §6.3: drop image/document:* routes under a source file op.

    A failed router (None) keeps the kNN decision. A convert/edit_docx route on a turn with
    a source and no decided file op decides it, with ``withheld_create`` as in §6.1.
    """
    consulted = replace(decision, router_consulted=True)
    if route is None:
        return consulted
    has_source = bool(inp.sources)
    deliberate = decision.deliberate or bool(route.deliberate)
    group = route.group if route.group in set(inp.groups) else ROUTE_NONE
    if has_source and decision.file_op in SOURCE_FILE_OPS:
        # The file op was decided before the router was asked: the rule keeps its group,
        # and a creation route is dropped (stage "rule").
        return replace(
            consulted,
            group=ROUTE_NONE if creation_group(decision.group) else decision.group,
            deliberate=deliberate,
            stage="rule" if creation_group(group) else decision.stage,
        )
    implied = _file_op_of_group(group)
    if implied is not None:
        if not has_source:
            return replace(
                consulted, group=ROUTE_NONE, deliberate=deliberate, stage="router"
            )
        targets = (
            convert_targets_in(inp.text, inp.convert_targets)
            if implied == "convert"
            else frozenset()
        )
        return replace(
            consulted,
            group=group,
            file_op=implied,
            targets=targets,
            withheld_create=withheld_for(implied, targets, inp.regex, create_tools),
            deliberate=deliberate,
            stage="router",
        )
    file_op = decision.file_op
    if creation_group(group):
        file_op = "create" if file_op in {"none", "create"} else file_op
    elif not has_source:
        file_op = "none"
    return replace(
        consulted,
        group=group,
        file_op=file_op,
        withheld_create=frozenset() if not has_source else decision.withheld_create,
        deliberate=deliberate,
        stage="router",
    )


def audit_fields(
    decision: Decision | None, *, state: str, ms: int, sources: int
) -> dict:
    """Closed agent_decision record: no text, names, ids or vectors (skill as name digest)."""
    if decision is None:
        group, skill = "none", None
    else:
        group, skill = audit_group(Route(decision.group))
    return {
        "state": state if state in STATES else "unavailable",
        "stage": decision.stage if decision is not None else "none",
        "group": group,
        "skill": skill,
        "file_op": decision.file_op if decision is not None else "none",
        "withheld": len(decision.withheld_create) if decision is not None else 0,
        "uncertain": int(bool(decision and decision.uncertain)),
        "router": int(bool(decision and decision.router_consulted)),
        "sources": int(sources),
        "ms": int(ms),
    }
