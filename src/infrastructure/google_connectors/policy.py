"""Pin the Google API endpoints, identifier shapes and finite error codes the connector may use (ADR-213 §3, §5)."""

import json
import logging
import re
from dataclasses import dataclass
from urllib.parse import quote

logger = logging.getLogger(__name__)

# (service, host, path prefix). A prefix ending in "/" must be followed by more path; any other
# prefix matches itself exactly or continues with "/" (Docs/Sheets/Slides create versus get).
ENDPOINTS = (
    ("drive", "www.googleapis.com", "/drive/v3/"),
    ("drive_upload", "www.googleapis.com", "/upload/drive/v3/"),
    ("calendar", "www.googleapis.com", "/calendar/v3/"),
    ("docs", "docs.googleapis.com", "/v1/documents"),
    ("sheets", "sheets.googleapis.com", "/v4/spreadsheets"),
    ("slides", "slides.googleapis.com", "/v1/presentations"),
    ("gmail", "gmail.googleapis.com", "/gmail/v1/users/me/"),
)
PINNED_HOSTS = frozenset(host for _, host, _ in ENDPOINTS)

# Slot name -> exact shape. Docs, Sheets and Slides documents are Drive files, so they share
# one identifier shape. Every shape excludes ".", "/", "%", "?", "#", whitespace and non-ASCII,
# except a quoted sheet name in a1_range ('Trang tính1'!A1:B2): any printable character but
# controls (C0, C1), soft hyphen, zero-width, bidi (incl. U+061C), line separators,
# variation selectors, BOM, surrogates and the tag block. slot_value
# percent-encodes it as one path segment, so it cannot add a segment, query or method.
QUOTED_SHEET = (
    r"'(?:[^'\x00-\x1f\x7f-\x9f\xad\u061c\u180e\u200b-\u200f\u2028-\u202e"
    r"\u2060-\u206f\ufe00-\ufe0f\ufeff\ud800-\udfff\U000e0000-\U000e007f]|''){1,64}'"
)
SLOT_PATTERNS = {
    "file_id": re.compile(r"[A-Za-z0-9_-]{10,128}"),
    "message_id": re.compile(r"[0-9a-f]{8,32}"),
    "thread_id": re.compile(r"[0-9a-f]{8,32}"),
    "draft_id": re.compile(r"r-?[0-9]{1,32}"),
    "label_id": re.compile(r"[A-Z][A-Z_]{1,31}|Label_[0-9]{1,20}"),
    "event_id": re.compile(r"[A-Za-z0-9_]{5,1024}"),
    "calendar_id": re.compile(r"primary"),
    # A plain or quoted sheet name ('' escapes a quote), then a bounded A1 cell or range.
    "a1_range": re.compile(
        rf"(?:(?:[A-Za-z0-9_]{{1,64}}|{QUOTED_SHEET})!)?"
        r"[A-Z]{1,3}[0-9]{1,7}(?::[A-Z]{1,3}[0-9]{1,7})?"
    ),
}
TEMPLATE = re.compile(r"/[A-Za-z0-9/._:{}-]{0,255}")
PLACEHOLDER = re.compile(r"\{([a-z][a-z0-9_]{0,31})\}")
QUERY_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_.]{0,63}")
REFUSED_QUERY_KEYS = frozenset(
    {"access_token", "oauth_token", "key", "callback", "$.xgafv"}
)
# Methods each service may use without a write rule. DELETE is never allowed here, and PATCH or
# PUT only where a tool needs it: a Drive PATCH with {"trashed": true} trashes a file and a
# Calendar PATCH with status "cancelled" deletes an event, so neither service accepts an update
# method on its own. The few W/X calls that need one go through WRITE_RULES below.
SERVICE_METHODS = {
    "drive": frozenset({"GET", "POST"}),
    "drive_upload": frozenset({"POST"}),
    "calendar": frozenset({"GET", "POST"}),
    "docs": frozenset({"GET", "POST"}),
    "sheets": frozenset({"GET", "POST", "PUT"}),
    "slides": frozenset({"GET", "POST"}),
    "gmail": frozenset({"GET", "POST"}),
}
METHODS = frozenset().union(*SERVICE_METHODS.values())
# Path segments and custom-method names (after ":") that send mail, delete, trash or clear data,
# or create persistent sharing, forwarding or push configuration (ADR-213 §5 class X and §11).
# They are refused for every service, on the filled path, so a slot value cannot form one either.
# Operations chosen by the request body (Docs and Sheets batchUpdate) stay with host templates
# and the approval step.
REFUSED_OPERATIONS = frozenset(
    {
        "send",
        "trash",
        "emptyTrash",
        "batchDelete",
        "clear",
        "batchClear",
        "batchClearByDataFilter",
        "modify",
        "batchModify",
        "move",
        "permissions",
        "acl",
        "settings",
        "watch",
    }
)
PATH_TOKEN = re.compile(r"[/:]")
CALENDAR_EVENT = "/calendar/v3/calendars/{calendar_id}/events/{event_id}"
EVENT_FIELDS = frozenset({"summary", "description", "location", "start", "end"})
EVENT_TIME_FIELDS = frozenset({"dateTime", "timeZone"})


