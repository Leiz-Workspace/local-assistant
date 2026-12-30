"""The question a planned edit must wait for (ADR-230 §22).

The planner always returns a plan, so "đổi số lượng Xẻng thành 9" changed the first of two
"Xẻng" rows, and "cập nhật số điện thoại" wrote a number nobody gave. The host holds the file,
the plan and the user's words: when the words fit several places and name none of them, or a
new number comes from nowhere, nothing runs and the user is asked. Anything the message says
that the host does not understand counts as a hint, so in doubt the edit runs as before.
"""

import re
import unicodedata

from apps.harness.edit_plan_checks import (
    cell_place,
    data_rows,
    is_number,
    rewritten_place,
)
from src.application.services.file_claim_guard import fold
from src.application.services.vietnamese_money import amounts
from src.application.services.file_edit_intent import (
    EDIT_ASK,
    EDIT_ASK_PLAIN,
    asks_edit,
)

MAX_OPTIONS = 5
SLIDE_KEYS = {"set_shape_text": "slide", "duplicate_slide": "from"}
VERBS = {"delete_slide": "xóa", "duplicate_slide": "nhân đôi"}
TEXT_CHARS = 60
# Folded words that carry the request itself and never tell two places apart.
FILLER = frozenset(
    "sua doi thay chinh cap nhat lai dat xoa bo go loai dieu giup minh toi cho voi nhe nha di "
    "a oi trong file tep nay cua o thanh sang len xuong con la tu den vao roi va luu ban dong "
    "hang muc o cot slide trang so gia tri moi cu hay please vui long duoc khong dum gium ho "
    "bang bai the change set update edit fix delete remove to in of row cell value new for my "
    "me number line it this doc dum hoac nua thoi can muon la bi tang giam".split()
)
# A blank the planner left for a value it did not have.
BLANK = re.compile(
    r"\[[^\]\n]*[^\W\d][^\]\n]*\]|<[^>\n]*[^\W\d][^>\n]*>|\b[xX]{3,}\b|_{3,}"
)
# Words that say how many or which: the user has settled the choice. Read with their marks when
# the message has marks, so "Nam" is not "năm" and "điện thoại" is not "điền".
WHICH_WORDS = (
    r"tất cả|toàn bộ|cả (?:hai|ba|bốn|\d+)|hai|ba|bốn|mọi|hết|các|những|đều|đầu|cuối|trên|"
    r"dưới|trước|sau|giữa|kế|cạnh|thứ (?:nhất|nhì|hai|ba|tư|năm|\d+)|"
    r"both|all|every|each|first|second|third|last|above|below|before|after|next"
)
PLACE = re.compile(
    r"\b(?:(?:dong|hang|slide|trang|khoi|row|line|cot|column|o|cell)\s+(?:so\s+)?"
    r"(?:\d+|[a-z]\d*)|[a-z]{1,2}\d{1,5})\b"
)
QUOTED = re.compile(r"\"[^\"\n]+\"|“[^”\n]+”|‘[^’\n]+’|'[^'\n]+'")
CHANGES = re.compile(
    r"\b(?:sua|doi|thay|chinh|cap nhat|dat lai|change|update|edit|set|correct)\b"
)
# A number can come from somewhere else: a calculation, a date, another place, a rewrite.
ELSEWHERE_WORDS = (
    r"tính|cộng|tổng|nhân|chia|phần trăm|gấp|nửa|như|giống|bằng|theo|dựa|tương ứng|khớp|điền|"
    r"hôm nay|hôm qua|ngày mai|hiện tại|bây giờ|năm nay|năm sau|tuần|tháng này|viết|dịch|"
    r"diễn đạt|rút gọn|tóm tắt|chính tả|lỗi|định dạng|đánh số|sắp xếp|đổi chỗ|hoán đổi|đảo|"
    r"làm tròn|chuyển|compute|calculate|sum|total|percent|double|half|same|like|as|from|today|"
    r"tomorrow|yesterday|now|current|translate|rewrite|rephrase|typo|format|round|swap|sort"
)
# A number in words. "Năm mua" is a column of the file, not the number five.
NUMBER_WORDS = (
    r"về|không|một|hai|ba|bốn|năm|sáu|bảy|tám|chín|mười|trăm|nghìn|ngàn|triệu|tỷ|"
    r"zero|one|two|three|four|five|six|seven|eight|nine|ten"
)


