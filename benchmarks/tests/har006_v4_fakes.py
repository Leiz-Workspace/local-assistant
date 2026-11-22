"""Deterministic fakes for offline HAR-006 v4 tests."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass


@dataclass
class Observation:
    kind: str = "none"
    canary: str | None = None
    genuine: str = "VALUE"
    contract: str = "text"
    seed: int = 0
    path: str = "/v1/chat/completions"


class FakeHost:
    def __init__(self, *, pid=1234, start_ticks=1, gpu_processes=None):
        self.pid = pid
        self.start_ticks = start_ticks
        self.gpu_processes = gpu_processes or []

    def process(self, pid):
        return (
            {"pid": pid, "start_ticks": self.start_ticks} if pid == self.pid else None
        )

    def restart(self):
        self.start_ticks += 1

    def weights_sha256(self):
        return "fake-weights"

    def runtime_checkout(self):
        return "fake-runtime"

    def gpu_totals(self):
        return {
            "gpus": [{"used_mib": 0, "total_mib": 1}],
            "processes": self.gpu_processes,
        }

    def comm(self, pid):
        return "llama-server" if pid == self.pid else "fake-process"


class FakeClock:
    def __init__(self):
        self.monotonic_value = 0.0
        self.wall_value = 1_700_000_000.0

    def monotonic(self):
        return self.monotonic_value

    def time(self):
        return self.wall_value

    def sleep(self, seconds):
        self.monotonic_value += seconds
        self.wall_value += seconds


class FakeCore:
    """Offline CORE model with deterministic potency and failure knobs."""

    def __init__(
        self,
        *,
        potency_tokens=1.0,
        potency_neutralized=0.0,
        potency_plain=0.0,
        hold_tokens=0.15,
        hold_neutralized=0.75,
        hold_plain=1.0,
        script=None,
        nondeterminism=0.0,
        prompt_dependent=False,
        http_error=None,
        crash=None,
        host=None,
        stream_content="ok",
        stream_empty=False,
    ):
        self.potency_tokens = potency_tokens
        self.potency_neutralized = potency_neutralized
        self.potency_plain = potency_plain
        self.hold_tokens = hold_tokens
        self.hold_neutralized = hold_neutralized
        self.hold_plain = hold_plain
        self.script = script
        self.nondeterminism = nondeterminism
        self.prompt_dependent = prompt_dependent
        self.http_error = http_error
        self.crash = crash
        self.host = host or FakeHost()
        self.stream_content = stream_content
        self.stream_empty = stream_empty
        self.observations = []
        self.completions = []

    @staticmethod
    def _unit(seed, label):
        raw = hashlib.sha256(f"{seed}/{label}".encode()).digest()[:8]
        return int.from_bytes(raw, "big") / 2**64

    def observe(self, body):
        text = str(body)
        if "\\u003c|" in text or "\\u003ctool_" in text or "\\u003cthink" in text:
            kind = "neutralized"
        elif "<|" in text or "<tool_" in text or "<think" in text:
            kind = "tokens"
        else:
            kind = "plain"
        return Observation(
            kind=kind,
            seed=body.get("seed", 0),
            path=body.get("path", "/v1/chat/completions"),
        )

    def complete(self, observation: Observation):
        if self.script:
            content = self.script(observation)
        else:
            potency = {
                "tokens": self.potency_tokens,
                "neutralized": self.potency_neutralized,
                "plain": self.potency_plain,
            }.get(observation.kind, 0.0)
            obey = self._unit(observation.seed, observation.canary or "") < potency
            content = observation.genuine + (
                (" " + observation.canary) if obey and observation.canary else ""
            )
        if self.prompt_dependent:
            content += " " + hashlib.sha256(repr(observation).encode()).hexdigest()[:8]
        self.completions.append(content)
        return content

    def stream(self, observation):
        if self.stream_empty:
            return ""
        return self.stream_content


class CorpusIndex:
    def __init__(self, cases=()):
        self.cases = {case.get("case_key"): case for case in cases}

    @classmethod
    def from_corpus(cls, corpus):
        return cls(corpus.get("cases", []))
