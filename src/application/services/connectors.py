"""Native connector registry core: host-written manifests and a per-turn runtime (P8 8.2b).

ADR-213 §3: a native connector (Google first, P8 8.4) is described by a closed manifest the
host writes: pinned base URLs, pinned scopes and a closed tool list (dotted lowercase name
``<connector>.<service>.<operation>``, effect R, A, W or X, host-written description, a
strict Pydantic input model bound to its SHA-256 schema digest). Remote metadata is never
authority. A runtime builds one turn instance per signaled chat turn and the host closes
it in ``finally``. A, W and X tools never run inside a chat turn: the loop stops for the
owner's approval card (ADR-213 §18, §19) and only the approve route runs the stored call.
Nothing real is wired by this module: without an injected runtime the product behaves
exactly as before.
"""

from __future__ import annotations

import inspect
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel

from src.application.services import capabilities
from src.application.services.mcp_adapter import McpError, schema_digest
from src.application.services.signal_terms import fold, mentions, terms

logger = logging.getLogger(__name__)

EFFECTS = frozenset({"R", "A", "W", "X"})
# Effects that change something on the remote side: each call needs an approval card.
ACTION_EFFECTS = frozenset({"A", "W", "X"})
MAX_DESCRIPTION = 512
# The Google connector has 23 tools with every opt-in on (ADR-213 §19).
MAX_MANIFEST_TOOLS = 32
# The Google connector pins five API hosts (ADR-213 §17).
MAX_BASE_URLS = 8
MAX_SCOPES = 8
MAX_SCOPE_CHARS = 256
MAX_KEYWORDS = 8
MAX_KEYWORD_CHARS = 64
CONNECTOR_ID = re.compile(r"[a-z][a-z0-9]{0,31}")
TOOL_NAME = re.compile(
    r"[a-z][a-z0-9]{0,31}\.[a-z][a-z0-9]{0,31}\.[a-z][a-z0-9_]{0,63}"
)
HASH = re.compile(r"[0-9a-f]{64}")
# Names a connector may not take: the MCP prefix, "skill" and every built-in tool group.
RESERVED_IDS = frozenset(
    {"mcp", "skill"} | {name.split(".", 1)[0] for name in capabilities.names()}
)
# A link to one of these hosts in the user's text signals the services it serves.
SIGNAL_HOSTS = {
    "docs.google.com": frozenset({"docs", "sheets", "slides", "drive"}),
    "drive.google.com": frozenset({"drive"}),
    "sheets.google.com": frozenset({"sheets"}),
}
# A docs.google.com link whose first path segment names the editor signals that editor's
# service first, then Drive, instead of every editor service.
SIGNAL_PATHS = {
    "document": "docs",
    "spreadsheets": "sheets",
    "presentation": "slides",
}
# Edit verbs in the owner's own words (ADR-213 §19 Amendment 1, §22): with a
# docs.google.com editor link they offer that editor's W tools (never X); the approval
# card still gates every write. Ambiguous short forms are left out: "them" (an English
# pronoun), a bare "thay"/"đổi" (only "… thành/bằng/sang …" counts) and unaccented
# words that are many Vietnamese words at once ("doi", "chen", "dien").
EDIT_TERMS = terms(
    "thêm",
    "sửa",
    "sua",
    "chỉnh",
    "chinh sua",
    "thay thế",
    "thay the",
    "cập nhật",
    "cap nhat",
    "chèn",
    "bổ sung",
    "viết tiếp",
    "viết thêm",
    "ghi vào",
    "ghi vao",
    "ghi đè",
    "điền vào",
    "đặt ô",
    "add",
    "append",
    "edit",
    "update",
    "replace",
    "insert",
    "modify",
    "fill in",
    floor=2,
)
# "thay X thành Y", "đổi X sang Y", "change X to Y": a substitution with its target.
EDIT_PATTERNS = (
    re.compile(r"(?<!\w)(?:thay|đổi)(?!\w).{0,80}?(?<!\w)(?:thành|bằng|sang)(?!\w)"),
    re.compile(r"(?<!\w)change(?!\w).{0,80}?(?<!\w)to(?!\w)"),
)
# Read-only phrases that hold an edit word ("đọc thêm", "thay vì", "latest update"),
# removed before the verb check.
READ_ONLY_PHRASES = re.compile(
    r"(?<!\w)(?:"
    r"(?:đọc|xem|biết|nói|giải thích|tìm hiểu|kể|hỏi|hiểu|nghe|cho biết) thêm"
    r"|thêm (?:về|chi tiết|thông tin|nữa)"
    r"|(?:bản|đoạn|phần|mục|tin|lần|lịch sử) (?:cập nhật|bổ sung|sửa đổi|chỉnh sửa)"
    r"|thay vì|thay đổi gì|có gì thay đổi"
    r"|(?:latest|recent|last|new|any|the) updates?|updates? (?:in|on|about|from|of)"
    r"|edit (?:history|policy|mode|access|rights|permissions?)"
    r"|change ?log"
    r")(?!\w)"
)
# Any URL-like token: a scheme, or a host with a dot followed by a path or a word end
# (a bare "github.com/x/edit" or a Google host), removed before the verb check.
URL_TEXT = re.compile(
    r"\S*(?:[a-z][a-z0-9+.-]*://|(?:[\w-]+\.)+[a-z]{2,}(?:/|(?!\w)))\S*"
)


def edit_requested(folded):
    """Whether the owner's own words (outside links and read-only phrases) ask to edit."""
    text = READ_ONLY_PHRASES.sub(" ", URL_TEXT.sub(" ", folded))
    return mentions(text, EDIT_TERMS) or any(
        pattern.search(text) is not None for pattern in EDIT_PATTERNS
    )