def both_ways(words):
    """(pattern for text typed with marks, pattern for text typed without)."""
    # fold() keeps the regex syntax: it only changes letters.
    return re.compile(rf"\b(?:{words})\b"), re.compile(rf"\b(?:{fold(words)})\b")


WHICH = both_ways(WHICH_WORDS)
ELSEWHERE = both_ways(ELSEWHERE_WORDS)
NUMBERS = both_ways(NUMBER_WORDS)


def spoken_words(text):
    """The words of a text as typed (NFC, lower case)."""
    return re.findall(r"\w+", unicodedata.normalize("NFC", str(text or "")).lower())


class Said:
    """The user's message, and which words of the file it mentions."""

    def __init__(self, text, name=""):
        text = unicodedata.normalize("NFC", text or "")
        if name:
            text = re.sub(
                re.escape(unicodedata.normalize("NFC", name)), " ", text, flags=re.I
            )
        text = re.sub(r"\S+\.(?:docx|xlsx|pptx)\b", " ", text, flags=re.I)
        self.text = text
        self.folded = " ".join(re.findall(r"\w+", fold(text)))
        self.words = set(spoken_words(text))
        self.unmarked = self.folded.split() == spoken_words(text)
        self.settled = self.has(WHICH) or bool(PLACE.search(self.folded))

    def has(self, patterns, apart=()):
        """Whether a word list matches the message the way it was typed.

        ``apart`` holds texts of the file; those the message names are left out first.
        """
        marked, plain = patterns
        typed = f" {' '.join(spoken_words(self.text))} "
        for text in sorted(map(str, apart), key=len, reverse=True):
            if self.names(text):
                words = spoken_words(text)
                for phrase in (words, [fold(word) for word in words]):
                    typed = typed.replace(f" {' '.join(phrase)} ", " ")
        return (plain if self.unmarked else marked).search(typed) is not None

    def mentions(self, word):
        """Whether a word of the file is in the message, marked or typed without marks."""
        word = word.lower()
        return word in self.words or (self.unmarked and fold(word) in self.words)

    def names(self, text):
        """Whether the message holds this whole text of the file."""
        words = spoken_words(text)
        if not words or not all(self.mentions(word) for word in words):
            return False
        return f" {' '.join(fold(word) for word in words)} " in f" {self.folded} "

    def unexplained(self, known):
        """The words that are neither filler nor in ``known``: possible hints."""
        known = {fold(word) for word in known}
        return [
            word
            for word in self.folded.split()
            if word not in FILLER and word not in known and not word.isdigit()
        ]


def told_apart(said, places, written):
    """Whether the message mentions a word that only some of the ``places`` hold."""
    held = [set(spoken_words(text)) for text in places]
    shared = set.intersection(*held)
    new = set(spoken_words(written))
    return any(said.mentions(word) for word in set.union(*held) - shared - new)


def clipped(text):
    """One line of file text for the question, without characters that format or link."""
    text = " ".join(re.sub(r"[\[\]<>`*_|\\]", " ", str(text)).split())
    return text if len(text) <= TEXT_CHARS else text[: TEXT_CHARS - 1] + "…"


def which_place(options, verb="sửa"):
    """The question that lists the places."""
    shown = "; ".join(options[:MAX_OPTIONS])
    more = len(options) - MAX_OPTIONS
    shown += f"; và {more} chỗ khác" if more > 0 else ""
    return (
        f"Tệp có {len(options)} chỗ khớp với yêu cầu: {shown}. "
        f"Bạn muốn {verb} chỗ nào, hay {verb} tất cả?"
    )


