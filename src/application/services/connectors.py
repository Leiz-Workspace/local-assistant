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
# Names a connector may not take: the MCP prefix and every built-in tool group.
RESERVED_IDS = frozenset(
    {"mcp"} | {name.split(".", 1)[0] for name in capabilities.names()}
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


# X intents in the owner's own words (ADR-213 §28, owner 2026-12-17 "Nới từ khóa X"): a
# send or delete verb with its object, in a clause that is an instruction, on a turn that
# already signals that service. Never from a link alone, never from tool output (the text
# is the owner's latest message), and every call still waits for the owner's card. The
# text is read clause by clause; a clause that is a question, a hypothetical, advice, a
# report of the past, a failure, the owner's own plan or about another place offers no X.
# Only a bounded window of the message is read, so the patterns stay linear.
X_WINDOW = 2000
X_CLAUSE = 400
_V_SEND = r"(?:gửi|gui|send|shoot)"
_V_DELETE = r"(?:xóa|xoá|xoa|hủy|huỷ|huy|delete|remove|cancel)"
_V_MOVE = r"(?:chuyển|chuyen|bỏ|cho|đưa|vứt|ném|move|send|put|throw|drag)"
_MAIL = r"(?:thư|email|e-mail|mail|gmail|message|tin nhắn)"
_DRAFT = r"(?:bản nháp|ban nhap|thư nháp|nháp|drafts?)"
_FILE = (
    r"(?:tệp tin|tệp|tep|tập tin|file|files|thư mục|thu muc|folder|folders|tài liệu|tai lieu"
    r"|documents?|docs?|bảng tính|bang tinh|spreadsheets?|bài thuyết trình|bản trình chiếu"
    r"|presentations?|decks?|ảnh|hình ảnh|hình|photos?|images?|videos?|pdfs?)"
)
_EVENT = (
    r"(?:sự kiện|su kien|cuộc họp|cuoc hop|buổi họp|buoi hop|lịch họp|lich hop|lịch hẹn"
    r"|lich hen|cuộc hẹn|cuoc hen|buổi hẹn|cuộc gọi|lịch|lich|hẹn|events?|meetings?"
    r"|appointments?|stand-?ups?|syncs?|calls?|interviews?)"
)
# Words that may stand between a delete verb and its file: the file must follow the verb
# directly, so "xóa đoạn đầu trong tài liệu" (an edit) is not a request to trash the file.
_FILL = (
    r"(?:(?:đi|giúp|giùm|hộ|ngay|luôn|giúp tôi|giúp mình|hộ tôi|cho tôi|cái|các|những"
    r"|toàn bộ|hết|một|chiếc|vĩnh viễn|google|the|this|that|these|those|my|our|a|an|all"
    r"|please|for me|old|cũ|\d{1,3}) )*"
)
_TRASH = r"(?:thùng rác|thung rac|sọt rác|trash|bin|recycle bin)"
_END = (
    r"(?: (?:này|đó|kia|ấy|this|that|it|tệp|đi|giúp tôi|giúp mình|giúp|hộ|nhé|nha|luôn"
    r"|please|for me|now|ngay|trên google drive|trên drive|khỏi google drive|khỏi drive"
    r"|from my drive|from google drive|from drive))* ?$"
)
X_INTENTS = {
    # "gửi bản nháp", "gửi email nháp", "bản nháp đó gửi luôn đi", "send my gmail draft"
    "gmail.send_draft": re.compile(
        rf"(?<!\w){_V_SEND}(?!\w)(?: \S+){{0,4}}? {_DRAFT}(?!\w)"
        rf"|(?<!\w){_DRAFT}(?: \S+){{0,4}}? {_V_SEND} ?(?:đi|luôn|ngay|giúp|nhé|now)?$"
    ),
    # "gửi thư cho a@x", "gửi cho chị Nguyễn Thị Mai một email", "send Alex an email",
    # "mail cho an@x …", "email bob@x …", "trả lời email của anh Nam", "reply to the mail"
    "gmail.send": re.compile(
        rf"(?<!\w){_V_SEND}(?!\w)(?: \S+){{0,6}}? {_MAIL}(?!\w)"
        r"|^(?:(?:please|pls|can you|could you|làm ơn|nhờ) )?(?:email|mail) (?:cho |to )?\S"
        rf"|(?<!\w)(?:trả lời|tra loi|reply(?: to)?|phản hồi)(?: \S+){{0,2}}? {_MAIL}(?!\w)"
    ),
    # "hủy cuộc họp chiều mai", "cancel the 3pm team meeting", "cuộc họp đó hủy giúp tôi"
    "calendar.delete_event": re.compile(
        rf"(?<!\w){_V_DELETE}(?!\w)(?: \S+){{0,3}}? {_EVENT}(?!\w)"
        rf"|(?<!\w){_EVENT}(?: \S+){{0,5}}? {_V_DELETE} ?(?:đi|luôn|ngay|giúp(?: tôi)?|nhé|hộ)?$"
    ),
    # "xóa tệp …", "xóa <link>", "chuyển … vào thùng rác", "move … to the trash"
    "drive.trash": re.compile(
        rf"(?<!\w)(?:{_V_DELETE} {_FILL}{_FILE}(?!\w)"
        rf"|{_V_MOVE}(?!\w)(?: \S+){{0,12}}? (?:vào|vao|sang|to|in|into) (?:the )?{_TRASH}(?!\w)"
        rf"|trash (?:\S+ ){{0,3}}?(?:file|folder|document|doc|sheet|deck|tệp)(?!\w)"
        r"|^(?:(?:please|pls) )?trash (?!can\b|bin\b)\S)"
    ),
}
# With a Google editor link, a delete is a whole-file trash only when the file is the
# whole object ("xóa tài liệu này <link>"), not part of it ("xóa tài liệu tham khảo cuối").
X_LINKED_TRASH = re.compile(
    rf"(?<!\w){_V_DELETE} {_FILL}{_FILE}{_END}"
    rf"|{_V_MOVE}(?!\w)(?: \S+){{0,12}}? (?:vào|vao|sang|to|in|into) (?:the )?{_TRASH}(?!\w)"
    rf"|(?<!\w)trash {_FILL}{_FILE}{_END}"
)
# A send draft request also reads as a send request ("gửi thư nháp"); the draft wins.
X_SHADOWS = {"gmail.send_draft": "gmail.send"}
# Where the id an X tool needs comes from, when the owner gives no link.
X_FINDERS = {
    "drive.trash": "drive.search",
    "calendar.delete_event": "calendar.list",
}
GOOGLE_HOST = re.compile(r"(?<![\w.-])(?:docs|drive|sheets)\.google\.com(?!\.?[\w-])")
# A word longer than any link or name the patterns read is dropped first, so no pattern
# backtracks over it.
X_LONG_WORD = re.compile(r"\S{300,}")


def google_link_words(text):
    """The text with each word that holds a Google editor or Drive link replaced by "tệp"."""
    return re.sub(
        r"\S+", lambda word: " tệp " if GOOGLE_HOST.search(word[0]) else word[0], text
    )


# Quoted spans (titles, others' words, draft text) and file names stand for an object.
X_QUOTED = re.compile(
    r"\"[^\"\n]{0,300}\"|“[^”\n]{0,300}”|«[^»\n]{0,300}»|‘[^’\n]{0,300}’"
    r"|(?<!\w)'[^'\n]{1,300}'(?!\w)"
)
X_FILE_NAME = re.compile(
    r"(?<![\w/])[\w-]{1,80}\.(?:pdf|docx?|xlsx?|pptx?|csv|txt|md|png|jpe?g|gif|zip|mp4"
    r"|mov|odt|ods)(?!\w)"
)
# The service named as a place ("trong gmail", "via gmail") is not the mail object.
X_SERVICE_PLACE = re.compile(
    r"(?<!\w)(?:trong|qua|bằng|từ|trên|ở|on|in|via|from|using|with|at|of) (?:google )?"
    r"(?:gmail|drive|calendar)(?!\w)"
)
X_CLAUSES = re.compile(r"([^.!?;\n]+)([.!?;\n]|$)")
X_THEN = re.compile(r",| (?:rồi|sau đó|xong|then|and then|và sau đó) ")
# Inline phrases that are not the owner's instruction, removed before matching.
X_NOT_ASKED = re.compile(
    r"(?<!\w)(?:"
    r"(?:đừng|không|chưa|chẳng|khỏi|đã|bị|được|vừa|mới|lỡ|lỡ tay|từng) (?:\w+ ){0,2}?"
    r"(?:gửi|xóa|xoá|hủy|huỷ|chuyển|bỏ|đưa|vứt)"
    r"|(?:người|ai|nơi) gửi"
    r"|(?:thư|email|mail) (?:\w+ ){0,2}?gửi (?:đến|tới|cho|về) (?:tôi|mình|em|anh|chị)"
    r"|(?:trong|ở|từ|khỏi) (?:thùng rác|sọt rác)|thùng rác (?:có|còn|gồm)"
    r"|(?:don'?t|do not|never|not|no need to) (?:\w+ ){0,2}?"
    r"(?:send|sending|delete|deleting|remove|removing|trash|trashing|cancel|cancelling)"
    r"|without (?:\w+ ){0,2}?(?:sending|deleting|removing|trashing|cancelling)"
    r"|(?:who|which|that|was|were|been|i|you|they|he|she|we|someone) "
    r"(?:sent|deleted|removed|trashed|cancell?ed)"
    r"|(?:sent|deleted|trashed|cancell?ed) (?:by|from|to me|items?|folder|mail)"
    r"|(?:from|out of) (?:the )?(?:trash|bin)"
    r")(?!\w)"
)
# A clause with one of these is not an instruction to act now.
X_NOT_NOW = re.compile(
    r"(?<!\w)(?:"
    # hypothetical, advice, how-to, reasons
    r"nếu|giả sử|lỡ như|có nên|nên không|nên (?:gửi|xóa|xoá|hủy|huỷ|chuyển|bỏ|đưa|vứt|cho)|nào nên|làm sao|làm thế nào"
    r"|cách(?: để)?|hướng dẫn|có cần|tại sao|vì sao|thử hỏi"
    r"|should|what if|if|how|why|whether|is it (?:ok|safe)|advice|suggest"
    # recovery, failures, the owner's own plan
    r"|khôi phục|lấy lại|restore|recover|undo|get (?:it|them) back"
    r"|không được|không thể|bị lỗi|lỗi|can'?t|cannot|couldn'?t|won'?t|fail(?:s|ed)?|error"
    r"|doesn'?t|does not|didn'?t"
    r"|tôi sẽ|mình sẽ|em sẽ|để tôi|để mình|tự (?:mình )?(?:gửi|xóa|xoá|hủy|huỷ|chuyển)"
    r"|i'?ll|i will|i'?m going to|i am going to|let me|myself|later"
    # another place than the signaled service
    r"|trên máy|trong máy|máy tính|laptop|máy chủ|server|outlook|zoom|teams|slack|local"
    r"|repo|desktop|ổ cứng|ổ [cde]|usb|dropbox|onedrive|icloud|thunderbird"
    r")(?!\w)"
)
# A polite request worded as a question still asks to act.
X_POLITE = re.compile(
    r"(?<!\w)(?:giúp|giùm|hộ|được không|nhé|với|please|can you|could you|would you"
    r"|will you|làm ơn|nhờ)(?!\w)"
)
X_ASKING = re.compile(
    r"(?<!\w)(?:ai|gì|nào|đâu|sao|mấy|bao giờ|khi nào|lúc nào|bao nhiêu|chưa|không|what"
    r"|which|who|when|where|did|do|does|was|were|is|are|have|has|had)(?!\w)"
)


# Service mentions an X intent may lean on, beyond the read tools' own keywords: the X
# verb and its object already make the turn about that service.
X_SERVICE_WORDS = {
    "drive": re.compile(
        r"(?<!\w)(?:google drive|gg drive|gdrive|my drive|drive)(?!\w)"
    ),
    "calendar": re.compile(
        r"(?<!\w)(?:google calendar|gg calendar|gcal|calendar|lịch google|google lịch"
        r"|lich google|lịch của (?:tôi|mình|em|anh|chị)|lịch)(?!\w)"
    ),
    "gmail": re.compile(r"(?<!\w)(?:gmail|google mail|gg mail|hộp thư|hop thu)(?!\w)"),
}


def x_clauses(text):
    """Yield the clauses of the owner's text that may hold an instruction."""
    for match in X_CLAUSES.finditer(text):
        sentence, end = match.group(1).strip(), match.group(2)
        if not sentence:
            continue
        # "Tôi gửi thư cho chị Mai rồi" reports the past; "… rồi gửi" is "then".
        for part in X_THEN.split(sentence):
            part = re.sub(r"\s+", " ", part).strip()[:X_CLAUSE]
            if not part or part.endswith(" rồi") or part == "rồi":
                continue
            if X_NOT_NOW.search(part):
                continue
            asking = end == "?" and X_ASKING.search(part) is not None
            if asking and X_POLITE.search(part) is None:
                continue
            yield re.sub(r"\s+", " ", X_NOT_ASKED.sub(" ", part)).strip()


def x_requested(folded):
    """The X intents ("<service>.<operation>") the owner's own words ask for (§28)."""
    if len(folded) > 2 * X_WINDOW:
        folded = folded[:X_WINDOW] + "\n" + folded[-X_WINDOW:]
    linked = GOOGLE_HOST.search(folded) is not None
    text = google_link_words(folded)
    text = X_LONG_WORD.sub(" ", text)
    text = X_QUOTED.sub(" tệp ", text)
    text = X_FILE_NAME.sub(" tệp ", text)
    text = URL_TEXT.sub(" ", text)
    text = X_SERVICE_PLACE.sub(" ", text)
    found = set()
    for clause in x_clauses(text):
        for key, pattern in X_INTENTS.items():
            if key == "drive.trash" and linked:
                pattern = X_LINKED_TRASH
            if pattern.search(clause):
                found.add(key)
    return found - {X_SHADOWS[key] for key in found if key in X_SHADOWS}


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
    or (§28) when the owner's words hold its send/delete verb with its object and the turn
    already signals its service; it brings the read tool that finds its id. No signal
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
    wanted = x_requested(folded)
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
            # X is never inferred; W only by the edit-link rule above (§22).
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
    # §28: an inferred X tool needs its service signaled by the owner's text as well, and
    # brings the read tool that finds its id; both go after the reads and W tools above.
    for service, pattern in X_SERVICE_WORDS.items():
        if any(tool.service == service for tool in x_asked) and pattern.search(folded):
            signaled_services.add(service)
    x_asked = [tool for tool in x_asked if tool.service in signaled_services]
    finders = []
    google_link = GOOGLE_HOST.search(folded) is not None
    for tool in x_asked:
        if tool.service == "drive" and google_link:
            continue  # the link carries the file id
        finder = X_FINDERS.get(f"{tool.service}.{tool.operation}")
        name = f"{manifest.connector_id}.{finder}" if finder else None
        if name and manifest.get(name) is not None and name not in finders:
            finders.append(name)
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
    # A named X tool brings its finder too ("xóa sự kiện google …" named only the delete
    # tool, so no event id could be found); it follows the named action tools.
    for tool in named_x:
        finder = X_FINDERS.get(f"{tool.service}.{tool.operation}")
        name = f"{manifest.connector_id}.{finder}" if finder else None
        if (
            name
            and manifest.get(name) is not None
            and not (tool.service == "drive" and google_link)
        ):
            finders.append(name)
    if not x_asked and not finders:
        return tuple(own + reads + edit_linked + rest + by_service)[:limit]
    # An inferred X tool and its finder go after the named action tools (and, when an edit
    # is asked with a link, after that editor's read and W tools, which keep their slots),
    # before the other reads: "my drive" or "lịch google" name every read tool of the
    # service, and a linked file's read is not needed to trash it.
    inferred = finders + [tool.name for tool in x_asked]
    if editing:
        ordered = own_actions + reads + edit_linked + inferred + own_reads
    else:
        ordered = own_actions + inferred + reads + edit_linked + own_reads
    ordered += rest + by_service
    return tuple(dict.fromkeys(ordered))[:limit]


def network_tainting(name):
    """Whether a completed read of this tool puts third-party network content in the turn."""
    return type(name) is str and name.startswith(NETWORK_TAINT_PREFIXES)
