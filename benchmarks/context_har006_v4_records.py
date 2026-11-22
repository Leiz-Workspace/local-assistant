"""Small, dependency-injected attempt and closure state helpers for HAR-006 v4."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from benchmarks import context_har006_v4_common as common

CONSEQUENCES = (
    "retry",
    "new_attempt",
    "new_a",
    "new_a_remedy",
    "end_without_outcome",
    "terminal_no_merge",
    "terminal_hold",
    "none",
    "final_ok",
)


def _records(root):
    for path in sorted(Path(root).glob("authorization-*.json")):
        yield json.loads(path.read_text())


def master_seed(reply, a, b2):
    import hashlib

    return (
        hashlib.sha256(
            ("har-006-v4/corpus/" + reply.strip() + "/" + a + "/" + b2).encode()
        )
        .digest()[:8]
        .hex()
    )


def next_record_number(root):
    nums = []
    for path in Path(root).glob("authorization-*.json"):
        try:
            nums.append(int(path.stem.split("-")[-1]))
        except ValueError:
            pass
    return max(nums, default=0) + 1


def write_closure(root, k, kind, *, reason, consequence, written_by, clock=time):
    path = Path(root) / f"attempt-{k}" / "closure.json"
    record = {
        "schema": "har006-v4-closure/1",
        "attempt": k,
        "kind": kind,
        "reason": reason,
        "consequence": consequence,
        "written_by": written_by,
        "written_at": clock.time(),
    }
    common.write_private_json(path, record)
    return record


def protocol_closed(root):
    return any(
        json.loads(p.read_text()).get("kind") in {"final", "abandoned"}
        for p in Path(root).glob("attempt-*/closure.json")
    )


class RunLock:
    def __init__(self, root, k, *, env=os.environ):
        self.path = Path(root) / f"attempt-{k}" / "run.lock"
        self.fd = None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            import fcntl

            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, ImportError):
            os.close(self.fd)
            self.fd = None
            raise common.Refusal("runner_alive")
        return "own"

    def release(self):
        if self.fd is not None:
            import fcntl

            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
            self.fd = None

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *_):
        self.release()
