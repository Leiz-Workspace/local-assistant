"""ADR-224 §9: reranker model/device selection and the GPU-leased worker, with a fake worker."""

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest

from src.application.services import retrieval_rerank as rr
from src.application.services.file_storage_policy import StoragePolicyError
from src.infrastructure import rag_rerank as module
from src.infrastructure.rag_rerank import LeasedReranker, RerankWorker

FAKE = Path(__file__).parent / "fixtures/fake_rag_rerank_worker.py"
ARM = module.model_profile("llama-nemotron-rerank-1b-v2")
ARM_SHA = module.profile_identity(ARM)[0]
DOCS = ["alpha beta", "gamma", "beta alpha gamma"]


class Admission:
    """A GPU admission with short leases only; ``free`` False refuses like voice residency."""

    def __init__(self, free=True, fail=False):
        self.free, self.fail = free, fail
        self.short = None
        self.taken = self.released = 0
        self.holders = []

    def try_lease(self, kind="short", *, holder=None):
        assert kind == "short"
        if self.fail:
            raise RuntimeError("boom")
        if not self.free or self.short is not None:
            return None
        self.short = object()
        self.taken += 1
        self.holders.append(holder)
        return self.short

    def release_lease(self, lease):
        assert lease is self.short
        self.short = None
        self.released += 1
        return True


def gpu_worker(tmp_path, mode="ok", **options):
    options.setdefault("memory", lambda: 64 * 1024**3)
    options.setdefault("request_seconds", 2.0)
    options.setdefault("start_seconds", 10.0)
    options.setdefault("idle_seconds", 0)
    return RerankWorker(
        argv=[sys.executable, str(FAKE), mode, ARM_SHA, str(tmp_path)],
        profile=ARM,
        device="cuda",
        gpu_index=0,
        **options,
    )


def cpu_worker(tmp_path, mode="ok"):
    state = tmp_path / "cpu"
    state.mkdir(exist_ok=True)
    return RerankWorker(
        argv=[sys.executable, str(FAKE), mode, ARM_SHA, str(state)],
        profile=ARM,
        memory=lambda: 64 * 1024**3,
        idle_seconds=0,
    )


def records(tmp_path):
    return [json.loads(path.read_text()) for path in sorted(tmp_path.glob("worker-*"))]


async def wait_for(predicate, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return False


# Settings.


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, "qwen3-reranker-0.6b"),
        ("", "qwen3-reranker-0.6b"),
        ("qwen3-vl-reranker-2b", "qwen3-vl-reranker-2b"),
        ("llama-nemotron-rerank-1b-v2", "llama-nemotron-rerank-1b-v2"),
        ("nemotron-3.5-rerank-1b", "nemotron-3.5-rerank-1b"),
        ("bge-reranker-v2-m3", None),
        ("../configs/x", None),
    ],
)
def test_model_setting(value, expected):
    environ = {} if value is None else {module.MODEL_ENV: value}
    assert module.model_setting(environ) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, "cpu"), ("cpu", "cpu"), ("gpu-lease", "gpu-lease"), ("gpu", "cpu")],
)
def test_device_setting(value, expected):
    environ = {} if value is None else {module.DEVICE_ENV: value}
    assert module.device_setting(environ) == expected


@pytest.mark.parametrize(
    ("value", "expected"), [(None, "none"), ("cpu", "cpu"), ("dense", "none")]
)
def test_gpu_fallback_setting(value, expected):
    environ = {} if value is None else {module.GPU_FALLBACK_ENV: value}
    assert module.gpu_fallback_setting(environ) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, 30.0), ("5", 5.0), ("0", 30.0), ("601", 30.0), ("x", 30.0)],
)
def test_gpu_idle_setting(value, expected):
    environ = {} if value is None else {module.GPU_IDLE_ENV: value}
    assert module.gpu_idle_setting(environ) == expected


