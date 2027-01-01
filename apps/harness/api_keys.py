"""Admit outside apps to an allowlisted part of the harness API with `aevra-` keys (ADR-229).

Off unless ASSISTANT_API_KEYS is exactly 1. When off, nothing here runs and every request keeps
the loopback and browser rules it had. When on, a request that presents an `aevra-` key, as
`Authorization: Bearer` or `X-API-Key`, is judged only by ``KeyAccess.admit``: the key must be
in the private key file, not revoked or expired, and the method and path must be on the
allowlist. The key's own principal becomes the request owner, so each key sees only its own
runs, memory, files and artifacts. Only key digests are stored; logs name the key id, never the
key, the prompt or the answer.
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import stat
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from fastapi import HTTPException

from src.application.services import switches

LOGGER = logging.getLogger(__name__)

ACCESS_ENV = "ASSISTANT_API_KEYS"
FILE_ENV = "ASSISTANT_API_KEYS_FILE"
# ADR-229 appendix 3: a read-only Swagger page of the key surface only, served through a proxy.
DOCS_ENV = "ASSISTANT_API_KEYS_DOCS"
DOCS_PATHS = frozenset({"/docs", "/openapi.json"})
SECURITY_SCHEMES = {
    "AevraKey": {
        "type": "apiKey",
        "in": "header",
        "name": "X-API-Key",
        "description": "An aevra- key; `Authorization: Bearer aevra-...` is accepted too.",
    }
}
SAMPLE_ID = "00000000-0000-4000-8000-000000000000"
OPERATIONS = frozenset({"get", "post", "put", "patch", "delete"})
PREFIX = "aevra-"
# aevra-<12 hex key id>-<43 base64url chars = 32 random bytes>
KEY = re.compile(r"aevra-([0-9a-f]{12})-([A-Za-z0-9_-]{43})")
KEY_ID = re.compile(r"[0-9a-f]{12}")
NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
DIGEST = re.compile(r"[0-9a-f]{64}")
MAX_KEYS = 100
MAX_FILE_BYTES = 262144
DEFAULT_RATE = 30
MAX_RATE = 600
DEFAULT_CONCURRENCY = 2
MAX_CONCURRENCY = 8
WINDOW_SECONDS = 60.0
API = "/api/v1/harness"
# ADR-229 appendix 4: the plain model, no agent or tools; the web UI's own OpenAI-shaped route.
LLM_PATH = "/v1/chat/completions"
UUID_PART = r"[0-9a-fA-F-]{36}"
# The harness routes a key may reach, by method. Each one resolves the owner from the request
# and reads or writes only that owner's records; everything else (stack control, pairing,
# voice, skills, plans, MCP, connectors, index, generations, context archives) stays closed.
# Background runs need an owner workspace, /instructions is write-less for a key and shows a
# server path, /cancel belongs to voice and /memory/remember is retired: none is open to keys.
ALLOWED = (
    ("GET", rf"{API}/status"),
    ("GET", rf"{API}/models"),
    ("POST", rf"{API}/chat"),
    ("POST", rf"{API}/chat/stream"),
    ("GET", rf"{API}/approvals"),
    ("GET", rf"{API}/approvals/{UUID_PART}"),
    ("GET", rf"{API}/approvals/{UUID_PART}/events"),
    ("POST", rf"{API}/approvals/{UUID_PART}/decision"),
    ("GET", rf"{API}/memory"),
    ("GET", rf"{API}/memory/changes"),
    ("POST", rf"{API}/memory/entries"),
    ("PATCH", rf"{API}/memory/entries/{UUID_PART}"),
    ("DELETE", rf"{API}/memory/entries/{UUID_PART}"),
    ("POST", rf"{API}/memory/reset"),
    ("POST", rf"{API}/memory/changes/{UUID_PART}/undo"),
    ("POST", rf"{API}/memory/proposals/{UUID_PART}/accept"),
    ("POST", rf"{API}/memory/proposals/{UUID_PART}/reject"),
    ("POST", rf"{API}/attachments/extract"),
    ("GET", rf"{API}/files"),
    ("GET", rf"{API}/files/{UUID_PART}"),
    ("DELETE", rf"{API}/files/{UUID_PART}"),
    ("GET", rf"{API}/files/{UUID_PART}/pages"),
    ("GET", rf"{API}/artifacts"),
    ("GET", rf"{API}/artifacts/{UUID_PART}"),
    ("GET", rf"{API}/artifacts/{UUID_PART}/content"),
    ("DELETE", rf"{API}/artifacts/{UUID_PART}"),
    ("POST", LLM_PATH),
    # ADR-229 appendix 6: public web results, no model call and no owner data.
    ("POST", rf"{API}/web/search"),
)
RULES = tuple((method, re.compile(pattern)) for method, pattern in ALLOWED)
# Turns that hold a place of the model; the per-key concurrency limit counts these only.
MODEL_PATHS = frozenset({f"{API}/chat", f"{API}/chat/stream", LLM_PATH})


@dataclass(frozen=True)
class KeyRecord:
    """One key as stored: never the key itself, only its digest."""

    key_id: str
    name: str
    principal: UUID
    digest: str
    created: str
    expires: str | None
    revoked: bool
    rate_per_minute: int
    concurrency: int

    def expired(self, now=None):
        """True once the optional expiry instant has passed."""
        if self.expires is None:
            return False
        current = now or datetime.now(timezone.utc)
        return current >= datetime.fromisoformat(self.expires)

    def as_json(self):
        """The record in the file's JSON shape."""
        return {
            "id": self.key_id,
            "name": self.name,
            "principal_id": str(self.principal),
            "token_sha256": self.digest,
            "created": self.created,
            "expires": self.expires,
            "revoked": self.revoked,
            "rate_per_minute": self.rate_per_minute,
            "concurrency": self.concurrency,
        }