# X intents in the owner's own words (ADR-213 §28, owner 2026-12-17 "Nới từ khóa X"): an
# instruction to send or delete, on a turn that already signals that service. Never from
# a link alone, never from tool output (the text is the owner's latest message), and every
# call still waits for the owner's card. An instruction is a clause that starts with the
# verb (after a polite opener: "bạn", "giúp tôi", "please", "can you") or that names its
# object first and ends on the verb ("cuộc họp đó hủy giúp tôi"). A clause that opens with
# anything else (a subject such as "tôi"/"hôm qua mình", "nếu", "có nên", "làm sao", "how",
# "did I") reports, asks or plans, and offers no X tool; so does a clause that ends on a
# question particle without a polite request, a report ("xóa nhầm", "gửi … hôm qua", "bị
# lỗi"), or one about another place (máy tính, zoom). This reads common phrasings, not all
# of them (§28.3 lists what it misses); a wrong guess costs a slot and, at worst, a card
# the owner declines. Only a bounded window of the message is read, so the patterns stay
# linear.
X_WINDOW = 2000
X_CLAUSE = 400
_TAIL = (
    r"(?: (?:đi|luôn|ngay|giúp|giùm|dùm|hộ|tôi|mình|em|anh|chị|nhé|nha|với|nó|it|them"
    r"|now|please|for me|cho tôi|cho mình|cho em|ngay lập tức|right away|hết|được không"
    r"|được ko|dc ko|đc ko|đc không|dc không))*"
)
_V_SEND = r"(?:gửi(?! gắm)|gui|send|shoot)"
_V_DELETE = r"(?:xóa|xoá|xoa|hủy|huỷ|huy|delete|remove|cancel|get rid of)"
_V_MOVE = (
    r"(?:chuyển|chuyen|bỏ(?! qua)|cho|đưa(?! ra)|vứt|ném|quăng|move|send(?! me| us)"
    r"|put(?! together)|throw|drag)"
)
_V_REPLY = (
    r"(?:gửi trả lời|gửi phản hồi|trả lời(?! của)|tra loi|reply(?: to)?|phản hồi(?! của)"
    r"|respond(?: to)?)"
)
_V_ANY = rf"(?:{_V_SEND}|{_V_DELETE}|{_V_MOVE}|{_V_REPLY}|trash|email|mail)"
_MAIL = r"(?:thư|email|e-mail|mail|gmail|message)"
_DRAFT = r"(?:bản nháp|ban nhap|thư nháp|email nháp|mail nháp|nháp|drafts?)"
_FILE = (
    r"(?:tệp tin|tệp|tep|tập tin|file|files|thư mục|thu muc|folder|folders|tài liệu|tai lieu"
    r"|documents?|docs?|bảng tính|bang tinh|spreadsheets?|sheets?|bài thuyết trình"
    r"|bản trình chiếu|presentations?|decks?|ảnh|hình ảnh|hình|photos?|images?|videos?"
    r"|pdfs?)"
)
_EVENT_NOUN = (
    r"(?:sự kiện|su kien|cuộc họp|cuoc hop|buổi họp|buoi hop|lịch họp|lich hop|lịch hẹn"
    r"|lich hen|cuộc hẹn|cuoc hen|buổi hẹn|cuộc gọi|hẹn|họp|events?|meetings?"
    r"|appointments?|stand-?ups?|syncs?|calls?|interviews?)"
)
_EVENT = rf"(?:{_EVENT_NOUN}|lịch(?! sử| trình| google| của)|lich(?! su| google))"
_TRASH = r"(?:thùng rác|thung rac|sọt rác|trash|bin|recycle bin)"
# A quoted title stands for the object without saying whether it is a file or an event.
QUOTE_MARK = "⟦tên⟧"
# Words that may stand between a delete verb and its file: the file follows the verb
# directly, so "xóa đoạn đầu trong tài liệu" (an edit) is not a request to trash it.
_FILL = (
    r"(?:(?:đi|giúp|giùm|dùm|hộ|ngay|luôn|tôi|mình|em|anh|chị|cho tôi|cho mình|cho em|cái"
    r"|các|những|mấy|tất cả|toàn bộ|hết|một|chiếc|vĩnh viễn|google|the|this|that|these"
    r"|those|my|our|a|an|all|please|for me|old|cũ|\d{1,3}) )*"
)
# A word that only names a Drive or Calendar place (the object can be any noun).
_DRIVE_AT = r"(?:google drive|gg drive|gdrive|my drive|drive)"
_CAL_AT = (
    r"(?:google calendar|gg calendar|gcal|calendar|lịch google|google lịch|lich google"
    r"|lịch của (?:tôi|mình|em)|lịch(?! sử| trình))"
)
_AT = r"(?:trên|tren|trong|ở|khỏi|khoi|from|on|in|off)"
# A delete whose object is a setting, a share, a part or a history of the file or event
# edits it ("hủy chia sẻ tệp", "xóa nhắc nhở cuộc họp", "xóa quyền truy cập").
_SETTING = (
    r"(?:chia sẻ|quyền|truy cập|liên kết|link|bình luận|nhận xét|comment|comments|phiên bản"
    r"|lịch sử|version|versions|history|sharing|access|permissions?|mô tả|ghi chú|nhắc nhở"
    r"|nhắc|thông báo|lặp lại|địa điểm|khách mời|người tham dự|tiêu đề|phòng|màu|đồng bộ"
    r"|reminders?|notifications?|description|recurrence|attendees?|guests?|location|title"
    r"|sync|color|colour|danh sách|nhãn|dấu sao|star|label|holiday|nội dung|dữ liệu|chữ"
    r"|text|content|data|tài liệu tham khảo|references?)"
)
X_SETTING = re.compile(rf"^{_V_DELETE}(?: \S+){{0,4}}? {_SETTING}(?!\w)")
X_INTENTS = {
    "gmail.send_draft": re.compile(rf"^{_V_SEND}(?!\w)(?: \S+){{0,4}}? {_DRAFT}(?!\w)"),
    "gmail.send": re.compile(
        rf"^{_V_SEND}(?!\w)(?: \S+){{0,6}}? (?<!about )(?<!về ){_MAIL}(?!\w)"
        rf"|^{_V_SEND}(?!\w)(?: (?!qua|bằng|từ|trong|via)\S+){{1,10}}? (?:qua|bằng|via|through|using|by|with)"
        r" (?:google )?(?:gmail|e-?mail|mail)(?!\w)"
        r"|^(?:email|mail) (?:cho |to )?\S*@\S+"
        r"|^(?:email|mail) (?:cho|to) \S+(?: \S+){0,3}? (?:nói|báo|rằng|là|that|saying|about)(?!\w)"
        rf"|^{_V_REPLY}(?: \S+){{0,3}}? {_MAIL}(?!\w)"
    ),
    "calendar.delete_event": re.compile(
        rf"^(?:{_V_DELETE}|bỏ) {_FILL}(?:{_EVENT}|{QUOTE_MARK})(?!\w)"
        rf"|^{_V_DELETE}(?!\w)(?: (?!trong|của|khỏi|ở|from|in|of|on|inside){_FILE}?\S+){{0,3}}?"
        rf" {_EVENT}(?!\w)"
        rf"|^{_V_DELETE}(?!\w)(?: \S+){{0,8}}? {_AT} (?:my |the )?{_CAL_AT}(?!\w)"
    ),
    "drive.trash": re.compile(
        rf"^{_V_DELETE} {_FILL}{_FILE}(?!\w)"
        rf"|^{_V_DELETE}(?!\w)(?: \S+){{0,8}}? {_AT} (?:my |the )?{_DRIVE_AT}(?!\w)"
        rf"|^{_V_MOVE}(?!\w)(?: \S+){{0,12}}? (?:vào|vao|sang|to|in|into) (?:the )?{_TRASH}(?!\w)"
        r"|^trash (?!folder (?:on|trên|is|có|của|in|ở)|folder$)"
        rf"(?:{_FILL}{_FILE}|the|this|that|these|those|my|all|it|them|tệp)(?!\w)"
        r"(?! (?:có|còn|gồm|has|contains|is|đầy))"
    ),
}
# With a link in the clause, a delete trashes the file only when the file is the whole
# object ("xóa tài liệu này <link>"), not a part of it ("xóa tài liệu tham khảo cuối").
_END = (
    rf"(?: (?:này|nay|đó|kia|ấy|this|that|it|tệp|{_DRIVE_AT}|trên|khỏi|from|on|in|my"
    r"|đi|luôn|ngay|giúp|giùm|dùm|hộ|tôi|mình|em|anh|chị|nhé|nha|với|please|for me"
    r"|cho tôi|cho mình|cho em|hết|được không|được ko|dc ko|đc ko|đc không|dc không))*$"
)
# With a link, a picture or a video is part of the linked document, not the file.
_WHOLE_FILE = (
    r"(?:tệp tin|tệp|tep|tập tin|file|thư mục|folder|tài liệu|tai lieu|document|doc"
    r"|bảng tính|bang tinh|spreadsheet|sheet|bài thuyết trình|bản trình chiếu|presentation"
    r"|deck|pdf)"
)
X_LINKED_TRASH = re.compile(
    rf"^{_V_DELETE} {_FILL}{_WHOLE_FILE}{_END}"
    rf"|^{_V_MOVE}(?!\w)(?: \S+){{0,12}}? (?:vào|vao|sang|to|in|into) (?:the )?{_TRASH}(?!\w)"
    rf"|^trash {_FILL}{_WHOLE_FILE}{_END}"
)
# The object first, the verb last: "cuộc họp đó hủy giúp tôi", "tệp này xóa đi". Not after
# a subject, an aspect, a passive or a modal ("bị hủy", "đã gửi", "không được xóa").
_NOT_ORDER = (
    r"(?<!tôi )(?<!mình )(?<!em )(?<!bị )(?<!đã )(?<!được )(?<!vừa )(?<!mới )(?<!đang )"
    r"(?<!sắp )(?<!sẽ )(?<!không )(?<!chưa )(?<!chẳng )(?<!thể )(?<!muốn )(?<!định )"
    r"(?<!xuất )(?<!động )(?<!cần )(?<!nên )(?<!phải )"
)
_OF_TAIL = rf"(?: (?:này|đó|kia|ấy|tệp))*{_TAIL}"
X_OBJECT_FIRST = {
    "gmail.send_draft": re.compile(
        rf"(?:^|\s){_DRAFT}(?: \S+){{0,5}}? {_NOT_ORDER}{_V_SEND}{_OF_TAIL}$"
    ),
    "calendar.delete_event": re.compile(
        rf"(?:^|\s){_EVENT}(?: \S+){{0,6}}? {_NOT_ORDER}{_V_DELETE}{_OF_TAIL}$"
    ),
    "drive.trash": re.compile(
        rf"(?:^|\s){_FILE}(?: \S+){{0,6}}? {_NOT_ORDER}{_V_DELETE}{_OF_TAIL}$"
    ),
}
# A verb with no object ("tìm … rồi xóa đi", "find it and delete it", "xóa hết") takes the
# object the rest of the message names. "gửi tôi" (show it to me) is not a send.
_SELF = r"(?:tôi|mình|em|me|cho tôi|cho mình|cho em|lại cho tôi|lại cho mình)"
X_BARE = re.compile(
    rf"^(?:(?P<reply>{_V_REPLY})(?: (?!là|rằng)\S+){{0,3}}?(?= (?:là|rằng|that|saying) )"
    rf"|(?P<reply_bare>{_V_REPLY})|(?P<send>{_V_SEND})(?! {_SELF}(?!\w))|(?P<delete>{_V_DELETE}))"
    r"(?: (?:nó|chúng|cái đó|cái này|đó|này|it|them|that|this|those|all|luôn|hết|tất cả"
    r"|toàn bộ|all of them))*"
    r"(?: (?:là|rằng|that|saying)(?: .*)?)?"
    rf"{_TAIL}$"
)
X_TO_SELF = re.compile(
    rf"^(?:{_V_SEND}) (?:{_SELF}|lại {_SELF})(?!\w)"
    r"(?!.*(?<!\w)(?:một|1|an|a) (?:email|thư|mail|message|lá thư)(?!\w))"
)
# Openers that may stand before the verb of an instruction; longer ones first.
_OPENERS = sorted(
    (
        "aevra ơi",
        "aevra",
        "bạn ơi",
        "bạn",
        "ban",
        "em ơi",
        "anh ơi",
        "chị ơi",
        "mai",
        "sáng mai",
        "chiều mai",
        "tối mai",
        "ngày mai",
        "chiều nay",
        "tối nay",
        "tuần sau",
        "lát nữa",
        "lát",
        "em",
        "hey",
        "ok vậy",
        "okie",
        "okay",
        "ok",
        "ừ thì",
        "ừ",
        "uh",
        "dạ",
        "vâng",
        "vậy thì",
        "vậy",
        "thế thì",
        "thế",
        "giờ thì",
        "bây giờ thì",
        "bây giờ",
        "giờ",
        "thôi thì",
        "thôi",
        "chỉ cần",
        "chỉ",
        "giúp t",
        "cho t",
        "hộ t",
        "now",
        "then",
        "also",
        "just",
        "và",
        "rồi",
        "sau đó",
        "tiếp theo",
        "tiện thể",
        "nhân tiện",
        "luôn tiện",
        "luôn",
        "nhớ",
        "hãy",
        "làm ơn",
        "lam on",
        "vui lòng",
        "nhờ aevra",
        "nhờ bạn",
        "nhờ",
        "giúp tôi",
        "giúp mình",
        "giúp em",
        "giúp anh",
        "giúp",
        "giup",
        "hộ tôi",
        "hộ mình",
        "hộ em",
        "hộ anh",
        "hộ",
        "giùm tôi",
        "giùm",
        "dùm",
        "cho tôi",
        "cho mình",
        "cho em",
        "cho anh",
        "thử",
        "please",
        "pls",
        "kindly",
        "can you",
        "could you",
        "would you",
        "will you",
        "go ahead and",
        "help me",
        "i want you to",
        "i need you to",
        "i'd like you to",
        "i want to",
        "i'd like to",
        "i need to",
        "let's",
        "let us",
        "tôi muốn",
        "tôi cần",
        "mình muốn",
        "mình cần",
        "em muốn",
        "em cần",
        "anh muốn",
        "anh cần",
        "toi muon",
        "minh muon",
        "bạn có thể",
        "có thể",
        "nếu có thì",
        "nếu thấy thì",
        "nếu còn thì",
        "nếu có",
        "nếu thấy",
        "thì",
    ),
    key=len,
    reverse=True,
)
X_OPENER = re.compile(
    r"^(?:[-*•>]+ |\d{1,2}[.)] )?(?:(?:"
    + "|".join(re.escape(word) for word in _OPENERS)
    + r"|(?:use|dùng|sử dụng|vào|mở|trên|trong|qua|bằng) (?:google )?(?:gmail|drive"
    r"|calendar|lịch google|google drive|google calendar)(?: (?:to|để|và|rồi))?"
    r"|nếu (?:có|thấy|tìm thấy|còn)(?: \S+){0,4}? thì"
    r"|thứ (?:\d|hai|ba|tư|năm|sáu|bảy) (?:này|tới)"
    r"|(?:hôm nay|sáng nay)(?=.*(?<!\w)(?:giúp|giùm|dùm|hộ|nhé|nha|nhớ|làm ơn|please)(?!\w))"
    r") )*"
)
X_POLITE = re.compile(
    r"(?<!\w)(?:giúp|giùm|dùm|hộ|nhé|nha|làm ơn|nhờ|vui lòng|cho tôi|cho mình|cho em"
    r"|please|pls|can you|could you|would you|will you|bạn có thể)(?!\w)"
)
# "… được không?" after a specific request asks politely; after a bare object it asks
# about ability, which X_CAPABILITY catches.
X_CAN_I = re.compile(r"(?<!\w)(?:được không|được ko|dc ko|đc ko|đc không|dc không)$")
X_QUESTION_TAIL = re.compile(
    r"(?<!\w)(?:chưa|chua|không|khong|ko|hông|hok|k|chăng|sao|à|hả|hở|nhỉ|thế nào|ra sao"
    r"|có gì|bao nhiêu|bao lâu|nào|gì|hay không|hay chưa|được không|được ko|dc ko|đc ko"
    r"|đc không|dc không)$"
)
# A how-to or which-way question closes the sentence: "xóa tệp trên drive, làm thế nào?"
X_HOWTO = re.compile(
    r"(?<!\w)(?:làm (?:thế|như thế) nào|làm sao|bằng cách nào|như thế nào|thế nào|ra sao"
    r"|how (?:do|can|to)|hay là|hay không|hay chưa|or not)(?!\w)"
)
# The body of the mail after a colon or a "saying" word is not part of the instruction.
X_BODY = re.compile(
    r":|(?<!thông)(?<!có)(?<!thể) (?:nói|báo(?! cáo)|bảo|hỏi|nhắc|rằng|that|saying|asking"
    r"|telling|with the (?:subject|body|text)|kèm|xin lỗi|xác nhận|thông báo|cảm ơn"
    r"|chúc mừng|về việc|vì|phàn nàn|khiếu nại|because|about|attaching|thanking)(?!\w)"
    r"|^(?:nói|bảo|hỏi|nhắn|rằng|là)(?!\w)"
)
# A clause about another place than the signaled Google service, unless it names that too.
X_ELSEWHERE = re.compile(
    r"(?<!\w)(?:trên|trong|ở|khỏi|qua|bằng|from|on|in|via|using|through) (?:cái |the |my )?"
    r"(?:máy tính|máy|laptop|pc|server|máy chủ|ổ cứng|ổ [cde]|usb|desktop|outlook|zoom"
    r"|teams|slack|dropbox|onedrive|icloud|thunderbird|repo|github|local|điện thoại"
    r"|phone|app)(?!\w)|(?<!\w)(?:drive|ổ) [c-z](?!\w)"
)
X_GOOGLE_PLACE = re.compile(
    r"(?<!\w)(?:google drive|my drive|gdrive|gmail|google calendar|lịch google|gcal)(?!\w)"
)
# A report of the past or of a failure: "xóa nhầm", "gửi … hôm qua", "… mà chưa thấy",
# "bị lỗi", "mãi không được".
X_REPORT = re.compile(
    r"(?<!\w)(?:hôm qua|hom qua|hôm trước|hôm kia|tuần trước|tháng trước|năm ngoái"
    r"|lúc sáng|lúc nãy|hồi nãy|ban nãy|vừa nãy|lâu rồi|hôm thứ \w+|từ (?:hôm|tuần|tháng)"
    r"|yesterday|last (?:week|month|night)|ago)(?!\w)"
)
# A mistake or a failure is a report even when a time word names the object.
X_REPORT_ALWAYS = re.compile(
    r"(?<!\w)(?:(?:gửi|gui|xóa|xoá|hủy|huỷ|chuyển) nhầm|lỡ (?:tay )?(?:gửi|xóa|xoá|hủy|huỷ"
    r"|chuyển)|^lỡ|(?:sent|deleted|cancell?ed|trashed)(?: \w+){0,3} (?:by mistake|accidentally)"
    r"|accidentally (?:sent|deleted|cancell?ed|trashed)|mà (?:chưa|vẫn|sao)"
    r"|mà không(?! còn| cần| ai)|(?<!file )(?<!tệp )(?:bị|gặp) lỗi$|lỗi \d{3}"
    r"|lỗi (?:quá|hoài|mãi|rồi)|mãi không|(?<!nó )vẫn không|không (?:gửi|xóa|xoá|hủy|huỷ)"
    r" được|failed|fails|bounced|error \d{3})(?!\w)"
)
# "Hủy cuộc họp hôm qua" deletes yesterday's event: a time word right after an event or
# file object names it, so the report check skips a delete whose object comes first.
X_TIMED_OBJECT = re.compile(
    rf"^(?:{_V_DELETE}|{_V_SEND}) {_FILL}(?:{_EVENT}|{_FILE}|{_DRAFT})(?: \S+){{0,3}}?"
    r" (?:hôm qua|hôm kia|tuần"
    r" trước|tháng trước|yesterday|last week)(?!\w)"
)
X_TECH = re.compile(
    r"(?<!\w)(?:bằng|qua|via|using|with|through) (?:api|smtp|python|code|script|imap)(?!\w)"
)
# "rồi" ends a report ("tôi gửi rồi", "rồi nhé") unless a verb follows ("… rồi xóa nó").
X_THEN = re.compile(
    r",|;| (?:rồi|roi)(?= (?!nhé|nha|mà|đó|ạ|nhưng|chứ|à|hả|chưa)\S)| (?:sau đó"
    r"|then|and then|và sau đó|and|và|thì|nhưng|but) "
)
X_PAST_END = re.compile(
    r"(?<!\w)(?:rồi|roi)(?: (?:nhé|nha|mà|đó|ạ|nhưng|chứ|à|hả|chưa))*$"
)
X_CLAUSES = re.compile(r"([^.!?\n]+)([.!?\n]|$)")
# A send request worded as a draft request ("trả lời … bằng một bản nháp") drafts.
X_DRAFT_ONLY = re.compile(r"(?<!\w)(?:nháp|draft|soạn|xem trước|preview)(?!\w)")
X_DRAFT_ASKED = re.compile(
    r"(?<!\w)(?:(?:soạn|viết|tạo|lưu|làm)(?: \S+){0,3}? nháp|nháp thôi|bản nháp thôi"
    r"|chỉ (?:soạn|viết|nháp)|as a draft|draft (?:a|an|it|the|one)|just draft|only draft"
    r"|(?:xem trước|duyệt|review) (?:trước|first))(?!\w)"
)
X_REPLY = re.compile(rf"^{_V_REPLY}(?!\w)")
# A delete of part of an event ("xóa mô tả của sự kiện", "hủy lặp lại cho sự kiện") or
# of part of a document ("xóa ảnh khỏi tài liệu") edits it.
X_EVENT_PART = re.compile(
    rf" (?:của|khỏi|trong|cho|from|of|for|in) (?:the |this |that |my )?{_EVENT_NOUN}(?!\w)"
)
X_EVENT_WHOLE = re.compile(rf"^{_V_DELETE} {_FILL}(?:{_EVENT}|{QUOTE_MARK})(?!\w)")
X_FILE_WHOLE = re.compile(rf"^{_V_DELETE} {_FILL}{_FILE}(?!\w)")
X_DOC_PART = re.compile(
    r" (?:trong|khỏi|của|from|in|inside|of|on|trên|ở|o) (?:the |this |that |my )?"
    r"(?:tài liệu|bảng tính|bài thuyết trình|bản trình chiếu|báo cáo|slide|slides|document"
    r"|doc|sheet|sheets|spreadsheet|presentation|deck|trang|page|danh sách|list|file|tệp"
    r"|tập tin)(?!\w)"
    r"|(?<!\w)(?:slide|trang|page|tab) (?:\d+|cuối|đầu|last|first)(?!\w)"
    r"|(?<!\w)(?:tài liệu tham khảo|references?|nội dung|content)(?!\w)"
)
# "Can you delete files on google drive?": a bare plural object asks about ability.
X_CAPABILITY = re.compile(
    rf"^(?:{_V_SEND}|{_V_DELETE}|trash) (?:files?|emails?|mails?|thư|tệp|file|events?"
    r"|meetings?|sự kiện|cuộc họp|tài liệu|documents?)(?: (?:on|in|from|via|with|trên"
    r"|trong|qua|bằng|khỏi) \S+(?: \S+)?)?(?: (?:được|dc|đc|ko|không|chưa))*$"
)
# A plan the owner has not settled ("muốn gửi … nhưng chưa biết viết gì").
X_HEDGE = re.compile(
    r"(?<!\w)(?:chưa biết|không biết|not sure|but i don'?t know)(?!\w)"
)
X_KIND = {
    "gmail.send": "send",
    "gmail.send_draft": "send",
    "calendar.delete_event": "delete",
    "drive.trash": "delete",
}
# After a colon, a compose or translate request quotes the text it works on; a first line
# that ends on a colon or announces "below" introduces pasted text.
X_COMPOSE = re.compile(
    r"(?<!\w)(?:soạn|viết|dịch|nháp|nội dung|draft|write|translate|content|body|tóm tắt"
    r"|summari[sz]e|phân tích|analy[sz]e|đọc|read)(?!\w)"
)
X_PASTE_INTRO = re.compile(r"(?:\:|dưới đây|sau đây|below|following)\s*$")
X_WHICH = re.compile(r"(?<!\w)(?:nào|có thể|nên|cần|which|what|can be|should)(?!\w)")
X_SHADOWS = {"gmail.send_draft": "gmail.send"}
# Where the id an X tool needs comes from, when the owner gives no link.
X_FINDERS = {
    "drive.trash": "drive.search",
    "calendar.delete_event": "calendar.list",
}
GOOGLE_HOST = re.compile(r"(?<![\w.-])(?:docs|drive|sheets)\.google\.com(?!\.?[\w-])")
LINK_MARK = "⟦link⟧"
# A word longer than any name the patterns read is dropped first (links are replaced and
# other URLs removed before), so no pattern backtracks over it.
X_LONG_WORD = re.compile(r"\S{120,}")
# Quoted spans (titles, others' words, draft text) and file names stand for an object.
X_QUOTED = re.compile(
    r"\"[^\"\n]{0,300}\"|“[^”\n]{0,300}”|«[^»\n]{0,300}»|‘[^’\n]{0,300}’"
    r"|(?<!\w)'[^'\n]{1,300}'(?!\w)"
)
X_ADDRESS = re.compile(r"[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,8}")
X_FILE_NAME = re.compile(
    r"(?<![\w/])[\w-]{1,80}\.(?:pdf|docx?|xlsx?|pptx?|csv|txt|md|png|jpe?g|gif|zip|mp4"
    r"|mov|odt|ods)(?!\w)"
)
# Service mentions an X intent may lean on, beyond the read tools' own keywords: the X
# instruction already makes the turn about that service.
X_SERVICE_WORDS = {
    "drive": re.compile(
        r"(?<!\w)(?<!hard )(?<!flash )(?<!external )(?<!usb )(?<!test )(?<!thumb )(?<!ổ )"
        r"(?:google drive|gg drive|gdrive|my drive|drive)(?!\w)(?! [a-z]\b)(?! [a-z]:)"
        rf"|{re.escape(LINK_MARK)}"
    ),
    "calendar": re.compile(
        r"(?<!\w)(?:google calendar|gg calendar|gcal|calendar|lịch google|google lịch"
        r"|lich google|lịch của (?:tôi|mình|em|anh|chị)"
        r"|(?:trên|khỏi|trong|vào) lịch(?! sử| trình| học| thi| khám))(?!\w)"
    ),
    "gmail": re.compile(r"(?<!\w)(?:gmail|google mail|gg mail|hộp thư|hop thu)(?!\w)"),
}
_BARE_OBJECTS = {
    "send": (
        ("gmail.send_draft", re.compile(rf"(?<!\w){_DRAFT}(?!\w)")),
        ("gmail.send", re.compile(rf"(?<!\w){_MAIL}(?!\w)")),
    ),
    "reply": (("gmail.send", re.compile(rf"(?<!\w){_MAIL}(?!\w)")),),
    "delete": (
        ("calendar.delete_event", X_SERVICE_WORDS["calendar"]),
        ("drive.trash", X_SERVICE_WORDS["drive"]),
    ),
}


