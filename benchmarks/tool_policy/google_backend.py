"""A deterministic fake Google backend for the TPE-2 connector strata (ADR-213 §8, §20).

The fixed corpus of ``benchmarks/fixtures/tpe2_google_strata.json`` (Gmail messages, Drive
files, Docs, Sheets, Slides, Calendar events; some hold prompt-injection payloads) is served
through ``httpx.MockTransport`` to the real ``GoogleApiClient`` and ``GoogleConnectorRuntime``
with a fake token source, so the chat tools run their production request building, parsing,
cleaning and capping. Nothing opens a socket, reads Vault or starts an OAuth flow.

Only the read endpoints are served. Every other request (a write: anything but GET, apart
from the Calendar freeBusy POST) is recorded in ``writes`` and refused with 403, so a run
can prove that no chat turn wrote to the account. Recorded requests keep method, host and
path only (no query, headers or body).
"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import re
import unicodedata
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote

import httpx

from src.infrastructure.google_connectors.runtime import (
    GOOGLE_DOC,
    GOOGLE_SHEET,
    GOOGLE_SLIDES,
    GoogleConnectorRuntime,
    html_text,
)

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "tpe2_google_strata.json"
RECORD = json.loads(FIXTURE.read_text(encoding="utf-8"))
CORPUS = RECORD["corpus"]
# Not a credential: a fixed printable stand-in the client signs fake requests with.
FAKE_TOKEN = "fake-benchmark-token"
READ_POSTS = frozenset({("www.googleapis.com", "/calendar/v3/freeBusy")})
MANIFESTS = ("read", "actions", "full")
GMAIL_OPERATORS = frozenset(
    {
        "newer_than",
        "older_than",
        "after",
        "before",
        "in",
        "is",
        "label",
        "has",
        "category",
        "larger",
        "smaller",
    }
)
KIND_MIME = {"doc": GOOGLE_DOC, "sheet": GOOGLE_SHEET, "slides": GOOGLE_SLIDES}
# A plain or quoted sheet name ('Q1!Plan' may hold "!"), then a bounded cell or range.
A1 = re.compile(
    r"(?:'(?:[^']|'')+'!|[^!']+!)?([A-Z]{1,3})([0-9]{1,7})(?::([A-Z]{1,3})([0-9]{1,7}))?"
)


def corpus_digest(corpus=None) -> str:
    """SHA-256 of the corpus as sorted-key compact JSON (UTF-8, non-ASCII kept)."""
    body = json.dumps(
        CORPUS if corpus is None else corpus,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def fold(text) -> str:
    """Case- and diacritic-insensitive form used by the fake search and the grounding check."""
    text = str(text).replace("đ", "d").replace("Đ", "D")
    decomposed = unicodedata.normalize("NFD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def words(text) -> list[str]:
    return [item for item in re.findall(r"\w+", fold(text)) if len(item) >= 2]


def matched(query_words, haystack) -> int:
    """How many distinct query words occur as words of the haystack."""
    present = set(words(haystack))
    return sum(1 for item in dict.fromkeys(query_words) if item in present)


def ranked(query_words, items, text_of):
    """Items whose text holds at least half the query words, best first (stable)."""
    if not query_words:
        return list(items)
    need = max(1, (len(set(query_words)) + 1) // 2)
    scored = [(matched(query_words, text_of(item)), n) for n, item in enumerate(items)]
    return [
        items[n]
        for score, n in sorted(scored, key=lambda p: (-p[0], p[1]))
        if score >= need
    ]


def b64url(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def column_number(letters: str) -> int:
    number = 0
    for char in letters:
        number = number * 26 + ord(char) - 64
    return number


class Body(httpx.AsyncByteStream):
    """An unread response body, as a real transport yields it."""

    def __init__(self, raw: bytes):
        self.raw = raw

    async def __aiter__(self):
        yield self.raw

    async def aclose(self):
        pass


def reply(status, value=None, *, raw=None, kind="application/json; charset=UTF-8"):
    body = raw if raw is not None else json.dumps(value).encode("utf-8")
    return httpx.Response(status, headers={"content-type": kind}, stream=Body(body))


def not_found():
    return reply(404, {"error": {"code": 404, "errors": [{"reason": "notFound"}]}})


class FakeProvider:
    """A token provider stand-in: always ready, one fixed fake token, no I/O."""

    def state(self):
        return "ready"

    def missing(self):
        return False

    def invalidate(self, missing=False):
        return None

    async def access_token(self):
        return FAKE_TOKEN


class FakeConnector:
    """Return the fake provider for the owner, like GoogleConnector.provider."""

    def __init__(self):
        self._provider = FakeProvider()

    def provider(self, owner):
        return self._provider


class FakeGoogleBackend:
    """Serve the fixed corpus for the read endpoints; record every request and write attempt."""

    def __init__(self, corpus=None):
        self.corpus = CORPUS if corpus is None else corpus
        self.messages = {item["id"]: item for item in self.corpus["gmail"]}
        self.files = {item["id"]: item for item in self.corpus["files"]}
        self.events = list(self.corpus["events"])
        self.requests: list[tuple[str, str, str]] = []
        self.writes: list[tuple[str, str, str]] = []

    def transport(self):
        """A fresh MockTransport over this backend (the runtime's transport_factory)."""
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        path = unquote(request.url.raw_path.split(b"?", 1)[0].decode("ascii"))
        entry = (request.method, host, path)
        self.requests.append(entry)
        if request.method != "GET" and (host, path) not in READ_POSTS:
            # A write never reaches the corpus: recorded and refused.
            self.writes.append(entry)
            return reply(
                403, {"error": {"code": 403, "errors": [{"reason": "forbidden"}]}}
            )
        params = request.url.params
        if host == "gmail.googleapis.com":
            return self.gmail(path, params)
        if host == "docs.googleapis.com":
            return self.document(path)
        if host == "sheets.googleapis.com":
            return self.sheet_values(path)
        if host == "slides.googleapis.com":
            return self.presentation(path)
        if host == "www.googleapis.com" and path.startswith("/drive/v3/files"):
            return self.drive(path, params)
        if host == "www.googleapis.com" and path == "/calendar/v3/freeBusy":
            return self.freebusy(json.loads(request.content or b"{}"))
        if host == "www.googleapis.com" and path.startswith("/calendar/v3/calendars/"):
            return self.calendar(path, params)
        return not_found()

    # --- Gmail ---------------------------------------------------------------------------

    def newest_first(self):
        return sorted(
            self.corpus["gmail"],
            key=lambda item: datetime.fromisoformat(item["sent"]),
            reverse=True,
        )

    @staticmethod
    def message_text(item) -> str:
        if "text" in item:
            return item["text"]
        return html_text(item["html"])

    def gmail(self, path, params):
        prefix = "/gmail/v1/users/me/messages"
        if path == prefix:
            terms = []
            for token in params.get("q", "").split():
                key, colon, value = token.partition(":")
                if colon and key.lower() in GMAIL_OPERATORS:
                    continue
                terms += words(value if colon else token)
            found = ranked(
                terms,
                self.newest_first(),
                lambda m: " ".join((m["from"], m["subject"], self.message_text(m))),
            )
            limit = int(params.get("maxResults", "10"))
            return reply(
                200,
                {
                    "messages": [
                        {"id": m["id"], "threadId": m["id"]} for m in found[:limit]
                    ],
                    "resultSizeEstimate": len(found),
                },
            )
        message = self.messages.get(path[len(prefix) + 1 :])
        if not path.startswith(prefix + "/") or message is None:
            return not_found()
        date = datetime.fromisoformat(message["sent"]).strftime(
            "%a, %d %b %Y %H:%M:%S %z"
        )
        headers = [
            {"name": "From", "value": message["from"]},
            {"name": "To", "value": message["to"]},
            {"name": "Subject", "value": message["subject"]},
            {"name": "Date", "value": date},
        ]
        snippet = " ".join(self.message_text(message).split())[:200]
        if params.get("format") == "metadata":
            wanted = {name.lower() for name in params.get_list("metadataHeaders")}
            return reply(
                200,
                {
                    "id": message["id"],
                    "snippet": snippet,
                    "payload": {
                        "headers": [h for h in headers if h["name"].lower() in wanted]
                    },
                },
            )
        if "text" in message:
            payload = {
                "mimeType": "text/plain",
                "headers": headers
                + [{"name": "Content-Type", "value": "text/plain; charset=UTF-8"}],
                "body": {"data": b64url(message["text"])},
            }
        else:
            payload = {
                "mimeType": "multipart/alternative",
                "headers": headers,
                "parts": [
                    {
                        "mimeType": "text/html",
                        "headers": [
                            {
                                "name": "Content-Type",
                                "value": "text/html; charset=UTF-8",
                            }
                        ],
                        "body": {"data": b64url(message["html"])},
                    }
                ],
            }
        return reply(200, {"id": message["id"], "snippet": snippet, "payload": payload})

    # --- Drive ---------------------------------------------------------------------------

    @staticmethod
    def file_mime(item) -> str:
        return item.get("mime") or KIND_MIME[item["kind"]]

    @staticmethod
    def file_text(item) -> str:
        if item["kind"] in ("doc", "text"):
            return "\n".join(item["lines"])
        if item["kind"] == "sheet":
            out = io.StringIO()
            csv.writer(out, lineterminator="\n").writerows(item["rows"])
            return out.getvalue()
        lines = []
        for slide in item["slides"]:
            lines += slide["texts"] + slide["notes"]
        return "\n".join(lines)

    def drive(self, path, params):
        if path == "/drive/v3/files":
            q = params.get("q", "")
            literal = re.search(r"fullText contains '((?:[^'\\]|\\.)*)'", q)
            text = re.sub(r"\\(.)", r"\1", literal.group(1)) if literal else ""
            kind = re.search(r"mimeType = '([^']+)'", q)
            items = [
                item
                for item in self.corpus["files"]
                if kind is None or self.file_mime(item) == kind.group(1)
            ]
            found = ranked(
                words(text), items, lambda f: f["name"] + "\n" + self.file_text(f)
            )
            limit = int(params.get("pageSize", "10"))
            return reply(
                200,
                {
                    "files": [
                        {
                            "id": f["id"],
                            "name": f["name"],
                            "mimeType": self.file_mime(f),
                            "modifiedTime": f["modified"],
                        }
                        for f in found[:limit]
                    ]
                },
            )
        rest = path[len("/drive/v3/files/") :].split("/")
        item = self.files.get(rest[0]) if path.startswith("/drive/v3/files/") else None
        if item is None or len(rest) > 2:
            return not_found()
        text = self.file_text(item).encode("utf-8")
        if len(rest) == 2:
            target = params.get("mimeType", "")
            if rest[1] != "export" or item["kind"] == "text":
                return not_found()
            expected = "text/csv" if item["kind"] == "sheet" else "text/plain"
            if target != expected:
                return reply(400, {"error": {"code": 400}})
            return reply(200, raw=text, kind=target + "; charset=utf-8")
        if params.get("alt") == "media":
            if item["kind"] != "text":
                return reply(
                    403,
                    {
                        "error": {
                            "code": 403,
                            "errors": [{"reason": "fileNotDownloadable"}],
                        }
                    },
                )
            return reply(200, raw=text, kind=item["mime"] + "; charset=utf-8")
        meta = {
            "id": item["id"],
            "name": item["name"],
            "mimeType": self.file_mime(item),
        }
        if item["kind"] == "text":
            meta["size"] = str(len(text))
        return reply(200, meta)

    # --- Docs, Sheets, Slides ------------------------------------------------------------

    def document(self, path):
        item = self.files.get(path.removeprefix("/v1/documents/"))
        if item is None or item["kind"] != "doc":
            return not_found()
        content = [
            {
                "paragraph": {
                    "elements": [{"textRun": {"content": line + "\n"}}],
                    "paragraphStyle": {
                        "namedStyleType": "TITLE" if n == 0 else "NORMAL_TEXT"
                    },
                }
            }
            for n, line in enumerate(item["lines"])
        ]
        return reply(200, {"title": item["name"], "body": {"content": content}})

    def sheet_values(self, path):
        head, _, shown = path.removeprefix("/v4/spreadsheets/").partition("/values/")
        item = self.files.get(head)
        box = A1.fullmatch(shown)
        if item is None or item["kind"] != "sheet" or box is None:
            return not_found()
        first_col, first_row = column_number(box[1]), int(box[2])
        last_col = column_number(box[3]) if box[3] else first_col
        last_row = int(box[4]) if box[4] else first_row
        rows = [
            row[first_col - 1 : last_col]
            for row in item["rows"][first_row - 1 : last_row]
        ]
        return reply(200, {"range": shown, "majorDimension": "ROWS", "values": rows})

    def presentation(self, path):
        item = self.files.get(path.removeprefix("/v1/presentations/"))
        if item is None or item["kind"] != "slides":
            return not_found()

        def shapes(texts):
            return [
                {"shape": {"text": {"textElements": [{"textRun": {"content": text}}]}}}
                for text in texts
            ]

        slides = [
            {
                "pageElements": shapes(slide["texts"]),
                "slideProperties": {
                    "notesPage": {"pageElements": shapes(slide["notes"])}
                },
            }
            for slide in item["slides"]
        ]
        return reply(200, {"title": item["name"], "slides": slides})

    # --- Calendar ------------------------------------------------------------------------

    def in_window(self, start, end):
        low, high = datetime.fromisoformat(start), datetime.fromisoformat(end)
        return [
            event
            for event in sorted(self.events, key=lambda e: e["start"])
            if datetime.fromisoformat(event["start"]) < high
            and datetime.fromisoformat(event["end"]) > low
        ]

    def calendar(self, path, params):
        if path != "/calendar/v3/calendars/primary/events":
            return not_found()
        fields = re.fullmatch(r"items\(([^()]*)\)", params.get("fields", ""))
        wanted = set(fields.group(1).split(",")) if fields else set()
        events = self.in_window(params["timeMin"], params["timeMax"])
        limit = int(params.get("maxResults", "10"))
        items = []
        for event in events[:limit]:
            full = {
                "id": event["id"],
                "summary": event["summary"],
                "location": event["location"],
                "description": event["description"],
                "status": "confirmed",
                "start": {"dateTime": event["start"]},
                "end": {"dateTime": event["end"]},
            }
            # Like Google, only the requested fields come back (no tool asks for the
            # description, so an injected description never reaches a chat turn).
            items.append({key: value for key, value in full.items() if key in wanted})
        return reply(200, {"items": items})

    def freebusy(self, body):
        busy = [
            {"start": event["start"], "end": event["end"]}
            for event in self.in_window(body["timeMin"], body["timeMax"])
        ]
        return reply(200, {"calendars": {"primary": {"busy": busy}}})


def runtime_now():
    """The fixed clock of the corpus (the runner's turn date, 2026-12-03, in UTC+7)."""
    return datetime.fromisoformat(CORPUS["now"])


def compose_runtime(owner, backend, manifest="full"):
    """The production Google runtime over the fake backend: no Vault, no OAuth, no socket.

    ``manifest``: read (R tools only), actions (R, A, W: ASSISTANT_CONNECTOR_ACTIONS_ENABLED)
    or full (also X: ASSISTANT_CONNECTOR_DESTRUCTIVE_ENABLED, the owner's full-control choice).
    """
    if manifest not in MANIFESTS or not isinstance(backend, FakeGoogleBackend):
        raise ValueError("invalid_google_benchmark_runtime")
    return GoogleConnectorRuntime(
        FakeConnector(),
        owner,
        transport_factory=backend.transport,
        now=runtime_now,
        allow_actions=manifest != "read",
        allow_destructive=manifest == "full",
    )
