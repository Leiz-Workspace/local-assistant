"""Serve read-only listings, text reads and literal search under one approved folder over MCP 2026-07-28 stdio.

A single stdlib file run by PinnedPythonStdio inside its offline bwrap sandbox (ADR-116,
ADR-213 §13): the folder is the only argument and is bound read-only. Every path is
resolved and must stay inside the folder (no ``..``, no symlink out); secret-looking
files (``.env``, keys, ``.ssh``, ``.git`` internals, in any letter case) are refused. Reads
are UTF-8 text only and every answer is bounded to fit one transport frame. No network, no credentials, no writes.
"""

import fnmatch
import collections
import json
import os
import re
import stat
import resource
import sys
import time
import unicodedata

PROTOCOL = "2026-07-28"
MAX_FRAME = 16384
MAX_TEXT = 10240
MAX_PART = 7000
MAX_ENTRIES = 200
MAX_FILE_BYTES = 1048576
MAX_SCANNED = 2000
MAX_MATCHES = 50
# Directory entries one call may look at (hidden ones included), so a folder with a
# million names cannot stall a call or fill memory.
MAX_VISITED = 20000
# Entries the exact-name check may scan in one folder (distinct "folder_too_large").
MAX_NAME_SCAN = 200000
# Bytes of rows one list_dir page may hold; the rest is reached with ``offset``.
LIST_BYTES = 8000
# Symlink rows one list_dir page resolves (each may scan folders to check names).
MAX_LINKS = 32
# Characters of one line read_text returns (a minified file is one huge line).
LINE_CHARS = 2000
# Symlinks one path may expand, like the kernel's limit; and path steps in total.
MAX_HOPS = 40
LINE_BREAK = re.compile(r"\r\n|\r|\n")
MAX_STEPS = 4096
# Tool and cache folders find_text never descends into (list_dir still shows them).
FIND_SKIPPED = {
    ".cache",
    ".claude",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    ".next",
    ".idea",
    ".vscode",
}
# Well under the host's 5-second request timeout, which would close the whole adapter.
SEARCH_SECONDS = 1.5
# The sandbox kills a process at 10 CPU seconds (prlimit --cpu=10). Each call runs in a
# fresh forked child, and its scans stop before CPU_CEILING.
CPU_CEILING = 7.0
# Matched case-insensitively, so a case-folding filesystem cannot reveal ``.ENV``.
HIDDEN = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.kdbx",
    "id_rsa*",
    "id_dsa*",
    "id_ecdsa*",
    "id_ed25519*",
    ".netrc",
    ".pgpass",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    "*.env",
    "client_secret*",
    "*.apps.googleusercontent.com.json",
    "token.json",
    "application_default_credentials.json",
    "credentials",
    "credentials.toml",
    ".vault-token",
    "vault-init*",
    "*.tfstate",
    "*.tfstate.*",
    "*.tfvars",
    "*.ovpn",
    "secring.*",
    "*.gpg",
    "rclone.conf",
    ".s3cfg",
    ".boto",
    ".envrc",
    "*.ppk",
    "*.jks",
    "*.keystore",
    "*.p8",
    ".htpasswd",
    "credentials.json",
    "service-account*.json",
    ".*_history",
    ".credentials.json",
    "auth.json",
    ".my.cnf",
    "credentials.tfrc.json",
    ".terraformrc",
    ".yarnrc.yml",
)
SKIPPED_DIRS = {
    ".git",
    ".ssh",
    ".gnupg",
    ".aws",
    ".docker",
    ".kube",
    ".azure",
    ".config",
    ".cargo",
    ".password-store",
    ".codex",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
}
# C0/C1 controls (NEL included), Unicode line/paragraph separators and bidi controls:
# any of them could make text render as extra rows or reorder what the model reads.
CONTROL = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028\u2029\u200e\u200f"
    r"\u202a-\u202e\u2066-\u2069]"
)