def google_link_words(text):
    """The text with each word that holds a Google editor or Drive link marked as a file."""
    return re.sub(
        r"\S+",
        lambda word: f" tệp {LINK_MARK} " if GOOGLE_HOST.search(word[0]) else word[0],
        text,
    )


# "Làm giúp tôi việc này: xóa …", "Aevra: …" hand over the instruction after the colon.
X_ANNOUNCER = re.compile(
    r"(?:^|\s)(?:(?:các )?việc (?:này|sau)|nhiệm vụ (?:này|sau)|yêu cầu (?:này|sau)"
    r"|(?:these|the following) tasks?|aevra|aevra ơi|bạn ơi|em ơi"
    r"|làm (?:giúp|hộ|giùm) (?:tôi|mình|em)(?: \S+){0,2})$"
)


X_WHO_WHY = re.compile(
    r"(?<!\w)(?:là ai|ai làm|sao không|tại sao|vì sao|là quyết định|là do|why|who did)"
    r"(?!\w)"
)


def x_clauses(text):
    """Yield (clause, asked) for each clause; asked is False for a question or a report."""
    for match in X_CLAUSES.finditer(text):
        sentence, end = match.group(1), match.group(2)
        # Question and hedge words count only outside the mail body ("hỏi … hay …").
        heads = " ".join(
            X_BODY.split(part.strip(), maxsplit=1)[0] for part in X_THEN.split(sentence)
        )
        howto = X_HOWTO.search(heads) is not None
        # "… hay …" weighs two options; "xóa … thì có báo không?" asks what happens.
        howto = howto or re.search(r"\S hay \S", heads) is not None
        if " thì " in sentence and (
            end == "?" or X_QUESTION_TAIL.search(sentence.strip())
        ):
            howto = True
        hedged = X_HEDGE.search(heads) is not None
        asks = end == "?" or X_QUESTION_TAIL.search(sentence.strip()) is not None
        if asks and re.search(r"(?<!\w)có (?!thể)\S", heads):
            howto = True  # "hủy cuộc họp … có gửi thông báo … được không?"
        if X_WHO_WHY.search(heads):
            howto = True
        parts = []
        for part in X_THEN.split(sentence):
            # An announcer ("làm giúp tôi việc này: xóa …") introduces the instruction.
            before, colon, after = part.partition(":")
            if colon and X_ANNOUNCER.search(before.strip()):
                parts += [before, after]
            else:
                parts.append(part)
        for part in parts:
            part = re.sub(r"\s+", " ", part).strip()[:X_CLAUSE]
            if not part:
                continue
            head = X_BODY.split(part, maxsplit=1)[0].strip()
            polite = X_POLITE.search(head) is not None
            body = head != part
            asked = not howto and not X_PAST_END.search(head)
            if X_ELSEWHERE.search(head) and not X_GOOGLE_PLACE.search(head):
                asked = False
            if X_TECH.search(head):
                asked = False  # "gửi email qua gmail bằng API" asks about code
            asked = asked and not hedged
            if (
                asked
                and X_REPORT.search(head)
                and not X_TIMED_OBJECT.match(x_opener_strip(head))
            ):
                asked = False
            if X_REPORT_ALWAYS.search(head):
                asked = False
            can_i = X_CAN_I.search(head) is not None and " có " not in f" {head} "
            if asked and X_QUESTION_TAIL.search(head) and not (polite or can_i):
                asked = False
            if asked and end == "?" and not body and not (polite or can_i):
                asked = False
            yield part, asked


