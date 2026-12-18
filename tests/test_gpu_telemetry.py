"""ADR-223 INFRA-1: the read-only GPU telemetry block on /status, with fakes only (no NVML, no GPU)."""

import asyncio
import json
import os
import subprocess
import sys
import threading
import types
from datetime import UTC, datetime, timedelta

import pytest

from apps.harness import gpu_telemetry
from apps.harness.gpu_telemetry import (
    GPUTelemetry,
    MIB,
    attribute,
    default_own_pids,
    lease_state,
    load_nvml,
    measurement_locks,
    nvml_path,
    pid_namespace,
    state_root,
    trusted_file,
)
import test_product_harness
from test_product_harness import PREFIX, bearer

# Reuse the product harness fixture (fake inference, two test principals).
product_client = test_product_harness.product_client

NAMESPACE = "pid:[4026531836]"


def row(pid, mib):
    """One NVML compute row; mib None means NVML reports no exact size."""
    used = 2**64 - 1 if mib is None else mib * MIB
    return types.SimpleNamespace(pid=pid, usedGpuMemory=used)


class FakeReader:
    """An NVML reader double: fixed memory and rows, optional gate and failure."""

    opened = 0

    def __init__(self, module, rows=None, gate=None, fail=None):
        FakeReader.opened += 1
        self.module = module
        self.rows = (
            rows if rows is not None else [row(10, 8788), row(11, 213), row(12, 600)]
        )
        self.gate, self.fail = gate, fail
        self.reads = 0

    def read(self):
        self.reads += 1
        if self.gate is not None:
            self.gate.wait(5)
        if self.fail is not None:
            raise self.fail
        return (16376 * MIB, 9800 * MIB, 6576 * MIB), self.rows


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def telemetry(tmp_path, reader=None, environ=None, **kwargs):
    """A GPUTelemetry over fakes: pid 12 is ours, pid 10 the stack llama, pid 11 foreign."""
    nvml = tmp_path / "pynvml.py"
    nvml.write_text("# fake\n")
    nvml.chmod(0o644)
    env = {"ASSISTANT_GPU_TELEMETRY_NVML": str(nvml)}
    env.update(environ or {})
    app = types.SimpleNamespace(state=types.SimpleNamespace())
    defaults = dict(
        loader=lambda path: types.SimpleNamespace(path=path),
        reader=reader or (lambda module: FakeReader(module)),
        own_pids=lambda rows: {12},
        llama_pids=lambda rows, port: {10},
        llama_port=8080,
        environ=env,
        clock=Clock(),
    )
    defaults.update(kwargs)
    return GPUTelemetry(app, **defaults)


def test_attribution_splits_llama_own_and_foreign_and_counts_unknown_sizes():
    rows = [row(10, 8788), row(11, 213), row(13, 17), row(12, 600), row(14, None)]
    split = attribute(rows, own={12}, llama={10})
    assert split["stack_llama_mib"] == 8788
    assert split["aevra_mib"] == 600
    assert split["foreign_mib"] == 230
    assert split["foreign_processes"] == 3
    assert split["unknown_size_processes"] == 1
    assert split["attributed"] == (8788 + 600 + 230) * MIB


def test_attribution_counts_a_duplicated_pid_once():
    split = attribute([row(11, 100), row(11, 100)], own=set(), llama=set())
    assert split["foreign_mib"] == 100 and split["foreign_processes"] == 1


def test_report_carries_memory_attribution_and_only_numbers_and_labels(tmp_path):
    block = asyncio.run(telemetry(tmp_path).report())
    assert block["available"] is True and block["reason"] is None
    assert (block["total_mib"], block["used_mib"], block["free_mib"]) == (
        16376,
        9800,
        6576,
    )
    assert block["stack_llama_mib"] == 8788
    assert block["aevra_mib"] == 600
    assert block["foreign_mib"] == 213
    assert block["unattributed_mib"] == 9800 - 8788 - 600 - 213
    assert block["processes"] == 3
    assert block["lease"] is None
    assert block["measurement_lock"] == dict(state="unknown", held=None, locks=[])
    for key, value in block.items():
        if key not in ("lease", "measurement_lock"):
            assert value is None or isinstance(value, (bool, int, str)), key


