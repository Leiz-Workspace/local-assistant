"""ADR-211 §10.2: the decision runtime loads in the background, fails open and never blocks."""

import asyncio
import hashlib
import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from apps.harness import decision_runtime as dr
from apps.harness.decision_runtime import DecisionRuntime
from src.application.services import decision_layer as dl
from src.application.services.decision_layer import DecisionInput, RegexFacts

ROOT = Path(__file__).resolve().parents[1]
BANK = ROOT / "configs/decision/exemplars.json"


class FakeEncoder:
    model_id = "e5-small-int8"
    fingerprint = "f" * 64
    dimension = 8

    def __init__(self, delay=0.0, error=None, gate=None):
        self.delay, self.error, self.gate = delay, error, gate
        self.calls = 0
        self.ready = False

    def _vectors(self, texts):
        rows = []
        for text in texts:
            seed = int(hashlib.sha256(text.encode()).hexdigest()[:8], 16)
            vector = np.random.default_rng(seed).normal(size=self.dimension)
            rows.append(vector / np.linalg.norm(vector))
        return np.asarray(rows, dtype=np.float32)

    def encode_queries(self, texts):
        if self.ready:
            self.calls += 1
            if self.gate is not None:
                self.gate.wait(5)
            if self.delay:
                time.sleep(self.delay)
            if self.error is not None:
                raise self.error
        return self._vectors(texts)

    def encode_passages(self, texts):
        return self._vectors(texts)


def write_config(root, *, bank_sha=None, raw=None):
    folder = root / "configs/decision"
    folder.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(BANK, folder / "exemplars.json")
    sha = bank_sha or dl.load_bank(BANK.read_bytes()).sha256
    record = {
        "schema": 1,
        "version": "t",
        "model": {
            "id": "e5-small-int8",
            "profile": "configs/embedding-candidates.json",
            "max_tokens": 128,
            "threads": 1,
        },
        "bank": {"path": "configs/decision/exemplars.json", "sha256": sha},
        "knn": {"k": 5, "temperature": 0.02},
        "group": {"accept": 0.5, "margin": 0.1},
        "file": {"accept": 0.5, "margin": 0.1},
        "skill": {"accept": 0.9, "margin": 0.0},
        "uncertain": {"delta": 0.15, "skill_delta": 0.03},
        "cross_encoder": {"enabled": False},
        "calibration": {
            "date": "d",
            "sets": [],
            "report": "r",
            "result_sha256": "0" * 64,
        },
    }
    path = folder / "decision.json"
    path.write_bytes(raw if raw is not None else json.dumps(record).encode())
    return path


def runtime(
    tmp_path, encoder=None, *, factory=None, memory=1 << 40, seconds=0.25, **kw
):
    path = write_config(tmp_path, **kw)
    encoder = encoder or FakeEncoder()
    return DecisionRuntime(
        config_path=path,
        root=tmp_path,
        encoder_factory=factory or (lambda config: encoder),
        memory_available=lambda: memory,
        decision_seconds=seconds,
    ), encoder


def ready(rt, encoder):
    rt.start()
    assert asyncio.run(rt.wait_ready(10))
    encoder.ready = True
    return rt


INP = DecisionInput(text="vẽ cho mình một con rồng", groups=("none", "image"))


def test_initial_state_is_off_and_decide_returns_none(tmp_path):
    rt, _ = runtime(tmp_path)
    assert rt.state == "off"
    assert asyncio.run(rt.decide(INP)) == (None, 0.0)


def test_loads_in_the_background_to_ready(tmp_path):
    rt, encoder = runtime(tmp_path)
    ready(rt, encoder)
    status = rt.status()
    assert status["state"] == "ready" and status["reason"] is None
    assert status["enabled"] is True and len(status["bank"]) == 12
    decision, seconds = asyncio.run(rt.decide(INP))
    assert decision is not None and seconds >= 0
    assert decision.bank_sha256 == rt.bank.sha256
    rt.close()


def test_loading_returns_none(tmp_path):
    gate = threading.Event()

    def slow(config):
        gate.wait(5)
        return FakeEncoder()

    rt, _ = runtime(tmp_path, factory=slow)
    rt.start()
    assert rt.state == "loading"
    assert asyncio.run(rt.decide(INP)) == (None, 0.0)
    gate.set()
    assert asyncio.run(rt.wait_ready(10))
    rt.close()


def test_timeout_returns_none_and_busy_never_queues(tmp_path):
    gate = threading.Event()
    rt, encoder = runtime(tmp_path, FakeEncoder(gate=gate), seconds=0.05)
    ready(rt, encoder)

    async def main():
        first = await rt.decide(INP)
        second = await rt.decide(INP)
        return first, second

    (first, s1), (second, _) = asyncio.run(main())
    assert first is None and s1 >= 0.04
    assert second is None and encoder.calls == 1
    gate.set()
    time.sleep(0.1)
    assert asyncio.run(rt.decide(INP))[0] is not None
    rt.close()


def test_cancellation_propagates_and_leaves_no_stuck_worker(tmp_path):
    rt, encoder = runtime(tmp_path, FakeEncoder(delay=0.2), seconds=5)
    ready(rt, encoder)

    async def main():
        task = asyncio.create_task(rt.decide(INP))
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.3)
        return await rt.decide(INP)

    decision, _ = asyncio.run(main())
    assert decision is not None
    rt.close()


