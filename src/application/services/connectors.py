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
# send or delete verb with its object, on a turn that already signals that service (its
# own keyword, "<connector> <service>" or a link). Still never from a link alone, never
# from tool output (the text is the owner's latest message), and every call still waits
# for the owner's card. Negated and past-tense phrases ("đừng gửi", "đã xóa", "who sent")
# and reads of the trash ("trong thùng rác") are removed first.
X_NOT_ASKED = re.compile(
    r"(?<!\w)(?:"
    r"(?:đừng|không|chưa|chẳng|đã|bị|được|vừa|mới) (?:\w+ ){0,2}?(?:gửi|xóa|xoá|hủy|huỷ)"
    r"|(?:người|ai|nơi) gửi|gửi (?:cho|tới|đến|về) (?:tôi|mình|em|anh|chị)"
    r"|(?:thư|email|mail) (?:\w+ ){0,2}?gửi (?:đến|tới|cho|về) (?:tôi|mình)"
    r"|(?:trong|ở|từ|khỏi) thùng rác|thùng rác (?:có|còn|gồm)"
    r"|(?:don'?t|do not|never|not|without|no need to) (?:\w+ ){0,2}?"
    r"(?:send|sending|delete|deleting|remove|removing|trash|trashing|cancel|cancelling)"
    r"|(?:who|which|that|was|were|been|i|you|they|he|she|we) "
    r"(?:sent|deleted|removed|trashed|cancell?ed)"
    r"|(?:sent|deleted|trashed|cancell?ed) (?:by|from|to me|items?|folder|mail)"
    r"|(?:in|from|out of) (?:the )?trash"
    r")(?!\w)"
)
_MAIL = r"(?:thư|email|e-mail|mail|gmail|message)"
_DRAFT = r"(?:bản nháp|thư nháp|nháp|draft)"
_FILE = (
    r"(?:tệp|tập tin|file|thư mục|folder|tài liệu|document|bảng tính|spreadsheet"
    r"|bài thuyết trình|bản trình chiếu|presentation)"
)
_EVENT = (
    r"(?:sự kiện|cuộc họp|buổi họp|lịch họp|lịch hẹn|cuộc hẹn|buổi hẹn|event|meeting"
    r"|appointment)"
)
_DELETE = r"(?:xóa|xoá|hủy|huỷ|delete|remove|cancel)"
# Words that may stand between a verb and its object: the object must follow the verb
# directly, so "xóa đoạn đầu trong tài liệu" (an edit) is not a request to trash the file.
_FILL = (
    r"(?:(?:đi|giúp|giùm|hộ|ngay|luôn|giúp tôi|giúp mình|hộ tôi|cho tôi|cái|các|những"
    r"|toàn bộ|hết|một|1|lá|bức|chiếc|the|this|that|these|those|my|a|an|all|please"
    r"|for me) )*"
)
# "gửi cho An một email": a recipient may come before the mail noun.
_TO = r"(?:(?:cho|tới|đến|to) \S+ (?:\S+ )?)?"
X_INTENTS = {
    # "gửi bản nháp", "gửi luôn thư nháp", "send the draft"
    "gmail.send_draft": re.compile(rf"(?<!\w)(?:gửi|send) {_FILL}{_DRAFT}(?!\w)"),
    # "gửi thư cho a@x", "gửi cho An một email", "send an email to …"
    "gmail.send": re.compile(rf"(?<!\w)(?:gửi|send) {_FILL}{_TO}{_FILL}{_MAIL}(?!\w)"),
    # "xóa cuộc họp chiều mai", "hủy giúp tôi sự kiện …", "cancel the meeting"
    "calendar.delete_event": re.compile(rf"(?<!\w){_DELETE} {_FILL}{_EVENT}(?!\w)"),
    # "xóa tệp …", "xóa <link>", "chuyển … vào thùng rác", "move … to trash"
    "drive.trash": re.compile(
        rf"(?<!\w)(?:{_DELETE} {_FILL}{_FILE}(?!\w)"
        r"|(?:chuyển|bỏ|cho|đưa|vứt|ném)(?!\w).{0,80}?(?<!\w)vào thùng rác(?!\w)"
        r"|(?:move|send|put)(?!\w).{0,80}?(?<!\w)to (?:the )?trash(?!\w)"
        rf"|trash {_FILL}(?:file|folder|document|doc|sheet|deck)(?!\w))"
    ),
}
# A send draft request also reads as a send request ("gửi thư nháp"); the draft wins.
X_SHADOWS = {"gmail.send_draft": "gmail.send"}
# Where the id an X tool needs comes from, when the owner gives no link.
X_FINDERS = {
    "drive.trash": "drive.search",
    "calendar.delete_event": "calendar.list",
}
GOOGLE_LINK = re.compile(
    r"\S*(?<![\w.-])(?:docs|drive|sheets)\.google\.com(?!\.?[\w-])\S*"
)


def x_requested(folded):
    """The X intents ("<service>.<operation>") the owner's own words ask for (§28)."""
    # A Google file link stands for the file itself ("xóa <link>"); other links go.
    text = URL_TEXT.sub(" ", GOOGLE_LINK.sub(" tệp ", folded))
    text = re.sub(r"\s+", " ", X_NOT_ASKED.sub(" ", text))
    found = {key for key, pattern in X_INTENTS.items() if pattern.search(text)}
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


def signaled(manifest, text, limit):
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
    returns () and the turn's catalog stays byte-identical.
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
    if any(manifest.get(name).effect == "X" for name in own):
        x_asked = []  # an X tool the owner named narrows the inferred ones out
    # §28: an inferred X tool needs its service signaled by the owner's text as well, and
    # brings the read tool that finds its id; both go after the reads and W tools above.
    x_asked = [tool for tool in x_asked if tool.service in signaled_services]
    finders = []
    for tool in x_asked:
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
    if not x_asked:
        return tuple(own + reads + edit_linked + rest + by_service)[:limit]
    # An inferred X tool and its finder go after the named action tools, the linked
    # editors' reads and the edit-link W tools (an edit asked with a link keeps its slots),
    # but before the other reads the owner's keywords named: "my drive" or "lịch google"
    # name every read tool of the service and would push the X tool out of the slots.
    own_actions = [name for name in own if manifest.get(name).effect in ACTION_EFFECTS]
    own_reads = [name for name in own if name not in own_actions]
    ordered = own_actions + reads + edit_linked + finders
    ordered += [tool.name for tool in x_asked] + own_reads + rest + by_service
    return tuple(dict.fromkeys(ordered))[:limit]


def network_tainting(name):
    """Whether a completed read of this tool puts third-party network content in the turn."""
    return type(name) is str and name.startswith(NETWORK_TAINT_PREFIXES)