TOOLS = [
    {
        "name": "list_dir",
        "description": "List one folder under the approved root in name order, one page at a time.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "path": {"type": "string", "maxLength": 512, "default": "."},
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 1000000,
                    "default": 0,
                },
            },
            "required": [],
        },
    },
    {
        "name": "read_text",
        "description": "Read numbered lines of one UTF-8 text file under the approved root.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "path": {"type": "string", "minLength": 1, "maxLength": 512},
                "start_line": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 1000000,
                    "default": 1,
                },
                "max_lines": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 400,
                    "default": 200,
                },
            },
            "required": ["path"],
        },
    },
    {
        "name": "find_text",
        "description": "Find lines containing one literal term in the text files under one folder.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "term": {"type": "string", "minLength": 1, "maxLength": 128},
                "path": {"type": "string", "maxLength": 512, "default": "."},
            },
            "required": ["term"],
        },
    },
]
SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in TOOLS}


class Refused(Exception):
    """A call the server answers with one finite error text."""


def arguments_for(name, arguments):
    """Validate one call's arguments against the published schema; return them complete."""
    schema = SCHEMAS.get(name)
    if schema is None:
        raise Refused("unknown_tool")
    if type(arguments) is not dict or not set(arguments) <= set(schema["properties"]):
        raise Refused("invalid_arguments")
    out = {}
    for key, rule in schema["properties"].items():
        if key not in arguments:
            if "default" not in rule:
                raise Refused("invalid_arguments")
            out[key] = rule["default"]
            continue
        value = arguments[key]
        kind = {"string": str, "integer": int}[rule["type"]]
        if type(value) is not kind:
            raise Refused("invalid_arguments")
        if kind is int and not rule["minimum"] <= value <= rule["maximum"]:
            raise Refused("invalid_arguments")
        if (
            kind is str
            and not rule.get("minLength", 0) <= len(value) <= rule["maxLength"]
        ):
            raise Refused("invalid_arguments")
        out[key] = value
    return out


def hidden(name):
    """Whether a file or folder name is one this server never reveals (any case folding)."""
    # NFKC + casefold, as a case-folding filesystem matches (``.awſ`` opens ``.aws``).
    folded = unicodedata.normalize("NFKC", name).casefold()
    return folded in SKIPPED_DIRS or any(
        fnmatch.fnmatchcase(folded, pattern) for pattern in HIDDEN
    )


def unsafe(name):
    """Names with separators or control characters could forge output rows: never shown."""
    return CONTROL.search(name) is not None or any(mark in name for mark in "\n\t\r")


def unopenable(name):
    """A name that is not UTF-8: shown, but no request can spell it back."""
    return any("\udc80" <= character <= "\udcff" for character in name)


def over(deadline):
    """Whether this call ran out of wall time or the process is near its CPU limit."""
    return time.monotonic() > deadline or cpu_seconds() > CPU_CEILING


def on_disk(parent, name, deadline):
    """The folder's own spelling of ``name``, or None.

    vfat and other folding filesystems also open ``.env.``, ``ENV~1`` or ``.ENV``; only a
    name the folder itself lists is accepted, so ``hidden`` always sees the real name.
    A non-ASCII name typed in NFC also finds the one entry stored in another normal
    form (NFD from macOS copies). Scanned as bytes within the call's deadline.
    """
    if over(deadline):
        raise Refused("path_timeout")
    wanted = os.fsencode(name)
    composed = None if name.isascii() else unicodedata.normalize("NFC", name)
    equivalent = []
    try:
        with os.scandir(os.fsencode(parent)) as entries:
            for count, entry in enumerate(entries, start=1):
                if entry.name == wanted:
                    return name
                if composed is not None and not entry.name.isascii():
                    spelled = os.fsdecode(entry.name)
                    if unicodedata.normalize("NFC", spelled) == composed:
                        equivalent.append(spelled)
                if count >= MAX_NAME_SCAN:
                    raise Refused("folder_too_large")
                if count % 256 == 0 and over(deadline):
                    raise Refused("path_timeout")
    except OSError:
        return None
    return equivalent[0] if len(equivalent) == 1 else None