def test_encoder_error_returns_none(tmp_path):
    rt, encoder = runtime(tmp_path, FakeEncoder(error=RuntimeError("boom")))
    ready(rt, encoder)
    assert asyncio.run(rt.decide(INP))[0] is None
    rt.close()


def test_short_reply_never_encodes(tmp_path):
    rt, encoder = runtime(tmp_path)
    ready(rt, encoder)
    inp = DecisionInput(text="ok", regex=RegexFacts(short_reply=True))
    decision, _ = asyncio.run(rt.decide(inp))
    assert decision.stage == "regex" and encoder.calls == 0
    rt.close()


def test_empty_text_returns_none(tmp_path):
    rt, encoder = runtime(tmp_path)
    ready(rt, encoder)
    assert asyncio.run(rt.decide(DecisionInput(text="  ")))[0] is None
    rt.close()


@pytest.mark.parametrize(
    "kwargs, reason",
    [
        ({"memory": 0}, "memory_low"),
        ({"bank_sha": "b" * 64}, "bank_sha_mismatch"),
        ({"raw": b"{bad"}, "config_invalid"),
    ],
)
def test_unavailable_reasons(tmp_path, kwargs, reason):
    rt, _ = runtime(tmp_path, **kwargs)
    rt.start()
    assert not asyncio.run(rt.wait_ready(10))
    assert rt.state == "unavailable" and rt.reason == reason
    assert asyncio.run(rt.decide(INP)) == (None, 0.0)


def test_import_error_is_import_failed(tmp_path):
    def missing(config):
        raise ImportError("onnxruntime")

    rt, _ = runtime(tmp_path, factory=missing)
    rt.start()
    asyncio.run(rt.wait_ready(10))
    assert rt.reason == "import_failed"


def test_artifact_mismatch_is_reported(tmp_path):
    from src.infrastructure.e5_decision_encoder import DecisionEncoderError

    def changed(config):
        raise DecisionEncoderError("artifact_mismatch")

    rt, _ = runtime(tmp_path, factory=changed)
    rt.start()
    asyncio.run(rt.wait_ready(10))
    assert rt.reason == "artifact_mismatch"


def test_load_error_is_load_failed(tmp_path):
    def broken(config):
        raise ValueError("x")

    rt, _ = runtime(tmp_path, factory=broken)
    rt.start()
    asyncio.run(rt.wait_ready(10))
    assert rt.reason == "load_failed"


def test_skill_cards_are_cached(tmp_path):
    rt, encoder = runtime(tmp_path)
    ready(rt, encoder)
    inp = DecisionInput(
        text="làm thẻ ghi nhớ",
        groups=("none", "skill:a", "skill:b"),
        skill_cards=(("a", "d1"), ("b", "d2"), ("c", "not in enum")),
    )
    asyncio.run(rt.decide(inp))
    assert len(rt._cards) == 2
    asyncio.run(rt.decide(inp))
    assert len(rt._cards) == 2
    rt.close()


def test_off_status_and_app_lookup():
    assert dr.off_status() == {
        "enabled": False,
        "state": "off",
        "reason": None,
        "model": "e5-small-int8",
        "bank": None,
    }
    assert dr.decision_runtime(None) is None
    app = type("A", (), {"state": type("S", (), {"decision_runtime": "x"})()})()
    assert dr.decision_runtime(app) is None


def test_mem_available_reads_meminfo(tmp_path, monkeypatch):
    info = tmp_path / "meminfo"
    info.write_text("MemTotal: 10 kB\nMemAvailable:    2048 kB\n")
    monkeypatch.setattr(dr, "MEMINFO", info)
    assert dr.mem_available() == 2048 * 1024
    monkeypatch.setattr(dr, "MEMINFO", tmp_path / "absent")
    assert dr.mem_available() == 0


def test_flag_off_never_imports_onnxruntime():
    code = (
        "import os, sys\n"
        "os.environ.pop('ASSISTANT_DECISION_LAYER', None)\n"
        "import apps.harness.main, apps.harness.routes, apps.harness.decision_runtime\n"
        "print('onnxruntime' in sys.modules)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip().splitlines()[-1] == "False"


def _real_model_present():
    from tests.test_e5_decision_encoder import model_present

    return model_present()


@pytest.mark.skipif(
    not _real_model_present(), reason="pinned e5-small-int8 artifacts not present"
)
def test_real_runtime_decides_a_long_overwrite_message():
    # Regression: a message over the encoder's 32 KiB bound raised input_invalid, so the
    # whole decision failed open and the regex-only structural rule never withheld the
    # requested creation tool. The real config, bank and encoder, as the app loads them.
    rt = DecisionRuntime(decision_seconds=5.0)
    rt.start()
    try:
        assert asyncio.run(rt.wait_ready(60)), rt.reason
        text = (
            "Đây là nội dung dài. " * 2000
        ) + " Ghi đè thẳng vào file gốc giúp mình."
        assert len(text.encode("utf-8")) > 32768
        inp = DecisionInput(
            text=text,
            sources=(dl.SourceFact("txt", "kept"),),
            groups=("none", "image", "document:docx"),
            regex=RegexFacts(
                requested_create=frozenset({"doc.create_docx"}),
                overwrite=dl.overwrite_intent(text),
            ),
        )
        decision, _ = asyncio.run(rt.decide(inp))
    finally:
        rt.close()
    assert decision is not None
    assert decision.file_op == "overwrite" and decision.group == "none"
    assert decision.withheld_create == frozenset({"doc.create_docx"})