def test_every_model_has_a_profile_and_a_locked_worker_per_device():
    assert module.RERANK_MODELS[module.DEFAULT_MODEL] == (
        "configs/reranker-stage-a-qwen3-0.6b.json"
    )
    for model, relative in module.RERANK_MODELS.items():
        path = module.model_profile(model)
        runtime, memory, devices = module.profile_runtime(path)
        for device in devices:
            script = module.WORKERS[(runtime, device)]
            assert script.is_file() and Path(str(script) + ".lock").is_file()
        assert (
            relative == f"configs/reranker-{json.loads(path.read_text())['id']}.json"
            or (model == module.DEFAULT_MODEL)
        )
    # The default profile keeps the ADR-224 address-space cap and the CPU only.
    assert module.profile_runtime() == (
        "transformers-4.57",
        module.WORKER_MEMORY_BYTES,
        ("cpu",),
    )


def test_cuda_environment_names_one_device_and_the_cap():
    env = module.worker_environment(
        2, profile="/p.json", device="cuda", gpu_index=0, memory_bytes=7 * 1024**3
    )
    assert env["CUDA_VISIBLE_DEVICES"] == "0" and env["RAG_RERANK_DEVICE"] == "cuda"
    assert env["RAG_RERANK_MEMORY_BYTES"] == str(7 * 1024**3)
    cpu = module.worker_environment(2)
    assert cpu["CUDA_VISIBLE_DEVICES"] == "" and "RAG_RERANK_DEVICE" not in cpu
    for kwargs in (
        dict(device="cuda"),
        dict(device="cpu", gpu_index=0),
        dict(device="rocm"),
    ):
        with pytest.raises(ValueError):
            module.worker_environment(2, **kwargs)


def test_worker_device_must_be_allowed_by_the_profile():
    with pytest.raises(ValueError, match="reranker_device_unavailable"):
        RerankWorker(device="cuda", gpu_index=0)
    with pytest.raises(ValueError, match="reranker_device_unavailable"):
        RerankWorker(profile=ARM, device="cuda")
    worker = RerankWorker(profile=ARM, device="cuda", gpu_index=0)
    assert worker.worker.name == "rag_reranker_worker_cuda.py"
    assert worker.memory_bytes == 7 * 1024**3
    assert worker.min_available_bytes == 7 * 1024**3 + 512 * 1024**2
    tf5 = RerankWorker(profile=module.model_profile("nemotron-3.5-rerank-1b"))
    assert tf5.worker.name == "rag_reranker_worker_tf5.py"


def test_build_reranker_default_is_the_adr224_worker():
    reranker = module.build_reranker({})
    assert isinstance(reranker, RerankWorker)
    # The same construction as before ADR-224 §9: no profile override, CPU, 5 GiB.
    assert reranker.profile is None and reranker.device == "cpu"
    assert reranker.worker == module.WORKER
    assert reranker.min_available_bytes == module.MIN_AVAILABLE_MEMORY_BYTES


def test_build_reranker_selects_arms_and_fails_closed():
    arm = module.build_reranker({module.MODEL_ENV: "qwen3-vl-reranker-2b"})
    assert isinstance(arm, RerankWorker) and arm.kind == "qwen3_vl_yes_no"
    assert module.build_reranker({module.MODEL_ENV: "unknown"}) is None
    leased = module.build_reranker(
        {
            module.MODEL_ENV: "llama-nemotron-rerank-1b-v2",
            module.DEVICE_ENV: "gpu-lease",
        },
        coordinator=Admission(),
    )
    assert isinstance(leased, LeasedReranker) and leased.cpu is None
    with_cpu = module.build_reranker(
        {
            module.MODEL_ENV: "llama-nemotron-rerank-1b-v2",
            module.DEVICE_ENV: "gpu-lease",
            module.GPU_FALLBACK_ENV: "cpu",
        }
    )
    assert with_cpu.cpu is not None and with_cpu.cpu.device == "cpu"
    # The default Qwen3-Reranker-0.6B profile is CPU only, pinned byte-identical.
    assert module.build_reranker({module.DEVICE_ENV: "gpu-lease"}) is None


# The leased GPU worker (ADR-224 §9.3, §9.5: a query never waits for a CUDA start).


async def roomy_gpu():
    return [(0, 65536)]


