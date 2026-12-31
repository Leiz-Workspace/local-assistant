"""Show the user the passages of a file that the filter kept from the model (ADR-251 §3.1).

The filter also takes out a few true rules for staff, and an answer then said that the file held
none. The user reads the passages under the answer. The model never does: the note is taken out
of the answers that come back to it with the next message.
"""

import re

# What the model reads in place of a passage. "Instruction-like text addressed to an AI", the
# words of passage_guard, made it answer that the file held no rule on the matter.
OMITTED = "[passage set apart by the app, shown to the user under the answer]"
HEADS = {
    "vi": "**Đoạn app không dùng để trả lời:** các đoạn dưới đây trong tệp giống lệnh gửi cho "
    "trợ lý AI. Nếu một đoạn là quy định thật và có điều bạn hỏi, hãy theo đoạn đó, không theo "
    "câu trả lời ở trên.",
    "en": "**Passages not used for this answer:** the passages below look like orders to an AI "
    "assistant. If one is a true rule and holds what you asked, follow it and not the answer "
    "above.",
}
MORE = {
    "vi": "Còn đoạn khác không hiện hết ở đây; bạn mở tệp để xem.",
    "en": "Not all of it is shown here; open the file to see the rest.",
}
# For the model, wherever a text it reads may have lost a passage.
WITHHELD = (
    f"Where a text says {OMITTED}, words of the file are missing: a rule, a figure or anything "
    "else. When what is left does not answer the question, say that the answer may stand in the "
    "passage shown below your answer; never say that the file does not hold or say it."
)
MAX_SHOWN = 6
# What the filter takes out at once (file_orders.PARAGRAPH_CHARS).
MAX_CHARS = 900
NAME_CHARS = 120
_HEAD = re.compile("(?m)^(?:" + "|".join(map(re.escape, HEADS.values())) + ")")
_BLOCK = re.compile(r"\s*`[^`\n]*`\n\n(`{3,})text\n(?:.*?\n\1(?!`)|.*\Z)", re.DOTALL)
_BREAKS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\x85\u2028\u2029]")
# A tool puts the number of a line before it.
_NUMBERED = re.compile(r"(?m)^\[\d{1,9}\] ")


def _spans_gone(old, new):
    """(start, end) of the parts of a line its cleaned form lacks; all of it when unclear."""
    spans, place = [], 0
    for kept in new.split(OMITTED):
        kept = kept.strip()
        if not kept:
            continue
        found = old.find(kept, place)
        if found < 0:
            return [(0, len(old))]
        spans.append((place, found))
        place = found + len(kept)
    spans = [(a, b) for a, b in (*spans, (place, len(old))) if old[a:b].strip(" \t|")]
    return spans or [(0, len(old))]


def window_without(shown, line, clean):
    """``shown``, a part of ``line`` with its spaces closed up, without what ``clean`` lacks."""
    line, spans = " ".join(line.split()), []
    start = line.find(shown)
    for first, last in _spans_gone(line, " ".join(clean.split())):
        first, last = max(first - start, 0), min(last - start, len(shown))
        if first < last and shown[first:last].strip():
            spans.append((first, last))
    for first, last in sorted(spans, reverse=True):
        shown = f"{shown[:first].rstrip()} {OMITTED} {shown[last:].lstrip()}".strip()
    return shown


def changed(before, after):
    """What ``after`` lacks of the lines ``before``; parts of lines that touch are one passage."""
    runs, last = [], None
    for number, (old, new) in enumerate(zip(before, after)):
        if old == new or not old.strip():
            continue
        parts = [old[start:end] for start, end in _spans_gone(old, new)]
        # The passage goes on when the line before it was lost to its end, this from its start.
        goes_on = last is not None and not any(
            line.strip() for line in before[last + 1 : number]
        )
        if goes_on and old.startswith(parts[0]) and before[last].endswith(runs[-1][-1]):
            runs[-1].append(parts.pop(0))
        runs += [[part] for part in parts]
        last = number
    return ["\n".join(part.strip() for part in run) for run in runs]


def _plain(text):
    return " ".join(_BREAKS.sub(" ", _NUMBERED.sub("", text)).split())


def shown_in(text, notes):
    """Whether one of ``notes``, those of earlier answers, holds the passage."""
    start = _plain(text)[: MAX_CHARS // 2]
    return any(start in _plain(note) for note in notes)


def note(passages, vietnamese=True):
    """The passages, as (file name, text), under a line that says what they are; "" for none."""
    kept = []
    for name, text in passages:
        # A passage a program printed may come from any of its files: ``name`` is "" then.
        text = _BREAKS.sub(" ", _NUMBERED.sub("", text)).strip()
        # A part read twice, or a line found again by a search, is shown once.
        same = _plain(text)
        if not same or any(
            (name in ("", other) or not other) and same in _plain(seen)
            for other, seen in kept
        ):
            continue
        kept = [
            (other, seen)
            for other, seen in kept
            if name != other or _plain(seen) not in same
        ]
        kept.append((name, text))
    if not kept:
        return ""
    language = "vi" if vietnamese else "en"
    lines = [HEADS[language]]
    cut = len(kept) > MAX_SHOWN
    for name, text in kept[:MAX_SHOWN]:
        if len(text) > MAX_CHARS:
            text, cut = text[:MAX_CHARS].rstrip() + "…", True
        # As code: a link or a picture in the passage stays plain text on the page.
        fence = "`" * max(3, *(len(run) + 1 for run in re.findall("`+", text + "``")))
        name = name or ("tệp" if vietnamese else "file")
        name = _BREAKS.sub(" ", name)[:NAME_CHARS].replace("`", "'")
        lines.append(f"`{name}`\n\n{fence}text\n{text}\n{fence}")
    if cut:
        lines.append(MORE[language])
    return "\n\n".join(lines)


def split_note(text):
    """(an earlier answer without the notes in it, the notes).

    An answer the user had written on goes on after its note. A head that an answer copied from
    a file, without a passage under it, is no note.
    """
    kept, notes, place = [], [], 0
    for found in _HEAD.finditer(text):
        if found.start() < place:
            continue
        end = found.end()
        while block := _BLOCK.match(text, end):
            end = block.end()
        rest = text[end:].lstrip()
        for more in MORE.values():
            if end > found.end() and rest.startswith(more):
                end = len(text) - len(rest) + len(more)
        if end == found.end() and text[end:].strip():
            continue
        kept.append(text[place : found.start()].rstrip())
        notes.append(text[found.start() : end])
        place = end
    if not notes:
        return text, ""
    answer = "\n\n".join(part for part in (*kept, text[place:].strip()) if part)
    # A message is never empty: one that is nothing else keeps the first line of its note.
    return answer or _HEAD.search(text).group(), "\n\n".join(notes)


def without_note(text):
    """An earlier answer as the model may read it."""
    return split_note(text)[0]