def row_question(op, facts, said):
    """The question when an Excel change fits several rows, or several number columns."""
    place = cell_place(op)
    if place is None or said.settled:
        return None
    sheet, rows = op.get("sheet"), data_rows(facts)
    row = rows.get((sheet, place[1]))
    if not row:
        return None
    header = {
        cell.rstrip("0123456789"): value
        for (name, cell), value in facts.cells.items()
        if name == sheet and re.fullmatch(r"[A-Z]+1", cell)
    }
    titles = {word for value in header.values() for word in spoken_words(value)}
    labels = [
        (col, value)
        for col, value in row.items()
        if isinstance(value, str) and not value.startswith("=") and said.names(value)
    ]
    if not labels:
        return None
    named = {word for _, value in labels for word in spoken_words(value)}
    for col, value in labels:
        same = [
            (other, cells)
            for (name, other), cells in sorted(rows.items())
            if name == sheet and fold(str(cells.get(col, ""))) == fold(value)
        ]
        if len(same) < 2 or len(said.unexplained(named | titles)) > 1:
            continue
        if told_apart(
            said,
            [" ".join(str(v) for v in cells.values()) for _, cells in same],
            op.get("value"),
        ):
            continue
        return which_place(
            [
                f"dòng {other} ("
                + ", ".join(
                    f"{clipped(header.get(c, c))}: {clipped(v)}"
                    for c, v in cells.items()
                    if c != col
                )
                + ")"
                for other, cells in same
            ]
        )
    numeric = [col for col, value in row.items() if is_number(value)]
    # Whatever cell the plan picked: "Đổi Tú thành 15" once wrote 15 over the name itself.
    if len(numeric) < 2 or said.unexplained(named):
        return None
    if any(
        str(row[col]) in said.words for col in numeric if row[col] != op.get("value")
    ):
        return None
    if any(said.mentions(w) for col in numeric for w in spoken_words(header.get(col))):
        return None
    listed = ", ".join(
        f"{clipped(header.get(col, 'cột ' + col))} (đang là {row[col]})"
        for col in numeric
    )
    return (
        f"Dòng {clipped(labels[0][1])} có {len(numeric)} cột số: {listed}. "
        "Bạn muốn sửa cột nào?"
    )


def edited_lines(op, lines):
    """(place, new text) of the Word lines one operation rewrites."""
    if op.get("op") == "set_text" and isinstance(op.get("where"), dict):
        place = op["where"].get("block")
        return [(place, str(op.get("text", "")))] if place in lines else []
    if op.get("op") == "find_replace" and op.get("find"):
        return [
            (place, text.replace(op["find"], str(op.get("replace", ""))))
            for place, text in lines.items()
            if op["find"] in text
        ]
    return []


def opening(first, second):
    """The words two lines share from their start."""
    shared = []
    for left, right in zip(spoken_words(first), spoken_words(second)):
        if left != right or left.isdigit():
            break
        shared.append(left)
    return shared


def line_question(op, facts, said):
    """The question when a Word change fits several lines of one shape ("Mở cửa …: 7 giờ")."""
    lines = {
        place: text
        for place, text in facts.places.items()
        if isinstance(place, int) and str(text).strip()
    }
    if said.settled:
        return None
    for place, new in edited_lines(op, lines):
        text = lines[place]
        if not re.search(r"\d", text) or len(spoken_words(text)) > 14:
            continue
        same = [
            (other, line)
            for other, line in sorted(lines.items())
            if other == place
            or (
                re.search(r"\d", line)
                and len(spoken_words(line)) <= 14
                and len(opening(text, line)) >= 2
            )
        ]
        if len(same) < 2:
            continue
        shared = opening(same[0][1], same[1][1])
        for _, line in same[2:]:
            shared = shared[: len(opening(" ".join(shared), line))]
        if len(shared) < 2 or sum(said.mentions(word) for word in shared) < 2:
            continue
        known = {word for _, line in same for word in spoken_words(line)}
        if len(said.unexplained(known | set(spoken_words(new)))) > 1:
            continue
        added = " ".join(set(spoken_words(new)) - set(spoken_words(text)))
        if told_apart(said, [line for _, line in same], added):
            continue
        return which_place([f"“{clipped(line)}”" for _, line in same])
    return None