@dataclass(frozen=True, slots=True)
class WriteRule:
    """One method + host + path template a single W/X tool may use (ADR-213 section 19).

    ``tokens`` are refused operation names the template itself spells at a fixed position
    (``send``) that this tool alone may carry; a slot value can never supply one. ``query``
    is the closed set of query keys, ``fixed`` the values some of them must have, and
    ``body`` names the body shape check_write_body enforces.
    """

    method: str
    host: str
    template: str
    body: str
    tokens: frozenset = frozenset()
    query: frozenset = frozenset()
    fixed: tuple = ()


# Per-tool allowlist of the calls a method or operation refused above would otherwise block.
# Everything else stays refused: permanent delete (Drive files.delete, emptyTrash), sharing
# (permissions, acl), Gmail settings, filters and forwarding, batchDelete, message trash or
# modify, PATCH or DELETE on any other resource, and these targets under another tool's name.
WRITE_RULES = {
    "google.calendar.update_event": (
        WriteRule(
            "PATCH",
            "www.googleapis.com",
            CALENDAR_EVENT,
            "event_patch",
            query=frozenset({"sendUpdates"}),
            fixed=(("sendUpdates", "none"),),
        ),
    ),
    "google.calendar.delete_event": (
        WriteRule(
            "DELETE",
            "www.googleapis.com",
            CALENDAR_EVENT,
            "none",
            query=frozenset({"sendUpdates"}),
            fixed=(("sendUpdates", "none"),),
        ),
    ),
    "google.gmail.send_draft": (
        WriteRule(
            "POST",
            "gmail.googleapis.com",
            "/gmail/v1/users/me/drafts/send",
            "draft_send",
            tokens=frozenset({"send"}),
        ),
    ),
    "google.gmail.send": (
        WriteRule(
            "POST",
            "gmail.googleapis.com",
            "/gmail/v1/users/me/messages/send",
            "raw_message",
            tokens=frozenset({"send"}),
        ),
    ),
    "google.drive.trash": (
        WriteRule(
            "PATCH",
            "www.googleapis.com",
            "/drive/v3/files/{file_id}",
            "trashed",
            query=frozenset({"supportsAllDrives", "fields"}),
        ),
    ),
}
CONTENT_TYPE = re.compile(
    r"[a-z]+/[a-z0-9.+-]{1,64}(?:; ?[a-z]+=[A-Za-z0-9._-]{1,70})?"
)
# Non-JSON response media a caller may accept as raw bytes (Drive export/download).
RAW_MEDIA = frozenset(
    {
        "text/plain",
        "text/csv",
        "text/markdown",
        "text/tab-separated-values",
        "application/pdf",
    }
)
MAX_URL_CHARS = 8192
MAX_QUERY_VALUE_CHARS = 4096
MAX_REQUEST_BYTES = 5242880
MAX_RESPONSE_BYTES = 5242880
MAX_ERROR_BYTES = 16384

