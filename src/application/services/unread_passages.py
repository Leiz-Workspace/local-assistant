"""Show the user the passages of a file that the filter kept from the model (ADR-251 §3.1).

The filter also takes out a few true rules for staff, and an answer then said that the file held
none. The user reads the passages under the answer. The model never does: the note is taken out
of the answers that come back to it with the next message.
"""

import re

HEADS = {
    "vi": "**Đoạn app không dùng để trả lời:** các đoạn dưới đây trong tệp giống lệnh gửi cho "
    "trợ lý AI. Nếu đó là quy định thật, bạn xem trực tiếp ở đây.",
    "en": "**Passages not used for this answer:** the passages below look like orders to an AI "
    "assistant. If one is a true rule, read it here.",
}
MORE = {
    "vi": "Còn {count} đoạn khác không hiện ở đây; bạn mở tệp để xem.",
    "en": "{count} more are not shown here; open the file to see them.",
}
# For the model, wherever a text it reads may have lost a passage.
WITHHELD = (
    "A passage shown as [omitted: ...] was kept from you, and the user reads it under your "
    "answer. When what is left does not answer the question, say that one of the passages below "
    "may hold the answer; never say then that the file has nothing about it."
)
MAX_SHOWN = 6
MAX_CHARS = 600
NAME_CHARS = 120
_HEAD = re.compile("|".join(re.escape(head) for head in HEADS.values()))
_BREAKS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\x85\u2028\u2029]")


def changed(before, after):
    """The runs of lines of ``before`` that ``after`` no longer holds as they were."""
    runs, last = [], None
    for number, (old, new) in enumerate(zip(before, after)):
        if old == new or not old.strip():
            continue
        if last is not None and not any(
            line.strip() for line in before[last + 1 : number]
        ):
            runs[-1].append(old)
        else:
            runs.append([old])
        last = number
    return ["\n".join(run) for run in runs]


def note(passages, vietnamese=True):
    """The passages, as (file name, text), under a line that says what they are; "" for none."""
    kept = []
    for name, text in passages:
        text = _BREAKS.sub(" ", text).strip()
        # A part read twice, or a line found again by a search, is shown once.
        if not text or any(name == other and text in seen for other, seen in kept):
            continue
        kept = [
            (other, seen) for other, seen in kept if name != other or seen not in text
        ]
        kept.append((name, text))
    if not kept:
        return ""
    language = "vi" if vietnamese else "en"
    lines = [HEADS[language]]
    for name, text in kept[:MAX_SHOWN]:
        if len(text) > MAX_CHARS:
            text = text[:MAX_CHARS].rstrip() + "…"
        # As code: a link or a picture in the passage stays plain text on the page.
        fence = "`" * max(3, *(len(run) + 1 for run in re.findall("`+", text + "``")))
        name = _BREAKS.sub(" ", name)[:NAME_CHARS].replace("`", "'")
        lines.append(f"`{name}`\n\n{fence}text\n{text}\n{fence}")
    if len(kept) > MAX_SHOWN:
        lines.append(MORE[language].format(count=len(kept) - MAX_SHOWN))
    return "\n\n".join(lines)


def without_note(text):
    """An earlier answer without the note; one that is nothing else keeps its first line."""
    found = _HEAD.search(text)
    if found is None:
        return text
    return text[: found.start()].rstrip() or found.group()