def absolute_parts(root, target):
    """The components of an absolute link target below the root, or None if outside.

    ``//`` and ``.`` are no-ops as for the kernel; the remainder keeps its ``..``
    components so they are resolved after the symlinks before them.
    """
    parts = [part for part in target.split("/") if part not in ("", ".")]
    prefix = [part for part in root.split("/") if part]
    if parts[: len(prefix)] != prefix:
        return None
    return parts[len(prefix) :]


def inside(root, value, deadline=None):
    """Resolve a root-relative path one component at a time, never leaving the root.

    Replaces ``os.path.realpath``, whose cost a folder of nested symlinks controls.
    Every component consumed — including one a later ``..`` removes, and every symlink
    name — must be visible, safely named and spelled exactly as its folder lists it,
    so a refusal never tells whether a hidden name exists. Hops, steps, the call's
    deadline and the lifetime CPU ceiling bound the work.
    """
    if type(value) is not str or "\x00" in value or os.path.isabs(value):
        raise Refused("path_refused")
    try:
        # One spelling per on-disk name: "\udcc5\udcbf" escapes the bytes of "ſ",
        # so the checks below must see the name those bytes decode to.
        canonical = os.fsdecode(os.fsencode(value))
    except UnicodeError:
        raise Refused("path_refused") from None
    if canonical != value:
        raise Refused("path_refused")
    if deadline is None:
        deadline = time.monotonic() + SEARCH_SECONDS
    pending = list(reversed(value.split("/")))
    current, hops, steps, directory = [], 0, 0, True
    while pending:
        steps += 1
        if steps > MAX_STEPS or hops > MAX_HOPS:
            raise Refused("path_refused")
        if steps % 64 == 0 and over(deadline):
            raise Refused("path_timeout")
        part = pending.pop()
        if part in ("", "."):
            continue
        if not directory:
            # "file.txt/x" or "file.txt/..": the kernel answers ENOTDIR.
            raise Refused("path_refused")
        if part == "..":
            # Never above the root, not even to come back down its own path: that
            # would let a planted link confirm, part by part, where the root lives.
            if not current:
                raise Refused("path_refused")
            current.pop()
            continue
        parent = os.path.join(root, *current)
        if hidden(part) or unsafe(part):
            raise Refused("path_refused")
        # The folder's own spelling; an NFC-equivalent one folds to the same NFKC
        # name, so the checks above hold for it too.
        part = on_disk(parent, part, deadline)
        if part is None:
            raise Refused("path_refused")
        candidate = os.path.join(parent, part)
        try:
            mode = os.lstat(candidate).st_mode
        except OSError:
            raise Refused("path_refused") from None
        if not stat.S_ISLNK(mode):
            current.append(part)
            directory = stat.S_ISDIR(mode)
            continue
        hops += 1
        try:
            target = os.readlink(candidate)
        except OSError:
            raise Refused("path_refused") from None
        if target.startswith("/"):
            below = absolute_parts(root, target)
            if below is None:
                raise Refused("path_refused")
            current, pending_parts = [], below
        else:
            pending_parts = target.split("/")
        pending.extend(reversed(pending_parts))
    return os.path.join(root, *current)


ENTRY_LIMIT = "...[entry limit]"
TIME_LIMIT = "...[search time limit]"


class Budget:
    """Wall time, lifetime CPU and visited-entry limits for one call."""

    def __init__(self, seconds):
        self.deadline = time.monotonic() + seconds
        self.visited = 0

    def spent(self):
        self.visited += 1
        if self.visited > MAX_VISITED:
            return ENTRY_LIMIT
        return self.late()

    def late(self):
        if time.monotonic() > self.deadline or cpu_seconds() > CPU_CEILING:
            return TIME_LIMIT
        return None