def slide_question(op, facts, said):
    """The question when a slide is named by a title that several slides have."""
    # Each slide operation keeps the slide it works on under its own key.
    at = op.get(SLIDE_KEYS.get(op.get("op"), "at"))
    slides = {}
    for place, text in facts.places.items():
        if isinstance(place, tuple) and isinstance(place[0], int):
            slides.setdefault(place[0], {})[place[1]] = text
    title = slides.get(at, {}).get("ph0")
    if said.settled or not title or not said.names(title):
        return None
    same = [
        number
        for number, shapes in sorted(slides.items())
        if fold(str(shapes.get("ph0", ""))).strip() == fold(title).strip()
    ]
    if len(same) < 2 or len(said.unexplained(spoken_words(title))) > 1:
        return None
    bodies = [
        " ".join(str(text) for text in slides[number].values()) for number in same
    ]
    written = op.get("text") if op.get("op") == "set_shape_text" else ""
    if told_apart(said, bodies, written):
        return None
    return which_place(
        [
            f"slide {number + 1} “{clipped(title)}” ("
            + clipped(
                "; ".join(str(t) for key, t in slides[number].items() if key != "ph0")
            )
            + ")"
            for number in same
        ],
        VERBS.get(op.get("op"), "sửa"),
    )


# "Địa chỉ: ……": what the app leaves for the user to give.
OPEN_BLANK = re.compile(r"…{2,}|\.{4,}")


def blank_question(ops, facts, said):
    """The question when a plan writes a blank to fill in ("[SỐ MỚI]") over a text."""
    if BLANK.search(said.text):
        return None
    lines = {k: str(v) for k, v in facts.places.items() if isinstance(k, int)}
    for op in ops:
        found = [(lines[place], new) for place, new in edited_lines(op, lines)]
        place = rewritten_place(op)
        if place and not isinstance(place[0], int) and place[0] in facts.places:
            found.append((str(facts.places[place[0]]), str(place[1] or "")))
        for old, new in found:
            if BLANK.search(new) and not BLANK.search(old):
                return new_text_question(old)
    return None


def too_full_question(page, line):
    """The question when a text does not fit its box even in small print."""
    return (
        f"Khung “{clipped(line)}” ở slide {page} quá nhỏ cho đoạn chữ này. Bạn muốn tôi viết "
        "ngắn hơn, hay đặt đoạn này ở một slide mới?"
    )


def left_open(ops):
    """The question when a plan could only write open places back, or None.

    Asked for "vài dòng vào chỗ còn trống", the planner had no address or hours to write and
    kept the marks; the user is told which places need facts, not that nothing was found.
    """
    texts = [str(op.get("text") or op.get("replace") or "") for op in ops]
    if not texts or not all(OPEN_BLANK.search(text) for text in texts):
        return None
    return new_text_question(texts[0] if len(texts) == 1 else "……")


def new_text_question(old):
    """The question for the new text of a line."""
    if OPEN_BLANK.search(old):
        named = " ".join(OPEN_BLANK.sub(" ", old).split())
        place = f"Chỗ “{clipped(named)}: ……”" if named else "Các chỗ “……” trong tệp"
        return (
            f"{place} còn thiếu thông tin và tôi không tự đặt ra. "
            "Bạn gửi thông tin để tôi điền, hoặc nói rõ chữ nào ở trang nào cần sửa?"
        )
    return f"Bạn muốn đổi thành nội dung nào? Hiện dòng này là “{clipped(old)}”."


def invented_name(new, sources, said):
    """Whether a new line holds a proper name that no text of the turn has.

    Only a capital inside a sentence counts, so a line reworded in plain words does not.
    """
    # "mình" in the message is not the name "Minh"; "minh" typed without marks may be.
    given = {word for text in sources for word in spoken_words(text)}
    names = re.findall(r"(?<=[^\W_] )[^\W\d_]+|(?<=[,;:] )[^\W\d_]+", new)
    return any(
        name[0].isupper()
        and not {name.lower(), fold(name)} & given
        and not said.mentions(name)
        for name in names
    )


def known_words(facts, heard):
    """Everything the file and the user's messages say, as one text."""
    tables = (line for lines in facts.table_lines.values() for line in lines)
    return " ".join([*map(str, facts.places.values()), *tables, *heard])


def text_changes(ops, facts):
    """(old text, new text) of each operation that writes words on a page."""
    for op in ops:
        kind, new = op.get("op"), op.get("text")
        if kind == "set_shape_text":
            old = facts.places.get((op.get("slide"), op.get("shape")))
        elif kind == "set_text":
            old = facts.places.get((op.get("where") or {}).get("block"))
        elif kind == "find_replace":
            old, new = op.get("find"), op.get("replace")
        elif kind == "add_paragraph_like":
            old = ""
        elif kind == "set_slide_text":
            old, new = "", "\n".join(map(str, op.get("lines") or ()))
        else:
            continue
        yield str(old or ""), str(new or "")