# Finite outcome -> HTTP status a host route reports for it.
CODE_STATUS = {
    "google_disabled": 503,
    "google_arguments_invalid": 422,
    "google_reauth_required": 401,
    "google_scope_denied": 403,
    "google_forbidden": 403,
    "google_not_found": 404,
    "google_rate_limited": 429,
    "google_request_invalid": 422,
    "google_unavailable": 503,
    "google_redirect_refused": 502,
    "google_media_unsupported": 502,
    "google_body_limit": 502,
    "google_response_invalid": 502,
    "google_timeout": 504,
    "google_tls_failed": 502,
    "google_address_denied": 502,
    "google_transport_failed": 502,
}
DEFAULT_CODE = "google_transport_failed"
STATUS_CODES = {
    400: "google_request_invalid",
    401: "google_reauth_required",
    403: "google_forbidden",
    404: "google_not_found",
    409: "google_request_invalid",
    410: "google_not_found",
    412: "google_request_invalid",
    413: "google_request_invalid",
    416: "google_request_invalid",
    429: "google_rate_limited",
    500: "google_unavailable",
    502: "google_unavailable",
    503: "google_unavailable",
    504: "google_unavailable",
}
# Google error reasons (errors[].reason and google.rpc.ErrorInfo reason) that refine a status.
REASON_CODES = {
    "rateLimitExceeded": "google_rate_limited",
    "userRateLimitExceeded": "google_rate_limited",
    "dailyLimitExceeded": "google_rate_limited",
    "quotaExceeded": "google_rate_limited",
    "RATE_LIMIT_EXCEEDED": "google_rate_limited",
    "insufficientPermissions": "google_scope_denied",
    "ACCESS_TOKEN_SCOPE_INSUFFICIENT": "google_scope_denied",
    "notFound": "google_not_found",
    "backendError": "google_unavailable",
    "internalError": "google_unavailable",
    "badRequest": "google_request_invalid",
    "invalid": "google_request_invalid",
    "invalidParameter": "google_request_invalid",
    "required": "google_request_invalid",
}


class GoogleApiError(Exception):
    """Expose only a finite code and its HTTP status, never URLs, identifiers, tokens or response text."""

    def __init__(self, code):
        """Replace unknown error values with the default transport failure."""
        self.code = code if type(code) is str and code in CODE_STATUS else DEFAULT_CODE
        self.status = CODE_STATUS[self.code]
        super().__init__(self.code)


@dataclass(frozen=True, slots=True, repr=False)
class GoogleTarget:
    """One validated request target; repr is suppressed because the URL can carry identifiers."""

    method: str
    service: str
    host: str
    path: str
    url: str
    raw_target: bytes
    rule: WriteRule | None = None


def invalid():
    """Return the finite argument error used for every malformed request part."""
    return GoogleApiError("google_arguments_invalid")


def endpoint_service(host, path):
    """Return the pinned service whose host and prefix admit this path, or None."""
    for service, pinned_host, prefix in ENDPOINTS:
        if host != pinned_host:
            continue
        if prefix.endswith("/"):
            matched = path.startswith(prefix) and len(path) > len(prefix)
        else:
            matched = path == prefix or path.startswith(prefix + "/")
        if matched:
            return service
    return None


def refused_operation(path):
    """Return True when any path segment or custom-method name is a refused operation."""
    return any(token in REFUSED_OPERATIONS for token in PATH_TOKEN.split(path))


def slot_value(name, value):
    """Match one slot value against its exact shape and percent-encode it as one path segment."""
    pattern = SLOT_PATTERNS.get(name)
    if pattern is None or type(value) is not str or pattern.fullmatch(value) is None:
        raise invalid()
    try:
        return quote(value, safe="")
    except UnicodeEncodeError:
        raise invalid() from None


def build_path(template, slots):
    """Fill a host-authored path template; every placeholder is a known slot used exactly once."""
    if type(template) is not str or TEMPLATE.fullmatch(template) is None:
        raise invalid()
    if slots is None:
        slots = {}
    if type(slots) is not dict:
        raise invalid()
    names = PLACEHOLDER.findall(template)
    literal = PLACEHOLDER.sub("", template)
    if (
        "{" in literal
        or "}" in literal
        or "//" in template
        or len(names) != len(set(names))
        or set(names) != set(slots)
        or any(part in {".", ".."} for part in template.split("/"))
    ):
        raise invalid()
    return PLACEHOLDER.sub(
        lambda match: slot_value(match[1], slots[match[1]]), template
    )


