"""Read SKILL.md skills trusted by filesystem ownership (ADR-210 §5.2-§5.6).

Four roots, in precedence order: the owner's config folder (scope ``user``), an owned
workspace's ``.aevra/skills`` and ``.claude/skills`` (scope ``workspace``) and, opt-in,
``~/.claude/skills`` (scope ``claude``). Every directory and file is opened without
following symlinks (``openat`` per component, or ``openat2`` beneath the workspace),
checked for owner and mode, and bounded in size. A skill grants nothing: frontmatter keys
such as ``allowed-tools`` are recorded as ignored and never read again.
"""

from __future__ import annotations

import contextlib
import dataclasses
import errno
import fcntl
import grp
import hashlib
import json
import logging
import os
import pwd
import re
import stat
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from uuid import uuid4

import yaml

from src.application.ports.skill_source import (
    MAX_CATALOG_BYTES,
    MAX_CATALOG_DESCRIPTION_BYTES,
    MAX_SKILL_BODY_BYTES,
    MAX_SKILL_FILE_BYTES,
    MAX_SKILL_READ_CHUNK_BYTES,
    MAX_SKILL_READ_FILE_BYTES,
    MAX_SKILL_READ_OFFSET,
    MAX_SKILL_READ_PATH_BYTES,
    ROOT_KINDS,
    SCOPES,
    SkillCatalogRow,
    SkillDoc,
    SkillEntry,
    SkillFileChunk,
    SkillLibraryError,
    SkillView,
    tier_of,
)
from src.application.services.harness_instructions import escape_instructions
from src.application.services.workspace_policy import WorkspaceAccessError

LOGGER = logging.getLogger(__name__)
NAME = re.compile(r"[a-z][a-z0-9-]{0,63}")
BUNDLE = re.compile(r"[A-Za-z0-9_-]{1,128}")
PATH_PART = re.compile(r"[A-Za-z0-9._-]+")
SKILL_FILE = "SKILL.md"
SYNCED = "synced"
FILE_DIRS = ("scripts", "references", "assets")
ROOT_SCOPE = {
    "config": "user",
    "workspace_aevra": "workspace",
    "workspace_claude": "workspace",
    "claude": "claude",
}
WORKSPACE_PREFIX = {
    "workspace_aevra": ".aevra/skills",
    "workspace_claude": ".claude/skills",
}
MAX_FRONTMATTER_BYTES = 4096
MAX_DESCRIPTION_BYTES = 1024
# Larger files are refused as too_large; their digest covers at most this much.
MAX_HASHED_BYTES = 1024 * 1024
MAX_ENTRIES_PER_LEVEL = 128
MAX_SKILLS_PER_ROOT = 64
SCAN_SECONDS = 0.05
BODY_TRUNCATED = (
    "\n[Only the first 12000 bytes of this skill are used; the rest was cut.]"
)
ELLIPSIS = "…"
MORE_ROW = "+{count} more skills; ask the user"
# The YAML core schema; any other explicit tag (python/*, binary, set, omap ...) is refused.
CORE_TAGS = frozenset(
    "tag:yaml.org,2002:" + name
    for name in ("str", "int", "float", "bool", "null", "map", "seq")
)
STATE_CODES = {
    "invalid_frontmatter": "skill_invalid_frontmatter",
    "too_large": "skill_too_large",
    "symlink": "skill_symlink",
    "not_owner": "skill_not_owner",
    "unsafe_permissions": "skill_unsafe_permissions",
    "name_mismatch": "skill_name_mismatch",
    "scan_limit": "skill_scan_limit",
    "shadowed": "skill_not_found",
}
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK


def name_digest(name):
    """Return a short stable digest of a skill name for audit lines (names stay out of logs)."""
    return hashlib.sha256(str(name).encode("utf-8")).hexdigest()[:12]


def default_config_root(environ=None):
    """Return $XDG_CONFIG_HOME/aevra/skills, or ~/.config/aevra/skills when unset or relative."""
    source = os.environ if environ is None else environ
    base = source.get("XDG_CONFIG_HOME") or ""
    if not base or not os.path.isabs(base):
        base = os.path.join(source.get("HOME") or os.path.expanduser("~"), ".config")
    return Path(base) / "aevra" / "skills"


def default_claude_root(environ=None):
    """Return ~/.claude/skills (used only while ASSISTANT_SKILLS_CLAUDE_DIR=1)."""
    source = os.environ if environ is None else environ
    return Path(source.get("HOME") or os.path.expanduser("~")) / ".claude" / "skills"


# ---------------------------------------------------------------------------------------
# Frontmatter (ADR-210 §5.3, S3)


class FrontmatterError(ValueError):
    """A SKILL.md that does not follow the grammar; carries the entry state only."""

    def __init__(self, state="invalid_frontmatter"):
        super().__init__(state)
        self.state = state


class NoAliasSafeLoader(yaml.SafeLoader):
    """SafeLoader that refuses aliases, anchors and tags outside the YAML core schema."""

    def compose_node(self, parent, index):
        event = self.peek_event()
        if isinstance(event, yaml.AliasEvent):
            raise FrontmatterError()
        if getattr(event, "anchor", None) is not None:
            raise FrontmatterError()
        tag = getattr(event, "tag", None)
        if tag not in (None, "!") and tag not in CORE_TAGS:
            raise FrontmatterError()
        return super().compose_node(parent, index)


SCALARS = (str, int, float, bool, type(None), date, datetime)


@dataclass(frozen=True, slots=True)
class Frontmatter:
    """The parsed head of a SKILL.md: required name and description, the body after it."""

    name: str
    description: str
    license: str | None
    metadata: tuple[tuple[str, str], ...]
    ignored_keys: tuple[str, ...]
    body: str

    @property
    def version(self):
        """metadata.version, shown in the UI only."""
        return dict(self.metadata).get("version")


