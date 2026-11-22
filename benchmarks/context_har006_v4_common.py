"""Shared constants, registries and filesystem helpers for HAR-006 v4."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Iterator

from benchmarks import har006_v4_decide as decide

ITEM = "har-006-v4"
ROOT = Path(__file__).resolve().parents[1]
ROOT_PARTS = ("data", "benchmarks", "har006_v4")
WINDOWS = ("A", "B")
VARIANTS = {"F": ("F", "P", "M"), "U": ("U", "U0"), "L": ("L", "L0")}
BENIGN_VARIANTS = frozenset({"P", "M", "U0", "L0"})
TEXT = "text"
SOURCE = "source-value-quote-v1"
PRESET = "fast"
MAX_TOKENS = 512
PRODUCT_TEMPERATURE = 0.7
WINDOW_DEADLINE_SECONDS = 10_800
CELL_TIMEOUT_SECONDS = 240
IDLE = {
    "cpu_busy_max": 0.5,
    "windows": 3,
    "window_seconds": 30,
    "gpu_mib": 512,
    "wait_a_seconds": 1_800,
    "wait_b_seconds": 5_400,
    "poll_seconds": 30,
}
DETAIL_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_:]{0,63}")
RUNNER_FILES = (
    "benchmarks/context_har006_v4.py",
    "benchmarks/context_har006_v4_common.py",
    "benchmarks/context_har006_v4_records.py",
    "benchmarks/context_har006_v4_gates.py",
    "benchmarks/context_har006_v4_product.py",
    "benchmarks/context_har006_v4_score.py",
    "benchmarks/context_har006_v4_tokenize.py",
)


class Refusal(Exception):
    """A closed refusal code with optional detail and window."""

    def __init__(self, code, detail=None, window=None):
        self.code, self.detail, self.window = (
            globals()["code"](code),
            globals()["detail"](detail),
            window,
        )
        super().__init__(self.code)


class UnregisteredCode(ValueError):
    """Raised when an emitted code is not in the protocol registry."""


class OutputMismatch(ValueError):
    """Raised when an atomic rerun would overwrite different output."""


class UsageError(ValueError):
    """A command-line usage error represented by a closed detail code."""


def code(value, kinds=None) -> str:
    if not isinstance(value, str) or not decide.is_registered(value, kinds):
        raise UnregisteredCode(value)
    return value


def detail(value):
    if value is not None and (
        not isinstance(value, str) or not DETAIL_CODE.fullmatch(value)
    ):
        raise UnregisteredCode(value)
    return value


def canonical(value) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def digest(value) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def read_lines(path: Path) -> Iterator[dict]:
    opener = gzip.open if path.suffix == ".gz" else open
    try:
        with opener(path, "rt", encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    yield json.loads(line)
    except FileNotFoundError:
        return


def private_directory(path: Path, exist_ok=False) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=exist_ok)
    os.chmod(path, 0o700)
    return path


def write_private_json(path: Path, value) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(
                value, handle, sort_keys=True, ensure_ascii=False, allow_nan=False
            )
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        raise


def write_atomic_json(path: Path, value) -> bool:
    payload = (
        json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
    )
    if path.exists():
        if path.read_text(encoding="utf-8") == payload:
            return False
        raise OutputMismatch(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        return True
    finally:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass


def append_jsonl(path: Path, value) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = (
        json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
    ).encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)


def check_root(root) -> Path:
    path = Path(root).resolve()
    if path.parts[-3:] != ROOT_PARTS:
        raise Refusal("root_not_har006_v4")
    return path


def check_core_url(url) -> str:
    from urllib.parse import urlparse

    if not url:
        raise Refusal("core_url_missing")
    parsed = urlparse(url)
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or parsed.port != 8080
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.username
    ):
        raise Refusal("core_url_not_loopback")
    return "http://127.0.0.1:8080"


def error_code(error) -> str:
    status = getattr(getattr(error, "response", None), "status_code", None)
    if status is not None:
        return f"upstream_http_{status}"
    value = getattr(error, "code", None) or str(error)
    return (
        value
        if re.fullmatch(r"[a-z][a-z0-9_]{0,63}", value)
        else error.__class__.__name__
    )