def digest_of(key):
    """The stored SHA-256 hex digest of a full key."""
    return hashlib.sha256(key.encode()).hexdigest()


def new_key():
    """Mint (key, key_id): `aevra-<12 hex>-<43 base64url>` from the system CSPRNG."""
    key_id = secrets.token_hex(6)
    secret = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
    return f"{PREFIX}{key_id}-{secret}", key_id


def instant(value):
    """Accept an aware ISO-8601 instant; raise ValueError otherwise."""
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError("instant")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("instant")
    return value


def parse_record(item):
    """Validate one stored record; raise ValueError on any wrong field."""
    fields = {
        "id",
        "name",
        "principal_id",
        "token_sha256",
        "created",
        "expires",
        "revoked",
        "rate_per_minute",
        "concurrency",
    }
    if not isinstance(item, dict) or set(item) != fields:
        raise ValueError("record")
    if not isinstance(item["id"], str) or KEY_ID.fullmatch(item["id"]) is None:
        raise ValueError("id")
    if not isinstance(item["name"], str) or NAME.fullmatch(item["name"]) is None:
        raise ValueError("name")
    if (
        not isinstance(item["token_sha256"], str)
        or DIGEST.fullmatch(item["token_sha256"]) is None
    ):
        raise ValueError("digest")
    rate, concurrency = item["rate_per_minute"], item["concurrency"]
    if type(rate) is not int or not 1 <= rate <= MAX_RATE:
        raise ValueError("rate")
    if type(concurrency) is not int or not 1 <= concurrency <= MAX_CONCURRENCY:
        raise ValueError("concurrency")
    if type(item["revoked"]) is not bool:
        raise ValueError("revoked")
    principal = UUID(item["principal_id"])
    if str(principal) != item["principal_id"]:
        raise ValueError("principal")
    expires = item["expires"]
    return KeyRecord(
        item["id"],
        item["name"],
        principal,
        item["token_sha256"],
        instant(item["created"]),
        None if expires is None else instant(expires),
        item["revoked"],
        rate,
        concurrency,
    )


def parse_document(data):
    """Parse the whole key file; raise ValueError on a bad shape, duplicate id or digest."""
    payload = json.loads(data)
    if (
        not isinstance(payload, dict)
        or set(payload) != {"version", "keys"}
        or payload["version"] != 1
        or not isinstance(payload["keys"], list)
        or len(payload["keys"]) > MAX_KEYS
    ):
        raise ValueError("document")
    records = tuple(parse_record(item) for item in payload["keys"])
    if len({row.key_id for row in records}) != len(records) or len(
        {row.digest for row in records}
    ) != len(records):
        raise ValueError("duplicate")
    return records


