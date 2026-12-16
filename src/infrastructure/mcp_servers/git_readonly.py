"""Serve read-only git history and state of one pre-approved repository over MCP 2026-07-28 stdio.

A single stdlib file run by PinnedPythonStdio inside its offline bwrap sandbox (ADR-116,
ADR-213 §13): the repository path is the only argument and is bound read-only. Every call
runs one fixed git subcommand with validated arguments after ``--end-of-options`` and with
external diff, textconv, signature checks, lazy fetches and fsmonitor disabled. A
repository whose own config names anything outside a small allowlist of inert keys (filter
or diff drivers, gpg programs, promisor remotes, ssh commands, includes, hooks paths, ...)
is refused before git runs, so a hostile ``.git/config`` cannot make a read run a program;
submodules are never entered and tracked secret files never appear in a patch or status.
Output is read with a byte cap and encoded to fit one transport frame. No network, no
credentials, no writes.
"""

import fnmatch
import json
import os
import re
import resource
import select
import signal
import subprocess
import time
import unicodedata
import sys

PROTOCOL = "2026-07-28"
MAX_FRAME = 16384
MAX_TEXT = 10240
MAX_PART = 7000
# One deadline for the whole tool call (config check + command), under the 5 s RPC limit.
TIMEOUT = 4
# The config key listing (hundreds of tracked branches are ordinary).
MAX_READ = 1048576
# Inert repository config keys (lower case; <name> segments are free). Anything else, for
# example filter.*, diff.<driver>.*, gpg.*, core.sshcommand, core.hookspath, include.*,
# includeif.*, remote.<name>.promisor or extensions.partialclone, refuses the repository.
# Keys that cannot make a read-only status/log/show/diff run a program: either inert for
# these commands (write-side settings, tool bookkeeping) or pinned by this server's own
# -c overrides (hooksPath, untrackedCache). Program-naming keys such as filter.*,
# diff.<driver>.*, gpg.*program, core.fsmonitor, core.sshCommand, core.pager, alias.*,
# include*, credential.* and remote.<name>.promisor/uploadpack stay refused.
SAFE_CONFIG = re.compile(
    r"(core\.(repositoryformatversion|bare|filemode|logallrefupdates|ignorecase"
    r"|precomposeunicode|symlinks|autocrlf|eol|safecrlf|quotepath|abbrev|checkstat"
    r"|trustctime|commitgraph|multipackindex|compression|loosecompression|hookspath"
    r"|untrackedcache|sparsecheckout|sparsecheckoutcone|splitindex|preloadindex"
    r"|longpaths|editor|whitespace|warnambiguousrefs)"
    r"|extensions\.(objectformat|worktreeconfig|refstorage)"
    r"|remote\.[^\n]+\.(url|pushurl|fetch|push|tagopt|prune|prunetags|mirror"
    r"|skipdefaultupdate|gh-resolved|github-pr-remote|github-pr-owner-number)"
    r"|remote\.pushdefault|branch\.[^\n]+\.[a-z0-9-]+"
    r"|submodule\.[^\n]+\.(url|path|active|branch|ignore|shallow|fetchrecursesubmodules)"
    r"|submodule\.(recurse|active)"
    r"|user\.(name|email|signingkey)|init\.defaultbranch|pull\.(rebase|ff)"
    r"|push\.(default|autosetupremote|followtags)|fetch\.(prune|prunetags|writecommitgraph)"
    r"|gc\.[a-z]+|maintenance\.[a-z0-9.-]+|rerere\.(enabled|autoupdate)"
    r"|merge\.(conflictstyle|ff)|rebase\.[a-z]+|commit\.(gpgsign|verbose|cleanup)"
    r"|tag\.(gpgsign|sort)|gpg\.format|blame\.(ignorerevsfile|markignoredlines)"
    r"|status\.(showuntrackedfiles|branch|short)|gui\.[a-z]+|lfs\.[^\n]+"
    r"|color\.[a-z.]+|column\.[a-z]+|advice\.[a-z]+|index\.(version|skiphash|sparse)"
    r"|feature\.(manyfiles|experimental)|pack\.[a-z]+|transfer\.fsckobjects)"
)
# Kept identical to filesystem_readonly (a test checks): tracked secrets never appear in
# a patch, stat or status, and cannot be asked for by path.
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
# Every hidden name, as a file and as a folder at any depth; plus LFS-tracked files,
# whose clean filter is not defined in the sandbox (they would show phantom changes).
SECRET_PATHSPECS = tuple(
    f":(exclude,icase,glob)**/{name}{tail}"
    for name in HIDDEN + tuple(sorted(SKIPPED_DIRS))
    for tail in ("", "/**")
) + (":(exclude,attr:filter=lfs)",)
# The sandbox kills a process at 10 CPU seconds (prlimit --cpu=10). Each call runs in a
# fresh forked child, and its reads stop well before that.
CPU_CEILING = 7.0
# C0/C1 controls (NEL included), Unicode line/paragraph separators and bidi controls:
# any of them could make text render as extra rows or reorder what the model reads.
CONTROL = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028\u2029\u200e\u200f"
    r"\u202a-\u202e\u2066-\u2069]"
)
REVISION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/~^@{}-]{0,63}")
GIT = "/usr/bin/git"

