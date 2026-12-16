"""Fold per-turn signal terms and find them in the user's own text (ADR-213 §3).

Shared by the pinned MCP registry and the native connector registry: both offer their
tools only on a turn whose user text names one of their terms.
"""

import re
import unicodedata

MIN_DERIVED_TERM = 3


def fold(text):
    """Fold user text the way the terms are folded (NFC, casefold)."""
    return unicodedata.normalize("NFC", text).casefold()


def mentions(folded, terms):
    """Whether one of the terms appears in the folded text as a whole word or phrase."""
    return any(
        re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", folded) is not None
        for term in terms
    )


def terms(*values, floor=MIN_DERIVED_TERM):
    """Fold signal terms the way ``fold`` folds the user text.

    Terms derived from identifiers and operation names shorter than ``floor`` would fire
    on ordinary words ("a", "q") and are dropped; owner keywords pass floor=2.
    """
    out = []
    for value in values:
        for item in (value, value.replace("-", " "), value.replace("_", " ")):
            term = unicodedata.normalize("NFC", item).casefold().strip()
            if len(term) >= floor and term not in out:
                out.append(term)
    return tuple(out)