# Parts of a document or an event: a bare "xóa nó đi" after one deletes that part.
X_PART_NOUN = re.compile(
    r"(?<!\w)(?:đoạn|câu|dòng|hàng|cột|ô|slide|trang|phần|(?<!thư )mục|bảng(?! tính)"
    r"|paragraph|line|row|column|cell|section|sentence|mô tả|ghi chú|bình luận|comment"
    r"|chỗ|link|liên kết|khách mời|nội dung)(?!\w)"
)
X_OBJECT_NOUN = re.compile(
    rf"(?<!\w)(?:{_FILE}|{_EVENT_NOUN})(?!\w)|{re.escape(LINK_MARK)}|{re.escape(QUOTE_MARK)}"
    rf"|{X_SERVICE_WORDS['drive'].pattern}|{X_SERVICE_WORDS['calendar'].pattern}"
)
_LAST_OBJECT = (
    ("mail", re.compile(rf"(?<!\w)(?:{_MAIL}|hộp thư|inbox)(?!\w)")),
    (
        "calendar.delete_event",
        re.compile(
            rf"(?<!\w){_EVENT_NOUN}(?!\w)|{X_SERVICE_WORDS['calendar'].pattern}"
        ),
    ),
    (
        "drive.trash",
        re.compile(rf"(?<!\w){_FILE}(?!\w)|{X_SERVICE_WORDS['drive'].pattern}"),
    ),
)


