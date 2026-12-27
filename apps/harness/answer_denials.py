"""Put right what an answer says about a new file (ADR-203 §34, §37, §42).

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
    r"(?:chua|khong) (?:cho|cung cap|neu|noi)|(?:la|du lieu) mau|(?:dien|ghi) tu dong|tam ghi|"
    r"chua co nguon)\b"
)
HOUR = re.compile(r"\b(?:gio|thoi gian|khung|lich)\b|\d ?h(?:\d\d)?\b|\d:\d\d")
DAY = re.compile(r"\b(?:ngay|thoi gian|lich)\b")
WHERE = re.compile(r"\b(?:dia diem|noi (?:tap trung|to chuc|hop)|vi tri)\b")
DATE_ITEM = re.compile(r"\bthang\b|\d[/-]\d|^(?:thu \w+|chu nhat)\b")
NAME_WORDS = 3


def _names(place):
    """A pattern for a place as an answer may shorten it: its first words."""
    words = re.findall(r"\w+", fold(place))[:NAME_WORDS]
    return re.compile(r"\b" + r"\W+".join(map(re.escape, words)) + r"\b")


FIGURES = re.compile(r"\b(?:so lieu|con so|chi so|ty le|thong ke)\b|%")


DUTIES = re.compile(
    r"\b(?:phu trach|phan cong|chiu trach nhiem|(?:nguoi|don vi) thuc hien)\b"
)
SLIDE_TEXT = re.compile(
    r"^  \[Slide (?P<slide>\d+): [^\n]*\] \((?P<count>\d+) ý[^)\n]*\)\n(?P<text>(?:  - [^\n]*\n?)*)",
    re.MULTILINE,
)
LIST_ITEM = re.compile(r"^(?P<indent>\s*)(?:[-*+•]|\d{1,2}[.)])\s+")
ABOUT_SLIDE = re.compile(r"^\W*(?:slide|trang) (\d+)\b", re.IGNORECASE)
POINTS = re.compile(
    r"\b(?P<said>\d{1,2})(?= (?:điểm|ý|tiêu chí|mục|gạch đầu dòng)\b)", re.IGNORECASE
)


def with_right_counts(answer, told):
    """The answer without more points on a slide than the slide has, or None as it is.

    ``told`` is the summary of the new deck. Live 2026-12-26 a slide of eight points was said
    to have nine. A smaller number may count a part of the points, and a number the slide
    itself states is not a count, so both stay. What is said about a slide is its line and
    the list below it: the live line was "2. **Slide 2:** …", and others put the number one
    line lower.
    """
    slides = {
        int(match["slide"]): (int(match["count"]), match["text"])
        for match in SLIDE_TEXT.finditer(told)
    }
    lines = answer.split("\n")
    slide, level = None, -1
    for index, line in enumerate(lines):
        item = LIST_ITEM.match(line)
        about = ABOUT_SLIDE.search(line[item.end() :] if item else line)
        if about:
            slide, level = int(about[1]), len(item["indent"]) if item else -1
        elif line.strip() and not (item and len(item["indent"]) > level):
            slide = None
        if slide not in slides:
            continue
        count, text = slides[slide]
        lines[index] = POINTS.sub(
            lambda match, count=count, text=text: (
                str(count)
                if int(match["said"]) > count
                and not re.search(rf"\b{match['said']}\b", text)
                else match["said"]
            ),
            line,
        )
    shown = "\n".join(lines)
    return shown if shown != answer else None


def with_proposal_note(answer, proposed, places=(), figures=(), duties=()):
    """The answer with a line on the times, places, duties and figures nobody gave, or None.

    The model is told to say it and does so in most answers, not in all: live 2026-12-26 one
    of two only asked the user to check the hours. None: nothing to add.
    """
    if not answer.strip():
        return None
    names = {place: _names(place) for place in places}
    said = set()
    for text in SENTENCE.split(answer):
        words = fold(text or "")
        if not PROPOSAL.search(words):
            continue
        said.update(
            item
            for item in proposed
            if (DAY if DATE_ITEM.search(fold(item)) else HOUR).search(words)
            or fold(item) in words
        )
        # "địa điểm (hẻm 1) là do tôi đề xuất" is about that place, not about every one.
        named = {place for place, name in names.items() if name.search(words)}
        said.update(named or (places if WHERE.search(words) else ()))
        if DUTIES.search(words):
            duties = ()
        if FIGURES.search(words):
            figures = ()
    left = [item for item in (*proposed, *places) if item not in said]
    notes = []
    if left:
        shown = ", ".join(f"“{item}”" for item in left)
        notes.append(
            f"Lưu ý: {shown} trong tệp là do tôi đề xuất, bạn chưa cho chi tiết này. Hãy "
            "kiểm tra lại trước khi dùng."
        )
    if duties:
        shown = ", ".join(f"“{item}”" for item in duties)
        notes.append(
            f"Lưu ý: người phụ trách ({shown}) trong tệp là do tôi đề xuất, bạn chưa cho chi "
            "tiết này. Hãy sửa lại cho đúng trước khi dùng."
        )
    if figures:
        shown = ", ".join(f"“{item}”" for item in figures)
        notes.append(
            f"Lưu ý: số liệu {shown} trong tệp là do tôi tự đặt, chưa có nguồn. Hãy thay bằng "
            "số thật hoặc bỏ đi trước khi dùng."
        )
    return "\n\n".join([answer.rstrip(), *notes]) if notes else None