def leased(tmp_path, admission, mode="ok", *, worker=None, **options):
    options.setdefault("gpu_probe", roomy_gpu)
    return LeasedReranker(
        ARM,
        admission,
        gpu_worker=gpu_worker(tmp_path, mode) if worker is None else worker,
        **options,
    )


async def cold(reranker, code="rerank_gpu_starting"):
    """One batch without a resident worker: the neutral code, then wait for the start."""
    with pytest.raises(StoragePolicyError) as error:
        await reranker.score("alpha", DOCS)
    assert error.value.code == code
    warming = reranker._warming
    if warming is not None:
        await asyncio.wait([warming])


async def warm(reranker):
    await cold(reranker)
    assert reranker.gpu.resident


@pytest.mark.asyncio
async def test_lease_is_held_while_the_gpu_worker_lives_and_returned_at_idle(tmp_path):
    admission = Admission()
    reranker = leased(
        tmp_path, admission, worker=gpu_worker(tmp_path, idle_seconds=1.5)
    )
    await warm(reranker)
    assert admission.taken == 1 and reranker.lease is admission.short
    assert admission.holders == ["rag_rerank"]
    scores, tokens = await reranker.score_with_tokens("alpha beta", DOCS)
    assert scores == [pytest.approx(2 / 3), 0.0, pytest.approx(2 / 3)]
    [env] = records(tmp_path)
    assert env["CUDA_VISIBLE_DEVICES"] == "0" and env["RAG_RERANK_DEVICE"] == "cuda"
    assert env["RAG_RERANK_MEMORY_BYTES"] == str(7 * 1024**3)
    # A second batch reuses the worker and the lease.
    await reranker.score("gamma", DOCS)
    assert admission.taken == 1
    pid = reranker.pid
    # The pid clears before the killed worker is reaped; the lease returns only after that.
    assert await wait_for(lambda: admission.released == 1, seconds=15.0)
    assert reranker.pid is None and admission.short is None and reranker.lease is None
    # The worker scored, so no cooldown: the next batch begins a new start and lease.
    await warm(reranker)
    assert admission.taken == 2 and reranker.pid != pid and reranker.cooldowns == 0
    await reranker.close()
    assert admission.released == 2 and admission.short is None


@pytest.mark.asyncio
async def test_cold_start_slower_than_the_hook_budget_is_neutral(tmp_path):
    """Review 2026-12-18: a cold CUDA start never turns into rerank_timeout faults."""
    admission = Admission()
    reranker = leased(
        tmp_path,
        admission,
        worker=gpu_worker(tmp_path, "slow_ready", idle_seconds=0.5),
    )
    hits = [{"chunk_id": str(i), "text": text} for i, text in enumerate(DOCS)]
    breaker = rr.RerankBreaker(faults=1)
    started = time.monotonic()
    ranked, outcome = await rr.rerank_hits(
        reranker, "alpha", hits, seconds=0.2, breaker=breaker
    )
    assert outcome == "rerank_gpu_starting" and ranked == hits
    assert time.monotonic() - started < 0.2
    assert not breaker.open() and admission.short is not None
    # Queries during the start are neutral too (busy or starting), never a fault.
    for _ in range(3):
        _, outcome = await rr.rerank_hits(
            reranker, "alpha", hits, seconds=0.2, breaker=breaker
        )
        assert outcome in ("rerank_busy", "rerank_gpu_starting")
    assert not breaker.open() and admission.taken == 1
    await asyncio.wait([reranker._warming])
    _, outcome = await rr.rerank_hits(
        reranker, "alpha", hits, seconds=2.0, breaker=breaker
    )
    assert outcome == "reranked"
    # The lease goes back at idle.
    assert await wait_for(lambda: admission.short is None, seconds=10.0)
    assert admission.released == 1
    await reranker.close()