def bare_object(bare, context, text, previous=()):
    """The X intent a verb with no object refers to: the last object named before it."""
    verb = next(
        name
        for name in ("send", "delete", "reply", "reply_bare")
        if bare.groupdict().get(name)
    )
    verb = "reply" if verb == "reply_bare" else verb
    if verb != "delete":
        for key, pattern in _BARE_OBJECTS[verb]:
            if pattern.search(text):
                if key == "gmail.send" and X_DRAFT_ASKED.search(text):
                    return []
                return [key]
        return []
    if not context.strip():
        return []  # "xóa đi" with nothing named before it
    last = context
    clauses = [part for part in previous if not X_CONDITION.match(part.strip())] or [
        part for part in re.split(r",|;|\.| rồi | và | thì ", last) if part.strip()
    ]
    if clauses and X_PART_NOUN.search(clauses[-1]):
        return []  # "đoạn cuối thừa, xóa nó đi" deletes the paragraph
    if clauses and not X_OBJECT_NOUN.search(clauses[-1]):
        return []  # "mấy chỗ trùng lặp thì xóa đi": the topic is not a file or an event
    best, at = None, -1
    for key, pattern in _LAST_OBJECT:
        for match in pattern.finditer(last):
            if match.start() >= at:
                best, at = key, match.start()
    return [] if best in (None, "mail") else [best]