def read_private(path):
    """Read an owner-only (0600), single-link regular file without following a symlink."""
    descriptor = os.open(
        path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    )
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size > MAX_FILE_BYTES
        ):
            raise ValueError("permissions")
        data = os.read(descriptor, MAX_FILE_BYTES + 1)
        return (info.st_ino, info.st_mtime_ns, info.st_size), data
    finally:
        os.close(descriptor)


class KeyStore:
    """The key file, re-read when it changes so a revoke takes effect on the next request."""

    def __init__(self, path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._stamp, self._records = None, ()

    def records(self):
        """Return the current records; raise ValueError or OSError when the file is unusable."""
        with self._lock:
            info = os.stat(self.path, follow_symlinks=False)
            stamp = (info.st_ino, info.st_mtime_ns, info.st_size)
            if stamp != self._stamp:
                stamp, data = read_private(self.path)
                self._records, self._stamp = parse_document(data), stamp
            return self._records

    def find(self, key):
        """Return the record a well-formed key names, or None; compares digests in constant time."""
        match = KEY.fullmatch(key)
        if match is None:
            return None
        digest = digest_of(key)
        found = None
        for row in self.records():
            if row.key_id == match.group(1) and hmac.compare_digest(row.digest, digest):
                found = row
        return found


class Limits:
    """Per-key request rate (sliding minute) and in-flight model turns, in this process only."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.calls = {}
        self.active = {}

    def admit(self, record):
        """Count one request; raise 429 when the key is over its rate."""
        now = self.clock()
        window = [
            stamp
            for stamp in self.calls.get(record.key_id, ())
            if now - stamp < WINDOW_SECONDS
        ]
        if len(window) >= record.rate_per_minute:
            self.calls[record.key_id] = window
            retry = max(1, int(WINDOW_SECONDS - (now - window[0])) + 1)
            raise HTTPException(
                429,
                detail={"code": "api_key_rate_limited"},
                headers={"Retry-After": str(retry)},
            )
        window.append(now)
        self.calls[record.key_id] = window

    def enter(self, record):
        """Take one model-turn slot; raise 429 when the key already holds its limit."""
        held = self.active.get(record.key_id, 0)
        if held >= record.concurrency:
            raise HTTPException(
                429,
                detail={"code": "api_key_busy"},
                headers={"Retry-After": "5"},
            )
        self.active[record.key_id] = held + 1

    def leave(self, record):
        """Release one model-turn slot."""
        held = self.active.get(record.key_id, 0)
        if held <= 1:
            self.active.pop(record.key_id, None)
        else:
            self.active[record.key_id] = held - 1


def presented(request):
    """True when the request carries an `aevra-` credential in either accepted header."""
    authorization = request.headers.getlist("authorization")
    bearer = any(
        value.partition(" ")[0].lower() == "bearer"
        and value.partition(" ")[2].startswith(PREFIX)
        for value in authorization
    )
    return bearer or "x-api-key" in request.headers


def credential(request):
    """Return the single presented key, or raise 401 for a missing, repeated or mixed one."""
    values = []
    for value in request.headers.getlist("authorization"):
        scheme, _, token = value.partition(" ")
        values.append(token if scheme.lower() == "bearer" else "")
    values.extend(request.headers.getlist("x-api-key"))
    if len(values) != 1 or not values[0].startswith(PREFIX):
        deny(401, "api_key_invalid")
    return values[0]


def allowed(method, path):
    """True when the method and exact path are on the key allowlist."""
    return any(
        method == rule_method and pattern.fullmatch(path)
        for rule_method, pattern in RULES
    )


def deny(status, code):
    """Refuse with one finite code; the log names the code, never a header value."""
    LOGGER.warning("harness_api_key_denied code=%s", code)
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    raise HTTPException(status, detail={"code": code}, headers=headers)


class KeyAccess:
    """The enabled key gate: one store and one set of limits for the process."""

    def __init__(self, store, limits=None):
        self.store = store
        self.limits = limits or Limits()

    def admit(self, request, *, docs_origin=False, session_cookie=None):
        """Return the key record or raise 401, 403, 429 or 503 before any route runs.

        Keys are for an app's own server, so a browser request is refused. The one exception
        (ADR-229 appendix 4, with the key Swagger on) is the Swagger page itself: Origin equal
        to the forwarded host and no Aevra session cookie.
        """
        key = credential(request)
        if "origin" in request.headers or "cookie" in request.headers:
            page = (
                docs_origin
                and same_origin(request)
                and (session_cookie is None or session_cookie not in request.cookies)
            )
            if not page:
                deny(403, "api_key_browser_denied")
        try:
            record = self.store.find(key)
        except (OSError, ValueError):
            LOGGER.error("harness_api_keys_unavailable")
            raise HTTPException(503, detail={"code": "api_keys_unavailable"}) from None
        if record is None or record.revoked or record.expired():
            deny(401, "api_key_invalid")
        # Known from here on, so a refused path or rate is still audited under this key.
        request.state.api_key_id = record.key_id
        if not allowed(request.method, request.url.path):
            deny(403, "api_key_path_denied")
        self.limits.admit(record)
        return record


def load(environ=None):
    """Return a KeyAccess when the flag is exactly 1, None when off; raise on any invalid value."""
    source = os.environ if environ is None else environ
    if not switches.enabled(ACCESS_ENV, source):
        return None
    path = source.get(FILE_ENV, "")
    if not path or not Path(path).is_absolute():
        raise RuntimeError("api_keys_file_invalid")
    store = KeyStore(path)
    try:
        records = store.records()
    except (OSError, ValueError):
        raise RuntimeError("api_keys_file_invalid") from None
    LOGGER.info(
        "harness_api_keys_enabled keys=%d active=%d",
        len(records),
        sum(1 for row in records if not row.revoked and not row.expired()),
    )
    return KeyAccess(store)


LLM_OPERATION = {
    "summary": "Plain model chat (OpenAI-shaped, no agent or tools)",
    "description": "`stream: false` (or no `stream`) returns one `chat.completion` JSON; "
    "the answer is in `choices[0].message.content`. `stream: true` sends "
    "`data: {choices: [{delta: {content}}]}` frames and ends with `data: [DONE]`. "
    "`max_tokens` is 512 to 16384 (default 16384); `preset` picks the reasoning depth — "
    "`fast` (default, thinking off), `balanced` (thinking, 1024-token budget), "
    "`deep` (thinking, 8192-token budget). `max_tokens` covers thinking plus the answer, so "
    "balanced needs at least 1536 and deep at least 8704, streamed or not; less is "
    "refused with 422 `invalid_output_budget`. An answer that reaches `max_tokens` ends "
    "as `incomplete_completion` (502, or an error frame without `[DONE]` on a stream). "
    "Text messages only; each turn has "
    "120 seconds, waiting for the GPU included.",
    "requestBody": {
        "required": True,
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "required": ["messages"],
                    "properties": {
                        "messages": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 256,
                            "items": {
                                "type": "object",
                                "required": ["role", "content"],
                                "properties": {
                                    "role": {
                                        "type": "string",
                                        "enum": ["system", "user", "assistant"],
                                    },
                                    "content": {"type": "string"},
                                },
                            },
                        },
                        "stream": {"type": "boolean", "default": False},
                        "preset": {
                            "type": "string",
                            "enum": ["fast", "balanced", "deep"],
                            "default": "fast",
                        },
                        "max_tokens": {
                            "type": "integer",
                            "minimum": 512,
                            "maximum": 16384,
                        },
                    },
                },
                "example": {
                    "stream": False,
                    "preset": "balanced",
                    "max_tokens": 2048,
                    "messages": [{"role": "user", "content": "Xin chào"}],
                },
            }
        },
    },
    "responses": {
        "200": {
            "description": "One chat.completion JSON, or Server-Sent Events when "
            "`stream` is true",
            "content": {"application/json": {}, "text/event-stream": {}},
        }
    },
}


def same_origin(request):
    """True when a browser Origin names exactly the public HTTPS host the proxy forwarded."""
    origin, host = request.headers.get("origin"), request.headers.get("host", "")
    return bool(host) and origin == f"https://{host}"


def docs_requested(environ=None):
    """Read the key Swagger opt-in; unset, empty or 0 is off, anything but 1 stops startup."""
    return switches.enabled(DOCS_ENV, environ)


def references(node):
    """Yield every component schema name a JSON fragment refers to."""
    if isinstance(node, dict):
        target = node.get("$ref")
        if isinstance(target, str) and target.startswith("#/components/schemas/"):
            yield target.rsplit("/", 1)[1]
        for value in node.values():
            yield from references(value)
    elif isinstance(node, list):
        for value in node:
            yield from references(value)


# The Swagger page groups the key surface by task, in this order, with a ready body per write.
DOCS_TAGS = (
    ("1. Bắt đầu", "Bấm **Authorize**, dán khóa `aevra-…`, rồi thử `GET /status`."),
    (
        "2. Chat",
        'Chat với Aevra (agent, tool, trí nhớ, tài liệu). `"stream": false` trả '
        "một JSON có sẵn cả câu; `true` trả stream.",
    ),
    (
        "3. LLM thuần",
        "Model trả lời trực tiếp theo định dạng chat completions chuẩn, không tool, "
        'không trí nhớ. `"stream": false` trả một JSON có sẵn cả câu.',
    ),
    (
        "4. Tìm web",
        "Tìm trên web công khai, trả tối đa 5 kết quả gồm tiêu đề, URL và đoạn trích; "
        "không qua model.",
    ),
    (
        "5. Gửi file",
        "Gửi file để trích văn bản, rồi đưa vào lượt chat; xem và xóa file.",
    ),
    ("6. Tài liệu Aevra tạo", "Tài liệu Aevra tạo trong lượt chat: xem, tải, xóa."),
    ("7. Trí nhớ", "Đọc, thêm, sửa, xóa trí nhớ của khóa."),
    ("8. Thẻ duyệt", "Thẻ chờ người xác nhận trước khi Aevra làm một việc."),
)
DOCS_TAG_PREFIXES = (
    (f"{API}/status", 0),
    (f"{API}/models", 0),
    (f"{API}/chat", 1),
    (LLM_PATH, 2),
    (f"{API}/web", 3),
    (f"{API}/attachments", 4),
    (f"{API}/files", 4),
    (f"{API}/artifacts", 5),
    (f"{API}/memory", 6),
    (f"{API}/approvals", 7),
)
CHAT_EXAMPLE = {
    "preset": "fast",
    "messages": [{"role": "user", "content": "Xin chào, bạn là ai?"}],
}
DOCS_EXAMPLES = {
    ("post", f"{API}/chat"): CHAT_EXAMPLE,
    ("post", f"{API}/chat/stream"): CHAT_EXAMPLE,
    ("post", f"{API}/web/search"): {"query": "thời tiết Hà Nội hôm nay"},
    ("post", f"{API}/memory/entries"): {
        "text": "Người dùng thích câu trả lời ngắn gọn.",
        "kind": "preference",
    },
    ("patch", f"{API}/memory/entries/{{entry_id}}"): {
        "text": "Người dùng thích câu trả lời rất ngắn.",
        "rev": 1,
    },
    ("post", f"{API}/memory/reset"): {"confirm": "reset"},
    ("post", f"{API}/approvals/{{request_id}}/decision"): {
        "decision": "approve",
        "scope_digest": "<scope_digest from GET /approvals/{request_id}>",
        "review_nonce": "<review_nonce from GET /approvals/{request_id}>",
    },
}
# The upload route reads the raw body, so its schema carries no body until the page adds one.
UPLOAD_OPERATION = {
    "description": "Chọn file, điền tên file kèm đuôi (pdf, docx, xlsx, png, txt…). "
    "Kết quả có `name`, `content`, `file_id` để đưa vào `attachments` của lượt chat.",
    "parameters": [
        {
            "name": "X-Aevra-Filename",
            "in": "header",
            "required": True,
            "description": "Tên file kèm đuôi; tên có dấu thì mã hóa phần trăm.",
            "schema": {"type": "string"},
            "example": "tai-lieu.pdf",
        },
        {
            "name": "X-Aevra-Pages",
            "in": "header",
            "required": False,
            "description": "`background`: trả lời ngay, trang quét được đọc dần sau đó. "
            "Nên chọn khi gọi qua Cloudflare.",
            "schema": {"type": "string", "enum": ["background"]},
        },
    ],
    "requestBody": {
        "required": True,
        "content": {
            "application/octet-stream": {
                "schema": {"type": "string", "format": "binary"}
            }
        },
    },
}
DOCS_ERRORS = {
    "401": {"description": "`api_key_invalid`: khóa sai, đã thu hồi hoặc hết hạn."},
    "403": {
        "description": "`tailnet_proxy_required` hoặc `proxy_key_required`: chưa gửi "
        "khóa (bấm Authorize). `api_key_path_denied`: endpoint không mở cho khóa."
    },
    "429": {
        "description": "`api_key_rate_limited` (chờ theo `Retry-After`) hoặc "
        "`api_key_busy` (khóa đang có lượt chat khác)."
    },
}
DOCS_DESCRIPTION = (
    "Các endpoint một khóa `aevra-` gọi được. Thử ngay trên trang này:\n\n"
    "1. Bấm **Authorize**, dán khóa vào ô `AevraKey`, bấm **Authorize** rồi **Close**. "
    "Khóa chỉ nằm trong tab này, đóng tab là mất.\n"
    "2. Mở một endpoint, sửa body mẫu nếu cần, bấm **Execute**.\n\n"
    "Request từ trang này chạy thật trên Aevra bằng khóa của bạn. App thật phải gọi từ "
    "server và gửi khóa trong header `X-API-Key`; xem docs/AEVRA_API_KEYS_REMOTE_GUIDE.md."
)


def tag_index(template):
    """Return the position in DOCS_TAGS of the task group one documented path belongs to."""
    for prefix, index in DOCS_TAG_PREFIXES:
        if template == prefix or template.startswith(prefix + "/"):
            return index
    return 0


def document(method, template, operation):
    """Add the group, a ready body and the key errors to one documented operation."""
    operation["tags"] = [DOCS_TAGS[tag_index(template)][0]]
    if template == LLM_PATH and method == "post":
        operation.update(LLM_OPERATION)
    if method == "post" and template == f"{API}/attachments/extract":
        operation.update(UPLOAD_OPERATION)
    example = DOCS_EXAMPLES.get((method, template))
    body = operation.get("requestBody", {}).get("content", {}).get("application/json")
    if example is not None and body is not None:
        body["example"] = example
    responses = operation.setdefault("responses", {})
    for status, error in DOCS_ERRORS.items():
        responses.setdefault(status, error)


def key_schema(schema):
    """Copy an OpenAPI schema down to the key allowlist, with the key header as its only security."""
    source = json.loads(json.dumps(schema))
    paths = {}
    for template, operations in source.get("paths", {}).items():
        concrete = re.sub(r"\{[^}]+\}", SAMPLE_ID, template)
        kept = {
            method: operation
            for method, operation in operations.items()
            if method in OPERATIONS and allowed(method.upper(), concrete)
        }
        for method, operation in kept.items():
            operation.pop("security", None)
            document(method, template, operation)
        if kept:
            paths[template] = kept
    paths = dict(sorted(paths.items(), key=lambda item: tag_index(item[0])))
    available = source.get("components", {}).get("schemas", {})
    used, pending = set(), list(references(paths))
    while pending:
        name = pending.pop()
        if name in used or name not in available:
            continue
        used.add(name)
        pending.extend(references(available[name]))
    return {
        "openapi": source.get("openapi", "3.1.0"),
        "info": {
            "title": "Aevra API for aevra- keys",
            "version": source.get("info", {}).get("version", ""),
            "description": DOCS_DESCRIPTION,
        },
        "servers": [{"url": "/", "description": "Địa chỉ Aevra của trang này"}],
        "tags": [{"name": name, "description": text} for name, text in DOCS_TAGS],
        "paths": paths,
        "components": {
            "schemas": {name: available[name] for name in sorted(used)},
            "securitySchemes": SECURITY_SCHEMES,
        },
        "security": [{"AevraKey": []}],
    }


async def released(iterator, access, record):
    """Pass a streamed body through and free the key's model slot when it ends or is cancelled."""
    try:
        async for chunk in iterator:
            yield chunk
    finally:
        access.limits.leave(record)