def visible_entries(folder, budget):
    """The non-hidden, safely named entries of one folder in name order, and a stop note."""
    chosen, note = [], None
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                # Only visible entries count toward the entry limit, so the totals a
                # listing reports never tell how many hidden names a folder holds.
                note = budget.late()
                if note is not None:
                    break
                if hidden(entry.name) or unsafe(entry.name):
                    continue
                note = budget.spent()
                if note is not None:
                    break
                chosen.append(entry)
    except OSError:
        raise Refused("folder_unavailable") from None
    return sorted(chosen, key=lambda item: item.name), note


def read_lines(path):
    """(lines, complete) of one UTF-8 text file, or None for binary/unreadable.

    A file over MAX_FILE_BYTES yields the whole lines of its first MAX_FILE_BYTES.
    """
    try:
        if not os.path.isfile(path):
            return None
        with open(path, "rb") as stream:
            raw = stream.read(MAX_FILE_BYTES + 1)
    except OSError:
        return None
    if b"\x00" in raw[:8192]:
        return None
    complete = len(raw) <= MAX_FILE_BYTES
    if not complete:
        cut = raw.rfind(b"\n", 0, MAX_FILE_BYTES)
        # No newline in the first MiB (minified JSON, CR-only CSV): keep the prefix.
        raw = raw[: cut + 1] if cut >= 0 else raw[:MAX_FILE_BYTES]
    text = None
    # A prefix may end inside a multibyte character: drop at most its 3 lead bytes.
    for trim in range(1 if complete else 4):
        try:
            text = raw[: len(raw) - trim].decode("utf-8")
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        return None
    # Newline-only splitting, so cited line numbers match the file (splitlines would
    # also break at form feeds, \x1c-\x1e and U+2028).
    # Line breaks are \n, \r\n and a lone \r (classic Mac files), as editors count
    # them; splitlines would also break at form feeds, \x1c-\x1e and U+2028.
    lines = LINE_BREAK.split(text)
    if lines and lines[-1] == "":
        lines.pop()
    return lines, complete


def cpu_seconds():
    """CPU this process (one call's child) has used."""
    usage = resource.getrusage(resource.RUSAGE_SELF)
    return usage.ru_utime + usage.ru_stime


