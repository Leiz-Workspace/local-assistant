"""Put right what an answer says about a new file (ADR-203 §34, §37, §42).

A request typed without accents is read by the harness, and the file follows the user's own
line. Live 2026-12-26 the file was right and the answer still said that the tool had
misunderstood the user, then offered a file about something else.
"""

import re

from src.application.services.file_claim_guard import fold
from src.application.services.own_claims import quoted
from src.application.services.stated_details import flat
from src.application.services.unaccented_request import is_unaccented
from src.application.services.vietnamese_money import amounts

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


# The notes a tool leaves for the model call the program "host"; a person knows it as Aevra.
OWN_NAME = re.compile(
    r"(?<![\w./:@`-])(?:host|harness)(?=\**[ \t]+(?:đã|đang|sẽ|vừa|tự|chưa|không|cũng)\b)",
    re.IGNORECASE,
)


def with_own_name(answer, said):
    """The answer with "Aevra" where it calls the program "Host", or None as it is.

    Live 2026-12-28 an answer began "Host đã tạo thành công 2 tệp", words of the tool's own
    note. ``said`` is what the user wrote: in a talk about a host the word keeps its meaning.
    """
    if re.search(r"host|harness", said, re.IGNORECASE):
        return None
    shown = OWN_NAME.sub("Aevra", answer)
    return shown if shown != answer else None


# "(file_id: `…`)" beside the name of a file, ", file_id=…" after it, or a link to it; a user
# knows files by name. Not `download(file_id="…")`: the argument of a call in code stays.
_ID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
FILE_ID = re.compile(
    rf"[ \t]*(?<!\w)\((?:theo |the )?[*`_]*file[_ ]?id[*`_]*\s*[:=]?\s*[*`_\"“]*{_ID}[*`_\"”]*\)"
    rf"|[ \t]*[,;][ \t]*(?:theo )?[*`_]*file[_ ]?id[*`_]*\s*[:=]?\s*[*`_“]*{_ID}[*`_”]*"
    rf"|(?<!!)\[(?P<name>[^\[\]\n]+)\]\(file:/*{_ID}\)",
    re.IGNORECASE,
)
# What may become one of these: the end of a text that is still being written.
_OPEN_ID = re.compile(
    r"(?:[ \t]+|[ \t]*[,;][ \t]*(?:theo ?)?[*`_]*(?:f|fi|fil|file(?:[_ ]?(?:i|id[^()\n,;]{0,50})?)?)?"
    r"|[ \t]*\([^()\n]{0,90}|\[[^\[\]\n]{0,300}(?:\](?:\([^()\n]{0,90})?)?)\Z"
)


def without_file_ids(answer, said):
    """The answer without the ids of files, or None as it is.

    Live 2026-12-31 an answer named "`hop-video.mp4.txt` (file_id: `e0a1d05f-…`)". ``said`` is
    what the user wrote: one who writes of a file_id gets to read it.
    """
    if re.search(r"file[_ ]?id", said, re.IGNORECASE):
        return None
    shown = FILE_ID.sub(lambda match: match["name"] or "", answer)
    return shown if shown != answer else None


class FileIdStream:
    """The same for an answer that arrives in pieces, as ``answer_links.LinkStream``."""

    def __init__(self, said):
        """``said`` is what the user wrote."""
        self.said, self.waits = said, ""
        # The last character let go: before a bracket it tells a call from a remark.
        self.before = ""

    def feed(self, text, last=False):
        """The text that may be shown now; ``last`` releases what still waits."""
        text, known = self.before + self.waits + text, len(self.before)
        begun = None if last else _OPEN_ID.search(text)
        text, self.waits = (
            (text[: begun.start()], text[begun.start() :]) if begun else (text, "")
        )
        self.before = text[-1:]
        shown = without_file_ids(text, self.said)
        return (text if shown is None else shown)[known:]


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


