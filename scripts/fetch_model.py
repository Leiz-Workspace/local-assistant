"""Fetch one allowlisted, pinned candidate model with a disk floor and a sha256 manifest (ADR-223, DL-1).

Only items with a manifest in configs/candidates/<name>.json can be fetched. Each manifest pins a
repository, a revision, the file patterns to take and a target directory under
<models root>/candidates/. The tool:

- refuses pickle formats (.bin, .pt, .pth, .pkl, .pickle, .ckpt) unless the manifest sets
  convert_once=true and names the file in convert_once_files;
- requires 40 GB free plus twice the item's size on the models disk before it starts;
- downloads into <target>.partial with HF_HOME, HF_HUB_CACHE, HF_XET_CACHE and TMPDIR all under
  <models root>/.dl-cache (never /tmp, a 16 GB tmpfs), checks every file's size and sha256 against
  the hub metadata and the manifest's pinned files, writes MANIFEST.json, then renames the
  directory into place and purges the cache;
- never reads, prints or passes a token: a gated repository works only through the owner's own
  environment (HF_TOKEN or the default token file, whose path is kept).

Each real download needs the owner's approval per item (ADR-223 D1-D8); this tool does not ask.

    uv run --no-sync python scripts/fetch_model.py check
    uv run --no-sync python scripts/fetch_model.py fetch bge-reranker-v2-m3
    uv run --no-sync python scripts/fetch_model.py verify bge-reranker-v2-m3
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import fnmatch
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

LOGGER = logging.getLogger("fetch_model")
PROJECT = Path(__file__).resolve().parents[1]
MANIFEST_DIR = PROJECT / "configs" / "candidates"
FLOOR_BYTES = 40 * 10**9
PICKLE_SUFFIXES = (".bin", ".pt", ".pth", ".pkl", ".pickle", ".ckpt")
FULL_REVISION = re.compile(r"[0-9a-f]{40}")
SHORT_REVISION = re.compile(r"[0-9a-f]{7,39}")
NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
REPOSITORY = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}/[A-Za-z0-9][A-Za-z0-9._-]{0,95}"
)
SUBSYSTEMS = frozenset({"rag", "ocr", "asr", "image", "llm", "video", "tts"})
SHA256 = re.compile(r"[0-9a-f]{64}")
TMPFS_ROOTS = (Path("/tmp"), Path("/dev/shm"), Path("/run"))
CACHE_NAME = ".dl-cache"
LOCK_NAME = "fetch.lock"
REQUIRED_KEYS = frozenset(
    {
        "schema",
        "name",
        "download_id",
        "subsystem",
        "repository",
        "revision",
        "revision_note",
        "license",
        "gated",
        "include",
        "target",
        "expected_bytes",
        "convert_once",
        "convert_once_files",
        "files",
    }
)
OPTIONAL_KEYS = frozenset({"approx_gb"})


class Refused(Exception):
    """A fetch, check or verify step refused; ``code`` is finite, details are labels only."""

    def __init__(self, code, **details):
        super().__init__(code)
        self.code = code
        self.details = details

    def __str__(self):
        extra = "".join(
            f" {key}={value}" for key, value in sorted(self.details.items())
        )
        return f"code={self.code}{extra}"


@dataclass(frozen=True)
class Item:
    """One validated candidate manifest."""

    name: str
    download_id: str
    subsystem: str
    repository: str
    revision: str
    license: str
    gated: bool
    include: tuple
    target: str
    expected_bytes: int | None
    convert_once: bool
    convert_once_files: tuple
    pins: dict

    @property
    def pinned(self):
        """True when the revision is a full 40-hex commit sha."""
        return bool(FULL_REVISION.fullmatch(self.revision))


def relative_path(value, code, name):
    """Return a safe relative POSIX path (no absolute part, no '..', no backslash), else refuse."""
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise Refused(code, item=name)
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in ("..", ".", "") for part in value.split("/")):
        raise Refused(code, item=name)
    return value


def is_pickle(filename):
    """Report whether a file name has a pickle-format suffix."""
    return filename.lower().endswith(PICKLE_SUFFIXES)


def parse_manifest(data, name):
    """Validate one manifest object strictly and return an Item; every problem refuses."""
    if not isinstance(data, dict):
        raise Refused("manifest_invalid", item=name)
    keys = set(data)
    if not REQUIRED_KEYS <= keys or keys - REQUIRED_KEYS - OPTIONAL_KEYS:
        raise Refused("manifest_keys", item=name)
    if data["schema"] != 1 or data["name"] != name or not NAME.fullmatch(name):
        raise Refused("manifest_name", item=name)
    if data["subsystem"] not in SUBSYSTEMS:
        raise Refused("manifest_subsystem", item=name)
    if not isinstance(data["download_id"], str) or not re.fullmatch(
        r"D[0-9]{1,2}[a-z]?", data["download_id"]
    ):
        raise Refused("manifest_download_id", item=name)
    if not isinstance(data["repository"], str) or not REPOSITORY.fullmatch(
        data["repository"]
    ):
        raise Refused("manifest_repository", item=name)
    revision, note = data["revision"], data["revision_note"]
    if not isinstance(revision, str):
        raise Refused("manifest_revision", item=name)
    if FULL_REVISION.fullmatch(revision):
        if note is not None:
            raise Refused("manifest_revision_note", item=name)
    elif SHORT_REVISION.fullmatch(revision):
        if not isinstance(note, str) or not note.strip():
            raise Refused("manifest_revision_note", item=name)
    else:
        raise Refused("manifest_revision", item=name)
    if not isinstance(data["license"], str) or not data["license"]:
        raise Refused("manifest_license", item=name)
    for key in ("gated", "convert_once"):
        if type(data[key]) is not bool:
            raise Refused("manifest_flags", item=name)
    include = data["include"]
    if (
        not isinstance(include, list)
        or not include
        or len(set(include)) != len(include)
    ):
        raise Refused("manifest_include", item=name)
    for pattern in include:
        relative_path(pattern, "manifest_include", name)
    target = relative_path(data["target"], "manifest_target", name)
    if target != f"candidates/{data['subsystem']}/{name}":
        raise Refused("manifest_target", item=name)
    expected = data["expected_bytes"]
    if expected is not None and (type(expected) is not int or expected <= 0):
        raise Refused("manifest_expected_bytes", item=name)
    convert = data["convert_once_files"]
    if not isinstance(convert, list) or (convert and not data["convert_once"]):
        raise Refused("manifest_convert_once", item=name)
    for filename in convert:
        relative_path(filename, "manifest_convert_once", name)
        if not is_pickle(filename) or filename not in include:
            raise Refused("manifest_convert_once", item=name)
    for pattern in include:
        if is_pickle(pattern) and pattern not in convert:
            raise Refused("pickle_refused", item=name, file=pattern)
    pins = {}
    files = data["files"]
    if not isinstance(files, list):
        raise Refused("manifest_files", item=name)
    for entry in files:
        if (
            not isinstance(entry, dict)
            or set(entry) != {"file", "bytes", "sha256"}
            or type(entry["bytes"]) is not int
            or entry["bytes"] < 0
            or not isinstance(entry["sha256"], str)
            or not SHA256.fullmatch(entry["sha256"])
        ):
            raise Refused("manifest_files", item=name)
        filename = relative_path(entry["file"], "manifest_files", name)
        if filename in pins or not matches(filename, include):
            raise Refused("manifest_files", item=name)
        if is_pickle(filename) and filename not in convert:
            raise Refused("pickle_refused", item=name, file=filename)
        pins[filename] = (entry["bytes"], entry["sha256"])
    if pins:
        if expected is None or sum(size for size, _ in pins.values()) != expected:
            raise Refused("manifest_expected_bytes", item=name)
        if not FULL_REVISION.fullmatch(revision):
            raise Refused("manifest_files", item=name)
    return Item(
        name=name,
        download_id=data["download_id"],
        subsystem=data["subsystem"],
        repository=data["repository"],
        revision=revision,
        license=data["license"],
        gated=data["gated"],
        include=tuple(include),
        target=target,
        expected_bytes=expected,
        convert_once=data["convert_once"],
        convert_once_files=tuple(convert),
        pins=pins,
    )


def matches(filename, include):
    """Report whether a repository file matches one include pattern (fnmatch; '*' spans '/')."""
    return any(fnmatch.fnmatchcase(filename, pattern) for pattern in include)


def allowlist(directory=MANIFEST_DIR):
    """Return the allowlisted item names: the stems of configs/candidates/*.json."""
    return sorted(path.stem for path in Path(directory).glob("*.json"))


def load_item(name, directory=MANIFEST_DIR):
    """Load one allowlisted manifest by name; a name outside the allowlist refuses."""
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise Refused("not_allowlisted", item="invalid")
    if name not in allowlist(directory):
        raise Refused("not_allowlisted", item=name)
    path = Path(directory) / f"{name}.json"
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024**2:
        raise Refused("manifest_invalid", item=name)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Refused("manifest_invalid", item=name) from None
    return parse_manifest(data, name)


def under_tmpfs(path):
    """Report whether a resolved path is below /tmp, /dev/shm or /run (RAM-backed on this host)."""
    resolved = Path(path).resolve()
    return any(
        resolved == root or resolved.is_relative_to(root) for root in TMPFS_ROOTS
    )


def cache_environment(models_root, environ):
    """Return the environment updates that keep every hub cache and temp file on the models disk.

    The token file path is kept where the owner's environment had it (HF_TOKEN_PATH, else the
    default under the original HF_HOME), so moving HF_HOME never hides or copies a token. The token
    itself is never read here.
    """
    cache = Path(models_root) / CACHE_NAME
    if under_tmpfs(cache):
        raise Refused("cache_on_tmpfs")
    home = environ.get("HF_HOME") or str(
        Path(environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "huggingface"
    )
    return dict(
        HF_HOME=str(cache),
        HF_HUB_CACHE=str(cache / "hub"),
        HF_XET_CACHE=str(cache / "xet"),
        TMPDIR=str(cache / "tmp"),
        HF_HUB_DISABLE_TELEMETRY="1",
        HF_HUB_DISABLE_PROGRESS_BARS="1",
        HF_TOKEN_PATH=environ.get("HF_TOKEN_PATH") or str(Path(home) / "token"),
    )


def apply_cache_environment(models_root, environ=os.environ):
    """Set the cache environment and create the temp directory before huggingface_hub is imported."""
    updates = cache_environment(models_root, environ)
    environ.update(updates)
    Path(updates["TMPDIR"]).mkdir(parents=True, exist_ok=True, mode=0o700)
    tempfile.tempdir = None
    return updates


def purge_cache(models_root):
    """Remove the hub, xet and temp caches; the downloaded target is never touched.

    The temp directory is recreated empty, since TMPDIR still points at it for the next item.
    """
    cache = Path(models_root) / CACHE_NAME
    for sub in ("hub", "xet", "tmp"):
        shutil.rmtree(cache / sub, ignore_errors=True)
    with contextlib.suppress(OSError):
        (cache / "tmp").mkdir(parents=True, exist_ok=True, mode=0o700)


@contextlib.contextmanager
def fetch_lock(models_root):
    """Hold <models root>/.dl-cache/fetch.lock for a whole fetch run, else refuse ``fetch_busy``.

    purge_cache() empties the shared hub, xet and temp caches and two runs of one item would share
    <target>.partial, so only one fetch run may work on a models root at a time. The lock is a
    non-blocking flock released by the kernel when the process exits, so a crash leaves no stale
    lock behind.
    """
    cache = Path(models_root) / CACHE_NAME
    try:
        cache.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(
            cache / LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600
        )
    except OSError:
        raise Refused("fetch_lock_unavailable") from None
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("fetch_busy") from None
        yield
    finally:
        os.close(descriptor)


def sha256_file(path):
    """Hash one file in 4 MiB chunks."""
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        while chunk := stream.read(4 * 1024**2):
            digest.update(chunk)
    return digest.hexdigest()


def remote_sha256(sibling):
    """Return the LFS sha256 the hub publishes for a file, or None for small non-LFS files."""
    lfs = getattr(sibling, "lfs", None)
    if lfs is None:
        return None
    value = lfs.get("sha256") if isinstance(lfs, dict) else getattr(lfs, "sha256", None)
    return value if isinstance(value, str) and SHA256.fullmatch(value) else None


def resolve(item, api, *, allow_short=False):
    """Read the repository's metadata at the pinned revision; returns (sha, info)."""
    if item.pinned:
        info = api.model_info(
            item.repository, revision=item.revision, files_metadata=True
        )
        if getattr(info, "sha", None) != item.revision:
            raise Refused("revision_mismatch", item=item.name)
        return item.revision, info
    if not allow_short:
        raise Refused("revision_not_pinned", item=item.name)
    info = api.model_info(item.repository, files_metadata=True)
    sha = getattr(info, "sha", None)
    if not isinstance(sha, str) or not FULL_REVISION.fullmatch(sha):
        raise Refused("revision_mismatch", item=item.name)
    if not sha.startswith(item.revision):
        raise Refused("revision_moved", item=item.name)
    return sha, info


def select_files(item, info):
    """Return the repository files the include patterns select, as (name, bytes, sha256 or None)."""
    siblings = list(getattr(info, "siblings", None) or [])
    selected = []
    for sibling in siblings:
        filename = getattr(sibling, "rfilename", None)
        if not isinstance(filename, str) or not matches(filename, item.include):
            continue
        relative_path(filename, "remote_path_invalid", item.name)
        if is_pickle(filename) and filename not in item.convert_once_files:
            raise Refused("pickle_refused", item=item.name, file=filename)
        size = getattr(sibling, "size", None)
        if type(size) is not int or size < 0:
            raise Refused("size_unknown", item=item.name, file=filename)
        selected.append((filename, size, remote_sha256(sibling)))
    names = {filename for filename, _, _ in selected}
    for pattern in item.include:
        if not any(fnmatch.fnmatchcase(filename, pattern) for filename in names):
            raise Refused("include_missing", item=item.name, pattern=pattern)
    if item.pins:
        if names != set(item.pins):
            raise Refused("pin_mismatch", item=item.name)
        for filename, size, remote in selected:
            pinned_size, pinned_sha = item.pins[filename]
            if size != pinned_size or remote not in (None, pinned_sha):
                raise Refused("pin_mismatch", item=item.name, file=filename)
    return sorted(selected)


def check_disk(item, models_root, size, disk_usage=shutil.disk_usage):
    """Require FLOOR_BYTES plus twice the item's size free; returns the free bytes."""
    free = disk_usage(models_root).free
    if free < FLOOR_BYTES + 2 * size:
        raise Refused(
            "disk_floor",
            item=item.name,
            free_gb=f"{free / 1e9:.1f}",
            required_gb=f"{(FLOOR_BYTES + 2 * size) / 1e9:.1f}",
        )
    return free


def present_revision(item, target):
    """Refuse when a fetched target holds another repository or revision than the manifest pins.

    The target is never overwritten: the operator moves it aside, then fetches again.
    """
    try:
        record = json.loads((target / "MANIFEST.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        raise Refused("target_manifest_invalid", item=item.name) from None
    if not isinstance(record, dict):
        raise Refused("target_manifest_invalid", item=item.name)
    revision = record.get("revision")
    if (
        record.get("repository") != item.repository
        or not isinstance(revision, str)
        or not FULL_REVISION.fullmatch(revision)
        or not revision.startswith(item.revision)
    ):
        raise Refused("target_revision_mismatch", item=item.name)


def tree_files(root):
    """Return every non-directory entry under root as a relative POSIX path, never following links.

    A symlink to a directory is listed as an entry (and not entered), so it cannot hide files.
    """
    root = Path(root)
    found = set()
    for current, directories, files in os.walk(root, followlinks=False):
        base = Path(current)
        for name in files:
            found.add((base / name).relative_to(root).as_posix())
        for name in directories:
            if (base / name).is_symlink():
                found.add((base / name).relative_to(root).as_posix())
    return found


def refuse_unlisted(item, root, listed, code):
    """Refuse any entry under root that is not a listed file or MANIFEST.json; pickles always refuse."""
    for filename in sorted(tree_files(root) - {"MANIFEST.json"}):
        if is_pickle(filename) and filename not in item.convert_once_files:
            raise Refused("pickle_refused", item=item.name, file=filename)
        if filename not in listed:
            raise Refused(code, item=item.name, file=filename)


def fetch(
    item,
    models_root,
    *,
    api,
    download,
    allow_short=False,
    disk_usage=shutil.disk_usage,
    clock=time.time,
):
    """Fetch one item into <models_root>/<target>; returns the written MANIFEST.json record.

    ``download(repo_id, filename, revision, local_dir)`` must return the local path of the file.
    A target that already holds MANIFEST.json is left alone (status "present").
    """
    models_root = Path(models_root)
    if not models_root.is_dir():
        raise Refused("models_root_missing")
    target = models_root / item.target
    staging = target.with_name(target.name + ".partial")
    if (target / "MANIFEST.json").is_file():
        present_revision(item, target)
        LOGGER.info("fetch_model_present item=%s", item.name)
        return dict(status="present", item=item.name)
    if target.exists():
        raise Refused("target_exists_incomplete", item=item.name)
    sha, info = resolve(item, api, allow_short=allow_short)
    files = select_files(item, info)
    size = sum(bytes_ for _, bytes_, _ in files)
    if item.expected_bytes is not None and size != item.expected_bytes:
        raise Refused("size_mismatch", item=item.name)
    free = check_disk(item, models_root, size, disk_usage)
    LOGGER.info(
        "fetch_model_start item=%s download_id=%s revision=%s files=%d bytes=%d free_gb=%.1f",
        item.name,
        item.download_id,
        sha[:12],
        len(files),
        size,
        free / 1e9,
    )
    started = clock()
    staging.mkdir(parents=True, exist_ok=True, mode=0o755)
    written = []
    try:
        for filename, expected, remote in files:
            local = Path(download(item.repository, filename, sha, str(staging)))
            if not local.resolve().is_relative_to(staging.resolve()):
                raise Refused("download_outside_target", item=item.name, file=filename)
            if local.stat().st_size != expected:
                local.unlink(missing_ok=True)
                raise Refused("size_mismatch", item=item.name, file=filename)
            digest = sha256_file(local)
            pinned = item.pins.get(filename, (None, None))[1]
            if digest != (remote or digest) or digest != (pinned or digest):
                local.unlink(missing_ok=True)
                raise Refused("sha256_mismatch", item=item.name, file=filename)
            written.append(dict(file=filename, bytes=expected, sha256=digest))
        shutil.rmtree(staging / ".cache", ignore_errors=True)
        # A reused .partial may hold leftovers of an earlier run; only the files just checked move.
        refuse_unlisted(
            item,
            staging,
            {entry["file"] for entry in written},
            "staging_unexpected_file",
        )
        card = getattr(info, "card_data", None)
        license_ = (
            card.get("license")
            if isinstance(card, dict)
            else getattr(card, "license", None)
        )
        record = dict(
            repository=item.repository,
            revision=sha,
            license=license_ if isinstance(license_, str) else item.license,
            downloaded=time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(clock())),
            files=written,
            total_bytes=size,
            manifest=f"configs/candidates/{item.name}.json",
            tool="scripts/fetch_model.py",
        )
        (staging / "MANIFEST.json").write_text(json.dumps(record, indent=1) + "\n")
        os.rename(staging, target)
    finally:
        purge_cache(models_root)
    LOGGER.info(
        "fetch_model_done item=%s bytes=%d seconds=%d",
        item.name,
        size,
        int(clock() - started),
    )
    return dict(status="fetched", item=item.name, revision=sha, total_bytes=size)


def verify(item, models_root):
    """Re-hash a fetched target against its MANIFEST.json and the item's pins; returns file count.

    Every entry in the target must be a listed file or MANIFEST.json: a leftover or planted extra
    file (a pickle above all) refuses, since a loader reading the directory would pick it up.
    """
    target = Path(models_root) / item.target
    try:
        record = json.loads((target / "MANIFEST.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        raise Refused("verify_manifest_missing", item=item.name) from None
    if record.get("repository") != item.repository or not str(
        record.get("revision", "")
    ).startswith(item.revision):
        raise Refused("verify_revision", item=item.name)
    files = record.get("files")
    if (
        not isinstance(files, list)
        or not files
        or not all(isinstance(entry, dict) for entry in files)
    ):
        raise Refused("verify_manifest_missing", item=item.name)
    listed = {
        relative_path(entry.get("file"), "verify_path", item.name) for entry in files
    }
    refuse_unlisted(item, target, listed, "unexpected_file")
    for entry in files:
        filename = relative_path(entry.get("file"), "verify_path", item.name)
        if is_pickle(filename) and filename not in item.convert_once_files:
            raise Refused("pickle_refused", item=item.name, file=filename)
        path = target / filename
        if path.is_symlink() or not path.is_file():
            raise Refused("verify_missing_file", item=item.name, file=filename)
        if path.stat().st_size != entry.get("bytes"):
            raise Refused("size_mismatch", item=item.name, file=filename)
        if sha256_file(path) != entry.get("sha256"):
            raise Refused("sha256_mismatch", item=item.name, file=filename)
        pinned = item.pins.get(filename)
        if item.pins and (
            pinned is None or pinned != (entry["bytes"], entry["sha256"])
        ):
            raise Refused("pin_mismatch", item=item.name, file=filename)
    if item.pins and {entry["file"] for entry in files} != set(item.pins):
        raise Refused("pin_mismatch", item=item.name)
    return len(files)


def default_models_root():
    """The project's models directory (gitignored)."""
    return PROJECT / "models"


def hub_clients():
    """Import huggingface_hub only after the cache environment is set; returns (api, download)."""
    from huggingface_hub import HfApi, hf_hub_download

    def download(repo_id, filename, revision, local_dir):
        return hf_hub_download(
            repo_id, filename, revision=revision, local_dir=local_dir
        )

    return HfApi(), download


def parser():
    """Build the CLI: check, fetch and verify."""
    root = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    root.add_argument("--models-root", type=Path, default=None)
    root.add_argument("--manifests", type=Path, default=MANIFEST_DIR)
    sub = root.add_subparsers(dest="command", required=True)
    check = sub.add_parser(
        "check", help="validate manifests offline (all when no name)"
    )
    check.add_argument("names", nargs="*")
    get = sub.add_parser("fetch", help="download named allowlisted items")
    get.add_argument("names", nargs="+")
    get.add_argument(
        "--allow-short-revision",
        action="store_true",
        help="resolve a short manifest revision against the default branch head",
    )
    again = sub.add_parser("verify", help="re-hash fetched items offline")
    again.add_argument("names", nargs="+")
    return root


def main(argv=None, *, environ=os.environ, clients=hub_clients):
    """Run one command; exit 0 when every named item passed, 2 when any refused."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    args = parser().parse_args(argv)
    models_root = args.models_root or default_models_root()
    names = getattr(args, "names", None) or allowlist(args.manifests)
    api = download = None
    if args.command == "fetch":
        try:
            if under_tmpfs(models_root):
                raise Refused("cache_on_tmpfs")
            apply_cache_environment(models_root, environ)
        except Refused as error:
            LOGGER.error("fetch_model_refused %s", error)
            return 2
    try:
        with (
            fetch_lock(models_root)
            if args.command == "fetch"
            else contextlib.nullcontext()
        ):
            if args.command == "fetch":
                api, download = clients()
            return run_items(args, names, models_root, api, download)
    except Refused as error:
        LOGGER.error("fetch_model_refused %s", error)
        return 2


def run_items(args, names, models_root, api, download):
    """Run one command over every named item; returns the exit code."""
    failed = 0
    for name in names:
        try:
            item = load_item(name, args.manifests)
            if args.command == "check":
                LOGGER.info(
                    "fetch_model_checked item=%s download_id=%s pinned=%s files=%d",
                    item.name,
                    item.download_id,
                    item.pinned,
                    len(item.pins),
                )
            elif args.command == "verify":
                count = verify(item, models_root)
                LOGGER.info("fetch_model_verified item=%s files=%d", item.name, count)
            else:
                fetch(
                    item,
                    models_root,
                    api=api,
                    download=download,
                    allow_short=args.allow_short_revision,
                )
        except Refused as error:
            failed += 1
            LOGGER.error("fetch_model_refused %s", error)
        except Exception as error:
            failed += 1
            # Exception text from the hub client can carry URLs; only the type is logged.
            LOGGER.error(
                "fetch_model_failed item=%s error=%s", name, type(error).__name__
            )
    return 2 if failed else 0


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        sys.exit(main())
    sys.exit(130)