def answer(root, name, arguments):
    """Run one validated tool call and return its text."""
    values = arguments_for(name, arguments)
    if name == "list_dir":
        folder = inside(root, values["path"])
        if not os.path.isdir(folder):
            raise Refused("not_a_folder")
        budget = Budget(SEARCH_SECONDS)
        entries, note = visible_entries(folder, budget)
        offset, rows, size, links, late = values["offset"], [], 0, 0, 0
        if note == TIME_LIMIT and offset:
            # A partial scan sorts differently from the full one: a later page cut
            # from it would skip names. Retry from offset 0 or narrow the path.
            raise Refused("listing_timeout")
        if entries and offset >= len(entries):
            return f"...[{len(entries)} entries; offset {offset} is past the end]"
        for entry in entries[offset:]:
            try:
                if unopenable(entry.name):
                    row = entry.name + "\t(name is not UTF-8; cannot be opened)"
                elif entry.is_symlink():
                    # Shown only when it resolves to a visible place inside the root,
                    # checked within this call's deadline and a per-page cap.
                    links += 1
                    if links > MAX_LINKS:
                        break
                    target = inside(
                        root, os.path.relpath(entry.path, root), budget.deadline
                    )
                    row = entry.name + ("/@" if os.path.isdir(target) else "@")
                elif not unopenable(entry.name) and entry.is_dir(follow_symlinks=False):
                    row = entry.name + "/"
                elif entry.is_file(follow_symlinks=False):
                    row = f"{entry.name}\t{entry.stat(follow_symlinks=False).st_size}"
                else:
                    row = entry.name + "\t(special)"
            except Refused as refusal:
                if str(refusal) not in ("path_timeout", "folder_too_large"):
                    row = None
                elif rows:
                    break  # the next page starts with this link
                else:
                    row, late = None, late + 1
            except OSError:
                row = None
            # Measured as it will be sent (JSON-escaped UTF-8), so the footer survives.
            cost = sent_size(row or "") + 2
            if size + cost > LIST_BYTES or len(rows) >= MAX_ENTRIES:
                break
            rows.append(row)
            size += cost
        shown = len(rows)
        rows = [row for row in rows if row is not None]
        if note == TIME_LIMIT:
            rows.append(f"{TIME_LIMIT} (partial listing; not paged)")
            note = None
        elif offset + shown < len(entries):
            rows.append(
                f"...[{len(entries)} entries; shown {offset}-{offset + shown - 1};"
                f" next offset={offset + shown}]"
            )
        if late:
            rows.append(f"...[{late} symlink not checked in time; not shown]")
        if note is not None:
            rows.append(note + " (listing incomplete)")
        return "\n".join(rows) or "empty_folder"
    if name == "read_text":
        read = read_lines(inside(root, values["path"]))
        if read is None:
            raise Refused("not_text")
        lines, complete = read
        total = (
            str(len(lines))
            if complete
            else f">{len(lines)} (only the first 1 MiB is read)"
        )
        start = values["start_line"]
        chosen = lines[start - 1 : start - 1 + values["max_lines"]]
        if not chosen:
            return f"no_lines total={total}"
        rows, size = [], 0
        for index, line in enumerate(chosen):
            row = f"{start + index}: {line}"
            if len(row) > LINE_CHARS:
                row = row[:LINE_CHARS] + " ...[line cut]"
            cost = sent_size(row) + 2
            # Keep the footer: stop before the reply would be cut by the frame limit.
            if rows and size + cost > LIST_BYTES:
                break
            rows.append(row)
            size += cost
        last = start + len(rows) - 1
        return "\n".join(rows) + f"\n[lines {start}-{last} of {total}]"
    if name == "find_text":
        folder = inside(root, values["path"])
        if not os.path.isdir(folder):
            raise Refused("not_a_folder")
        term, matches, scanned = values["term"], [], 0
        budget, queue = Budget(SEARCH_SECONDS), collections.deque([folder])
        # Breadth first, so shallow files are searched before deep data folders.
        while queue:
            current = queue.popleft()
            try:
                entries, note = visible_entries(current, budget)
            except Refused:
                continue
            for entry in entries:
                if note is not None:
                    break
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name not in FIND_SKIPPED:
                            queue.append(entry.path)
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                if scanned >= MAX_SCANNED:
                    note = f"...[scan limit {MAX_SCANNED} files]"
                    break
                note = budget.spent()
                if note is not None:
                    break
                scanned += 1
                read = read_lines(entry.path)
                for number, line in enumerate(read[0] if read else (), start=1):
                    if term in line:
                        relative = os.path.relpath(entry.path, root)
                        at = max(0, line.index(term) - 80)
                        excerpt = line[at : at + 200]
                        if at:
                            excerpt = "..." + excerpt
                        matches.append(f"{relative}:{number}: {excerpt}")
                        if len(matches) >= MAX_MATCHES:
                            return "\n".join(matches) + "\n...[more matches]"
            if note is not None:
                where = os.path.relpath(current, root)
                matches.append(
                    f"{note} stopped in {where}; narrow path to search deeper"
                )
                return "\n".join(matches)
        return "\n".join(matches) or "no_match"
    raise Refused("unknown_tool")


def clean(text):
    """Valid UTF-8 text without control characters other than newline and tab."""
    try:
        raw = text.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        raw = text.encode("utf-8", "replace")
    return CONTROL.sub("?", raw.decode("utf-8", "replace").replace("\r", ""))


def sent_size(text):
    """Bytes ``text`` takes once cleaned and JSON-encoded, as the reply will carry it."""
    return len(json.dumps(clean(text), ensure_ascii=False).encode("utf-8")) - 2


def encoded_size(character):
    """Bytes one character takes inside a JSON string (ensure_ascii=False)."""
    return len(json.dumps(character, ensure_ascii=False).encode("utf-8")) - 2


