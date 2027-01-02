"""Render the bounded memory body a chat request carries inside <memory> (ADR-207 section 5.3).

The body is plain text; the composer escapes it with ``data_block("memory", ...)``.
"""

from __future__ import annotations

import re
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


# An entry starts its line; its note stands indented below it.
_ENTRY = re.compile(r"(?m)^(?=- \()")
PREFERENCE = "- (preference) "


def split_memory(text: str) -> tuple[str, list[str]]:
    """(What stands before the entries, each entry with its note) of a rendered body."""
    head, *entries = _ENTRY.split(text)
    return head, entries


def asked_entries(text: str) -> dict[int, str]:
    """The entries a message may do without, by their place in the body, as plain text.

    How the user wants to be answered holds for every message, so a preference is none of them.
    """
    return {
        place: " ".join(re.sub(r"^- \(\w+\) ", "", entry).replace("**", "").split())
        for place, entry in enumerate(split_memory(text)[1])
        if not entry.startswith(PREFERENCE)
    }


def without_entries(text: str, places) -> str:
    """The body without the entries at ``places``.

    The summary speaks of every entry, so it only stays while all of them do.
    """
    gone = set(places)
    if not gone:
        return text
    entries = split_memory(text)[1]
    kept = (entry for place, entry in enumerate(entries) if place not in gone)
    return "".join(kept).rstrip("\n")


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