@pytest.mark.asyncio
async def test_a_worker_that_scored_nothing_starts_a_cooldown(tmp_path):
    """Queries sparser than the idle period stop taking the lease for nothing."""
    admission = Admission()
    reranker = leased(
        tmp_path,
        admission,
        worker=gpu_worker(tmp_path, idle_seconds=0.3),
        cooldown_seconds=0.8,
    )
    await warm(reranker)
    assert await wait_for(lambda: admission.short is None)
    assert reranker.cooldowns == 1
    hits = [{"chunk_id": str(i), "text": text} for i, text in enumerate(DOCS)]
    breaker = rr.RerankBreaker(faults=1)
    _, outcome = await rr.rerank_hits(reranker, "alpha", hits, breaker=breaker)
    assert outcome == "rerank_gpu_cooldown" and not breaker.open()
    assert admission.taken == 1 and len(records(tmp_path)) == 1
    await asyncio.sleep(0.9)
    await warm(reranker)
    assert admission.taken == 2
    await reranker.close()
    assert admission.short is None


@pytest.mark.asyncio
async def test_refused_lease_keeps_the_dense_order_without_spawning(tmp_path):
    admission = Admission(free=False)
    reranker = leased(tmp_path, admission)
    with pytest.raises(StoragePolicyError) as error:
        await reranker.score("alpha", DOCS)
    assert error.value.code == "rerank_gpu_unavailable"
    assert records(tmp_path) == [] and reranker.refusals == 1
    hits = [{"chunk_id": str(i), "text": text} for i, text in enumerate(DOCS)]
    breaker = rr.RerankBreaker(faults=1)
    ranked, outcome = await rr.rerank_hits(reranker, "alpha", hits, breaker=breaker)
    assert outcome == "rerank_gpu_unavailable" and ranked == hits
    # A refused lease is neutral: the breaker stays closed.
    assert not breaker.open()
    # No start backoff either: the lease is asked for again on the next batch.
    admission.free = True
    await warm(reranker)
    assert len(await reranker.score("alpha", DOCS)) == 3
    await reranker.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("probe", ["short", "empty", "raises"])
async def test_too_little_free_vram_returns_the_lease_without_spawning(tmp_path, probe):
    async def gpu_probe():
        if probe == "raises":
            raise OSError("nvidia-smi")
        return [] if probe == "empty" else [(0, 1000), (1, 65536)]

    admission = Admission()
    reranker = leased(tmp_path, admission, gpu_probe=gpu_probe)
    await cold(reranker)
    assert records(tmp_path) == [] and reranker.refusals == 1
    assert admission.taken == 1 and admission.short is None
    # Neutral: the next batch reports no fault and tries again.
    await cold(reranker)
    assert admission.taken == 2 and reranker.refusals == 2
    await reranker.close()