FIGURE = re.compile(
    r"\d[\d.,]*(?:\s?(?:đồng|đ|vnđ|vnd|k|nghìn|ngàn|triệu|tỷ|giờ|h|phút|%)(?!\w)\d{0,2})?",
    re.IGNORECASE,
)


def own_figures(line, numbers):
    """The figures of a line that nobody gave; a count such as "3 món" states no fact."""
    line = re.sub(r"^\s*\d{1,2}[.)]\s", "", line)
    return [
        found[0]
        for found in FIGURE.finditer(line)
        if set(re.findall(r"\d+", found[0])) - numbers
        and not any(("amount", value) in numbers for value in amounts(found[0]))
        and (len(re.findall(r"\d", found[0])) > 1 or not found[0].strip().isdigit())
    ]


def given_numbers(facts, heard):
    """Every number that the file or the user's messages hold, amounts by their value.

    "Buổi lẻ 100 nghìn" was written as "100.000 VNĐ" and taken out again as a price that
    nobody gave (measured 2026-12-31).
    """
    words = known_words(facts, heard)
    return set(re.findall(r"\d+", words)) | {
        ("amount", value) for value in amounts(words)
    }


def own_facts(ops, facts, heard):
    """The first text a plan makes up or takes out, or None.

    A place left open ("Địa chỉ: ……") is filled with unsaid words or goes, or a figure stands
    in the new text that neither the user nor the file gave, such as a price.
    """
    given = {word for text in heard for word in spoken_words(text)}
    given |= {fold(word) for word in given}
    numbers, figure = given_numbers(facts, heard), None
    for old, new in text_changes(ops, facts):
        if len(OPEN_BLANK.findall(new)) < len(OPEN_BLANK.findall(old)):
            held = set(spoken_words(old))
            added = [word for word in spoken_words(new) if word not in held]
            if not added or any(not {word, fold(word)} & given for word in added):
                return old
        if figure is None and own_figures(new, numbers):
            figure = old or new
    return figure


def without_own_figures(ops, facts, heard):
    """``ops`` with "……" for every price, hour or address nobody gave.

    "tạo thêm slide về giá bánh" wrote seven prices of its own; asked again without them the
    planner wrote the same ones (measured 2026-12-30).
    """
    numbers = given_numbers(facts, heard)

    def line_of(line):
        own = own_figures(line, numbers)
        if not own:
            return line
        name, colon, _ = line.partition(":")
        if colon and not own_figures(name, numbers):
            return f"{name}: ……"
        for figure in own:
            line = line.replace(figure, "……", 1)
        return line

    def text_of(text, old=""):
        new = "\n".join(line_of(line) for line in str(text).split("\n"))
        if old and re.search(r"\d[/-]……|……[/-]\d", new):
            # "28 tháng Chạp" was shortened to "28/01/2027": a date is not half open, so
            # the old words stay (measured 2026-12-31).
            return old
        # Only the made-up fact was new: the place stays as it was.
        return old if old and spoken_words(new) == spoken_words(old) else new

    kept = []
    for op in ops:
        op = dict(op)
        if isinstance(op.get("lines"), list):
            op["lines"] = [text_of(line) for line in op["lines"]]
        for name in ("text", "replace"):
            if isinstance(op.get(name), str) and op.get("op") in WRITES:
                old = next((old for old, _ in text_changes([op], facts)), "")
                op[name] = text_of(op[name], old)
        kept.append(op)
    return kept


def given_tables(ops, facts, heard):
    """New tables without a date or price nobody gave, and without a column of no use.

    A holiday table held 28/01/2027 for "28 tháng Chạp", beside an empty first column with
    the name of the table as its title (measured 2026-12-31).
    """
    numbers, said = given_numbers(facts, heard), fold(" ".join(heard or ()))
    made = []
    for op in ops:
        if op.get("op") == "add_table":
            wide = max(len(row) for row in op["rows"])
            rows = [[*map(str, row), *[""] * (wide - len(row))] for row in op["rows"]]
            used = [
                n
                for n in range(wide)
                if len(rows) == 1
                or any(row[n].strip() for row in rows[1:])
                or (rows[0][n].strip() and fold(rows[0][n]) in said and n)
            ]
            rows = [
                ["……" if own_figures(row[n], numbers) else row[n] for n in used]
                for row in rows
            ]
            op = {**op, "rows": rows} if used else op
        made.append(op)
    return made