FULL_DATE = re.compile(
    r"(?<![\w/.-])(?:ngay )?0?(\d{1,2})(?:/| thang )0?(\d{1,2})(?:/| nam )(\d{4})(?![\w/-])"
)
MONEY = re.compile(
    r"(?<![\w.,-])\d[\d.,]*(?: ?(?:-|–|đến) ?\d[\d.,]*)? ?"
    r"(?:nghìn|ngàn|triệu|tỷ|tỉ)? ?(?:đồng|vnđ|vnd|đ)(?!\w)|"
    r"(?<![\w.,-])\d[\d.,]* ?(?:triệu|tỷ|tỉ)(?!\w)",
    re.IGNORECASE,
)
# "ngày 28/12" of a file is the 28/12/2026 of the answer.
SHORT_DATE = re.compile(
    r"(?<![\w/.,-])0?(\d{1,2})(?:/| thang )0?(\d{1,2})(?![\d/]| nam \d|/\d)"
)
ITEM = re.compile(r"^\s*(?:[-*•+]\s|\d{1,2}[.)]\s|\*(?!\*))")


def _figures(text):
    """The whole dates and the sums of money of a text, as {key: label}."""
    plain, found = fold(text), {}
    for match in FULL_DATE.finditer(plain):
        found[tuple(map(int, match.groups()))] = "/".join(match.groups())
    for match in MONEY.finditer(text):
        for value in amounts(flat(match[0])):
            if value >= 1000:
                found[value] = f"{value:,} đồng".replace(",", ".")
    return found


def without_unheld_figures(answer, known, today):
    """The answer without dates and sums that neither the file nor the user has, or None.

    Measured 2026-12-27: an answer gave a budget of 3.500.000 - 6.000.000 for a plan that held
    none, and dated an order 25/12/2026 that was dated 27/12/2026. A list item or a remark with
    such a figure goes; in running text it stays and the user is told.
    """
    held = set(_figures(known)) | amounts(flat(known))
    held.add((today.day, today.month, today.year))
    for match in SHORT_DATE.finditer(fold(known)):
        day, month = map(int, match.groups())
        held |= {(day, month, today.year + shift) for shift in (-1, 0, 1)}
    kept, told = [], {}
    for line in answer.split("\n"):
        wrong = {key: label for key, label in _figures(line).items() if key not in held}
        if not wrong or re.search(r"\bvi du\b", fold(line)):
            kept.append(line)
        elif not ITEM.match(line):
            kept.append(line)
            told |= wrong
    if len(kept) == len(answer.split("\n")) and not told:
        return None
    shown = "\n".join(kept).rstrip()
    if told:
        shown += (
            f"\n\nLưu ý: {', '.join(told.values())} nêu ở trên không có trong tệp. Hãy theo "
            "nội dung trong tệp."
        )
    return shown.strip() or None


# More invented details than this are easier to go through one below the other.
IN_A_LINE = 3


def with_proposal_note(
    answer, proposed, places=(), figures=(), duties=(), details=(), borrowed=()
):
    """The answer with a line on the times, places, duties and figures nobody gave, or None.

    The model is told to say it and does so in most answers, not in all: live 2026-12-26 one
    of two only asked the user to check the hours. None: nothing to add.
    """
    if not answer.strip():
        return None
    names, told = {place: _names(place) for place in places}, len(details)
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
        details = [item for item in details if fold(item) not in words]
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
    borrowed = [item for item in borrowed if fold(item) not in fold(answer)]
    if borrowed:
        notes.append(
            "Lưu ý: những điều dưới đây trong tệp lấy từ trang web của nơi khác, không phải "
            "bạn cho. Hãy sửa cho đúng với nơi của bạn hoặc bỏ đi trước khi dùng:\n"
            + "\n".join(f"- {quoted(item)}" for item in borrowed)
        )
    # An answer that already owned up to most of them has told the user what to check.
    if details and 2 * len(details) >= told:
        if len(details) > IN_A_LINE:
            notes.append(
                "Lưu ý: tôi tự đặt những điều dưới đây trong tệp vì bạn chưa cho. Hãy sửa lại "
                "cho đúng hoặc bỏ đi trước khi dùng:\n"
                + "\n".join(f"- {quoted(item)}" for item in details)
            )
        else:
            shown = ", ".join(quoted(item) for item in details)
            notes.append(
                f"Lưu ý: tôi tự đặt các chi tiết {shown} trong tệp vì bạn chưa cho. Hãy sửa "
                "lại cho đúng hoặc bỏ đi trước khi dùng."
            )
    return "\n\n".join([answer.rstrip(), *notes]) if notes else None