def test_samples_are_cached_for_the_ttl(tmp_path):
    readers = []

    def reader(module):
        readers.append(FakeReader(module))
        return readers[-1]

    clock = Clock()
    owner = telemetry(tmp_path, reader=reader, clock=clock)

    async def run():
        await owner.report()
        await owner.report()
        clock.now += gpu_telemetry.SAMPLE_TTL - 0.01
        await owner.report()
        clock.now += 0.02
        await owner.report()

    asyncio.run(run())
    assert len(readers) == 1 and readers[0].reads == 2


def test_no_nvml_source_reports_not_configured(tmp_path):
    owner = telemetry(tmp_path, environ={"ASSISTANT_GPU_TELEMETRY_NVML": ""})
    block = asyncio.run(owner.report())
    assert block["available"] is False
    assert block["reason"] == "nvml_not_configured"
    assert block["free_mib"] is None


def test_a_loader_failure_reports_unavailable_and_retries_next_time(tmp_path):
    calls = []

    def loader(path):
        calls.append(path)
        raise OSError("nvml_unavailable")

    clock = Clock()
    owner = telemetry(tmp_path, loader=loader, clock=clock)
    assert asyncio.run(owner.report())["reason"] == "nvml_unavailable"
    clock.now += gpu_telemetry.SAMPLE_TTL
    assert asyncio.run(owner.report())["reason"] == "nvml_unavailable"
    assert len(calls) == 2


def test_a_read_failure_after_open_reports_nvml_error(tmp_path):
    owner = telemetry(
        tmp_path, reader=lambda module: FakeReader(module, fail=RuntimeError("driver"))
    )
    block = asyncio.run(owner.report())
    assert block["reason"] == "nvml_error" and block["available"] is False


def test_a_hung_driver_times_out_without_a_second_thread(tmp_path):
    gate = threading.Event()
    readers = []

    def reader(module):
        readers.append(FakeReader(module, gate=gate))
        return readers[-1]

    owner = telemetry(tmp_path, reader=reader, timeout=0.05)

    async def run():
        first = await owner.report()
        second = await owner.report()
        gate.set()
        await asyncio.sleep(0)
        third = await owner.report()
        return first, second, third

    first, second, third = asyncio.run(run())
    assert first["reason"] == second["reason"] == "timeout"
    assert third["available"] is True
    assert len(readers) == 1 and readers[0].reads == 1


def test_a_cancelled_status_leaves_the_sample_for_the_next_report(tmp_path):
    gate = threading.Event()
    readers = []

    def reader(module):
        readers.append(FakeReader(module, gate=gate))
        return readers[-1]

    owner = telemetry(tmp_path, reader=reader, timeout=5)

    async def run():
        waiting = asyncio.ensure_future(owner.report())
        await asyncio.sleep(0.05)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        gate.set()
        return await owner.report()

    block = asyncio.run(run())
    assert block["available"] is True
    assert len(readers) == 1 and readers[0].reads == 1


def gated_owner(tmp_path, timeout):
    gate = threading.Event()
    readers = []

    def reader(module):
        readers.append(FakeReader(module, gate=gate))
        return readers[-1]

    return telemetry(tmp_path, reader=reader, timeout=timeout), gate, readers


def test_concurrent_reports_share_one_sample_without_failing(tmp_path):
    owner, gate, readers = gated_owner(tmp_path, timeout=5)

    async def run():
        asyncio.get_running_loop().call_later(0.2, gate.set)
        return await asyncio.gather(*(owner.report() for _ in range(3)))

    blocks = asyncio.run(run())
    assert [block["available"] for block in blocks] == [True, True, True]
    assert len({block["used_mib"] for block in blocks}) == 1
    assert len(readers) == 1 and readers[0].reads == 1
    assert owner.task is None and owner.sample["reason"] is None


def test_concurrent_reports_after_a_timeout_wait_on_the_held_task(tmp_path):
    owner, gate, readers = gated_owner(tmp_path, timeout=0.05)

    async def run():
        first = await owner.report()
        owner.timeout = 5
        asyncio.get_running_loop().call_later(0.2, gate.set)
        rest = await asyncio.gather(*(owner.report() for _ in range(3)))
        return first, rest

    first, rest = asyncio.run(run())
    assert first["reason"] == "timeout"
    assert [block["available"] for block in rest] == [True, True, True]
    assert len(readers) == 1 and readers[0].reads == 1