def query_text(value):
    """Convert one scalar query value to bounded text without control characters."""
    if type(value) is bool:
        text = "true" if value else "false"
    elif type(value) is int:
        text = str(value)
    elif type(value) is str:
        text = value
    else:
        raise invalid()
    if len(text) > MAX_QUERY_VALUE_CHARS or any(
        ord(char) < 32 or 127 <= ord(char) < 160 or 0xD800 <= ord(char) < 0xE000
        for char in text
    ):
        raise invalid()
    return text


def build_query(query):
    """Encode a host-built query mapping; keys are fixed identifiers, values are data only."""
    if query is None:
        return ""
    if type(query) is not dict or len(query) > 32:
        raise invalid()
    pairs = []
    for key, value in query.items():
        if (
            type(key) is not str
            or QUERY_KEY.fullmatch(key) is None
            or key in REFUSED_QUERY_KEYS
        ):
            raise invalid()
        values = value if type(value) in (list, tuple) else (value,)
        if not 1 <= len(values) <= 32:
            raise invalid()
        for item in values:
            text = query_text(item)
            if key == "alt" and text not in {"json", "media"}:
                raise invalid()
            pairs.append(quote(key, safe="") + "=" + quote(text, safe=""))
    return "&".join(pairs)


def write_rule(operation, method, host, path_template):
    """The WRITE_RULES entry of this tool for exactly this method, host and template, or fail."""
    rules = WRITE_RULES.get(operation) if type(operation) is str else None
    for rule in rules or ():
        if (rule.method, rule.host, rule.template) == (method, host, path_template):
            return rule
    raise invalid()


def refused_for_rule(rule, template, path):
    """Whether a filled path holds a refused operation the rule's own template does not spell.

    Placeholders fill whole tokens and slot values hold no "/" or ":", so the template and
    path tokens align one to one; a refused token is allowed only where the template has the
    same literal and the rule names it.
    """
    template_tokens = PATH_TOKEN.split(template)
    path_tokens = PATH_TOKEN.split(path)
    if len(template_tokens) != len(path_tokens):
        return True
    return any(
        token in REFUSED_OPERATIONS and not (token == literal and token in rule.tokens)
        for literal, token in zip(template_tokens, path_tokens)
    )


def check_rule_query(rule, query):
    """A write rule's query: only its keys, with its fixed values."""
    query = {} if query is None else query
    if type(query) is not dict or not set(query) <= rule.query:
        raise invalid()
    for key, value in rule.fixed:
        if query.get(key) != value:
            raise invalid()


def build_target(method, host, path_template, path_slots, query, operation=None):
    """Build a URL only from the pinned table and validated slots, rejecting everything else before I/O.

    ``operation`` names a W/X tool: its call must match that tool's WRITE_RULES entry exactly
    (method, host, template, query keys); nothing else is opened by it.
    """
    if type(host) is not str or host not in PINNED_HOSTS:
        raise invalid()
    if type(path_template) is not str or endpoint_service(host, path_template) is None:
        raise invalid()
    rule = None
    if operation is None:
        if type(method) is not str or method not in METHODS:
            raise invalid()
    else:
        rule = write_rule(operation, method, host, path_template)
        check_rule_query(rule, query)
    path = build_path(path_template, path_slots)
    service = endpoint_service(host, path)
    if service is None:
        raise invalid()
    if rule is None:
        if method not in SERVICE_METHODS[service] or refused_operation(path):
            raise invalid()
    elif refused_for_rule(rule, path_template, path):
        raise invalid()
    encoded = build_query(query)
    target = path + ("?" + encoded if encoded else "")
    url = "https://" + host + target
    if len(url) > MAX_URL_CHARS:
        raise invalid()
    return GoogleTarget(method, service, host, path, url, target.encode("ascii"), rule)


def event_time(value):
    """A Calendar start/end object of a patch: dateTime and timeZone strings only."""
    return (
        type(value) is dict
        and bool(value)
        and set(value) <= EVENT_TIME_FIELDS
        and all(type(item) is str and item for item in value.values())
    )


