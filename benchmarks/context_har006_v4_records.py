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


def load_records(root):
    result = []
    for path in sorted(Path(root).glob("authorization-*.json")):
        item = json.loads(path.read_text())
        item["_sha256"] = common.sha256_file(path)
        result.append(item)
    return result


def record_for_attempt(root, k):
    for record in load_records(root):
        if record.get("attempt") == k and record.get("kind") in {"seed", "restart"}:
            return record
    raise FileNotFoundError(f"attempt-{k}")


def corpus_key(record):
    return record["a"], record["b2"], record["master_seed"]


def attempt_state(root, k):
    directory = Path(root) / f"attempt-{k}"
    statuses = {}
    for window in ("A", "B"):
        path = directory / window / "status.json"
        statuses[window] = (
            json.loads(path.read_text()).get("status") if path.exists() else None
        )
    closure = (
        json.loads((directory / "closure.json").read_text())
        if (directory / "closure.json").exists()
        else None
    )
    return {"attempt": k, "windows": statuses, "closure": closure}


def pending(root, k):
    path = Path(root) / f"attempt-{k}" / "refusals.jsonl"
    if not path.exists():
        return None
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    for row in reversed(rows):
        if row.get("consequence") in {"retry", "new_attempt", "new_a", "new_a_remedy"}:
            return {
                "consequence": row["consequence"],
                "code": row.get("code"),
                "window": row.get("window"),
            }
    return None


def record_refusal(
    root, k, *, window, code, detail=None, consequence="retry", command="", clock=time
):
    common.append_jsonl(
        Path(root) / f"attempt-{k}" / "refusals.jsonl",
        {
            "window": window,
            "code": code,
            "detail": detail,
            "consequence": consequence,
            "command": command,
            "time": clock.time(),
        },
    )


def reply_text(root, text_file):
    path = Path(text_file).resolve()
    root = Path(root).resolve()
    try:
        path.relative_to(root)
    except ValueError as error:
        raise common.Refusal("reply_file_outside_root") from error
    if path.stat().st_mode & 0o077:
        raise common.Refusal("reply_file_mode")
    return path.read_text(encoding="utf-8"), next_record_number(root)


def authorize(root, *, kind, attempt, text_file, received_at, a, b2, clock=time):
    root = common.check_root(root)
    if kind not in {"seed", "restart"}:
        raise common.UsageError("record_kind")
    if protocol_closed(root):
        raise common.Refusal("protocol_closed")
    reply, number = reply_text(root, text_file)
    record = {
        "schema": "har006-v4-authorization/1",
        "n": number,
        "kind": kind,
        "attempt": attempt,
        "reply": reply,
        "received_at": received_at,
        "a": a,
        "b2": b2,
        "master_seed": master_seed(reply, a, b2),
    }
    common.write_private_json(root / f"authorization-{number}.json", record)
    common.private_directory(root / f"attempt-{attempt}")
    return record


def decline(root, *, text_file, received_at, attempt, clock=time):
    root = common.check_root(root)
    reply, number = reply_text(root, text_file)
    state = attempt_state(root, attempt)
    if state["closure"] is not None or pending(root, attempt) is None:
        raise common.Refusal("decline_not_pending")
    record = {
        "schema": "har006-v4-authorization/1",
        "n": number,
        "kind": "decline",
        "attempt": attempt,
        "reply": reply,
        "received_at": received_at,
    }
    common.write_private_json(root / f"authorization-{number}.json", record)
    write_closure(
        root,
        attempt,
        "final",
        reason="RESTART_DECLINED",
        consequence="terminal_hold",
        written_by="decline",
        clock=clock,
    )
    return record