def test_concurrent_reports_that_all_time_out_keep_the_task(tmp_path):
    owner, gate, readers = gated_owner(tmp_path, timeout=0.05)

    async def run():
        blocks = await asyncio.gather(*(owner.report() for _ in range(3)))
        held = owner.task
        gate.set()
        owner.timeout = 5
        return blocks, held, await owner.report()

    blocks, held, after = asyncio.run(run())
    assert [block["reason"] for block in blocks] == ["timeout"] * 3
    assert held is not None
    assert after["available"] is True
    assert len(readers) == 1 and readers[0].reads == 1


def test_a_cancelled_waiter_does_not_break_a_concurrent_one(tmp_path):
    owner, gate, readers = gated_owner(tmp_path, timeout=5)

    async def run():
        cancelled = asyncio.ensure_future(owner.report())
        survivor = asyncio.ensure_future(owner.report())
        await asyncio.sleep(0.05)
        cancelled.cancel()
        gate.set()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        return await survivor

    block = asyncio.run(run())
    assert block["available"] is True
    assert len(readers) == 1 and readers[0].reads == 1


class TimedReader(FakeReader):
    """A reader whose used memory changes with every read, so a stale sample is visible."""

    def read(self):
        (total, used, free), rows = super().read()
        return (total, (1024 + self.reads) * MIB, free), rows


def test_a_sample_that_finished_unobserved_long_ago_is_resampled(tmp_path):
    gate = threading.Event()
    readers = []

    def reader(module):
        readers.append(TimedReader(module, gate=gate))
        return readers[-1]

    clock = Clock()
    owner = telemetry(tmp_path, reader=reader, clock=clock, timeout=0.05)

    async def run():
        first = await owner.report()
        gate.set()
        while not owner.task.done():
            await asyncio.sleep(0.01)
        # The read finished at t=100; nobody saw it. An hour later it must not be current.
        clock.now += 3600
        later = await owner.report()
        clock.now += 1
        cached = await owner.report()
        return first, later, cached

    first, later, cached = asyncio.run(run())
    assert first["reason"] == "timeout"
    assert later["available"] is True and later["used_mib"] == 1026
    assert cached["used_mib"] == 1026
    assert readers[0].reads == 2
    assert owner.sampled_at == 3700.0


def test_a_sample_that_finished_unobserved_within_the_ttl_is_served(tmp_path):
    gate = threading.Event()
    readers = []

    def reader(module):
        readers.append(TimedReader(module, gate=gate))
        return readers[-1]

    clock = Clock()
    owner = telemetry(tmp_path, reader=reader, clock=clock, timeout=0.05)

    async def run():
        await owner.report()
        gate.set()
        while not owner.task.done():
            await asyncio.sleep(0.01)
        clock.now += gpu_telemetry.SAMPLE_TTL / 2
        return await owner.report()

    block = asyncio.run(run())
    assert block["used_mib"] == 1025 and readers[0].reads == 1
    assert owner.task is None and owner.sampled_at == 100.0


def test_the_sample_time_is_the_read_time_not_the_collection_time(tmp_path):
    clock = Clock()

    class SlowReader(TimedReader):
        def read(self):
            result = super().read()
            clock.now += 1.5
            return result

    owner = telemetry(tmp_path, reader=lambda module: SlowReader(module), clock=clock)
    asyncio.run(owner.report())
    # Stamped after the read (101.5), so 0.6 s later the 2 s TTL is still running.
    assert owner.sampled_at == 101.5


def test_a_cancelled_sampling_task_settles_as_an_error_and_resamples(tmp_path):
    clock = Clock()
    owner = telemetry(tmp_path, clock=clock)

    async def run():
        task = asyncio.get_running_loop().create_future()
        task.cancel()
        owner.task = task
        first = await owner.report()
        clock.now += gpu_telemetry.SAMPLE_TTL
        return first, await owner.report()

    first, after = asyncio.run(run())
    assert first["available"] is False and first["reason"] == "nvml_error"
    assert after["available"] is True
    assert owner.task is None


