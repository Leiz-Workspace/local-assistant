"""Whether a turn with the user's files keeps the measured data path (ADR-230 §17).

``file.edit_plan`` replaces ``code.run`` on every turn whose
conversation holds a file. A request to compute or draw a chart from data needs
``code.run``, so such a turn keeps the measured data path. An edit request
always keeps the measured edit path. Only the user's own latest message is read, never file
or tool text.
"""

from __future__ import annotations

import re
import unicodedata

from src.application.services.code_intent import code_intent, explicit_run
from src.application.services.file_claim_guard import fold
from src.application.services.file_edit_intent import QUOTED_SPAN, asks_edit

# Phrases that hold an edit verb but describe data or ask for an answer: "sự thay đổi",
# "đưa ra", "the change in". They are removed before the edit check.
_NOT_EDITS = (
    r"(?:sự|mức|độ|những|các|tỷ lệ|tỉ lệ|xu hướng|phần trăm) (?:thay đổi|chuyển dịch)"
    r"|thay đổi (?:theo|qua|giữa)|đưa ra|đưa cho|thay vì|tăng thêm|giảm bớt"
)
_NOT_EDITS_ENGLISH = (
    r"(?:the|rate of|percent|percentage|monthly|yearly|annual) changes?"
    r"|change (?:in|over|between|from) (?:the )?(?:time|months?|years?|quarters?)"
)
_IDIOMS = re.compile(rf"\b(?:{_NOT_EDITS}|{_NOT_EDITS_ENGLISH})\b", re.IGNORECASE)
_IDIOMS_PLAIN = re.compile(
    rf"\b(?:{fold(_NOT_EDITS)}|{_NOT_EDITS_ENGLISH})\b", re.IGNORECASE
)
# Edit requests that name no verb of ``asks_edit``: "append a total row", "tô đậm dòng tổng",
# "ô B3 phải là 12", "viết tổng vào ô B10".
_MORE_EDITS = (
    r"tô|bôi|in đậm|in nghiêng|làm đậm|gạch chân|phải là|viết (?:lại|vào|tiếp)"
    r"|(?:tạo|viết|đặt|lập) (?:\S+ ){0,6}?(?:dòng|hàng|cột|sheet|slide)"
    r"|vào (?:ô|cột|dòng|hàng|cuối|đầu|file|tệp|bảng|sheet|slide)"
)
_MORE_EDITS_ENGLISH = (
    r"append|highlight|bold|italic|underline|should (?:read|be|become|say)"
    r"|(?:put|write|set|make) (?:\S+ ){0,6}?(?:row|column|cell|sheet|slide|bold)"
)
_EDITS = re.compile(rf"\b(?:{_MORE_EDITS}|{_MORE_EDITS_ENGLISH})\b")
_EDITS_PLAIN = re.compile(rf"\b(?:{fold(_MORE_EDITS)}|{_MORE_EDITS_ENGLISH})\b")
# ``file.edit_plan`` has no chart operation, so a request to make a chart from an attached
# data file needs a program even when it also says "insert" or "change".
_CHART = re.compile(
    r"\b(?:(?:vẽ|tạo|làm|xuất|plot|draw|make|create|render) (?:\S+ ){0,3}?"
    r"|(?:thêm|chèn|add|insert) (?:(?:một|1|a|an|the) )?)"
    r"(?:biểu đồ|đồ thị|chart|graph|plot)\b"
    # The same request typed without diacritics.
    r"|\b(?:(?:ve|tao|lam|xuat) (?:\S+ ){0,3}?|(?:them|chen) (?:(?:mot|1) )?)"
    r"(?:bieu do|do thi)\b"
)


# A message that opens with the verb and names a row, a column, a cell or a slide is an order:
# "Thêm một dòng…", "Trong bảng, đổi cột …". Without such a unit the same verb may ask for
# anything ("Chuyển nội dung này thành thơ", "Đổi 500 USD sang VND"), and after another request it
# only narrows that one ("Tóm tắt tệp này, bỏ dòng đầu").
_ORDER_WORDS = (
    "thêm|chèn|sửa|xóa|xoá|bỏ|gỡ|thay|đổi|cập nhật|chỉnh|điều chỉnh|nhân đôi|nhân bản|sao chép|"
    "hoán đổi|di chuyển|chuyển|dời|định dạng"
)
_ORDER_ENGLISH = "add|insert|edit|update|change|replace|delete|remove|rename|duplicate|swap|move|fix|correct"
_ORDER_UNITS = r"dòng|hàng|cột|ô|sheet|slide|trang tính|rows?|columns?|cells?"
# Typed without accents "dong" is "đồng" as well as "dòng", so only these units count there.
_PLAIN_UNITS = r"sheet|slide|rows?|columns?|cells?"
_CLAUSE_HEAD = (
    r"^(?:(?:trong|ở|tại|o|tai|in|on|at) [^.,;:!?]{1,80}, ?)?"
    r"(?:(?:hãy|hay|please|bạn hãy|ban hay) )?"
)
_ORDER = re.compile(
    rf"{_CLAUSE_HEAD}(?:{_ORDER_WORDS}|{_ORDER_ENGLISH})\b(?! qua\b)"
    rf"[^.,;:!?]*?\b(?:{_ORDER_UNITS})\b"
)
_ORDER_PLAIN = re.compile(
    rf"{_CLAUSE_HEAD}(?:{fold(_ORDER_WORDS)}|{_ORDER_ENGLISH})\b(?! qua\b)"
    rf"[^.,;:!?]*?\b(?:{_PLAIN_UNITS})\b"
)


def _words(text: str) -> str:
    """The request's own words: quoted text and file names left out, lower case, NFC."""
    text = unicodedata.normalize("NFC", QUOTED_SPAN.sub(" ", text)).lower()
    return " ".join(text.split())


def wants_edit(text: str) -> bool:
    """``asks_edit`` without the data idioms, plus the requests it has no verb for."""
    typed = _words(text)
    plain = fold(typed) == typed
    rest = (_IDIOMS_PLAIN if plain else _IDIOMS).sub(" ", text)
    if asks_edit(rest):
        return True
    return (_EDITS_PLAIN if plain else _EDITS).search(_words(rest)) is not None


def orders_edit(text) -> bool:
    """True when the message plainly orders an edit of a part only a file has.

    Any other message with edit words may mean something else, and CORE is asked about it.
    """
    if not isinstance(text, str) or not wants_edit(text):
        return False
    typed = _words(text)
    return (_ORDER_PLAIN if fold(typed) == typed else _ORDER).search(typed) is not None


def keeps_data_path(text, *, data_attachments=0, creating=False) -> bool:
    """True when the message needs ``code.run`` and asks for no edit ``file.edit_plan`` does.

    ``data_attachments`` counts this turn's data files, the only files that path can read.
    """
    if not isinstance(text, str) or not text.strip():
        return False
    if not code_intent(text, data_attachments=data_attachments, creating=creating):
        return False
    if data_attachments > 0 and (_CHART.search(_words(text)) or explicit_run(text)):
        return True
    return not wants_edit(text)