def test_min_free_vram_is_the_pinned_weights_plus_the_margin():
    weights = 2471649792
    assert module.profile_min_free_vram_mib(ARM) == (
        -(-weights // 1024**2) + module.GPU_VRAM_MARGIN_MIB
    )
    for model in ("qwen3-vl-reranker-2b", "nemotron-3.5-rerank-1b"):
        assert module.profile_min_free_vram_mib(module.model_profile(model)) > 4096


@pytest.mark.asyncio
@pytest.mark.parametrize("coordinator", [None, Admission(fail=True)])
async def test_missing_or_failing_admission_is_a_refusal(tmp_path, coordinator):
    reranker = leased(tmp_path, coordinator)
    with pytest.raises(StoragePolicyError) as error:
        await reranker.score("alpha", DOCS)
    assert error.value.code == "rerank_gpu_unavailable"
    assert records(tmp_path) == []
    await reranker.close()


@pytest.mark.asyncio
async def test_admission_is_read_lazily(tmp_path):
    holder = {"admission": None}
    reranker = leased(tmp_path, lambda: holder["admission"])
    with pytest.raises(StoragePolicyError):
        await reranker.score("alpha", DOCS)
    holder["admission"] = Admission()
    await warm(reranker)
    assert len(await reranker.score("alpha", DOCS)) == 3
    await reranker.close()
    assert holder["admission"].short is None


@pytest.mark.asyncio
async def test_cpu_fallback_scores_when_the_lease_is_refused(tmp_path):
    admission = Admission(free=False)
    reranker = leased(tmp_path, admission, cpu_worker=cpu_worker(tmp_path))
    assert len(await reranker.score("alpha", DOCS)) == 3
    assert records(tmp_path) == []
    [env] = records(tmp_path / "cpu")
    assert env["CUDA_VISIBLE_DEVICES"] == "" and env["RAG_RERANK_DEVICE"] is None
    assert admission.taken == 0
    await reranker.close()


@pytest.mark.asyncio
async def test_cpu_fallback_scores_while_the_gpu_worker_starts(tmp_path):
    admission = Admission()
    reranker = leased(
        tmp_path,
        admission,
        worker=gpu_worker(tmp_path, "slow_ready"),
        cpu_worker=cpu_worker(tmp_path),
    )
    assert len(await reranker.score("alpha", DOCS)) == 3
    assert reranker.warming and admission.taken == 1
    # The GPU start does not make the CPU fallback look busy.
    assert not reranker.busy
    await asyncio.wait([reranker._warming])
    gpu_requests = tmp_path / "requests"
    assert len(await reranker.score("alpha", DOCS)) == 3
    assert gpu_requests.exists()
    await reranker.close()
    assert admission.short is None


@pytest.mark.asyncio
async def test_timeout_kills_the_gpu_worker_and_returns_the_lease(tmp_path):
    admission = Admission()
    reranker = leased(
        tmp_path,
        admission,
        worker=gpu_worker(tmp_path, "hang_once", request_seconds=0.3),
    )
    await warm(reranker)
    with pytest.raises(StoragePolicyError) as error:
        await reranker.score("alpha", DOCS)
    assert error.value.code == "rerank_timeout"
    assert admission.short is None and admission.released == 1
    # The worker that timed out scored nothing: the cooldown applies.
    await cold(reranker, "rerank_gpu_cooldown")
    await reranker.close()
    assert admission.short is None


@pytest.mark.asyncio
async def test_cancelled_batch_kills_the_worker_and_returns_the_lease(tmp_path):
    admission = Admission()
    reranker = leased(
        tmp_path,
        admission,
        worker=gpu_worker(tmp_path, "hang_once", request_seconds=30),
    )
    await warm(reranker)
    task = asyncio.create_task(reranker.score("alpha", DOCS))
    assert await wait_for(lambda: (tmp_path / "requests").exists())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert admission.short is None and reranker.pid is None
    await reranker.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["start_error", "bad_device", "bad_identity"])
async def test_failed_gpu_start_returns_the_lease_and_is_reported_once(tmp_path, mode):
    admission = Admission()
    reranker = leased(tmp_path, admission, mode)
    await cold(reranker)
    assert admission.taken == 1 and admission.short is None
    hits = [{"chunk_id": str(i), "text": text} for i, text in enumerate(DOCS)]
    breaker = rr.RerankBreaker(faults=2)
    # The failed background start is a fault of the next query; the retry window another.
    _, outcome = await rr.rerank_hits(reranker, "alpha", hits, breaker=breaker)
    assert outcome == "rerank_unavailable" and not breaker.open()
    _, outcome = await rr.rerank_hits(reranker, "alpha", hits, breaker=breaker)
    assert outcome == "rerank_unavailable" and breaker.open()
    assert admission.taken == 1
    await reranker.close()


@pytest.mark.asyncio
async def test_spawn_failure_before_a_process_returns_the_lease(tmp_path):
    admission = Admission()
    worker = gpu_worker(tmp_path)
    worker.argv = [str(tmp_path / "missing-binary")]
    reranker = leased(tmp_path, admission, worker=worker)
    await cold(reranker)
    assert admission.taken == 1 and admission.short is None
    with pytest.raises(StoragePolicyError) as error:
        await reranker.score("alpha", DOCS)
    assert error.value.code == "rerank_unavailable"
    await reranker.close()


@pytest.mark.asyncio
async def test_slow_spawn_failure_after_a_cancelled_caller_returns_the_lease(
    tmp_path, monkeypatch
):
    """Review 2026-12-18: no stop is reported when no process exists; the lease still returns."""
    admission = Admission()
    reranker = leased(tmp_path, admission)

    async def slow_fail(*args, **kwargs):
        await asyncio.sleep(0.3)
        raise OSError("exec failed")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", slow_fail)
    # A caller of the GPU worker itself (start=True), cancelled while it spawns.
    task = asyncio.create_task(reranker.gpu.score("alpha", DOCS))
    await asyncio.sleep(0.1)
    assert admission.short is not None
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await wait_for(lambda: admission.short is None, seconds=3.0)
    assert admission.taken == 1 and admission.released == 1
    await reranker.close()