def test_trusted_file_refuses_symlinks_world_writable_and_foreign_group_write(tmp_path):
    good = tmp_path / "pynvml.py"
    good.write_text("x")
    good.chmod(0o644)
    assert trusted_file(good)
    good.chmod(0o664)
    assert trusted_file(good) == (good.stat().st_gid == os.getegid())
    good.chmod(0o646)
    assert not trusted_file(good)
    good.chmod(0o644)
    link = tmp_path / "link.py"
    link.symlink_to(good)
    assert not trusted_file(link)
    assert not trusted_file(tmp_path / "missing.py")
    assert not trusted_file(tmp_path)


def test_load_nvml_refuses_an_untrusted_or_broken_module(tmp_path):
    with pytest.raises(OSError, match="nvml_unavailable"):
        load_nvml(None)
    bad = tmp_path / "pynvml.py"
    bad.write_text("x")
    bad.chmod(0o666)
    with pytest.raises(OSError, match="nvml_unavailable"):
        load_nvml(bad)
    bad.chmod(0o644)
    bad.write_text("raise ImportError('no driver')\n")
    with pytest.raises(OSError, match="nvml_unavailable"):
        load_nvml(bad)
    assert gpu_telemetry.NVML_MODULE not in sys.modules
    good = tmp_path / "good.py"
    good.write_text("def nvmlInit():\n    return 'ok'\n")
    good.chmod(0o644)
    try:
        assert load_nvml(good).nvmlInit() == "ok"
    finally:
        sys.modules.pop(gpu_telemetry.NVML_MODULE, None)
    assert not (tmp_path / "__pycache__").exists()


def test_nvml_path_prefers_the_env_then_the_voice_cuda_venv(tmp_path):
    from pathlib import Path

    app = types.SimpleNamespace(state=types.SimpleNamespace())
    assert nvml_path(app, {}) is None
    assert nvml_path(app, {"ASSISTANT_GPU_TELEMETRY_NVML": "relative.py"}) is None
    assert nvml_path(app, {"ASSISTANT_GPU_TELEMETRY_NVML": "/x/pynvml.py"}) == Path(
        "/x/pynvml.py"
    )
    settings = types.SimpleNamespace(paths={"cuda_venv": Path("/venv")})
    app.state.harness_voice = types.SimpleNamespace(settings=settings)
    assert nvml_path(app, {}) == Path("/venv/lib/python3.12/site-packages/pynvml.py")


def voice_manifest(tmp_path, value, mode=0o600):
    path = tmp_path / "manifest.json"
    path.write_text(value if isinstance(value, str) else json.dumps(value))
    path.chmod(mode)
    return {"ASSISTANT_VOICE_MANIFEST": str(path)}


def test_voice_off_reads_cuda_venv_from_the_named_manifest(tmp_path):
    from pathlib import Path

    app = types.SimpleNamespace(state=types.SimpleNamespace())
    env = voice_manifest(tmp_path, {"paths": {"cuda_venv": "/venv-cuda"}})
    assert nvml_path(app, env) == Path(
        "/venv-cuda/lib/python3.12/site-packages/pynvml.py"
    )
    # The explicit path and composed voice settings still win.
    explicit = dict(env, ASSISTANT_GPU_TELEMETRY_NVML="/x/pynvml.py")
    assert nvml_path(app, explicit) == Path("/x/pynvml.py")
    settings = types.SimpleNamespace(paths={"cuda_venv": Path("/venv")})
    app.state.harness_voice = types.SimpleNamespace(settings=settings)
    assert nvml_path(app, env) == Path("/venv/lib/python3.12/site-packages/pynvml.py")
    # Voice composed but not started yet (settings None) falls back to the manifest.
    app.state.harness_voice = types.SimpleNamespace(settings=None)
    assert nvml_path(app, env) == Path(
        "/venv-cuda/lib/python3.12/site-packages/pynvml.py"
    )


@pytest.mark.parametrize(
    "value",
    [
        "not json",
        "[1, 2]",
        "[" * 100000,
        {"paths": []},
        {"paths": {"cuda_venv": "relative/venv"}},
        {"paths": {"cuda_venv": 7}},
        {"paths": {"cuda_venv": "/venv\x00x"}},
        {"other": 1},
    ],
)
def test_an_unusable_voice_manifest_reports_not_configured(tmp_path, value):
    app = types.SimpleNamespace(state=types.SimpleNamespace())
    assert nvml_path(app, voice_manifest(tmp_path, value)) is None