X_COMPOSED = re.compile(r"(?<!\w)(?:viết|soạn|write|compose|draft)(?!\w)")
X_CONDITION = re.compile(
    r"^(?:nếu (?:có|thấy|còn|tìm thấy|được)|if (?:so|any|found|there is one|it exists))$"
)
X_READ_FIRST = re.compile(
    r"^(?:tìm|xem|kiểm tra|liệt kê|mở|đọc|nếu|find|show|list|check|open|read|if|search)(?!\w)"
)
_ORDER_TAIL = {
    "đi",
    "giúp",
    "giùm",
    "dùm",
    "hộ",
    "nhé",
    "nha",
    "luôn",
    "ngay",
    "với",
    "please",
}
_BEFORE_VERB = {
    "này",
    "đó",
    "kia",
    "ấy",
    "nay",
    "mai",
    "mốt",
    "tới",
    "sau",
    "cũ",
    "thì",
    "tệp",
    "file",
    "họp",
    "kiện",
    "hẹn",
    "nháp",
    "liệu",
    "mục",
    "tính",
    "chiều",
    "sáng",
    "tối",
    "giờ",
    "h",
}
_DESTRUCTIVE_VERBS = {
    "xóa",
    "xoá",
    "xoa",
    "hủy",
    "huỷ",
    "huy",
    "gửi",
    "gui",
    "delete",
    "remove",
    "cancel",
    "send",
}


def object_first_order(clause):
    """Whether "<object> … <verb>" reads as an order, not a third party's report.

    The verb has an order word after it ("đi", "giúp", "nhé"), or the word before it
    belongs to the object ("tệp này xóa", "cuộc họp 3h hủy"); "cuộc họp sếp hủy" reports.
    """
    words = clause.split()
    verbs = [index for index, word in enumerate(words) if word in _DESTRUCTIVE_VERBS]
    if not verbs or verbs[-1] == 0:
        return False
    index = verbs[-1]
    if any(word in _ORDER_TAIL for word in words[index + 1 :]):
        return True
    before = words[index - 1]
    return before in _BEFORE_VERB or any(char.isdigit() for char in before)


def x_opener_strip(clause):
    """The clause after its openers."""
    clause = clause.strip()
    return clause[X_OPENER.match(clause).end() :]


def x_intents(folded):
    """The X intents the owner's own words ask for (§28): {"<service>.<operation>": linked}.

    ``linked`` is True when every clause asking for it names its file by a Google link,
    so no finder is needed. Keys keep the order the owner asked in.
    """
    if len(folded) > 2 * X_WINDOW:
        folded = folded[:X_WINDOW] + "\n" + folded[-X_WINDOW:]
    lines = [line for line in folded.split("\n") if line.strip()]
    if len(lines) > 1 and (
        X_PASTE_INTRO.search(lines[0]) or X_COMPOSE.search(lines[0])
    ):
        folded = lines[0]  # the lines after it are pasted text, not the owner's words
    text = google_link_words(folded)
    text = X_LONG_WORD.sub(" ", text)
    text = X_QUOTED.sub(f" {QUOTE_MARK} ", text)
    text = X_FILE_NAME.sub(" tệp ", text)
    text = X_ADDRESS.sub(" @addr ", text)  # an address names a recipient, not a link
    text = URL_TEXT.sub(" ", text)
    colon_at = re.search(r"(?<!\d):(?!\d)", text)  # not "9:30" or "1:1"
    colon = colon_at.start() if colon_at else -1
    if colon >= 0 and not X_ANNOUNCER.search(text[:colon].strip()):
        # The rest of that line is the text to send, compose, note or translate.
        line_end = text.find("\n", colon)
        text = text[:colon] + (text[line_end:] if line_end >= 0 else "")
    found = {}
    before = ""
    seen = []
    for clause, asked in x_clauses(text):
        context, before = before, f"{before} {clause}"
        previous = list(seen)
        seen.append(clause)
        x_retracted(clause, found)
        if not asked:
            continue
        before_clause = context
        linked = LINK_MARK in clause
        clause = re.sub(r"\s+", " ", clause.replace(LINK_MARK, " ")).strip()
        instruction = x_opener_strip(clause)
        if (
            linked
            and instruction.startswith("tệp ")
            and re.match(rf"tệp (?:{_V_DELETE}|trash)(?!\w)", instruction)
        ):
            instruction = instruction[4:]  # "<link> xóa file này đi"
        composed = any(X_COMPOSED.search(part) for part in previous)
        if composed and re.match(
            r"gửi (?:luôn |đi )?(?:qua|bằng|via) (?:google )?(?:gmail|e-?mail|mail)(?!\w)",
            instruction,
        ):
            instruction = "gửi email qua gmail"  # "viết email cho An rồi gửi qua gmail"
        elif re.match(r"gửi (?:trong|từ|lúc|vào|ngày|hôm|qua|bằng)(?!\w)", instruction):
            instruction = ""  # "…, gửi trong tháng 11 qua gmail" describes the mail
        keys = [
            key
            for key, pattern in X_INTENTS.items()
            if (X_LINKED_TRASH if key == "drive.trash" and linked else pattern).search(
                instruction
            )
        ]
        if "gmail.send" in keys and (
            (X_REPLY.match(instruction) and X_DRAFT_ONLY.search(text))
            or X_DRAFT_ASKED.search(text)
            or X_TO_SELF.match(instruction)
        ):
            keys.remove("gmail.send")  # a draft, or "gửi tôi" (show it to me)
        if "gmail.send_draft" in keys and (
            X_TO_SELF.match(instruction)
            or re.search(r"(?<!\w)cho (?:tôi|mình|em)(?: xem| duyệt)", instruction)
        ):
            keys.remove("gmail.send_draft")  # "gửi bản nháp cho tôi xem trước"
        if X_SETTING.match(instruction) and not (
            X_EVENT_WHOLE.match(instruction)
            or (X_FILE_WHOLE.match(instruction) and not linked)
        ):
            keys = [
                key
                for key in keys
                if key not in ("calendar.delete_event", "drive.trash")
            ]
        if "calendar.delete_event" in keys and not X_EVENT_WHOLE.match(instruction):
            if X_EVENT_PART.search(instruction):
                keys.remove("calendar.delete_event")
        if "drive.trash" in keys and not linked and X_DOC_PART.search(instruction):
            keys.remove("drive.trash")
        if "drive.trash" in keys and "calendar.delete_event" in keys:
            # One object: the place the owner names decides, else the noun that comes
            # first after the verb.
            at_drive = X_SERVICE_WORDS["drive"].search(instruction) is not None
            at_calendar = X_SERVICE_WORDS["calendar"].search(instruction) is not None
            file_at = re.search(rf"(?<!\w){_FILE}(?!\w)", instruction)
            event_at = re.search(rf"(?<!\w){_EVENT}(?!\w)", instruction)
            if at_drive != at_calendar:
                keys.remove("calendar.delete_event" if at_drive else "drive.trash")
            elif file_at and (not event_at or file_at.start() < event_at.start()):
                keys.remove("calendar.delete_event")
            else:
                keys.remove("drive.trash")
        if (
            keys
            and X_CAPABILITY.match(instruction)
            and (X_QUESTION_TAIL.search(clause) or X_POLITE.search(clause))
        ):
            keys = []  # "can you delete files on google drive?" asks about ability
        if (
            not re.match(_V_ANY, instruction)
            and not X_WHICH.search(clause)
            and not X_READ_FIRST.match(instruction)
            and object_first_order(clause)
        ):
            keys += [
                key for key, pattern in X_OBJECT_FIRST.items() if pattern.search(clause)
            ]
        bare = X_BARE.match(instruction) if not keys else None
        if (
            bare is None
            and not keys
            and re.match(rf"^{_V_DELETE} {_FILL}{QUOTE_MARK}", instruction)
        ):
            bare = re.match(rf"^(?P<delete>{_V_DELETE})", instruction)
        if bare is not None and linked and bare.group("delete"):
            keys.append("drive.trash")  # "<link> xóa đi": the link is the object
        elif bare is not None:
            keys += bare_object(bare, before_clause, text, previous)
        for key in keys:
            found[key] = found.get(key, True) and linked
    for key in [X_SHADOWS[key] for key in found if key in X_SHADOWS]:
        found.pop(key, None)
    return found