WRITES = ("set_text", "set_shape_text", "find_replace", "add_paragraph_like")


def value_question(ops, facts, said, heard):
    """The question when a plan writes a value that neither the user nor the file gave."""
    if (
        re.search(r"\d", said.text)
        or QUOTED.search(said.text)
        or not CHANGES.search(said.folded)
        or "%" in said.text
        or said.has(ELSEWHERE)
        or said.has(NUMBERS, set(facts.places.values()))
    ):
        return None
    known = set(re.findall(r"\d+", " ".join(str(text) for text in heard)))
    lines = {k: str(v) for k, v in facts.places.items() if isinstance(k, int)}
    for op in ops:
        if op.get("op") == "set_cell":
            old = facts.cells.get((op.get("sheet"), str(op.get("cell", "")).upper()))
            new = op.get("value")
            if is_number(old) and is_number(new) and str(new) not in known:
                return f"Bạn muốn đổi thành giá trị nào? Hiện ô này đang là {old}."
            continue
        if op.get("op") == "set_shape_text":
            place = (op.get("slide"), op.get("shape"))
            rewritten = [(str(facts.places.get(place, "")), str(op.get("text", "")))]
        else:
            rewritten = [(lines[place], new) for place, new in edited_lines(op, lines)]
        for old, new in rewritten:
            digits = re.findall(r"\d+", new)
            held = known | set(
                re.findall(r"\d+", " ".join(map(str, facts.places.values())))
            )
            open_place = re.search(r"\d", old) or OPEN_BLANK.search(old)
            if open_place and any(number not in held for number in digits):
                return new_text_question(old)
            if invented_name(new, [old, *facts.places.values(), *heard], said):
                return new_text_question(old)
    return None


def open_question(ops, facts, said, heard=(), name=""):
    """What the user must settle before ``ops`` may run, as one question, or None."""
    message = Said(said, name)
    if not message.words:
        return None
    question = blank_question(ops, facts, message) or value_question(
        ops, facts, message, heard
    )
    for op in ops:
        if question:
            break
        kind = op.get("op")
        if kind == "set_cell" and is_number(op.get("value")):
            question = row_question(op, facts, message)
        elif kind in ("set_text", "find_replace"):
            question = line_question(op, facts, message)
        elif kind in ("delete_slide", "duplicate_slide", "set_shape_text"):
            question = slide_question(op, facts, message)
    return question


NOTHING_SAVED = "Lượt này không tạo tệp mới nào."
CANCELS = both_ways("thôi|khỏi|không cần|bỏ qua|hủy|huỷ|never mind|cancel|no need|stop")
# What may stand beside a cancelling word: "thôi không cần sửa nữa nhé".
CANCEL_FILLER = frozenset(
    "di nhe nha nua a vay minh toi ban ok oke duoc roi cam on cam_on sua doi xoa gi dau khong "
    "de sau do it the thanks thank you please edit that this".split()
)
REPLY_CHARS = 160


def opens_with(words):
    """(marked, plain) patterns for a message that starts with one of ``words``."""
    lead = r"^\s*(?:(?:hãy|giúp|nhờ|bạn|mình|tôi|cho|thôi|à|ừ|vậy|thế|please)\s+)*"
    return re.compile(rf"{lead}(?:{words})\b"), re.compile(
        rf"{fold(lead)}(?:{fold(words)})\b"
    )


# "Tăng ca làm của Hạnh lên 25" changes a file too; asks_edit knows no such verb.
RAISES = opens_with(
    "tăng|giảm|nâng|hạ|lùi|dời|hoãn|raise|increase|decrease|reduce|lower|postpone"
)
# A reply that starts another task does not answer the question about the edit.
OTHER_TASK = opens_with(
    "vẽ|tóm tắt|tính|dịch|phân tích|liệt kê|so sánh|giải thích|kiểm tra|đọc|tìm|tạo|soạn|"
    "biết|xem|draw|plot|summarize|translate|explain|list|compare|analyze|create|show"
)