def test_a_voice_manifest_others_can_read_or_a_symlink_is_ignored(tmp_path):
    app = types.SimpleNamespace(state=types.SimpleNamespace())
    good = {"paths": {"cuda_venv": "/venv-cuda"}}
    assert nvml_path(app, voice_manifest(tmp_path, good, mode=0o644)) is None
    env = voice_manifest(tmp_path, good)
    link = tmp_path / "link.json"
    link.symlink_to(tmp_path / "manifest.json")
    assert nvml_path(app, {"ASSISTANT_VOICE_MANIFEST": str(link)}) is None
    assert nvml_path(app, {"ASSISTANT_VOICE_MANIFEST": "relative.json"}) is None
    missing = {"ASSISTANT_VOICE_MANIFEST": str(tmp_path / "missing.json")}
    assert nvml_path(app, missing) is None
    assert nvml_path(app, env) is not None


def test_an_oversized_voice_manifest_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setattr(gpu_telemetry, "VOICE_MANIFEST_MAX_BYTES", 64)
    app = types.SimpleNamespace(state=types.SimpleNamespace())
    value = {"paths": {"cuda_venv": "/venv-cuda"}, "pad": "x" * 64}
    assert nvml_path(app, voice_manifest(tmp_path, value)) is None


def test_voice_off_telemetry_samples_through_the_manifest_cuda_venv(tmp_path):
    loaded = []
    env = voice_manifest(tmp_path, {"paths": {"cuda_venv": str(tmp_path / "cuda")}})
    env["ASSISTANT_GPU_TELEMETRY_NVML"] = ""
    owner = telemetry(
        tmp_path,
        environ=env,
        loader=lambda path: loaded.append(path) or types.SimpleNamespace(),
    )
    block = asyncio.run(owner.report())
    assert block["available"] is True
    assert loaded == [tmp_path / "cuda" / gpu_telemetry.NVML_RELATIVE]


def test_own_pids_follow_the_parent_chain_to_this_process():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        rows = [row(child.pid, 10), row(1, 10), row(os.getppid(), 10)]
        assert default_own_pids(rows) == {child.pid}
        assert default_own_pids(rows, root=os.getppid()) == {child.pid, os.getppid()}
        assert default_own_pids([row(None, 1), row(-5, 1)]) == set()
    finally:
        child.kill()
        child.wait()


def test_lease_state_reads_the_voice_admission_without_changing_it():
    from apps.harness.voice import HarnessGPUAdmission

    admission = HarnessGPUAdmission()
    app = types.SimpleNamespace(
        state=types.SimpleNamespace(
            harness_voice=types.SimpleNamespace(admission=admission)
        )
    )
    assert lease_state(app) == dict(
        voice_resident=False, voice_calls=0, image=False, quarantined=False
    )
    lease = admission.try_image_lease()
    assert lease_state(app) == dict(
        voice_resident=False, voice_calls=0, image=True, quarantined=False
    )
    admission.release_image_lease(lease)
    assert lease_state(types.SimpleNamespace(state=types.SimpleNamespace())) is None


def test_lease_state_names_the_gpu_reranker_lease_apart_from_an_image_job(caplog):
    from apps.harness.voice import HarnessGPUAdmission
    from src.application.services.gpu_admission import AdmissionBusy

    admission = HarnessGPUAdmission()
    app = types.SimpleNamespace(
        state=types.SimpleNamespace(
            harness_voice=types.SimpleNamespace(admission=admission)
        )
    )
    lease = admission.try_lease("short", holder="rag_rerank")
    assert lease_state(app) == dict(
        voice_resident=False,
        voice_calls=0,
        image=False,
        quarantined=False,
        rag_rerank=True,
    )
    with caplog.at_level("WARNING"), pytest.raises(AdmissionBusy):
        admission.acquire()
    assert "gpu_residency_denied reason=rag_rerank" in caplog.text
    assert "reason=image_job" not in caplog.text
    assert admission.release_lease(lease) is True
    # A generic short lease without a holder is still reported as the image job's.
    lease = admission.try_lease("short")
    assert lease_state(app)["image"] is True and "rag_rerank" not in lease_state(app)
    admission.release_lease(lease)


