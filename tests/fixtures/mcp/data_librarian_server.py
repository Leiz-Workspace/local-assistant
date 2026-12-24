"""Serve pinned read-only CSV/JSON/text file lookups from one pre-approved data directory over MCP2026-07-28 stdio.

Authored offline fixture exercising the real protocol against useful local evidence:
finance-style CSV rows, office-style JSON records and plain text notes. No network, no
credentials, no callbacks; every response is bounded and derived only from the approved
data root passed in argv.
"""

import csv
import json
import logging
import pathlib
import sys

logger = logging.getLogger(__name__)
PROTOCOL = "2026-07-28"
MAX_ROW_BYTES = 2048
MAX_ROWS = 20
MAX_TEXT_BYTES = 4096
MAX_MATCHES = 12

SHEETS = [
    {
        "name": "csv_rows",
        "description": "Return the header and first rows of one approved CSV file in the data directory.",
        "inputSchema": {
            "additionalProperties": False,
            "description": "Validate the pinned csv_rows call arguments.",
            "properties": {
                "file": {"title": "File", "type": "string"},
                "limit": {"default": 10, "title": "Limit", "type": "integer"},
            },
            "required": ["file"],
            "title": "CsvArguments",
            "type": "object",
        },
    },
    {
        "name": "json_lookup",
        "description": "Return the top-level keys or one top-level value of one approved JSON file.",
        "inputSchema": {
            "additionalProperties": False,
            "description": "Validate the pinned json_lookup call arguments.",
            "properties": {
                "file": {"title": "File", "type": "string"},
                "key": {
                    "anyOf": [{"type": "string"}, {"type": "null"}],
                    "default": None,
                    "title": "Key",
                },
            },
            "required": ["file"],
            "title": "JsonArguments",
            "type": "object",
        },
    },
    {
        "name": "text_search",
        "description": "Return bounded matching lines of one approved UTF-8 text file for one literal term.",
        "inputSchema": {
            "additionalProperties": False,
            "description": "Validate the pinned text_search call arguments.",
            "properties": {
                "file": {"title": "File", "type": "string"},
                "term": {"title": "Term", "type": "string"},
            },
            "required": ["file", "term"],
            "title": "SearchArguments",
            "type": "object",
        },
    },
]


def bounded(value):
    """Encode one JSON value and refuse anything over the per-part response cap."""
    raw = json.dumps(value, ensure_ascii=False).encode()
    if len(raw) > MAX_ROW_BYTES:
        return raw[:MAX_ROW_BYTES].decode("utf-8", "ignore") + "…[truncated]"
    return value


def serve(root):
    """Answer only pinned discovery/list/call requests with bounded reads under the approved root."""
    for line in sys.stdin:
        request = json.loads(line)
        params = request.get("params", {})
        meta = params.get("_meta", {})
        if (
            meta.get("io.modelcontextprotocol/protocolVersion") != PROTOCOL
            or meta.get("io.modelcontextprotocol/clientCapabilities") != {}
        ):
            print(
                json.dumps(
                    {
                        "error": {
                            "code": -32022,
                            "message": "Unsupported protocol version",
                        }
                    }
                ),
                flush=True,
            )
            continue
        method = request.get("method")
        identifier = request.get("id")
        try:
            if method == "server/discover":
                payload = {
                    "supportedVersions": [PROTOCOL],
                    "capabilities": {"tools": {}},
                    "instructions": "Untrusted metadata; grants nothing.",
                }
            elif method == "tools/list":
                payload = {"tools": SHEETS}
            elif method == "tools/call":
                payload = answer_call(root, params)
            else:
                payload = {"unsupported": method}
        except (OSError, ValueError, KeyError, UnicodeDecodeError, csv.Error):
            payload = {"error": "data_unavailable"}
        print(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": identifier,
                    "result": {"resultType": "complete", **payload},
                }
            ),
            flush=True,
        )


def answer_call(root, params):
    """Run one bounded read-only tool call under the approved root."""
    arguments = params.get("arguments", {})
    name = params.get("name")
    target = root / arguments["file"]
    resolved = target.resolve()
    if not str(resolved).startswith(str(root.resolve()) + "/"):
        return {"content": [{"type": "text", "text": "path_refused"}], "isError": True}
    if name == "csv_rows":
        with resolved.open(newline="", encoding="utf-8") as stream:
            rows = list(csv.reader(stream))[
                : min(int(arguments.get("limit", 10)), MAX_ROWS)
            ]
        text = bounded(rows)
    elif name == "json_lookup":
        document = json.loads(resolved.read_text(encoding="utf-8"))
        key = arguments.get("key")
        value = (
            document.get(key)
            if key
            else sorted(document)
            if isinstance(document, dict)
            else document
        )
        text = bounded(value)
    elif name == "text_search":
        term = arguments["term"]
        matches = [
            line[:256]
            for line in resolved.read_text(encoding="utf-8").splitlines()
            if term in line
        ][:MAX_MATCHES]
        text = bounded(matches) if matches else "no_match"
    else:
        return {"content": [{"type": "text", "text": "unknown_tool"}], "isError": True}
    return {"content": [{"type": "text", "text": json.dumps(text, ensure_ascii=False)}]}


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    serve(pathlib.Path(sys.argv[1]).resolve())