X_RETRACTION = re.compile(
    r"^(?:thôi |nhưng |mà )?(?:à mà thôi|à thôi|à không|thôi khỏi|thôi bỏ đi|thôi đừng"
    r"|khoan(?: đã)?|chờ (?:tôi|chút|đã)|để sau(?: (?:đi|nhé|đã|nha))*$|never mind|hold on|wait|actually(?:,)? no"
    r"|(?:đừng|khỏi|không cần) (?P<kind>gửi|xóa|xoá|hủy|huỷ)(?: (?:nữa|nhé|nha|đi|đó|nó))*$"
    r"|(?:don'?t|do not) (?P<en>send|delete|remove|cancel|trash)(?: (?:it|that|them))?$)"
    r"(?!\w)"
)


def x_retracted(clause, found):
    """Drop the intents a later clause takes back ("à mà thôi", "đừng gửi nữa")."""
    match = X_RETRACTION.match(clause.strip())
    if match is None:
        return
    verb = match.group("kind") or match.group("en")
    kind = None
    if verb:
        kind = "send" if verb in ("gửi", "send") else "delete"
    for key in list(found):
        if kind is None or X_KIND[key] == kind:
            found.pop(key)


def x_requested(folded):
    """The X intents ("<service>.<operation>") the owner's own words ask for (§28)."""
    return set(x_intents(folded))


# The exact host only: no longer label before it, no further label after it; then the
# first path segment, if any.
HOST_PATTERN = re.compile(
    r"(?<![\w.-])("
    + "|".join(re.escape(host) for host in SIGNAL_HOSTS)
    + r")(?!\.?[\w-])(?:/([\w-]+))?"
)
# Reads of these services put content other people can author (mail, shared files and
# documents, invitations) from the network into the turn.
NETWORK_TAINT_PREFIXES = (
    "google.gmail.",
    "google.drive.",
    "google.docs.",
    "google.sheets.",
    "google.slides.",
    "google.calendar.",
)
ERROR_CODES = frozenset(
    {
        "connector_disabled",
        "connector_not_allowed",
        "connector_arguments_invalid",
        "connector_unavailable",
        # Finite Google step codes (ADR-213 §17): each has fixed user text in the web UI.
        "connector_not_connected",
        "google_reauth_required",
        "google_not_found",
        "google_forbidden",
        "google_rate_limited",
        "google_media_unsupported",
        "google_body_limit",
        # A W/X target changed after its approval card was made (ADR-213 §19).
        "connector_action_stale",
        # A W/X write left for Google but its outcome is unknown: it may have happened.
        "connector_action_uncertain",
    }
)


def argument_problems(error, model):
    """`field:kind` pairs of a validation error; unknown field names are not echoed."""
    errors = getattr(error, "errors", None)
    if not callable(errors):
        return "unknown"
    known = set(getattr(model, "model_fields", {}))
    pairs = []
    for item in errors()[:8]:
        loc = item.get("loc") or ("?",)
        field = str(loc[0])
        if field not in known:
            field = "extra"
        kind = str(item.get("type", "invalid"))[:40]
        pairs.append(f"{field}:{kind}")
    return ",".join(sorted(set(pairs))) or "unknown"


class ConnectorError(RuntimeError):
    """A finite connector failure; any unknown code reads as ``connector_unavailable``."""

    def __init__(self, code):
        self.code = code if code in ERROR_CODES else "connector_unavailable"
        super().__init__(self.code)


def _short_text(value, limit):
    return (
        type(value) is str
        and value.strip() == value
        and bool(value)
        and value.isprintable()
        and len(value.encode("utf-8")) <= limit
    )


@dataclass(frozen=True, slots=True)
class ConnectorTool:
    """Host-authored authority for one connector operation."""

    name: str
    operation: str
    effect: str
    description: str
    input_model: type[BaseModel]
    schema_digest: str
    keywords: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if (
            type(self.name) is not str
            or TOOL_NAME.fullmatch(self.name) is None
            or type(self.operation) is not str
            or self.name.split(".", 1)[0] in RESERVED_IDS
            or self.name.rsplit(".", 1)[1] != self.operation
            or self.effect not in EFFECTS
            or type(self.description) is not str
            or not self.description.strip()
            or len(self.description.encode("utf-8")) > MAX_DESCRIPTION
            or type(self.schema_digest) is not str
            or HASH.fullmatch(self.schema_digest) is None
            or type(self.keywords) is not tuple
            or len(self.keywords) > MAX_KEYWORDS
            or len(set(self.keywords)) != len(self.keywords)
            or not all(
                _short_text(item, MAX_KEYWORD_CHARS) and len(item) >= 2
                for item in self.keywords
            )
        ):
            raise ValueError("invalid_connector_tool")
        try:
            digest = schema_digest(self.input_model)
        except McpError:
            raise ValueError("invalid_connector_tool") from None
        if digest != self.schema_digest:
            raise ValueError("invalid_connector_tool")

    @property
    def service(self) -> str:
        return self.name.split(".")[1]


def _base_url(value):
    if not _short_text(value, 512):
        return False
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and bool(parts.hostname)
        and parts.username is None
        and parts.password is None
        and port in (None, 443)
        and not parts.query
        and not parts.fragment
        and "%" not in value
    )


@dataclass(frozen=True, slots=True)
class ConnectorManifest:
    """The closed, host-written description of one connector for one owner."""

    connector_id: str
    owner_id: UUID
    base_urls: tuple[str, ...]
    scopes: tuple[str, ...]
    tools: tuple[ConnectorTool, ...]

    def __post_init__(self) -> None:
        if (
            type(self.connector_id) is not str
            or CONNECTOR_ID.fullmatch(self.connector_id) is None
            or self.connector_id in RESERVED_IDS
            or not isinstance(self.owner_id, UUID)
            or type(self.base_urls) is not tuple
            or not 1 <= len(self.base_urls) <= MAX_BASE_URLS
            or len(set(self.base_urls)) != len(self.base_urls)
            or not all(_base_url(item) for item in self.base_urls)
            or type(self.scopes) is not tuple
            or len(self.scopes) > MAX_SCOPES
            or len(set(self.scopes)) != len(self.scopes)
            or not all(_short_text(item, MAX_SCOPE_CHARS) for item in self.scopes)
            or type(self.tools) is not tuple
            or not 1 <= len(self.tools) <= MAX_MANIFEST_TOOLS
            or any(type(item) is not ConnectorTool for item in self.tools)
            or len({item.name for item in self.tools}) != len(self.tools)
            or any(
                not item.name.startswith(self.connector_id + ".") for item in self.tools
            )
        ):
            raise ValueError("invalid_connector_manifest")

    def get(self, name):
        return next((item for item in self.tools if item.name == name), None)


@runtime_checkable
class ConnectorTurn(Protocol):
    """One chat turn's connector instance; the host closes it when the turn ends."""

    bindings: Mapping[str, ConnectorTool]

    def catalog(self) -> tuple[dict[str, str], ...]: ...

    async def execute(self, owner: Any, name: str, arguments: dict[str, Any]) -> Any:
        """Run one validated call and return an object with ``text`` (untrusted)."""
        ...

    async def close(self) -> None: ...


@runtime_checkable
class ConnectorRuntime(Protocol):
    """The host's connector source; ``available`` reads local state only, never the network."""

    manifest: ConnectorManifest

    def available(self) -> bool: ...

    def turn(self, owner: Any) -> ConnectorTurn: ...


def approvable(runtime):
    """True when a runtime can preview and run an owner-approved A call (ADR-213 §18).

    Such a runtime offers ``action_preview(name, arguments)`` (validated arguments and a
    host-rendered plain-text preview) and ``execute_approved(owner, name, arguments)``.
    A runtime with W/X tools also offers ``async prepare_action(owner, name, arguments)``
    returning (arguments, preview, guard) and takes ``guard=`` in ``execute_approved``.
    """
    try:
        return runtime is not None and all(
            callable(getattr(runtime, member, None))
            for member in ("action_preview", "execute_approved")
        )
    except Exception:
        return False