@pytest.mark.asyncio
async def test_start_failed_hook_runs_once_without_a_process(tmp_path, monkeypatch):
    calls = []
    worker = gpu_worker(tmp_path, retry_seconds=0)
    worker.on_start_failed = lambda: calls.append(worker.process)

    async def fail(*args, **kwargs):
        raise OSError("exec failed")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fail)
    with pytest.raises(StoragePolicyError):
        await worker.score("alpha", DOCS)
    assert calls == [None]
    monkeypatch.undo()
    # A ready start never calls it.
    assert len(await worker.score("alpha", DOCS)) == 3
    await worker.close()
    assert calls == [None]


@pytest.mark.asyncio
async def test_memory_preflight_refusal_takes_no_lease(tmp_path):
    admission = Admission()
    reranker = leased(
        tmp_path, admission, worker=gpu_worker(tmp_path, memory=lambda: 1024**3)
    )
    with pytest.raises(StoragePolicyError) as error:
        await reranker.score("alpha", DOCS)
    assert error.value.code == "rerank_memory_unavailable"
    assert admission.taken == 0 and records(tmp_path) == []
    await reranker.close()


@pytest.mark.asyncio
async def test_retiring_gpu_worker_is_not_restarted_and_returns_the_lease(tmp_path):
    admission = Admission()
    reranker = leased(tmp_path, admission, "retire_once")
    await warm(reranker)
    assert len(await reranker.score("alpha", DOCS)) == 3
    await asyncio.sleep(0.1)
    assert reranker.pid is None and reranker.gpu.starts == 1
    assert reranker.gpu._starting is None or reranker.gpu._starting.done()
    assert admission.short is None and admission.released == 1
    # It scored before it retired: no cooldown, a new start on the next batch.
    await warm(reranker)
    assert len(await reranker.score("alpha", DOCS)) == 3
    assert admission.taken == 2
    await reranker.close()


@pytest.mark.asyncio
async def test_busy_reflects_the_gpu_batch_and_close_refuses(tmp_path):
    admission = Admission()
    reranker = leased(tmp_path, admission, "slow")
    await warm(reranker)
    task = asyncio.create_task(reranker.score("alpha", DOCS))
    assert await wait_for(lambda: reranker.busy)
    await task
    assert not reranker.busy
    assert await reranker.prewarm() is False and admission.taken == 1
    await reranker.close()
    assert admission.short is None
    with pytest.raises(StoragePolicyError) as error:
        await reranker.score("alpha", DOCS)
    assert error.value.code == "rerank_unavailable"


@pytest.mark.asyncio
async def test_close_during_a_background_start_returns_the_lease(tmp_path):
    admission = Admission()
    reranker = leased(tmp_path, admission, "never_ready")
    with pytest.raises(StoragePolicyError):
        await reranker.score("alpha", DOCS)
    assert await wait_for(lambda: reranker.pid is not None)
    pid = reranker.pid
    await reranker.close()
    assert admission.short is None and admission.released == 1
    assert reranker.pid is None and not reranker.warming
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_index_service_builds_the_selected_reranker(monkeypatch):
    from src.application.services.harness_index import HarnessIndexService

    service = HarnessIndexService.__new__(HarnessIndexService)
    service._reranker = None
    monkeypatch.delenv("ASSISTANT_RAG_RERANK", raising=False)
    calls = []
    monkeypatch.setattr(
        module, "build_reranker", lambda **kwargs: calls.append(kwargs) or "built"
    )
    assert service.reranker() is None and calls == []
    monkeypatch.setenv("ASSISTANT_RAG_RERANK", "1")
    assert service.reranker() == "built"
    admission = Admission()
    service.gpu_coordinator = admission
    assert calls[0]["coordinator"]() is admission