def _scalar_text(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _check_value(value):
    if isinstance(value, SCALARS):
        return
    if isinstance(value, dict) and all(
        isinstance(key, str) and isinstance(item, SCALARS)
        for key, item in value.items()
    ):
        return
    raise FrontmatterError()


# PyYAML's scanner and composer cost grows with the square of flow nesting ("x: [[[[...") and
# the composer recurses once per level; a valid head needs at most one (metadata: {k: v}).
MAX_FLOW_DEPTH = 4


def flow_depth(head):
    """Deepest run of unclosed '[' / '{' in head, counted lexically (quotes included)."""
    depth = deepest = 0
    for char in head:
        if char in "[{":
            depth += 1
            if depth > deepest:
                deepest = depth
        elif char in "]}" and depth:
            depth -= 1
    return deepest


def parse_frontmatter(raw):
    """Parse SKILL.md bytes; raise FrontmatterError("invalid_frontmatter") on any grammar fault.

    The name is returned as written; the caller compares it with the directory name
    (``name_mismatch``).
    """
    if not isinstance(raw, (bytes, bytearray)):
        raise FrontmatterError()
    raw = bytes(raw)
    if (
        raw.startswith(b"\xef\xbb\xbf")
        or b"\x00" in raw
        or not raw.startswith(b"---\n")
    ):
        raise FrontmatterError()
    end = raw.find(b"\n---\n", 3)
    closing = 5
    if end < 0 and raw.endswith(b"\n---"):
        end, closing = len(raw) - 4, 4
    if end < 0 or end + closing > MAX_FRONTMATTER_BYTES:
        raise FrontmatterError()
    try:
        head = raw[4 : end + 1].decode("utf-8")
        body = raw[end + closing :].decode("utf-8")
    except UnicodeDecodeError:
        raise FrontmatterError() from None
    if flow_depth(head) > MAX_FLOW_DEPTH:
        raise FrontmatterError()
    try:
        data = yaml.load(head, Loader=NoAliasSafeLoader)  # noqa: S506 (alias-free SafeLoader)
    except (yaml.YAMLError, RecursionError, ValueError, TypeError):
        raise FrontmatterError() from None
    if not isinstance(data, dict) or not all(isinstance(key, str) for key in data):
        raise FrontmatterError()
    for value in data.values():
        _check_value(value)
    name = data.get("name")
    description = data.get("description")
    if not isinstance(name, str) or not isinstance(description, str):
        raise FrontmatterError()
    description = description.strip()
    if not 1 <= len(description.encode("utf-8")) <= MAX_DESCRIPTION_BYTES:
        raise FrontmatterError()
    license_text = data.get("license")
    if license_text is not None and not isinstance(license_text, str):
        raise FrontmatterError()
    metadata = data.get("metadata")
    if metadata is None:
        metadata = {}
    if not isinstance(metadata, dict):
        raise FrontmatterError()
    ignored = tuple(
        key for key in data if key not in {"name", "description", "license", "metadata"}
    )
    return Frontmatter(
        name=name,
        description=description,
        license=license_text,
        metadata=tuple((key, _scalar_text(value)) for key, value in metadata.items()),
        ignored_keys=ignored,
        body=body,
    )


def cut_utf8(text, limit):
    """Return the longest prefix of text whose UTF-8 encoding is at most limit bytes."""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    return raw[:limit].decode("utf-8", "ignore")


def deliver_body(body):
    """Escape a skill body like AEVRA.md (S5) and cap it at MAX_SKILL_BODY_BYTES with a marker."""
    text = escape_instructions(body.strip())
    if len(text.encode("utf-8")) <= MAX_SKILL_BODY_BYTES:
        return text, False
    room = MAX_SKILL_BODY_BYTES - len(BODY_TRUNCATED.encode("utf-8"))
    return cut_utf8(text, room) + BODY_TRUNCATED, True


# ---------------------------------------------------------------------------------------
# Catalog trimming (ADR-210 §6.2, pure)


def catalog_description(text):
    """Escape a description and cut it at a UTF-8 boundary to at most 120 B (… when cut)."""
    escaped = escape_instructions(" ".join(str(text).split()))
    if len(escaped.encode("utf-8")) <= MAX_CATALOG_DESCRIPTION_BYTES:
        return escaped
    room = MAX_CATALOG_DESCRIPTION_BYTES - len(ELLIPSIS.encode("utf-8"))
    return cut_utf8(escaped, room).rstrip() + ELLIPSIS


def _catalog_size(rows):
    return len(
        json.dumps(
            [row.as_json() for row in rows], ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    )


def _more(count):
    return SkillCatalogRow(name="", description=MORE_ROW.format(count=count))


def catalog_order(entries):
    """Loadable winners in catalog order: user, workspace (.aevra, .claude), claude; then name."""
    winners = [entry for entry in entries if entry.state == "ok"]
    return sorted(
        winners, key=lambda entry: (ROOT_KINDS.index(entry.root_kind), entry.name)
    )


def catalog_rows(entries, *, exclude=()):
    """Trim the winners into model catalog rows (≤ 2400 B JSON) and their loadable names.

    Rows are appended in catalog order while the JSON, with the "+k more" row when winners
    are left out, stays within the budget; the first row that does not fit stops the loop.
    Names in ``exclude`` (an explicitly selected skill) are left out entirely.
    """
    winners = [entry for entry in catalog_order(entries) if entry.name not in exclude]
    candidates = [
        SkillCatalogRow(
            name=entry.name, description=catalog_description(entry.description)
        )
        for entry in winners
    ]
    accepted = []
    for row in candidates:
        trial = accepted + [row]
        rest = len(candidates) - len(trial)
        if _catalog_size(trial + ([_more(rest)] if rest else [])) > MAX_CATALOG_BYTES:
            break
        accepted = trial
    names = tuple(row.name for row in accepted)
    omitted = len(candidates) - len(accepted)
    rows = tuple(accepted) + ((_more(omitted),) if omitted else ())
    return rows, names


def skill_view(entries, *, source=None, workspace_id=None, exclude=()):
    """Build one turn's SkillView from library entries (the inert empty view when none fit)."""
    rows, names = catalog_rows(entries, exclude=exclude)
    if not names:
        return SkillView()
    by_name = {entry.name: entry for entry in catalog_order(entries)}
    return SkillView(
        catalog=rows,
        names=names,
        entries=tuple(by_name[name] for name in names),
        source=source,
        workspace_id=workspace_id,
    )


# ---------------------------------------------------------------------------------------
# Owner and mode checks (ADR-210 §5.4, S2)

# gid -> (monotonic expiry, answer): account changes are seen within PRIVATE_GROUP_SECONDS.
_PRIVATE_GROUPS = {}
PRIVATE_GROUP_SECONDS = 30.0


def private_group(gid):
    """True when gid is the owner's own group: same name as the user and no other members.

    gr_mem never lists accounts whose primary group is gid, so any other passwd entry with
    that pw_gid also makes the group shared.
    """
    now = time.monotonic()
    cached = _PRIVATE_GROUPS.get(gid)
    if cached is not None and cached[0] > now:
        return cached[1]
    try:
        uid = os.geteuid()
        owner = pwd.getpwuid(uid).pw_name
        group = grp.getgrgid(gid)
        result = (
            gid == os.getegid()
            and group.gr_name == owner
            and set(group.gr_mem) <= {owner}
            and not any(
                account.pw_gid == gid and account.pw_uid != uid
                for account in pwd.getpwall()
            )
        )
    except (KeyError, OSError):
        result = False
    _PRIVATE_GROUPS[gid] = (now + PRIVATE_GROUP_SECONDS, result)
    return result


def owner_state(info):
    """Return None when an owner-scope path is safe, else its refusal state."""
    if info.st_uid != os.geteuid():
        return "not_owner"
    if info.st_mode & 0o002:
        return "unsafe_permissions"
    if info.st_mode & 0o020 and not private_group(info.st_gid):
        return "unsafe_permissions"
    return None


def workspace_state(info):
    """Workspace scope checks no uid (like workspace AEVRA.md) but refuses o+w."""
    return "unsafe_permissions" if info.st_mode & 0o002 else None


class _Refused(Exception):
    """A path on the walk failed a check; ``state`` is "symlink", a permission state or "absent"."""

    def __init__(self, state):
        super().__init__(state)
        self.state = state


def _classify(parent_fd, name):
    """Tell a missing entry from a symlink or something that is neither file nor directory."""
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "unsafe_permissions"
    if stat.S_ISLNK(info.st_mode):
        return "symlink"
    return "absent"


def _admit(descriptor, directory, check):
    """Check one opened descriptor's type, link count and owner/mode."""
    info = os.fstat(descriptor)
    if directory and not stat.S_ISDIR(info.st_mode):
        raise _Refused("absent")
    if not directory and not stat.S_ISREG(info.st_mode):
        raise _Refused("absent")
    if not directory and info.st_nlink != 1:
        raise _Refused("unsafe_permissions")
    state = check(info)
    if state is not None:
        raise _Refused(state)
    return info


class _FsTree:
    """Walk an owner root from its pinned fd: openat with O_NOFOLLOW per component (S1)."""

    def __init__(self, root_fd, check):
        self.root_fd = root_fd
        self.check = check

    def open(self, parts, *, directory):
        """Return an fd for parts beneath the root; every directory on the way is checked."""
        current = os.dup(self.root_fd)
        try:
            for index, part in enumerate(parts):
                last = index == len(parts) - 1
                as_dir = directory or not last
                try:
                    child = os.open(
                        part, _DIR_FLAGS if as_dir else _FILE_FLAGS, dir_fd=current
                    )
                except OSError as error:
                    if error.errno == errno.ENOENT:
                        raise _Refused("absent") from None
                    raise _Refused(_classify(current, part)) from None
                try:
                    _admit(child, as_dir, self.check)
                except BaseException:
                    os.close(child)
                    raise
                os.close(current)
                current = child
            result, current = current, None
            return result
        finally:
            if current is not None:
                os.close(current)


class _WorkspaceTree:
    """Walk .aevra/skills or .claude/skills through ReadonlyWorkspace.skill_entry (openat2)."""

    def __init__(self, workspace, prefix):
        self.workspace = workspace
        self.prefix = prefix
        self.check = workspace_state

    def _open(self, parts):
        with self.workspace.skill_entry(self.prefix, "/".join(parts)) as descriptor:
            return os.dup(descriptor)

    def open(self, parts, *, directory):
        try:
            descriptor = self._open(parts)
        except WorkspaceAccessError as error:
            if error.code != "workspace_entry_unavailable" or not parts:
                raise _Refused(
                    "absent"
                    if error.code == "workspace_entry_unavailable"
                    else "unsafe_permissions"
                ) from None
            try:
                parent = self._open(parts[:-1])
            except WorkspaceAccessError:
                raise _Refused("absent") from None
            try:
                raise _Refused(_classify(parent, parts[-1])) from None
            finally:
                os.close(parent)
        try:
            _admit(descriptor, directory, self.check)
        except BaseException:
            os.close(descriptor)
            raise
        return descriptor


@dataclass(frozen=True, slots=True)
class _Record:
    """One scanned skill: its public entry plus where it lives and what the UI shows."""

    entry: SkillEntry
    parts: tuple[str, ...]
    bundle: str
    mtime_ns: int
    truncated: bool
    version: str | None
    # A name past MAX_ENTRIES_PER_LEVEL: never opened or listed, it only keeps its root's
    # precedence (S7) so a lower root cannot take the name.
    reserved: bool = False


def _listing(descriptor):
    """Visible names of one directory, sorted: (examined, past the cap).

    At most MAX_ENTRIES_PER_LEVEL names are examined; the rest are returned only so the
    caller can reserve them (they are never opened).
    """
    names = sorted(name for name in os.listdir(descriptor) if not name.startswith("."))
    if len(names) > MAX_ENTRIES_PER_LEVEL:
        LOGGER.warning(
            "skill_library_level_capped entries=%d cap=%d",
            len(names),
            MAX_ENTRIES_PER_LEVEL,
        )
    return names[:MAX_ENTRIES_PER_LEVEL], names[MAX_ENTRIES_PER_LEVEL:]


def _read_file(descriptor, limit):
    """Read at most limit + 1 bytes; return (bytes, sha256 or "" when over MAX_HASHED_BYTES)."""
    digest, data, total = hashlib.sha256(), bytearray(), 0
    while total <= MAX_HASHED_BYTES and (
        chunk := os.read(descriptor, min(65536, MAX_HASHED_BYTES + 1 - total))
    ):
        digest.update(chunk)
        total += len(chunk)
        if len(data) <= limit:
            data.extend(chunk[: limit + 1 - len(data)])
    return bytes(data), (digest.hexdigest() if total <= MAX_HASHED_BYTES else "")


class SkillLibrary:
    """The SkillSource adapter: bounded scans with an mtime cache; the body is never cached."""

    def __init__(
        self,
        config_root=None,
        claude_root=None,
        workspace_catalog=None,
        *,
        scan_seconds=SCAN_SECONDS,
        clock=time.monotonic,
    ):
        self.config_root = Path(config_root) if config_root is not None else None
        self.claude_root = Path(claude_root) if claude_root is not None else None
        self.workspace_catalog = workspace_catalog
        self.scan_seconds = scan_seconds
        self.clock = clock
        self._cache = {}
        self._guard = threading.Lock()
        self._write_lock = threading.Lock()
        self.last_scan_limited = False

    # -- public facts ------------------------------------------------------------------

    @property
    def sources(self):
        """Scopes this library can read, in precedence order."""
        enabled = {
            "user": self.config_root is not None,
            "workspace": self.workspace_catalog is not None,
            "claude": self.claude_root is not None,
        }
        return [scope for scope in SCOPES if enabled[scope]]

    @property
    def claude_dir(self):
        return self.claude_root is not None

    def workspaces(self, owner):
        """The owner's workspaces as (workspace_id, label), from the catalog only."""
        if self.workspace_catalog is None:
            return []
        return [
            (spec.workspace_id, spec.name)
            for spec in getattr(self.workspace_catalog, "specifications", ())
            if spec.owner_id == owner
        ]

    def owns_workspace(self, owner, workspace_id):
        return any(
            identifier == workspace_id for identifier, _ in self.workspaces(owner)
        )

    # -- scanning ----------------------------------------------------------------------

    def entries(self, owner, workspace_id=None):
        """Every entry of every enabled root, refused and shadowed ones included."""
        return tuple(record.entry for record in self._scan(owner, workspace_id))

    def records(self, owner, workspace_id=None):
        """The scan with location facts the routes need (path hints, truncation, version)."""
        return tuple(self._scan(owner, workspace_id))

    def _scan(self, owner, workspace_id):
        started = self.clock()
        deadline = started + self.scan_seconds
        found = []
        limited = False
        if self.config_root is not None:
            limited |= self._scan_fs("config", self.config_root, deadline, found)
        if workspace_id is not None and self.owns_workspace(owner, workspace_id):
            limited |= self._scan_workspace(owner, workspace_id, deadline, found)
        if self.claude_root is not None:
            limited |= self._scan_fs("claude", self.claude_root, deadline, found)
        records = self._shadow(found)
        self.last_scan_limited = limited
        LOGGER.info(
            "skill_library_scanned entries=%d ok=%d limited=%s ms=%d",
            len(records),
            sum(record.entry.state == "ok" for record in records),
            limited,
            int((self.clock() - started) * 1000),
        )
        return records

    def _scan_fs(self, kind, root, deadline, found):
        try:
            root_fd = os.open(str(root), _DIR_FLAGS)
        except FileNotFoundError:
            return False
        except OSError:
            LOGGER.warning(
                "skill_root_refused kind=%s reason=symlink_or_unreadable", kind
            )
            return False
        try:
            try:
                _admit(root_fd, True, owner_state)
            except _Refused as refused:
                LOGGER.warning(
                    "skill_root_refused kind=%s reason=%s", kind, refused.state
                )
                return False
            tree = _FsTree(root_fd, owner_state)
            return self._scan_tree(kind, tree, root_fd, deadline, found, None)
        finally:
            os.close(root_fd)

    def _scan_workspace(self, owner, workspace_id, deadline, found):
        limited = False
        try:
            with self.workspace_catalog.open(owner, workspace_id) as workspace:
                for kind in ("workspace_aevra", "workspace_claude"):
                    tree = _WorkspaceTree(workspace, WORKSPACE_PREFIX[kind])
                    try:
                        base = tree.open((), directory=True)
                    except _Refused as refused:
                        if refused.state != "absent":
                            LOGGER.warning(
                                "skill_root_refused kind=%s reason=%s",
                                kind,
                                refused.state,
                            )
                        continue
                    try:
                        limited |= self._scan_tree(
                            kind, tree, base, deadline, found, workspace_id
                        )
                    finally:
                        os.close(base)
        except (WorkspaceAccessError, OSError):
            LOGGER.warning("skill_workspace_unavailable workspace_id=%s", workspace_id)
        return limited

    def _candidates(self, kind, tree, base_fd):
        """(parts, bundle, name, reserved) of each possible skill directory under one root.

        reserved is True for a name past MAX_ENTRIES_PER_LEVEL: it is not opened, only
        reserved against lower roots.
        """
        out = []
        examined, overflow = _listing(base_fd)
        out.extend(
            ((name,), "", name, True) for name in overflow if NAME.fullmatch(name)
        )
        for name in examined:
            if kind == "claude" and name == SYNCED:
                try:
                    synced = tree.open((SYNCED,), directory=True)
                except _Refused:
                    continue
                try:
                    bundles = [
                        item for item in _listing(synced)[0] if BUNDLE.fullmatch(item)
                    ]
                finally:
                    os.close(synced)
                for bundle in bundles:
                    try:
                        folder = tree.open((SYNCED, bundle), directory=True)
                    except _Refused:
                        continue
                    try:
                        names, past = _listing(folder)
                    finally:
                        os.close(folder)
                    out.extend(
                        ((SYNCED, bundle, item), bundle, item, item in past)
                        for item in names + past
                        if NAME.fullmatch(item)
                    )
            elif NAME.fullmatch(name):
                out.append(((name,), "", name, False))
        return out

    def _scan_tree(self, kind, tree, base_fd, deadline, found, workspace_id):
        limited = False
        ok = 0
        for parts, bundle, name, reserved in self._candidates(kind, tree, base_fd):
            if reserved:
                limited = True
                found.append(
                    self._limited(
                        kind, parts, bundle, name, workspace_id, reserved=True
                    )
                )
                continue
            if ok >= MAX_SKILLS_PER_ROOT or self.clock() > deadline:
                limited = True
                found.append(self._limited(kind, parts, bundle, name, workspace_id))
                continue
            record = self._skill(kind, tree, parts, bundle, name, workspace_id)
            if record is None:
                continue
            found.append(record)
            ok += record.entry.state == "ok"
        if limited:
            LOGGER.warning("skill_scan_limited kind=%s", kind)
        return limited

    def _entry(self, kind, name, workspace_id, **values):
        scope = ROOT_SCOPE[kind]
        fields = dict(
            description="",
            state="ok",
            bytes=0,
            raw_sha256="",
            has_files=False,
            ignored_keys=(),
        )
        fields.update(values)
        return SkillEntry(
            scope=scope,
            name=name,
            tier=tier_of(scope),
            root_kind=kind,
            workspace_id=workspace_id if scope == "workspace" else None,
            **fields,
        )

    def _limited(self, kind, parts, bundle, name, workspace_id, *, reserved=False):
        return _Record(
            self._entry(kind, name, workspace_id, state="scan_limit"),
            parts,
            bundle,
            0,
            False,
            None,
            reserved,
        )

    def _skill(self, kind, tree, parts, bundle, name, workspace_id):
        """Scan one skill directory; None when it holds no SKILL.md (not a skill)."""
        try:
            folder = tree.open(parts, directory=True)
        except _Refused as refused:
            if refused.state == "absent":
                return None
            return _Record(
                self._entry(kind, name, workspace_id, state=refused.state),
                parts,
                bundle,
                0,
                False,
                None,
            )
        try:
            has_files = any(_is_dir(folder, item) for item in FILE_DIRS)
            try:
                descriptor = tree.open(parts + (SKILL_FILE,), directory=False)
            except _Refused as refused:
                if refused.state == "absent":
                    return None
                return _Record(
                    self._entry(
                        kind,
                        name,
                        workspace_id,
                        state=refused.state,
                        has_files=has_files,
                    ),
                    parts,
                    bundle,
                    0,
                    False,
                    None,
                )
            try:
                info = os.fstat(descriptor)
                key = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
                cache_key = (kind, workspace_id, parts)
                with self._guard:
                    cached = self._cache.get(cache_key)
                if cached is not None and cached[0] == key:
                    parsed = cached[1]
                else:
                    parsed = self._parse(descriptor, info, name)
                    with self._guard:
                        self._cache[cache_key] = (key, parsed)
            finally:
                os.close(descriptor)
        finally:
            os.close(folder)
        state, frontmatter, sha256, size = parsed
        return _Record(
            self._entry(
                kind,
                name,
                workspace_id,
                description=frontmatter.description if frontmatter else "",
                state=state,
                bytes=size,
                raw_sha256=sha256,
                has_files=has_files,
                ignored_keys=frontmatter.ignored_keys if frontmatter else (),
            ),
            parts,
            bundle,
            info.st_mtime_ns,
            bool(frontmatter)
            and len(frontmatter.body.strip().encode("utf-8")) > MAX_SKILL_BODY_BYTES,
            frontmatter.version if frontmatter else None,
        )

    @staticmethod
    def _parse(descriptor, info, name):
        """Return (state, Frontmatter or None, sha256, size) for one opened SKILL.md."""
        raw, sha256 = _read_file(descriptor, MAX_SKILL_FILE_BYTES)
        size = max(info.st_size, len(raw))
        if size > MAX_SKILL_FILE_BYTES:
            return "too_large", None, sha256, size
        try:
            frontmatter = parse_frontmatter(raw)
        except FrontmatterError as error:
            return error.state, None, sha256, size
        if frontmatter.name != name:
            return "name_mismatch", frontmatter, sha256, size
        return "ok", frontmatter, sha256, size

    @staticmethod
    def _shadow(found):
        """Apply precedence (S7): the first record per name wins, the others are shadowed.

        Root order decides across roots, so a lower root never takes a name a higher root
        already uses (even a broken one, or one past MAX_ENTRIES_PER_LEVEL: a reserved
        record shadows lower roots and is then dropped, so the overflow adds no rows).
        Within one root (bundles of the claude root) an ok entry beats a refused one, then
        the newest SKILL.md, then the smaller bundle name.
        """
        ordered = sorted(
            found,
            key=lambda record: (
                record.entry.name,
                ROOT_KINDS.index(record.entry.root_kind),
                record.entry.state != "ok",
                -record.mtime_ns,
                record.bundle,
            ),
        )
        seen, out = set(), []
        for record in ordered:
            if record.reserved:
                seen.add(record.entry.name)
                continue
            if record.entry.name in seen:
                record = dataclasses.replace(
                    record, entry=dataclasses.replace(record.entry, state="shadowed")
                )
            else:
                seen.add(record.entry.name)
            out.append(record)
        return sorted(
            out,
            key=lambda record: (
                ROOT_KINDS.index(record.entry.root_kind),
                record.entry.name,
                record.entry.state == "shadowed",
                record.bundle,
            ),
        )

    # -- reading -----------------------------------------------------------------------

    def winner(self, owner, workspace_id, scope, name):
        """The non-shadowed record of (scope, name), or None."""
        for record in self._scan(owner, workspace_id):
            entry = record.entry
            if (
                entry.scope == scope
                and entry.name == name
                and entry.state != "shadowed"
            ):
                return record
        return None

    @contextlib.contextmanager
    def _tree(self, owner, record, workspace_id):
        """Open the record's root again for one read and close it afterwards."""
        kind = record.entry.root_kind
        if kind in WORKSPACE_PREFIX:
            if workspace_id is None or not self.owns_workspace(owner, workspace_id):
                raise SkillLibraryError("skill_not_found")
            try:
                with self.workspace_catalog.open(owner, workspace_id) as workspace:
                    yield _WorkspaceTree(workspace, WORKSPACE_PREFIX[kind])
            except WorkspaceAccessError:
                raise SkillLibraryError("skill_not_found") from None
            return
        root = self.config_root if kind == "config" else self.claude_root
        try:
            root_fd = os.open(str(root), _DIR_FLAGS)
        except OSError:
            raise SkillLibraryError("skill_not_found") from None
        try:
            try:
                _admit(root_fd, True, owner_state)
            except _Refused:
                raise SkillLibraryError("skill_not_found") from None
            yield _FsTree(root_fd, owner_state)
        finally:
            os.close(root_fd)

    def _read_record(self, owner, workspace_id, record, limit):
        """Re-open SKILL.md of a record; return (raw bytes, sha256, size)."""
        with self._tree(owner, record, workspace_id) as tree:
            try:
                descriptor = tree.open(record.parts + (SKILL_FILE,), directory=False)
            except _Refused as refused:
                raise SkillLibraryError(
                    "skill_not_found"
                    if refused.state == "absent"
                    else STATE_CODES.get(refused.state, "skill_not_found")
                ) from None
            try:
                info = os.fstat(descriptor)
                raw, sha256 = _read_file(descriptor, limit)
            finally:
                os.close(descriptor)
        return raw, sha256, max(info.st_size, len(raw))

    def get(self, owner, workspace_id, scope, name):
        """Return the escaped body of one ok winner, or raise SkillLibraryError.

        The body is read again and reparsed, so an edit since the scan reports its new state.
        """
        record = self._loadable(owner, workspace_id, scope, name)
        raw, sha256, size = self._read_record(
            owner, workspace_id, record, MAX_SKILL_FILE_BYTES
        )
        if size > MAX_SKILL_FILE_BYTES:
            raise SkillLibraryError("skill_too_large")
        try:
            frontmatter = parse_frontmatter(raw)
        except FrontmatterError:
            raise SkillLibraryError("skill_invalid_frontmatter") from None
        if frontmatter.name != name:
            raise SkillLibraryError("skill_name_mismatch")
        entry = record.entry
        if sha256 != entry.raw_sha256:
            entry = dataclasses.replace(
                entry,
                raw_sha256=sha256,
                bytes=size,
                description=frontmatter.description,
                ignored_keys=frontmatter.ignored_keys,
            )
        instructions, truncated = deliver_body(frontmatter.body)
        LOGGER.info(
            "skill_loaded scope=%s name_sha=%s bytes=%d truncated=%s",
            scope,
            name_digest(name),
            size,
            truncated,
        )
        return SkillDoc(
            entry=entry,
            instructions=instructions,
            raw_sha256=sha256,
            truncated=truncated,
        )

    def _loadable(self, owner, workspace_id, scope, name):
        if scope not in SCOPES or not isinstance(name, str) or not NAME.fullmatch(name):
            raise SkillLibraryError("skill_not_found")
        record = self.winner(owner, workspace_id, scope, name)
        if record is None:
            raise SkillLibraryError("skill_not_found")
        if record.entry.state != "ok":
            raise SkillLibraryError(
                STATE_CODES.get(record.entry.state, "skill_not_found")
            )
        return record

    def raw(self, owner, workspace_id, scope, name):
        """Return (record, text or None, sha256) of one entry for the viewer and editor.

        The first entry of (scope, name) is used, a shadowed one included. The text is the
        raw file (≤ 256 KiB); it is None for refused files that must not be read (symlink,
        not owner, unsafe permissions, too large, scan limit). It never reaches the model.
        """
        if scope not in SCOPES or not isinstance(name, str) or not NAME.fullmatch(name):
            raise SkillLibraryError("skill_not_found")
        record = next(
            (
                item
                for item in self._scan(owner, workspace_id)
                if item.entry.scope == scope and item.entry.name == name
            ),
            None,
        )
        if record is None:
            raise SkillLibraryError("skill_not_found")
        if record.entry.state not in {
            "ok",
            "invalid_frontmatter",
            "name_mismatch",
            "shadowed",
        }:
            return record, None, record.entry.raw_sha256
        try:
            raw, sha256, size = self._read_record(
                owner, workspace_id, record, MAX_SKILL_FILE_BYTES
            )
        except SkillLibraryError:
            if record.entry.state != "shadowed":
                raise
            # A shadowed entry keeps no state of its own; a refused file is shown without text.
            return record, None, record.entry.raw_sha256
        if size > MAX_SKILL_FILE_BYTES:
            return record, None, sha256
        return record, raw.decode("utf-8", "replace"), sha256

    def read_file(self, owner, workspace_id, scope, name, path, offset):
        """Return one bounded text chunk of a file beneath an ok skill's directory (S4, S9)."""
        parts = read_path_parts(path)
        if (
            isinstance(offset, bool)
            or not isinstance(offset, int)
            or not 0 <= offset <= MAX_SKILL_READ_OFFSET
        ):
            raise SkillLibraryError("skill_path_invalid")
        record = self._loadable(owner, workspace_id, scope, name)
        with self._tree(owner, record, workspace_id) as tree:
            try:
                descriptor = tree.open(record.parts + parts, directory=False)
            except _Refused as refused:
                raise SkillLibraryError(
                    "skill_file_not_found"
                    if refused.state == "absent"
                    else STATE_CODES.get(refused.state, "skill_file_not_found")
                ) from None
            try:
                if os.fstat(descriptor).st_size > MAX_SKILL_READ_FILE_BYTES:
                    raise SkillLibraryError("skill_file_too_large")
                raw, _ = _read_file(descriptor, MAX_SKILL_READ_FILE_BYTES)
            finally:
                os.close(descriptor)
        if len(raw) > MAX_SKILL_READ_FILE_BYTES:
            raise SkillLibraryError("skill_file_too_large")
        if b"\x00" in raw:
            raise SkillLibraryError("skill_file_binary")
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError:
            raise SkillLibraryError("skill_file_binary") from None
        start = min(offset, len(raw))
        while start < len(raw) and raw[start] & 0xC0 == 0x80:
            start += 1
        end = min(start + MAX_SKILL_READ_CHUNK_BYTES, len(raw))
        while end < len(raw) and end > start and raw[end] & 0xC0 == 0x80:
            end -= 1
        LOGGER.info(
            "skill_file_read scope=%s name_sha=%s bytes=%d",
            scope,
            name_digest(name),
            end - start,
        )
        return SkillFileChunk(
            scope=scope,
            name=name,
            path="/".join(parts),
            offset=start,
            text=raw[start:end].decode("utf-8"),
            next_offset=end if end < len(raw) else None,
            file_bytes=len(raw),
        )

    # -- writing (user scope only, S10) ------------------------------------------------

    def _user_root(self, create):
        """Open the user root fd (created 0700 on first write) after the owner checks."""
        if self.config_root is None:
            raise SkillLibraryError("skill_read_only")
        if create:
            try:
                os.makedirs(self.config_root, mode=0o700, exist_ok=True)
            except OSError:
                raise SkillLibraryError("skill_unsafe_permissions") from None
        try:
            root_fd = os.open(str(self.config_root), _DIR_FLAGS)
        except FileNotFoundError:
            raise SkillLibraryError("skill_not_found") from None
        except OSError:
            raise SkillLibraryError("skill_symlink") from None
        try:
            _admit(root_fd, True, owner_state)
        except _Refused as refused:
            os.close(root_fd)
            raise SkillLibraryError(
                STATE_CODES.get(refused.state, "skill_symlink")
            ) from None
        return root_fd

    def _locked_root(self, create):
        root_fd = self._user_root(create)
        try:
            lock = os.open(
                ".lock",
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=root_fd,
            )
        except OSError:
            os.close(root_fd)
            raise SkillLibraryError("skill_unsafe_permissions") from None
        fcntl.flock(lock, fcntl.LOCK_EX)
        return root_fd, lock

    @staticmethod
    def _current_sha256(root_fd, name):
        """sha256 of the user skill's SKILL.md, None when there is none; refused paths raise."""
        try:
            info = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(info.st_mode):
            raise SkillLibraryError("skill_symlink")
        if not stat.S_ISDIR(info.st_mode):
            raise SkillLibraryError("skill_exists")
        try:
            descriptor = _FsTree(root_fd, owner_state).open(
                (name, SKILL_FILE), directory=False
            )
        except _Refused as refused:
            if refused.state == "absent":
                return None
            raise SkillLibraryError(
                STATE_CODES.get(refused.state, "skill_conflict")
            ) from None
        try:
            return _read_file(descriptor, MAX_SKILL_FILE_BYTES)[1]
        finally:
            os.close(descriptor)

    def write_user(self, name, text, sha256_base):
        """Create (sha256_base None) or replace a user skill atomically; returns its entry."""
        if self.config_root is None:
            raise SkillLibraryError("skill_read_only")
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise SkillLibraryError("skill_not_found")
        raw = validate_skill_text(text, name)
        with self._write_lock:
            root_fd, lock = self._locked_root(create=True)
            try:
                current = self._current_sha256(root_fd, name)
                if sha256_base is None and current is not None:
                    raise SkillLibraryError("skill_exists")
                if sha256_base is not None and current != sha256_base:
                    raise SkillLibraryError("skill_conflict")
                try:
                    os.mkdir(name, 0o700, dir_fd=root_fd)
                except FileExistsError:
                    pass
                except OSError:
                    raise SkillLibraryError("skill_unsafe_permissions") from None
                folder = _FsTree(root_fd, owner_state)
                try:
                    folder_fd = folder.open((name,), directory=True)
                except _Refused as refused:
                    raise SkillLibraryError(
                        STATE_CODES.get(refused.state, "skill_symlink")
                    ) from None
                try:
                    _replace(folder_fd, SKILL_FILE, raw)
                finally:
                    os.close(folder_fd)
            finally:
                os.close(lock)
                os.close(root_fd)
        LOGGER.info(
            "skill_written scope=user name_sha=%s bytes=%d created=%s",
            name_digest(name),
            len(raw),
            sha256_base is None,
        )
        return hashlib.sha256(raw).hexdigest()

    def remove_user(self, name, sha256_base):
        """Remove a user SKILL.md (base must match), then its folder when that is empty."""
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise SkillLibraryError("skill_not_found")
        with self._write_lock:
            root_fd, lock = self._locked_root(create=False)
            try:
                current = self._current_sha256(root_fd, name)
                if current is None:
                    raise SkillLibraryError("skill_not_found")
                if current != sha256_base:
                    raise SkillLibraryError("skill_conflict")
                folder = _FsTree(root_fd, owner_state)
                try:
                    folder_fd = folder.open((name,), directory=True)
                except _Refused as refused:
                    raise SkillLibraryError(
                        STATE_CODES.get(refused.state, "skill_symlink")
                    ) from None
                try:
                    os.unlink(SKILL_FILE, dir_fd=folder_fd)
                    os.fsync(folder_fd)
                finally:
                    os.close(folder_fd)
                try:
                    os.rmdir(name, dir_fd=root_fd)
                    removed = "directory"
                except OSError as error:
                    if error.errno not in {errno.ENOTEMPTY, errno.EEXIST}:
                        raise SkillLibraryError("skill_unsafe_permissions") from None
                    removed = "skill_md_only"
            finally:
                os.close(lock)
                os.close(root_fd)
        LOGGER.info(
            "skill_removed scope=user name_sha=%s removed=%s",
            name_digest(name),
            removed,
        )
        return removed


def _is_dir(parent_fd, name):
    try:
        return stat.S_ISDIR(
            os.stat(name, dir_fd=parent_fd, follow_symlinks=False).st_mode
        )
    except OSError:
        return False


def _replace(folder_fd, name, raw):
    """Write raw to name in folder_fd atomically: 0600 temp file, fsync, rename, fsync dir."""
    temporary = f".aevra-{uuid4().hex}"
    descriptor = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
        dir_fd=folder_fd,
    )
    try:
        try:
            view = memoryview(raw)
            while view:
                written = os.write(descriptor, view)
                view = view[written:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.replace(temporary, name, src_dir_fd=folder_fd, dst_dir_fd=folder_fd)
        os.fsync(folder_fd)
    except BaseException:
        try:
            os.unlink(temporary, dir_fd=folder_fd)
        except OSError:
            pass
        raise SkillLibraryError("skill_unsafe_permissions") from None


def validate_skill_text(text, name):
    """Return the UTF-8 bytes of a new SKILL.md, or raise the finite code the API answers."""
    if not isinstance(text, str):
        raise SkillLibraryError("skill_invalid_frontmatter")
    try:
        raw = text.encode("utf-8")
    except UnicodeError:
        raise SkillLibraryError("skill_invalid_frontmatter") from None
    if len(raw) > MAX_SKILL_FILE_BYTES:
        raise SkillLibraryError("skill_too_large")
    try:
        frontmatter = parse_frontmatter(raw)
    except FrontmatterError:
        raise SkillLibraryError("skill_invalid_frontmatter") from None
    if frontmatter.name != name:
        raise SkillLibraryError("skill_name_mismatch")
    return raw


def read_path_parts(path):
    """Validate a skill.read_file path (S9): relative, ≤ 255 B, [A-Za-z0-9._-] parts, no dot-start."""
    if not isinstance(path, str) or not path:
        raise SkillLibraryError("skill_path_invalid")
    try:
        size = len(path.encode("utf-8"))
    except UnicodeError:
        raise SkillLibraryError("skill_path_invalid") from None
    if size > MAX_SKILL_READ_PATH_BYTES:
        raise SkillLibraryError("skill_path_invalid")
    parts = tuple(path.split("/"))
    if any(
        not part or part.startswith(".") or not PATH_PART.fullmatch(part)
        for part in parts
    ):
        raise SkillLibraryError("skill_path_invalid")
    return parts


def skill_template(name, description="khi nào dùng skill này, 1-2 câu"):
    """The SKILL.md template of the UI's and CLI's "new skill" (ADR-210 §7.2)."""
    return (
        f"---\nname: {name}\ndescription: {description}\n---\n# {name}\n\n"
        "Viết cách làm việc của skill ở đây.\n"
    )


def migrated_text(identifier, description, version, instructions):
    """SKILL.md for one legacy JSON manifest (``aevra skills migrate``); permissions dropped."""
    head = yaml.safe_dump(
        {
            "name": identifier,
            "description": description,
            "metadata": {"version": str(version), "migrated_from": "legacy-json"},
        },
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )
    return f"---\n{head}---\n{instructions}\n"