TOOLS = [
    {
        "name": "git_status",
        "description": "Show the current branch and the short status of the working tree.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {},
            "required": [],
        },
    },
    {
        "name": "git_log",
        "description": "List recent commits (hash, date, author, subject), optionally for one path.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "default": 10,
                },
                "path": {"type": "string", "maxLength": 512, "default": ""},
            },
            "required": [],
        },
    },
    {
        "name": "git_show",
        "description": "Show one commit: its message and changed files, or its patch.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "revision": {"type": "string", "minLength": 1, "maxLength": 64},
                "patch": {"type": "boolean", "default": False},
            },
            "required": ["revision"],
        },
    },
    {
        "name": "git_diff",
        "description": "Show uncommitted changes (or staged ones), as a summary or a patch.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "path": {"type": "string", "maxLength": 512, "default": ""},
                "staged": {"type": "boolean", "default": False},
                "patch": {"type": "boolean", "default": False},
            },
            "required": [],
        },
    },
]
SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in TOOLS}


class Refused(Exception):
    """A call the server answers with one finite error text."""


def hidden(name):
    """Whether a file or folder name is one this server never reveals (any case folding)."""
    # NFKC + casefold, as a case-folding filesystem matches (``.awſ`` opens ``.aws``).
    folded = unicodedata.normalize("NFKC", name).casefold()
    return folded in SKIPPED_DIRS or any(
        fnmatch.fnmatchcase(folded, pattern) for pattern in HIDDEN
    )


def relative_path(value):
    """A repository-relative path that cannot name an option or leave the repository."""
    if type(value) is not str or len(value) > 512 or "\x00" in value:
        raise Refused("path_refused")
    while value.startswith("./"):
        value = value[2:]
    value = value.rstrip("/")
    if not value or value == ".":
        return None
    parts = value.split("/")
    if value.startswith(("/", "-")) or any(part in {"", ".", ".."} for part in parts):
        raise Refused("path_refused")
    if any(hidden(part) for part in parts):
        raise Refused("path_refused")
    # Literal, so a path cannot carry pathspec magic such as ``:(exclude)`` or ``:/``.
    return ":(literal)" + value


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
        kind = {"string": str, "integer": int, "boolean": bool}[rule["type"]]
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


ENVIRONMENT = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/tmp",
    "LANG": "C.UTF-8",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_NO_REPLACE_OBJECTS": "1",
}


def bounded_run(command, limit, deadline):
    """Run one command with no stdin until ``deadline``; return (code, bytes, truncated).

    git runs in its own process group so a timeout or a byte cap also ends any child it
    started (submodule status, a filter): nothing outlives the reply.
    """
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=ENVIRONMENT,
            start_new_session=True,
        )
    except OSError:
        raise Refused("git_unavailable") from None

    def stop():
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass

    chunks, size, truncated, finished = [], 0, False, False
    try:
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise Refused("git_timeout")
            ready, _, _ = select.select([process.stdout], [], [], left)
            if not ready:
                continue
            block = os.read(process.stdout.fileno(), 65536)
            if not block:
                break
            chunks.append(block)
            size += len(block)
            if size > limit:
                truncated = True
                break
        if truncated:
            # git may be blocked writing into the full pipe: end it now.
            stop()
        code = process.wait(timeout=max(0.0, deadline - time.monotonic()))
        finished = True
    except subprocess.TimeoutExpired:
        raise Refused("git_timeout") from None
    finally:
        if not finished:
            stop()
            process.wait()
        else:
            # The leader exited; end anything it left behind in its group.
            stop()
        process.stdout.close()
    return code, b"".join(chunks)[:limit], truncated


