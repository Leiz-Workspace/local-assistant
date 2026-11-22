"""Offline-testable driver state machine for HAR-006 v4."""

from __future__ import annotations

import json
from pathlib import Path

from benchmarks.context_har006_v4_records import RunLock


class Driver:
    def __init__(
        self,
        *,
        authorization,
        root,
        worktree_a,
        worktree_b2,
        step,
        port_in_use=lambda: False,
        start_core=lambda: None,
        stop_core=lambda: "core_stopped",
    ):
        self.authorization = authorization
        self.root = Path(root)
        self.worktree_a = Path(worktree_a)
        self.worktree_b2 = Path(worktree_b2)
        self.step = step
        self.port_in_use = port_in_use
        self.start_core = start_core
        self.stop_core = stop_core

    def state(self):
        attempt = int(self.authorization["attempt"])
        directory = self.root / f"attempt-{attempt}"
        closure = None
        closure_path = directory / "closure.json"
        if closure_path.exists():
            closure = json.loads(closure_path.read_text())
        windows = {}
        for window in ("A", "B"):
            value = None
            status = directory / window / "status.json"
            if status.exists():
                value = json.loads(status.read_text()).get("status")
            windows[window] = value
        return {"attempt": attempt, "closure": closure, "windows": windows}

    def run(self):
        attempt = int(self.authorization["attempt"])
        with RunLock(self.root, attempt):
            state = self.state()
            if state["closure"] is not None:
                if (
                    state["closure"].get("kind") == "final"
                    and not (self.root / "comparison.json").exists()
                ):
                    self.step(
                        ["--compare", "--attempt", str(attempt)], cwd=self.worktree_a
                    )
                return 0
            if state["windows"]["A"] and state["windows"]["B"]:
                self.step(
                    ["--determinism-check", "--attempt", str(attempt)],
                    cwd=self.worktree_a,
                )
                return 0
            if self.port_in_use():
                return 3
            self.start_core()
            try:
                if not state["windows"]["A"]:
                    result = self.step(
                        ["--window", "A", "--attempt", str(attempt)],
                        cwd=self.worktree_a,
                    )
                    if result and result.get("status") != "COMPLETE":
                        return 1
                if not state["windows"]["B"]:
                    self.step(
                        ["--window", "B", "--attempt", str(attempt)],
                        cwd=self.worktree_b2,
                    )
                return 0
            finally:
                self.stop_core()
