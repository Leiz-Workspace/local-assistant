"""Render the bounded memory body a chat request carries inside <memory> (ADR-207 section 5.3).

The body is plain text; the composer escapes it with ``data_block("memory", ...)``.
"""

from __future__ import annotations

from dataclasses import dataclass

from src.application.services.harness_memory import stable_key
from src.application.services.memory_policy import content_tokens, idf_weights

# About 1.5K tokens of Vietnamese text on the CORE tokenizer (to verify live, ADR-207 §10).
MEMORY_PROMPT_CHARS = 4500
SUMMARY_PROMPT_CHARS = 1500
# about_user entries are placed first on overflow, up to this many characters.
ABOUT_USER_CHARS = 1200


@dataclass(frozen=True)
class MemorySelection:
    """The rendered body and what it contains (ids only)."""

    text: str
    entries: tuple
    summary_used: bool
    chars: int


EMPTY = MemorySelection("", (), False, 0)


def line(entry) -> str:
    return f"- ({entry['kind']}) {entry['text']}\n"


def render_memory(view, *, query: str = "") -> MemorySelection:
    """Return every entry when they fit, else the summary plus the most relevant entries."""
    if view is None or not view.settings.get("use_memory", True):
        return EMPTY
    entries = sorted(view.entries, key=stable_key)
    summary = (view.summary or {}).get("text") or ""
    if not entries and not summary.strip():
        return EMPTY
    lines = {entry["id"]: line(entry) for entry in entries}
    total = sum(len(text) for text in lines.values())
    if total <= MEMORY_PROMPT_CHARS:
        text = "".join(lines[entry["id"]] for entry in entries).rstrip("\n")
        if not text:
            return EMPTY
        return MemorySelection(
            text, tuple(entry["id"] for entry in entries), False, len(text)
        )
    head = ""
    if summary.strip():
        head = (
            "Summary:\n"
            + summary.strip()[:SUMMARY_PROMPT_CHARS]
            + "\n\nRelevant entries:\n"
        )
    budget = MEMORY_PROMPT_CHARS - len(head)
    chosen, about = set(), 0
    for entry in entries:
        if entry["kind"] != "about_user":
            continue
        size = len(lines[entry["id"]])
        if about + size <= ABOUT_USER_CHARS and size <= budget:
            chosen.add(entry["id"])
            about += size
            budget -= size
    tokens = {entry["id"]: content_tokens(entry["text"]) for entry in entries}
    weights = idf_weights(tokens.values())
    wanted = content_tokens(query or "")

    def score(entry):
        return sum(weights.get(token, 0.0) for token in tokens[entry["id"]] & wanted)

    rest = [entry for entry in entries if entry["id"] not in chosen]
    # Highest overlap first, then the newest; the id keeps the order deterministic.
    rest.sort(key=lambda entry: entry["id"])
    rest.sort(key=lambda entry: entry["updated_at"], reverse=True)
    rest.sort(key=score, reverse=True)
    for entry in rest:
        size = len(lines[entry["id"]])
        if size <= budget:
            chosen.add(entry["id"])
            budget -= size
    selected = [entry for entry in entries if entry["id"] in chosen]
    text = (head + "".join(lines[entry["id"]] for entry in selected)).rstrip("\n")
    return MemorySelection(
        text, tuple(entry["id"] for entry in selected), bool(head), len(text)
    )