# Measurement lock (the format of benchmarks/measurement_lock.py on feat/stack-measurement-lock).


def write_lock(root, stack_dir, **record):
    directory = root / stack_dir
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "measurement.lock"
    path.write_text(json.dumps(record))
    path.chmod(0o600)
    return path


def lock_record(**overrides):
    now = datetime.now(UTC)
    record = dict(
        token="t" * 32,
        pid=os.getpid(),
        pid_ns=pid_namespace() or NAMESPACE,
        pid_start=gpu_telemetry.start_ticks(os.getpid()),
        owner="bench-runner",
        purpose="SECRET-PURPOSE-TEXT do not publish",
        started_at=now.isoformat(),
        expected_end=(now + timedelta(hours=1)).isoformat(),
    )
    record.update(overrides)
    return record


def test_stack_dirs_match_the_guard():
    from scripts.aevra_stack import STACKS

    assert gpu_telemetry.STACK_DIRS == STACKS


def test_state_root_comes_from_the_stack_harness_dir(tmp_path):
    harness = tmp_path / "aevra-core-stack" / "harness"
    assert state_root({"ASSISTANT_HARNESS_STATE_DIR": str(harness)}) == tmp_path
    assert (
        state_root({"ASSISTANT_HARNESS_STATE_DIR": str(tmp_path / "x" / "h")}) is None
    )
    assert (
        state_root({"ASSISTANT_HARNESS_STATE_DIR": "relative/aevra-core-stack/h"})
        is None
    )
    assert state_root({}) is None


def test_no_lock_is_free(tmp_path):
    assert measurement_locks(tmp_path) == dict(state="free", held=False, locks=[])
    assert measurement_locks(None)["state"] == "unknown"


def test_a_live_lock_names_its_owner_but_never_its_purpose(tmp_path):
    write_lock(tmp_path, "aevra-core-stack", **lock_record())
    report = measurement_locks(tmp_path)
    assert report["state"] == "held" and report["held"] is True
    (lock,) = report["locks"]
    assert lock["stack"] == "core" and lock["state"] == "held"
    assert lock["owner"] == "bench-runner" and lock["pid"] == os.getpid()
    assert lock["overdue"] is False
    assert "SECRET" not in json.dumps(report) and "token" not in lock


def test_a_dead_holder_is_stale_and_does_not_hold(tmp_path):
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    write_lock(tmp_path, "aevra-unrestricted-stack", **lock_record(pid=child.pid))
    report = measurement_locks(tmp_path)
    assert report["state"] == "stale" and report["held"] is False
    assert report["locks"][0]["stack"] == "unrestricted"


def test_a_reused_pid_with_another_start_time_is_stale(tmp_path):
    start = gpu_telemetry.start_ticks(os.getpid())
    write_lock(tmp_path, "aevra-core-stack", **lock_record(pid_start=start + 1))
    assert measurement_locks(tmp_path)["locks"][0]["state"] == "stale"


def test_a_lock_from_another_pid_namespace_is_foreign_and_holds(tmp_path):
    write_lock(tmp_path, "aevra-core-stack", **lock_record(pid_ns="pid:[1]"))
    report = measurement_locks(tmp_path, namespace=NAMESPACE)
    assert report["held"] is True and report["locks"][0]["state"] == "foreign"


@pytest.mark.parametrize(
    "content",
    [
        b"not json",
        b"[]",
        json.dumps({"pid": 0, "pid_ns": NAMESPACE}).encode(),
        json.dumps({"pid": 5000000, "pid_ns": NAMESPACE}).encode(),
        json.dumps({"pid": True, "pid_ns": NAMESPACE}).encode(),
        json.dumps({"pid": 5, "pid_ns": "bad"}).encode(),
        b"x" * 5000,
    ],
)
def test_odd_lock_content_is_invalid_and_holds(tmp_path, content):
    directory = tmp_path / "aevra-core-stack"
    directory.mkdir()
    (directory / "measurement.lock").write_bytes(content)
    report = measurement_locks(tmp_path, namespace=NAMESPACE)
    assert report["held"] is True
    assert report["locks"] == [dict(stack="core", state="invalid")]


