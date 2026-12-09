"""Detect, on the host, a request to convert or edit a file the turn already carries (ADR-210 §9.2).

Pure and deterministic. ``transform_intent`` reads only the user's own latest message and the
turn's validated transform sources (``routes.turn_transform_sources``). With zero sources it
always returns None, which is the structural guard for decision-byte identity: a turn without
a kept source file can never offer file.convert or doc.edit_docx (R10).

Anything ambiguous asks for nothing: a missed request costs one rephrase, while a transform
the user did not ask for writes an unrequested file (ADR-203 §13.1). The model still decides
whether to call the offered tool.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from src.application.services.office_plan_contract import CONVERT_PAIRS

# Allowlisted conversion pairs (office_plan_contract.CONVERT_PAIRS) read as data.
CONVERT_SOURCE_SUFFIXES = frozenset(source for source, _ in CONVERT_PAIRS)
CONVERT_TARGETS = frozenset(target for _, target in CONVERT_PAIRS)
# doc.edit_docx edits Word documents only.
EDIT_SOURCE_SUFFIX = "docx"
TRANSFORM_SOURCE_SUFFIXES = CONVERT_SOURCE_SUFFIXES | {EDIT_SOURCE_SUFFIX}
# Target format words a conversion request may name (a subset of these, §9.2). md is a
# target word but not an allowlisted conversion target: such a request is still recognised,
# so the registry can decide that no pair allows it.
TARGET_WORDS = {
    "pdf": "pdf",
    "docx": "docx",
    "doc": "docx",
    "word": "docx",
    "xlsx": "xlsx",
    "excel": "xlsx",
    "csv": "csv",
    "md": "md",
    "markdown": "md",
}
MAX_SOURCES = 8


@dataclass(frozen=True)
class TransformIntent:
    """One recognised transform request.

    ``kind`` is "convert" or "edit". ``targets`` are the requested target formats (for an
    edit, the docx the copy is written as). ``claims_create_kinds`` are the creation kinds
    (tool_registry.CREATE_TOOLS values) the same words would otherwise ask for, so the
    registry can withhold them when it offers the transform tool.
    """

    kind: str
    targets: frozenset = frozenset()
    claims_create_kinds: frozenset = frozenset()


@dataclass(frozen=True)
class TransformTools:
    """Which transform tools can run on this turn: the flag is on and the tool reported ready."""

    convert: bool = False
    edit: bool = False

    @property
    def any(self):
        """True when at least one transform tool is ready."""
        return self.convert or self.edit


def fold(text):
    """Lowercase text without Vietnamese marks or extra spaces (đ becomes d)."""
    decomposed = unicodedata.normalize("NFD", str(text).casefold())
    stripped = "".join(c for c in decomposed if unicodedata.category(c) != "Mn")
    return " ".join(stripped.replace("đ", "d").split())


def convert_targets(suffix):
    """Return the allowlisted conversion targets of one source suffix."""
    return frozenset(target for source, target in CONVERT_PAIRS if source == suffix)


B = r"(?<![\w.])"
E = r"(?![\w])"
CONVERT_VERB = re.compile(
    B + r"(?:chuyen(?: doi)?|doi|bien|convert|xuat|export|luu|save|turn)" + E
)
CONNECTOR = r"(?:sang|thanh|qua|ra|to|into|as)"
FORMAT = r"(?:pdf|docx|doc|word|xlsx|excel|csv|md|markdown)"
TARGET = re.compile(
    B
    + CONNECTOR
    + r" (?:(?:dinh dang|dang|kieu|file|tep|tap tin|ban|mot|a|an|the|format|type) )*\.?("
    + FORMAT
    + r")"
    + E
)
EDIT_VERB = re.compile(
    B + r"(?:sua(?: lai| doi)?|chinh(?: sua| lai)?|thay(?: the| doi)?|doi|cap nhat|"
    r"edit|fix|revise|replace|correct|update|change|rewrite|proofread)" + E
)
# A reference to a file the turn carries.
ATTACHED = re.compile(
    B + r"(?:dinh kem|attached|attachment|uploaded|vua gui|da gui|gui len|tai len)" + E
)
FILE_NOUN = (
    r"(?:file|tep|tap tin|tai lieu|van ban|document|doc|docx|word|ban word|bang tinh|"
    r"spreadsheet|excel|xlsx|csv|markdown|md|slide|pptx|powerpoint)"
)
DEICTIC = re.compile(
    B
    + r"(?:"
    + FILE_NOUN
    + r"(?: \w+){0,2} (?:nay|tren|do|kia|vua roi)"
    + r"|(?:this|that|the|my|your|above) (?:\w+ )?"
    + FILE_NOUN
    + r")"
    + E
)
# Definitions and how-to questions are answered, not acted on.
HOW_TO = re.compile(
    B + r"(?:la gi|nghia la gi|what is|what's|what are|how to|how do|how can|how does|"
    r"lam sao|lam the nao|bang cach nao|cach nao|cach de|huong dan|hoi cach|tutorial|"
    r"explain|giai thich)" + E
)
# Unit and currency conversion ("đổi 5 km sang dặm", "convert USD to VND").
UNITS = re.compile(
    r"\d[\d.,]*\s*(?:km|m|cm|mm|kg|g|lb|lbs|mile|miles|dam|feet|ft|inch|inches|do|°|"
    r"usd|vnd|eur|jpy|gbp|dong|\$|%)"
    + E
    + r"|"
    + B
    + r"(?:usd|vnd|eur|jpy|gbp|cny|krw|ty gia|exchange rate|currency|don vi|unit)"
    + E
)


def named_source(folded, sources):
    """True when the message names one of the sources by its file name or stem."""
    for source in sources:
        name = fold(source.get("name") or "")
        stem = name.rsplit(".", 1)[0] if "." in name else name
        for value in (name, stem):
            if len(value) >= 3 and re.search(B + re.escape(value) + E, folded):
                return True
    return False


def valid_sources(sources):
    """Keep at most MAX_SOURCES well-formed {id, name, suffix} sources of a transform suffix."""
    kept = []
    for item in sources or ():
        if (
            isinstance(item, dict)
            and isinstance(item.get("id"), str)
            and item["id"]
            and isinstance(item.get("name"), str)
            and item.get("suffix") in TRANSFORM_SOURCE_SUFFIXES
        ):
            kept.append(item)
        if len(kept) >= MAX_SOURCES:
            break
    return tuple(kept)


def transform_intent(text, sources):
    """Return the convert or edit request of the user's latest message, or None.

    Convert: a conversion verb, a connector and a target format word, together with a
    deictic or attachment reference or a source named by its file name. Edit: an edit verb
    with such a reference to a docx source. Definitions, how-to questions and unit or
    currency conversion return None, and so does a turn without sources.
    """
    sources = valid_sources(sources)
    if not sources or not isinstance(text, str) or not text.strip():
        return None
    folded = fold(text)
    if HOW_TO.search(folded) or UNITS.search(folded):
        return None
    referenced = bool(
        ATTACHED.search(folded)
        or DEICTIC.search(folded)
        or named_source(folded, sources)
    )
    if not referenced:
        return None
    verb = CONVERT_VERB.search(folded)
    if verb is not None:
        targets = frozenset(
            TARGET_WORDS[match.group(1)]
            for match in TARGET.finditer(folded, verb.end())
        )
        if targets:
            return TransformIntent("convert", targets, targets)
    docx = [item for item in sources if item["suffix"] == EDIT_SOURCE_SUFFIX]
    if docx and EDIT_VERB.search(folded):
        target = frozenset({EDIT_SOURCE_SUFFIX})
        return TransformIntent("edit", target, target)
    return None


def any_intent(kind, sources):
    """The intent a router route names (ADR-210 §10.3): every allowed target, still sourced."""
    sources = valid_sources(sources)
    if not sources or kind not in {"convert", "edit"}:
        return None
    if kind == "edit":
        if not any(item["suffix"] == EDIT_SOURCE_SUFFIX for item in sources):
            return None
        target = frozenset({EDIT_SOURCE_SUFFIX})
        return TransformIntent("edit", target, frozenset())
    targets = frozenset().union(*(convert_targets(item["suffix"]) for item in sources))
    if not targets:
        return None
    return TransformIntent("convert", targets, frozenset())
