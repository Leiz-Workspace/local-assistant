"""Recognise a user message about the selected workspace's code (ADR-209 §11).

workspace.inventory/search/read are offered beyond the catalog cap only when the request
names an owned workspace and this matches the user's own latest message. Only the user's
words are read, never tool results or attachments.
"""

from __future__ import annotations

import re
import unicodedata

_TERMS = re.compile(
    r"(?<![^\W_])(?:workspace|repo|repository|codebase|mã\s+nguồn|source\s+code|"
    r"trong\s+dự\s+án)(?![^\W_])",
    re.IGNORECASE,
)
_PATH = re.compile(
    r"[\w./-]+\.(?:py|js|ts|tsx|md|toml|json|ya?ml|rs|go|java|c|h|cpp|sh|css|html)\b",
    re.IGNORECASE,
)
_SYMBOL = re.compile(
    r"(?<![^\W_])(?:hàm|function|class|method)\s+(`?)([A-Za-z_][A-Za-z0-9_.]*)(\(\)|`)?",
    re.IGNORECASE,
)
_CAMEL = re.compile(r"[a-z0-9][A-Z]")


def _code_name(match):
    """A name that reads as code: backticked, called, snake_case, dotted or camelCase.

    Plain words ("a function of x", "class A", "hàm số") are prose, not a symbol.
    """
    tick, name, tail = match.group(1), match.group(2), match.group(3) or ""
    end = match.end(2)
    after = match.string[end : end + 1]
    if after and (after.isalnum() or after == "_") and not tail:
        # The ASCII name continues with a non-ASCII letter ("số"): a word, not a name.
        return False
    return bool(
        (tick and tail == "`")
        or tail == "()"
        or "_" in name.strip("_")
        or "." in name.strip(".")
        or _CAMEL.search(name)
    )


def workspace_intent(text) -> bool:
    """Whether the latest user message asks about workspace code, files or symbols."""
    if not isinstance(text, str) or not text.strip():
        return False
    line = unicodedata.normalize("NFC", text)
    return bool(
        _TERMS.search(line)
        or _PATH.search(line)
        or any(_code_name(match) for match in _SYMBOL.finditer(line))
    )
