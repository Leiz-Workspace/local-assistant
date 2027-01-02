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


def note_lines(entry) -> str:
    """The note behind an entry, indented below its line; "" without one."""
    rows = (row.strip() for row in (entry.get("body") or "").split("\n"))
    return "".join(f"  {row}\n" for row in rows if row)


def _with_notes(entries, lines, budget, score) -> dict:
    """The lines with the notes that fit ``budget``: all of them, or the most relevant first."""
    notes = {entry["id"]: note_lines(entry) for entry in entries}
    if sum(map(len, notes.values())) > budget:
        # Newest first, then by the words shared with the question; the id settles ties.
        order = sorted(entries, key=lambda entry: entry["id"])
        order.sort(key=lambda entry: entry["updated_at"], reverse=True)
        order.sort(key=score, reverse=True)
        kept = {}
        for entry in order:
            if len(notes[entry["id"]]) <= budget:
                kept[entry["id"]] = notes[entry["id"]]
                budget -= len(notes[entry["id"]])
        notes = kept
    return {key: text + notes.get(key, "") for key, text in lines.items()}


def render_memory(view, *, query: str = "") -> MemorySelection:
    """Return every entry when they fit, else the summary plus the most relevant entries.

    Notes only take the room the entries leave, so a long note never pushes an entry out.
    """
    if view is None or not view.settings.get("use_memory", True):
        return EMPTY
    entries = sorted(view.entries, key=stable_key)
    summary = (view.summary or {}).get("text") or ""
    if not entries and not summary.strip():
        return EMPTY
    lines = {entry["id"]: line(entry) for entry in entries}
    total = sum(len(text) for text in lines.values())
    tokens = {
        entry["id"]: content_tokens(f"{entry['text']} {entry.get('body') or ''}")
        for entry in entries
    }
    weights = idf_weights(tokens.values())
    wanted = content_tokens(query or "")

    def score(entry):
        return sum(weights.get(token, 0.0) for token in tokens[entry["id"]] & wanted)

    if total <= MEMORY_PROMPT_CHARS:
        lines = _with_notes(entries, lines, MEMORY_PROMPT_CHARS - total, score)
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