def text_parts(text):
    """Split text into content parts whose JSON-encoded size stays within the frame."""
    parts, current, current_size, total = [], [], 0, 0
    for character in clean(text):
        size = encoded_size(character)
        if total + size > MAX_TEXT:
            current.append("\n...[truncated]")
            break
        if current_size + size > MAX_PART:
            parts.append("".join(current))
            current, current_size = [], 0
        current.append(character)
        current_size += size
        total += size
    parts.append("".join(current))
    return [{"type": "text", "text": part} for part in parts if part] or [
        {"type": "text", "text": "empty"}
    ]


def frame(identifier, payload):
    """One response line; content built by text_parts always fits the transport frame."""
    line = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": identifier,
            "result": {"resultType": "complete", **payload},
        },
        ensure_ascii=False,
    )
    if len(line.encode("utf-8")) > MAX_FRAME - 1:
        return frame(
            identifier,
            {
                "content": [{"type": "text", "text": "response_too_large"}],
                "isError": True,
            },
        )
    return line


def call_payload(root, params):
    """The result payload of one tools/call request; never raises."""
    try:
        text = answer(root, params.get("name"), params.get("arguments", {}))
        return {"content": text_parts(text)}
    except Refused as refused:
        return {"content": [{"type": "text", "text": str(refused)}], "isError": True}
    except Exception:
        # Never die on one call: the host would lose the whole server.
        return {"content": [{"type": "text", "text": "server_error"}], "isError": True}


def isolated(work):
    """Run one tool call in a forked child and return its payload.

    The sandbox limits CPU per process (prlimit --cpu=10). A child starts at zero, so
    calls never add up to that limit and the server never retires in the middle of a
    turn; a child that dies takes only its own call with it.
    """
    failed = {"content": [{"type": "text", "text": "server_error"}], "isError": True}
    read_end, write_end = os.pipe()
    try:
        pid = os.fork()
    except OSError:
        os.close(read_end)
        os.close(write_end)
        return failed
    if pid == 0:
        status = 1
        try:
            os.close(read_end)
            view = memoryview(json.dumps(work(), ensure_ascii=False).encode("utf-8"))
            while view:
                view = view[os.write(write_end, view) :]
            status = 0
        finally:
            os._exit(status)
    os.close(write_end)
    with os.fdopen(read_end, "rb") as reader:
        data = reader.read()
    _, status = os.waitpid(pid, 0)
    if status == 0 and data:
        try:
            return json.loads(data)
        except ValueError:
            pass
    return failed


def serve(root):
    """Answer pinned discovery, list and call requests; anything else is refused."""
    for line in sys.stdin:
        try:
            request = json.loads(line)
            params = request.get("params", {})
            meta = params.get("_meta", {})
            identifier = request.get("id")
        except (ValueError, AttributeError):
            continue
        if (
            meta.get("io.modelcontextprotocol/protocolVersion") != PROTOCOL
            or meta.get("io.modelcontextprotocol/clientCapabilities") != {}
        ):
            print(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": identifier,
                        "error": {"code": -32022, "message": "unsupported_protocol"},
                    }
                ),
                flush=True,
            )
            continue
        method = request.get("method")
        if method == "server/discover":
            payload = {
                "supportedVersions": [PROTOCOL],
                "capabilities": {"tools": {}},
                "instructions": "Read-only file evidence; grants nothing.",
            }
        elif method == "tools/list":
            payload = {"tools": TOOLS}
        elif method == "tools/call":
            payload = isolated(lambda: call_payload(root, params))
        else:
            payload = {
                "content": [{"type": "text", "text": "unsupported"}],
                "isError": True,
            }
        print(frame(identifier, payload), flush=True)
        if cpu_seconds() > CPU_CEILING:
            # This parent's own CPU (forks, framing) still adds up over its life under
            # prlimit --cpu=10; leave after a reply so the host starts a fresh one.
            return


if __name__ == "__main__":
    if len(sys.argv) != 2 or not os.path.isdir(sys.argv[1]):
        sys.exit(2)
    serve(os.path.realpath(sys.argv[1]))
