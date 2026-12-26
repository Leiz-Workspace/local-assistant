"""Remove the model's claim that the tool misread the user (ADR-203 §34).

A request typed without accents is read by the harness, and the file follows the user's own
line. Live 2026-12-26 the file was right and the answer still said that the tool had
misunderstood the user, then offered a file about something else.
"""

import re

from src.application.services.file_claim_guard import fold
from src.application.services.unaccented_request import is_unaccented

DENIAL = re.compile(
    r"\b(?:cong cu|he thong|host|harness|tool|may|toi|minh)\b.{0,60}"
    r"\b(?:hieu (?:nham|sai|lam)|nham lan|dien giai sai|doc (?:nham|sai))\b"
)
# "Nếu bạn thực sự muốn ... (như ý ban đầu của bạn)": the offer that follows the claim.
OFFER = re.compile(r"^\W*neu (?:ban|anh|chi|y ban)\b.*\b(?:muon|can|y dinh|dinh)\b")
SENTENCE = re.compile(r"(?<=[.!?:])([ \t]+|\n+)|(\n+)")


def without_denial(answer, request):
    """The answer without a claim that the user was misread, or None when it has none."""
    if not is_unaccented(request):
        return None
    pieces, start = [], 0
    for gap in SENTENCE.finditer(answer):
        pieces.append((answer[start : gap.start()], gap[0]))
        start = gap.end()
    pieces.append((answer[start:], ""))
    kept, dropped = [], False
    for text, gap in pieces:
        words = fold(text)
        if DENIAL.search(words) or (dropped and OFFER.search(words)):
            # A label in front ("**Lưu ý quan trọng:**") goes with its sentence.
            if (
                not dropped
                and kept
                and re.fullmatch(r"\W*[^.!?\n]{1,40}:\W*", kept[-1][0])
            ):
                kept.pop()
            dropped = True
            if kept and "\n" in gap and "\n" not in kept[-1][1]:
                kept[-1] = (kept[-1][0], gap)
            continue
        kept.append((text, gap))
    shown = "".join(text + gap for text, gap in kept).strip()
    return shown if dropped and shown else None