def test_a_symlinked_lock_is_invalid(tmp_path):
    target = write_lock(tmp_path, "elsewhere", **lock_record())
    directory = tmp_path / "aevra-core-stack"
    directory.mkdir()
    (directory / "measurement.lock").symlink_to(target)
    assert measurement_locks(tmp_path)["locks"][0]["state"] == "invalid"


def test_unsafe_owner_and_times_become_unknown(tmp_path):
    past = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    write_lock(
        tmp_path,
        "aevra-core-stack",
        **lock_record(owner="evil\nowner", started_at="yesterday", expected_end=past),
    )
    (lock,) = measurement_locks(tmp_path)["locks"]
    assert lock["owner"] == "unknown"
    assert lock["started_at"] is None
    assert lock["expected_end"] == past and lock["overdue"] is True
    write_lock(
        tmp_path, "aevra-core-stack", **lock_record(expected_end="2026-01-01T00:00")
    )
    (lock,) = measurement_locks(tmp_path)["locks"]
    assert lock["expected_end"] is None and lock["overdue"] is None


def test_report_includes_the_lock_from_the_harness_state_dir(tmp_path):
    write_lock(tmp_path, "aevra-core-stack", **lock_record())
    harness = tmp_path / "aevra-core-stack" / "harness"
    owner = telemetry(tmp_path, environ={"ASSISTANT_HARNESS_STATE_DIR": str(harness)})
    block = asyncio.run(owner.report())
    assert block["measurement_lock"]["held"] is True
    assert "SECRET" not in json.dumps(block)


# The /status route: flag off keeps the exact bytes; flag on adds one block.


def status_bytes(client, settings):
    response = client.get(PREFIX + "/status", headers=bearer(settings))
    assert response.status_code == 200
    return response.content


def test_flag_off_status_is_byte_identical_and_never_touches_telemetry(
    product_client,
    monkeypatch,
):
    client, _, settings, _ = product_client
    calls = []
    monkeypatch.setattr(
        gpu_telemetry, "telemetry_for", lambda app: calls.append(app) or None
    )
    monkeypatch.delenv("ASSISTANT_GPU_TELEMETRY", raising=False)
    unset = status_bytes(client, settings)
    monkeypatch.setenv("ASSISTANT_GPU_TELEMETRY", "0")
    zero = status_bytes(client, settings)
    monkeypatch.setenv("ASSISTANT_GPU_TELEMETRY", "")
    empty = status_bytes(client, settings)
    assert unset == zero == empty
    assert "gpu" not in json.loads(unset)
    assert calls == []


def test_flag_on_adds_only_the_gpu_block(product_client, monkeypatch):
    client, _, settings, _ = product_client
    monkeypatch.delenv("ASSISTANT_GPU_TELEMETRY", raising=False)
    before = json.loads(status_bytes(client, settings))

    class Fake:
        async def report(self):
            return {"telemetry": "nvml", "available": False, "reason": "timeout"}

    monkeypatch.setattr(gpu_telemetry, "telemetry_for", lambda app: Fake())
    monkeypatch.setenv("ASSISTANT_GPU_TELEMETRY", "1")
    after = json.loads(status_bytes(client, settings))
    assert after.pop("gpu") == {
        "telemetry": "nvml",
        "available": False,
        "reason": "timeout",
    }
    assert after == before


def test_flag_on_without_nvml_reports_not_configured_on_status(
    product_client,
    monkeypatch,
):
    client, _, settings, _ = product_client
    monkeypatch.setenv("ASSISTANT_GPU_TELEMETRY", "1")
    monkeypatch.delenv("ASSISTANT_GPU_TELEMETRY_NVML", raising=False)
    monkeypatch.delenv("ASSISTANT_VOICE_MANIFEST", raising=False)
    block = json.loads(status_bytes(client, settings))["gpu"]
    assert block["available"] is False and block["reason"] == "nvml_not_configured"
    assert block["measurement_lock"]["state"] in ("unknown", "free", "held", "stale")
    assert settings["tokens"][0] not in json.dumps(block)


def test_an_invalid_flag_value_fails_the_status_read(product_client, monkeypatch):
    client, _, settings, _ = product_client
    monkeypatch.setenv("ASSISTANT_GPU_TELEMETRY", "yes")
    with pytest.raises(RuntimeError, match="gpu_telemetry_flag_invalid"):
        client.get(PREFIX + "/status", headers=bearer(settings))