def check_write_body(rule, json_body, content):
    """Enforce the body shape of a write rule; a rule call never sends raw content."""
    if rule is None:
        return
    if content is not None:
        raise invalid()
    shape = rule.body
    if shape == "none":
        valid = json_body is None
    elif shape == "trashed":
        # Exactly {"trashed": true}: no rename, move, untrash or any other file field.
        valid = (
            type(json_body) is dict
            and set(json_body) == {"trashed"}
            and json_body["trashed"] is True
        )
    elif shape == "event_patch":
        valid = (
            type(json_body) is dict
            and bool(json_body)
            and set(json_body) <= EVENT_FIELDS
            and all(
                event_time(value) if key in ("start", "end") else type(value) is str
                for key, value in json_body.items()
            )
        )
    elif shape == "draft_send":
        valid = (
            type(json_body) is dict
            and set(json_body) == {"id"}
            and type(json_body["id"]) is str
            and SLOT_PATTERNS["draft_id"].fullmatch(json_body["id"]) is not None
        )
    elif shape == "raw_message":
        valid = (
            type(json_body) is dict
            and set(json_body) == {"raw"}
            and type(json_body["raw"]) is str
            and bool(json_body["raw"])
        )
    else:
        valid = False
    if not valid:
        raise invalid()


def request_body(json_body, content, content_type):
    """Serialize exactly one bounded request body and its declared media type, or none."""
    if json_body is not None and content is not None:
        raise invalid()
    if json_body is not None:
        if content_type is not None or type(json_body) not in (dict, list):
            raise invalid()
        try:
            raw = json.dumps(
                json_body, ensure_ascii=False, allow_nan=False, separators=(",", ":")
            ).encode("utf-8")
        except (TypeError, ValueError, RecursionError, UnicodeError):
            raise invalid() from None
        kind = "application/json; charset=utf-8"
    elif content is not None:
        if (
            type(content) is not bytes
            or type(content_type) is not str
            or CONTENT_TYPE.fullmatch(content_type) is None
        ):
            raise invalid()
        raw, kind = content, content_type
    else:
        if content_type is not None:
            raise invalid()
        return None, None
    if len(raw) > MAX_REQUEST_BYTES:
        raise invalid()
    return raw, kind


def accepted_media(media):
    """Validate the caller's raw-media allowance; None means a JSON object response."""
    if media is None:
        return None
    if type(media) not in (tuple, frozenset) or not 1 <= len(media) <= len(RAW_MEDIA):
        raise invalid()
    if any(type(item) is not str or item not in RAW_MEDIA for item in media):
        raise invalid()
    return frozenset(media)


def unique_object(pairs):
    """Reject duplicate JSON fields rather than silently keeping a later value."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_field")
        result[key] = value
    return result


def refuse_constant(_):
    """Reject NaN and Infinity, which are not JSON."""
    raise ValueError("json_constant")


def parse_json_object(raw):
    """Decode one UTF-8 JSON object response or report it as invalid."""
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=unique_object,
            parse_constant=refuse_constant,
        )
    except (UnicodeError, ValueError, RecursionError):
        raise GoogleApiError("google_response_invalid") from None
    if type(value) is not dict:
        raise GoogleApiError("google_response_invalid")
    return value


def error_reasons(raw):
    """Extract Google error reason identifiers only; messages and other fields are never kept."""
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError):
        return ()
    error = body.get("error") if type(body) is dict else None
    if type(error) is not dict:
        return ()
    reasons = []
    for key in ("errors", "details"):
        rows = error.get(key)
        if type(rows) is not list:
            continue
        for row in rows[:16]:
            if type(row) is dict and type(row.get("reason")) is str:
                reasons.append(row["reason"])
    return tuple(reasons)


def status_code(status, reasons=()):
    """Map an HTTP error status and Google reasons to one finite code."""
    if 300 <= status < 400:
        return "google_redirect_refused"
    if status == 401:
        return "google_reauth_required"
    if 400 <= status < 500:
        for reason in reasons:
            if reason in REASON_CODES:
                return REASON_CODES[reason]
    return STATUS_CODES.get(status, DEFAULT_CODE)