def base_command(repository):
    # safe.directory=* in every run, so a repository owned by another user is read (and
    # vetted) exactly as the real command reads it.
    return [
        GIT,
        "-C",
        repository,
        "--no-pager",
        "--no-optional-locks",
        "-c",
        "safe.directory=*",
    ]


def fingerprint(repository):
    """Identity of every file that steers how git reads this repository.

    Taken before the config check and again after the command: a host-side writer that
    swaps the config in between gets the answer discarded (the sandbox, read-only and
    offline, bounds what a raced program could do meanwhile).
    """
    git_dir = os.path.join(repository, ".git")
    if os.path.islink(git_dir) or not os.path.isdir(git_dir):
        # Worktree ``.git`` files and symlinks would point the read somewhere else.
        raise Refused("repository_unavailable")
    if os.path.lexists(os.path.join(git_dir, "commondir")):
        raise Refused("repository_unavailable")
    marks = []
    for path in (
        os.path.join(git_dir, "config"),
        os.path.join(git_dir, "config.worktree"),
        os.path.join(git_dir, "info", "attributes"),
        os.path.join(repository, ".gitattributes"),
    ):
        try:
            info = os.lstat(path)
            marks.append(
                (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            )
        except OSError:
            marks.append(None)
    return marks


def check_config(repository, deadline):
    """Refuse a repository whose effective config names anything outside SAFE_CONFIG."""
    code, raw, truncated = bounded_run(
        base_command(repository)
        + ["config", "--list", "--includes", "--show-scope", "--name-only", "-z"],
        MAX_READ,
        deadline,
    )
    fields = raw.decode("utf-8", "replace").split("\x00")
    if fields and fields[-1] == "":
        fields.pop()
    if len(fields) % 2:
        raise Refused("repository_unavailable")
    # (scope, key) pairs; "command" is this server's own -c overrides.
    keys = [
        key.lower()
        for scope, key in zip(fields[::2], fields[1::2])
        if scope != "command"
    ]
    # A real repository always lists its format version; nothing listed means git did
    # not open this folder as a repository, so the config was not actually vetted.
    if code != 0 or truncated or "core.repositoryformatversion" not in keys:
        raise Refused("repository_unavailable")
    for key in keys:
        if SAFE_CONFIG.fullmatch(key) is None:
            raise Refused("repository_config_refused")


def git(repository, *arguments, deadline=None):
    """Run one read-only git command on a vetted repository and return bounded text.

    ``deadline`` lets several git runs of one tool call share the call's single budget.
    """
    if deadline is None:
        deadline = time.monotonic() + TIMEOUT
    before = fingerprint(repository)
    check_config(repository, deadline)
    command = base_command(repository) + [
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.untrackedCache=false",
        "-c",
        "core.attributesFile=/dev/null",
        "-c",
        "diff.external=",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.packedGitWindowSize=16m",
        "-c",
        "core.packedGitLimit=64m",
        "-c",
        "core.deltaBaseCacheLimit=16m",
        "-c",
        "core.bigFileThreshold=16m",
        "-c",
        "diff.ignoreSubmodules=all",
        "-c",
        "status.submoduleSummary=false",
        "-c",
        "submodule.recurse=false",
        "-c",
        "log.showSignature=false",
        "-c",
        "protocol.allow=never",
        "-c",
        "color.ui=false",
        "-c",
        "color.diff=false",
        "-c",
        "color.status=false",
        "-c",
        "color.branch=false",
        # Threads under prlimit --as=256MiB fail to start on many-CPU hosts and git
        # aborts ("unable to create threaded lstat"): read the index single-threaded.
        "-c",
        "core.preloadIndex=false",
        "-c",
        "index.threads=1",
        "-c",
        "core.quotePath=false",
        *arguments,
    ]
    code, raw, truncated = bounded_run(command, MAX_TEXT * 2, deadline)
    if fingerprint(repository) != before:
        raise Refused("repository_changed")
    if truncated:
        return raw.decode("utf-8", "replace") + "\n...[truncated]"
    if code != 0:
        raise Refused("git_refused")
    return raw.decode("utf-8", "replace")


def answer(repository, name, arguments):
    """Run one validated tool call and return its text."""
    values = arguments_for(name, arguments)
    if name == "git_status":
        return (
            git(
                repository,
                "status",
                "--porcelain=v1",
                "--branch",
                "--ignore-submodules=all",
                "--",
                *SECRET_PATHSPECS,
            )
            or "clean"
        )
    if name == "git_log":
        command = [
            "log",
            "--no-ext-diff",
            "--no-textconv",
            "--no-show-signature",
            "--date=short",
            "--format=%h %ad %an: %s",
            f"-n{values['limit']}",
            "--end-of-options",
            "HEAD",
            "--",
        ]
        path = relative_path(values["path"])
        if path is not None:
            command.append(path)
        deadline = time.monotonic() + TIMEOUT
        try:
            return git(repository, *command, deadline=deadline) or "no_commits"
        except Refused as refused:
            # ``git log HEAD`` fails on an unborn branch; tell that apart from real errors.
            if str(refused) != "git_refused":
                raise
            try:
                git(
                    repository,
                    "rev-parse",
                    "--verify",
                    "--quiet",
                    "HEAD",
                    deadline=deadline,
                )
            except Refused as missing:
                if str(missing) == "git_refused":
                    return "no_commits"
            raise
    if name == "git_show":
        revision = values["revision"]
        if REVISION.fullmatch(revision) is None or ".." in revision:
            raise Refused("revision_refused")
        shape = ["--patch"] if values["patch"] else ["--stat"]
        return git(
            repository,
            "show",
            "--no-ext-diff",
            "--no-textconv",
            "--no-show-signature",
            "--format=%H%n%an %ad%n%n%B",
            "--date=short",
            # The secret excludes would otherwise turn on history simplification
            # and hide a merge whose tree equals a parent's ("Merge pull request").
            "--full-history",
            *shape,
            "--end-of-options",
            # Only commits (tags peel to theirs): a tree or blob id would list
            # hidden names or print content with no path filtering.
            revision + "^{commit}",
            "--",
            *SECRET_PATHSPECS,
        )
    if name == "git_diff":
        command = ["diff", "--no-ext-diff", "--no-textconv", "--ignore-submodules=all"]
        if values["staged"]:
            command.append("--cached")
        command.append("--patch" if values["patch"] else "--stat")
        command.append("--")
        path = relative_path(values["path"])
        if path is not None:
            command.append(path)
        command.extend(SECRET_PATHSPECS)
        return git(repository, *command) or "no_changes"
    raise Refused("unknown_tool")


def clean(text):
    """Valid UTF-8 text without control characters other than newline and tab."""
    try:
        raw = text.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        raw = text.encode("utf-8", "replace")
    return CONTROL.sub("?", raw.decode("utf-8", "replace").replace("\r", ""))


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


def call_payload(repository, params):
    """The result payload of one tools/call request; never raises."""
    try:
        text = answer(repository, params.get("name"), params.get("arguments", {}))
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


def serve(repository):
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
                "instructions": "Read-only git evidence; grants nothing.",
            }
        elif method == "tools/list":
            payload = {"tools": TOOLS}
        elif method == "tools/call":
            payload = isolated(lambda: call_payload(repository, params))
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


def cpu_seconds():
    """CPU this process (one call's child) has used; git children excluded."""
    usage = resource.getrusage(resource.RUSAGE_SELF)
    return usage.ru_utime + usage.ru_stime


if __name__ == "__main__":
    if len(sys.argv) != 2 or not os.path.isdir(sys.argv[1]):
        sys.exit(2)
    serve(os.path.realpath(sys.argv[1]))