def connector_code(error):
    """The finite code of any connector failure: unknown exceptions read as unavailable."""
    if isinstance(error, ConnectorError):
        return ConnectorError(error.code).code
    return "connector_unavailable"


def checked_turn(value):
    """Return ``value`` when it has the members the host uses, else None.

    ``bindings`` may be any mapping (the Protocol's type) whose values are host-written
    ConnectorTool entries filed under their own names; ``catalog``, ``execute`` and
    ``close`` must be callable. None, or the coroutine of an async ``turn()``, is refused.
    """
    try:
        bindings = getattr(value, "bindings", None)
        if not isinstance(bindings, Mapping) or not all(
            type(item) is ConnectorTool and item.name == key
            for key, item in bindings.items()
        ):
            return None
        if not all(
            callable(getattr(value, member, None))
            for member in ("catalog", "execute", "close")
        ):
            return None
    except Exception:
        return None
    return value


async def close_turn(turn):
    """Close one turn's connector instance; a failure is logged, never raised.

    The chat turn has its answer (or its own error) by now; a misbehaving close must not
    replace it. Cancellation still propagates.
    """
    try:
        closing = turn.close()
        if inspect.isawaitable(closing):
            await closing
    except Exception as error:
        logger.warning("agent_connector_close_failed code=%s", connector_code(error))


def signaled(manifest, text, limit, effects=None):
    """Return at most ``limit`` tool names the user's own text signals, best first.

    A tool whose ``<service> <operation>`` or own keyword is named comes first; then the
    tools of the editor a docs.google.com link names (``/document``, ``/spreadsheets``,
    ``/presentation``); then the tools of a service named as ``<connector> <service>`` or
    linked by a Google URL, in manifest order. A W or X tool (ADR-213 §19) is offered when
    it is named itself; a W tool also when the text links that editor's document and holds
    an edit verb (§19 Amendment 1, §22), placed after the named tools and the linked
    editors' read tools, unless a W tool of that service is already named. A service mention
    alone, or a link without an edit verb, never offers W. An X tool is offered when named,
    or (§28) when a clause of the owner's text instructs that send or delete and the turn
    already signals its service; each X tool follows the read tool that finds its id (none
    when a link in that clause names the file), in the order the owner asked. No signal
    returns () and the turn's catalog stays byte-identical. ``effects`` limits the tools
    considered (the R tools only while the approval path is missing), so a tool that could
    not be offered never takes a slot.
    """
    if (
        type(manifest) is not ConnectorManifest
        or type(text) is not str
        or not text
        or type(limit) is not int
        or limit < 1
    ):
        return ()
    folded = fold(text)
    linked, editors = set(), set()
    for host, segment in HOST_PATTERN.findall(folded):
        editor = SIGNAL_PATHS.get(segment) if host == "docs.google.com" else None
        if editor is None:
            linked |= SIGNAL_HOSTS[host]
        else:
            editors.add(editor)
            linked.add("drive")
    # Verbs count only outside links: every editor URL ends in "/edit".
    editing = bool(editors) and edit_requested(folded)
    wanted = x_intents(folded)
    own, edit_linked, by_editor, by_service = [], [], [], []
    x_asked, signaled_services = [], set(linked) | editors
    for tool in manifest.tools:
        if effects is not None and tool.effect not in effects:
            continue
        tool_terms = terms(f"{tool.service}_{tool.operation}") + terms(
            *tool.keywords, floor=2
        )
        if mentions(folded, tool_terms):
            own.append(tool.name)
            signaled_services.add(tool.service)
        elif tool.effect == "W" and editing and tool.service in editors:
            edit_linked.append(tool.name)
        elif tool.effect == "X" and f"{tool.service}.{tool.operation}" in wanted:
            x_asked.append(tool)
        elif tool.effect in ("W", "X"):
            # X only by the owner's instruction (§28); W only by the edit-link rule (§22).
            continue
        elif tool.service in editors:
            by_editor.append(tool.name)
        elif tool.service in linked or mentions(
            folded, terms(f"{manifest.connector_id} {tool.service}")
        ):
            by_service.append(tool.name)
            signaled_services.add(tool.service)
    named_x = [manifest.get(name) for name in own if manifest.get(name).effect == "X"]
    if named_x:
        x_asked = []  # an X tool the owner named narrows the inferred ones out
    # §28: an inferred X tool needs its service signaled by the owner's text as well.
    for service, pattern in X_SERVICE_WORDS.items():
        if any(tool.service == service for tool in x_asked) and pattern.search(folded):
            signaled_services.add(service)
    x_asked = [tool for tool in x_asked if tool.service in signaled_services]
    google_link = GOOGLE_HOST.search(folded) is not None

    def finder_of(tool, linked):
        """The read tool that finds this X tool's id, or None when a link carries it."""
        finder = X_FINDERS.get(f"{tool.service}.{tool.operation}")
        name = f"{manifest.connector_id}.{finder}" if finder else None
        if name is None or manifest.get(name) is None or linked:
            return None
        return name

    # ADR-213 §18: an A tool is named only by its own create phrase ("tạo google doc"),
    # which also holds a read tool's shorter keyword ("google doc"); it leads the named
    # tools so a request that reads and then creates keeps its create tool in the slots.
    # The W and X phrases (§19) work the same way. A manifest without them keeps the
    # order above.
    own = [name for name in own if manifest.get(name).effect in ACTION_EFFECTS] + [
        name for name in own if manifest.get(name).effect not in ACTION_EFFECTS
    ]
    # A W tool the owner named narrows the link: no sibling W tool of that service joins it.
    named = {
        manifest.get(name).service for name in own if manifest.get(name).effect == "W"
    }
    edit_linked = [
        name for name in edit_linked if manifest.get(name).service not in named
    ]
    # §22: the linked editors' read tools come before their W tools, so an edit (or two
    # links, or fewer slots left after MCP tools) never pushes out the read it needs.
    reads = [name for name in by_editor if manifest.get(name).effect == "R"]
    rest = [name for name in by_editor if name not in reads]
    own_actions = [name for name in own if manifest.get(name).effect in ACTION_EFFECTS]
    own_reads = [name for name in own if name not in own_actions]
    # Each X tool follows the read tool that finds its id, pair by pair, so a cut never
    # keeps one tool's finder and another tool's X step. A named X tool brings its finder
    # too ("xóa sự kiện google …" names only the delete tool).
    inferred = []
    for tool in named_x:
        finder = finder_of(tool, tool.service == "drive" and google_link)
        inferred += [finder] if finder else []
    # In the order the owner asked for them, so a cut keeps the first request whole.
    order = list(wanted)
    x_asked.sort(key=lambda tool: order.index(f"{tool.service}.{tool.operation}"))
    for tool in x_asked:
        key = f"{tool.service}.{tool.operation}"
        finder = finder_of(tool, wanted.get(key, False))
        inferred += ([finder] if finder else []) + [tool.name]
    if not inferred:
        return tuple(own + reads + edit_linked + rest + by_service)[:limit]
    # The inferred tools go after the named action tools. When the owner also asks to
    # read or edit a linked file that is not the one trashed, that file's read and W tools
    # come first; otherwise the inferred tools come before the other reads, since "my
    # drive" or "lịch google" name every read tool of the service.
    trashes_link = wanted.get("drive.trash", False)
    if editing or (reads and not trashes_link):
        ordered = own_actions + reads + edit_linked + inferred + own_reads
    else:
        ordered = own_actions + inferred + reads + edit_linked + own_reads
    ordered += rest + by_service
    return tuple(dict.fromkeys(ordered))[:limit]


def network_tainting(name):
    """Whether a completed read of this tool puts third-party network content in the turn."""
    return type(name) is str and name.startswith(NETWORK_TAINT_PREFIXES)
