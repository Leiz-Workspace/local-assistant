"""Put right what an answer says about a new file (ADR-203 §34, §37).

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


PROPOSAL = re.compile(
    r"\b(?:de xuat|goi y|mac dinh|gia dinh|uoc tinh|tam dat|tu (?:dong )?(?:dat|dien|them|chon)|"
    r"(?:chua|khong) (?:cho|cung cap|neu|noi))\b"
)
WHEN = re.compile(r"\b(?:gio|thoi gian|khung|ngay|lich)\b|\d ?h\b|\d:\d\d")


def with_proposal_note(answer, proposed):
    """The answer with a line on the times the user never gave, or None when it says so.

    The model is told to say it and does so in most answers, not in all: live 2026-12-26 one
    of two only asked the user to check the hours.
    """
    if not proposed or not answer.strip():
        return None
    for text in SENTENCE.split(answer):
        words = fold(text or "")
        if PROPOSAL.search(words) and WHEN.search(words):
            return None
    shown = ", ".join(f"“{item}”" for item in proposed)
    return (
        f"{answer.rstrip()}\n\nLưu ý: {shown} trong tệp là do tôi đề xuất, bạn chưa cho chi "
        "tiết này. Hãy kiểm tra lại trước khi dùng."
    )