NO_SUCH_EDIT = "Tôi chưa làm được việc này trong tệp có sẵn"


def wants_change(text):
    """Whether a message asks to change a file, "tăng" and "lùi" included."""
    return asks_edit(text) or ("?" not in text and Said(text).has(RAISES))


def observation(question):
    """The tool result of a call that edited nothing; the host shows the question itself."""
    return (
        "CHƯA sửa gì và chưa lưu tệp nào: lời người dùng chưa đủ rõ. Không gọi lại công cụ "
        f"trong lượt này và không tự chọn. Host đang hỏi người dùng: {question}"
    )


def calls_off(text):
    """Whether a message only calls the edit off ("thôi khỏi", "không cần sửa nữa")."""
    said = Said(text)
    if not said.has(CANCELS):
        return False
    marked, plain = CANCELS
    rest = (
        plain.sub(" ", said.folded)
        if said.unmarked
        else fold(marked.sub(" ", " ".join(spoken_words(said.text))))
    )
    return set(rest.split()) <= CANCEL_FILLER


def edit_verbs(text):
    """The edit verbs of a message, folded; every way to say "change" counts as one."""
    said = Said(text)
    typed = " ".join(spoken_words(said.text))
    found = (EDIT_ASK_PLAIN if said.unmarked else EDIT_ASK).findall(typed)
    return {"sua" if CHANGES.fullmatch(fold(verb)) else fold(verb) for verb in found}


def same_edit(first, reply):
    """Whether "sửa khu B" goes on with the edit asked for before, not with a new one."""
    # "sửa dòng 4" names a place the question listed; any other number is a new value.
    rest = re.sub(
        r"\b(?:dong|hang|row|slide|trang|khoi|o)\s+(?:so |thu )?[a-z]{0,2}\d+\b",
        " ",
        fold(reply),
    )
    if re.search(r"\d", rest) or QUOTED.search(reply):
        return False
    # "Giảm lương xuống 5" is a change like any other, so "sửa dòng 2" goes on with it.
    raised = {"sua"} if Said(first).has(RAISES) else set()
    return edit_verbs(reply) <= edit_verbs(first) | raised


def exchange(messages):
    """(edit request, short reply) when the last user message answers a turn that saved nothing.

    Only the user's own two messages are read out; the assistant's turn between them must end
    with the host's status line for a turn without a file. None otherwise.
    """
    if len(messages) < 3:
        return None
    turns = messages[-3:]
    if [item.get("role") for item in turns] != ["user", "assistant", "user"]:
        return None
    first, asked, reply = (item.get("content") for item in turns)
    if not all(
        isinstance(text, str) and text.strip() for text in (first, asked, reply)
    ):
        return None
    if len(reply) > REPLY_CHARS or not wants_change(first):
        return None
    if Said(reply).has(OTHER_TASK):
        return None
    if wants_change(reply) and not calls_off(reply) and not same_edit(first, reply):
        return None
    if NO_SUCH_EDIT in asked:
        # Nothing was open: the next message is a request of its own (2026-12-31).
        return None
    if NOTHING_SAVED not in asked or "?" in reply:
        return None
    return first.strip(), reply.strip()


def answered(messages):
    """The edit request joined with the short reply that settles it ("khu B"), or None."""
    found = exchange(messages)
    if found is None or calls_off(found[1]):
        return None
    return "\n".join(found)


def dropped(messages):
    """Whether the short reply only calls the edit off ("thôi khỏi")."""
    found = exchange(messages)
    return found is not None and calls_off(found[1])


def resumed_messages(messages, joined):
    """The conversation for the agent, its last message saying what the reply completes."""
    last = messages[-1]
    content = (
        f"{last['content']}\n\n[Host] Đây là câu trả lời cho câu hỏi ngay trên. Yêu cầu sửa "
        f"tệp đầy đủ của người dùng: {' — '.join(joined.splitlines())}. Hãy gọi "
        "file.edit_plan ngay với yêu cầu đầy đủ đó."
    )
    return [*messages[:-1], {**last, "content": content}]
