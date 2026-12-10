"""Exercise the resident Qwen query worker owner with a protocol-speaking fake worker."""

import asyncio
import os
import signal
import sys
import time
from pathlib import Path

import pytest

from src.application.services.file_storage_policy import StoragePolicyError
from src.application.services.harness_index import (
    HarnessIndexService,
    HarnessRetrievalService,
)
from src.infrastructure import qwen_query_worker as module
from src.infrastructure.qwen_query import QwenQueryEmbedding, query_prefix
from src.infrastructure.qwen_query_worker import QwenQueryWorker

FAKE = Path(__file__).parent / "fixtures/fake_qwen_query_worker.py"
MODEL = "a" * 64


def make_worker(tmp_path, mode="ok", **options):
    """Bind an owner to the fake worker; plenty of memory unless a test says otherwise."""
    options.setdefault("memory", lambda: 64 * 1024**3)
    options.setdefault("request_seconds", 2.0)
    options.setdefault("start_seconds", 10.0)
    options.setdefault("idle_seconds", 0)
    return QwenQueryWorker(
        MODEL, argv=[sys.executable, str(FAKE), mode, MODEL, str(tmp_path)], **options
    )


def gone(pid, seconds=5.0):
    """Return True once pid no longer runs (absent or a zombie awaiting init)."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except (FileNotFoundError, ProcessLookupError):
            return True
        if state in {"Z", "X"}:
            return True
        time.sleep(0.02)
    return False


def worker_pids(tmp_path):
    return sorted(int(path.name.split("-")[1]) for path in tmp_path.glob("worker-*"))


@pytest.mark.asyncio
async def test_lazy_start_and_reuse_across_requests(tmp_path):
    worker = make_worker(tmp_path)
    assert worker.pid is None and worker_pids(tmp_path) == []
    count, vector = await worker.encode("abc")
    assert count == 3 and len(vector) == 1024
    assert abs(sum(value * value for value in vector) - 1) < 1e-5
    pid = worker.pid
    for text in ("de", "fghij"):
        assert (await worker.encode(text))[0] == len(text)
    assert worker.pid == pid and worker.starts == 1
    assert len(worker_pids(tmp_path)) == 1
    await worker.close()
    assert worker.pid is None and gone(pid)


@pytest.mark.asyncio
async def test_prewarm_starts_once_and_encode_reuses(tmp_path):
    worker = make_worker(tmp_path)
    assert await worker.prewarm() is True
    pid = worker.pid
    assert pid is not None and worker.starts == 1
    await worker.encode("abc")
    assert worker.pid == pid and worker.starts == 1
    await worker.close()
    assert gone(pid)
    assert await worker.prewarm() is False


@pytest.mark.asyncio
async def test_timeout_kills_group_then_next_request_restarts(tmp_path):
    worker = make_worker(tmp_path, "hang_once", request_seconds=0.3)
    started = time.monotonic()
    with pytest.raises(StoragePolicyError) as error:
        await worker.encode("abc")
    assert error.value.code == "retrieval_encoder_timeout"
    assert error.value.status_code == 503
    assert time.monotonic() - started < 5
    [first] = worker_pids(tmp_path)
    assert worker.pid is None and gone(first)
    count, _ = await worker.encode("abcd")
    assert count == 4 and worker.starts == 2
    assert len(worker_pids(tmp_path)) == 2
    await worker.close()


@pytest.mark.asyncio
async def test_crash_mid_request_fails_finitely_and_restarts(tmp_path):
    worker = make_worker(tmp_path, "crash_once")
    with pytest.raises(StoragePolicyError) as error:
        await worker.encode("abc")
    assert error.value.code == "retrieval_encoder_failed"
    [first] = worker_pids(tmp_path)
    assert gone(first) and worker.pid is None
    assert (await worker.encode("xy"))[0] == 2
    assert worker.starts == 2
    await worker.close()


@pytest.mark.asyncio
async def test_worker_exit_between_requests_restarts(tmp_path):
    worker = make_worker(tmp_path)
    await worker.encode("abc")
    pid = worker.pid
    os.killpg(pid, 9)
    await worker.process.wait()
    assert (await worker.encode("abcd"))[0] == 4
    assert worker.pid != pid and worker.starts == 2
    await worker.close()


async def wait_stopped(worker, seconds=5.0):
    """Wait until the owner has no worker; return whether that happened in time."""
    for _ in range(int(seconds / 0.05)):
        if worker.pid is None:
            return True
        await asyncio.sleep(0.05)
    return worker.pid is None


@pytest.mark.asyncio
async def test_idle_shutdown_counts_from_last_use_and_restarts_on_demand(tmp_path):
    loop = asyncio.get_running_loop()
    worker = make_worker(tmp_path, idle_seconds=0.6)
    await worker.encode("abc")
    first_use = loop.time()
    pid = worker.pid
    await asyncio.sleep(0.35)
    await worker.encode("abcd")
    # Past the deadline counted from the first use, before the one from the second use.
    await asyncio.sleep(max(0.0, first_use + 0.8 - loop.time()))
    assert worker.pid == pid and worker.starts == 1
    assert await wait_stopped(worker) and gone(pid)
    assert (await worker.encode("ab"))[0] == 2
    assert worker.starts == 2
    await worker.close()


@pytest.mark.asyncio
async def test_idle_timer_rechecks_use_after_waiting_for_a_request(tmp_path):
    loop = asyncio.get_running_loop()
    worker = make_worker(tmp_path, "slow", idle_seconds=0.5)
    await worker.encode("abc")
    pid = worker.pid
    await asyncio.sleep(0.3)
    # The timer expires while this 0.4 s request holds the lock; the request renews it.
    await worker.encode("abcd")
    finished = loop.time()
    await asyncio.sleep(max(0.0, finished + 0.2 - loop.time()))
    assert worker.pid == pid and worker.starts == 1
    assert await wait_stopped(worker) and gone(pid)
    await worker.close()


@pytest.mark.asyncio
async def test_close_kills_whole_group_including_grandchild(tmp_path):
    worker = make_worker(tmp_path, "grandchild")
    await worker.encode("abc")
    pid = worker.pid
    grandchild = int((tmp_path / "grandchild").read_text())
    assert not gone(grandchild, 0.1)
    await worker.close()
    assert gone(pid) and gone(grandchild)
    with pytest.raises(StoragePolicyError) as error:
        await worker.encode("abc")
    assert error.value.code == "retrieval_unavailable"
    assert worker_pids(tmp_path) == [pid]


@pytest.mark.asyncio
async def test_cancelled_request_kills_and_reaps_worker(tmp_path):
    worker = make_worker(tmp_path, "hang_once", request_seconds=30)
    task = asyncio.create_task(worker.encode("abc"))
    for _ in range(200):
        if (tmp_path / "requests").exists():
            break
        await asyncio.sleep(0.02)
    pid = worker.pid
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert worker.pid is None and gone(pid)
    assert not worker.lock.locked()
    assert (await worker.encode("ab"))[0] == 2
    await worker.close()


@pytest.mark.asyncio
async def test_cancelled_caller_during_start_leaves_start_running(tmp_path):
    worker = make_worker(tmp_path, "slow_ready")
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.1):
            await worker.encode("abc")
    assert not worker.lock.locked()
    count, _ = await worker.encode("abcd")
    assert count == 4 and worker.starts == 1
    assert len(worker_pids(tmp_path)) == 1
    await worker.close()


@pytest.mark.asyncio
async def test_close_during_start_kills_starting_worker(tmp_path):
    worker = make_worker(tmp_path, "never_ready")
    task = asyncio.create_task(worker.encode("abc"))
    for _ in range(200):
        if worker_pids(tmp_path):
            break
        await asyncio.sleep(0.02)
    [pid] = worker_pids(tmp_path)
    await worker.close()
    with pytest.raises(StoragePolicyError) as error:
        await task
    assert error.value.code == "retrieval_unavailable"
    assert worker.pid is None and gone(pid)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "code"),
    [
        # Over the reader limit: readline fails before any reply is parsed.
        ("oversize", "retrieval_encoder_failed"),
        ("wrong_id", "retrieval_encoding_invalid"),
        ("wrong_model", "retrieval_encoding_invalid"),
        ("nan", "retrieval_encoding_invalid"),
        ("not_unit", "retrieval_encoding_invalid"),
        ("bool_value", "retrieval_encoding_invalid"),
        ("short_vector", "retrieval_encoding_invalid"),
        ("count_zero", "retrieval_encoding_invalid"),
        ("count_over", "retrieval_encoding_invalid"),
        ("unknown_error", "retrieval_encoding_invalid"),
        ("extra_key", "retrieval_encoding_invalid"),
        ("non_json", "retrieval_encoding_invalid"),
    ],
)
async def test_invalid_replies_are_rejected_and_worker_killed(tmp_path, mode, code):
    worker = make_worker(tmp_path, mode)
    with pytest.raises(StoragePolicyError) as error:
        await worker.encode("abc")
    assert error.value.code == code
    assert error.value.status_code == 503
    [pid] = worker_pids(tmp_path)
    assert worker.pid is None and gone(pid)
    await worker.close()


@pytest.mark.asyncio
async def test_reply_without_newline_times_out_and_is_killed(tmp_path):
    worker = make_worker(tmp_path, "no_newline", request_seconds=0.3)
    with pytest.raises(StoragePolicyError) as error:
        await worker.encode("abc")
    assert error.value.code == "retrieval_encoder_timeout"
    [pid] = worker_pids(tmp_path)
    assert gone(pid)
    await worker.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "code"),
    [("limit", "ingestion_token_limit"), ("input_invalid", "retrieval_input_invalid")],
)
async def test_well_formed_refusal_keeps_worker(tmp_path, mode, code):
    worker = make_worker(tmp_path, mode)
    with pytest.raises(StoragePolicyError) as error:
        await worker.encode("abc")
    assert error.value.code == code
    assert error.value.status_code == 422
    pid = worker.pid
    with pytest.raises(StoragePolicyError):
        await worker.encode("abc")
    assert worker.pid == pid and worker.starts == 1
    await worker.close()


@pytest.mark.asyncio
async def test_oversize_request_is_refused_without_touching_worker(tmp_path):
    worker = make_worker(tmp_path)
    await worker.encode("abc")
    pid = worker.pid
    with pytest.raises(StoragePolicyError) as error:
        await worker.encode("\x01" * (module.MAX_REQUEST_BYTES // 2))
    assert error.value.code == "retrieval_input_invalid"
    assert worker.pid == pid
    await worker.close()


@pytest.mark.asyncio
async def test_concurrent_queries_are_serialized(tmp_path):
    worker = make_worker(tmp_path, "slow")
    started = time.monotonic()
    first, second = await asyncio.gather(worker.encode("abc"), worker.encode("abcde"))
    elapsed = time.monotonic() - started
    assert (first[0], second[0]) == (3, 5)
    assert worker.starts == 1 and elapsed >= 0.8
    lines = (tmp_path / "requests").read_text().split()
    stamps = [float(value) for value in lines[2::3]]
    assert stamps[1] - stamps[0] >= 0.39
    await worker.close()


@pytest.mark.asyncio
async def test_memory_preflight_refuses_without_spawning(tmp_path):
    worker = make_worker(tmp_path, memory=lambda: 1024**3)
    with pytest.raises(StoragePolicyError) as error:
        await worker.encode("abc")
    assert error.value.code == "retrieval_encoder_memory_unavailable"
    assert worker_pids(tmp_path) == [] and worker.pid is None
    assert await worker.prewarm() is False

    def unreadable():
        raise StoragePolicyError("ingestion_memory_preflight_failed", 503)

    worker.memory = unreadable
    with pytest.raises(StoragePolicyError) as error:
        await worker.encode("abc")
    assert error.value.code == "retrieval_encoder_memory_preflight_failed"
    worker.memory = lambda: 64 * 1024**3
    assert (await worker.encode("abc"))[0] == 3
    await worker.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["bad_identity", "start_error", "never_ready"])
async def test_start_failure_is_finite_and_backs_off(tmp_path, mode):
    worker = make_worker(tmp_path, mode, start_seconds=0.5, retry_seconds=60)
    with pytest.raises(StoragePolicyError) as error:
        await worker.encode("abc")
    assert error.value.code == "retrieval_encoder_unavailable"
    [pid] = worker_pids(tmp_path)
    assert gone(pid) and worker.pid is None
    with pytest.raises(StoragePolicyError) as error:
        await worker.encode("abc")
    assert error.value.code == "retrieval_encoder_unavailable"
    assert worker_pids(tmp_path) == [pid]
    worker.retry_seconds = 0
    with pytest.raises(StoragePolicyError):
        await worker.encode("abc")
    assert len(worker_pids(tmp_path)) == 2
    await worker.close()


@pytest.mark.asyncio
async def test_missing_runtime_is_finite(tmp_path, monkeypatch):
    worker = QwenQueryWorker(MODEL, memory=lambda: 64 * 1024**3, idle_seconds=0)
    monkeypatch.setattr(module.shutil, "which", lambda name: None)
    with pytest.raises(StoragePolicyError) as error:
        await worker.encode("abc")
    assert error.value.code == "retrieval_encoder_unavailable"
    await worker.close()


@pytest.mark.asyncio
async def test_query_embedding_sends_instructed_text_and_validates_first(tmp_path):
    worker = make_worker(tmp_path)
    embedding = QwenQueryEmbedding(MODEL, worker=worker)
    query = "  tài liệu\nnguyên bản  "
    vector = await embedding.encode(query)
    assert len(vector) == 1024
    count, expected = await worker.encode(query_prefix() + query)
    assert vector == expected and count == min(len(query_prefix() + query), 512)
    for bad in ("", "   ", "x" * 4097):
        with pytest.raises(StoragePolicyError) as error:
            await embedding.encode(bad)
        assert error.value.code == "retrieval_input_invalid"
    await embedding.close()
    assert worker.closed and worker.pid is None


@pytest.mark.asyncio
async def test_index_service_shares_one_query_encoder_and_closes_it(tmp_path):
    index = HarnessIndexService(
        None,
        str(tmp_path / "state"),
        selection={"collection": {"model_fingerprint": MODEL}},
    )
    index.vectors = object()
    first = HarnessRetrievalService(index)
    second = HarnessRetrievalService(index)
    assert first.encoder is second.encoder is index.query_encoder()
    assert first.encoder.worker.pid is None
    first.encoder.worker.argv = [
        sys.executable,
        str(FAKE),
        "ok",
        MODEL,
        str(tmp_path),
    ]
    first.encoder.worker.memory = lambda: 64 * 1024**3
    await first.encoder.encode("query")
    pid = first.encoder.worker.pid
    await index.close()
    assert first.encoder.worker.closed and gone(pid)


def record_killpg(monkeypatch):
    """Record every group SIGKILL the owner sends while still delivering it."""
    calls = []
    real = os.killpg

    def killpg(pid, sig):
        calls.append(pid)
        return real(pid, sig)

    monkeypatch.setattr(module.os, "killpg", killpg)
    return calls


@pytest.mark.asyncio
async def test_close_while_reaping_a_dead_worker_never_starts_another(tmp_path):
    worker = make_worker(tmp_path, idle_seconds=60)
    await worker.encode("abc")
    [first] = worker_pids(tmp_path)
    os.killpg(first, signal.SIGKILL)
    await worker.process.wait()
    task = asyncio.create_task(worker.encode("abcd"))
    # Run the request until it is suspended reaping the dead worker, then close.
    for _ in range(100):
        await asyncio.sleep(0)
        if worker.process is None:
            break
    assert worker.process is None and not task.done()
    await worker.close()
    with pytest.raises(StoragePolicyError) as error:
        await task
    assert error.value.code == "retrieval_unavailable"
    assert worker.pid is None and worker._idle is None and worker._starting is None
    assert worker_pids(tmp_path) == [first] and worker.starts == 1


@pytest.mark.asyncio
async def test_start_after_close_is_refused_without_spawning(tmp_path):
    worker = make_worker(tmp_path)
    await worker.close()
    with pytest.raises(StoragePolicyError) as error:
        await worker._start()
    assert error.value.code == "retrieval_unavailable"
    assert worker_pids(tmp_path) == [] and worker.pid is None


@pytest.mark.asyncio
async def test_close_during_request_signals_the_group_once(tmp_path, monkeypatch):
    calls = record_killpg(monkeypatch)
    worker = make_worker(tmp_path, "hang_once", request_seconds=30)
    task = asyncio.create_task(worker.encode("abc"))
    for _ in range(200):
        if (tmp_path / "requests").exists():
            break
        await asyncio.sleep(0.02)
    pid = worker.pid
    await worker.close()
    with pytest.raises(StoragePolicyError) as error:
        await task
    # The request saw EOF from the killed worker and reaped it again without a signal.
    assert error.value.code == "retrieval_encoder_failed"
    assert calls == [pid] and gone(pid)


@pytest.mark.asyncio
async def test_reaped_leader_remnants_are_killed_once(tmp_path, monkeypatch):
    worker = make_worker(tmp_path, "grandchild")
    await worker.encode("abc")
    child = worker.process
    grandchild = int((tmp_path / "grandchild").read_text())
    os.kill(child.pid, signal.SIGKILL)
    # wait() would block: the surviving grandchild still holds the stdout pipe.
    for _ in range(250):
        if child.returncode is not None:
            break
        await asyncio.sleep(0.02)
    assert child.returncode is not None and not gone(grandchild, 0.1)
    calls = record_killpg(monkeypatch)
    assert (await worker.encode("abcd"))[0] == 4
    assert gone(grandchild) and calls == [child.pid]
    await worker._kill(child, "exited")
    assert calls == [child.pid]
    await worker.close()


@pytest.mark.asyncio
async def test_reaped_leader_whose_pid_is_reused_is_not_signalled(
    tmp_path, monkeypatch
):
    worker = make_worker(tmp_path)
    await worker.encode("abc")
    child = worker.process
    os.kill(child.pid, signal.SIGKILL)
    await child.wait()
    real_kill = os.kill

    def kill(pid, sig):
        # Pretend an unrelated process now owns the dead leader's pid.
        if pid == child.pid and sig == 0:
            return None
        return real_kill(pid, sig)

    monkeypatch.setattr(module.os, "kill", kill)
    calls = record_killpg(monkeypatch)
    assert (await worker.encode("abcd"))[0] == 4
    assert child.pid not in calls and worker.starts == 2
    monkeypatch.setattr(module.os, "kill", real_kill)
    await worker.close()


def test_host_memory_admission_covers_the_worker_cap():
    from scripts import qwen_query_worker as script

    assert module.WORKER_MEMORY_BYTES == script.MEMORY_BYTES
    assert module.MIN_AVAILABLE_MEMORY_BYTES >= script.MEMORY_BYTES + 512 * 1024**2


def test_settings_parsing():
    assert module.idle_seconds_setting({}) == module.IDLE_SECONDS
    assert module.idle_seconds_setting({module.IDLE_ENV: "0"}) == 0
    assert module.idle_seconds_setting({module.IDLE_ENV: "120"}) == 120
    for bad in ("-1", "nan", "x", "1e9"):
        assert (
            module.idle_seconds_setting({module.IDLE_ENV: bad}) == module.IDLE_SECONDS
        )
    assert module.prewarm_enabled({}) is True
    assert module.prewarm_enabled({module.PREWARM_ENV: "0"}) is False
    assert module.prewarm_enabled({module.PREWARM_ENV: "1"}) is True


def test_worker_environment_is_credential_free(monkeypatch):
    monkeypatch.setenv("VAULT_TOKEN", "private-vault")
    monkeypatch.setenv("ASSISTANT_RAG_PASSIVE", "1")
    env = module.worker_environment()
    assert "VAULT_TOKEN" not in env and not any(
        key.startswith("ASSISTANT_") for key in env
    )
    assert env["CUDA_VISIBLE_DEVICES"] == "" and env["HF_HUB_OFFLINE"] == "1"
    assert env["QWEN_INGESTION_PARENT_PID"] == str(os.getpid())


class RecordingQueryEmbedding:
    """Stand in for the resident encoder inside the harness lifespan."""

    created = []

    def __init__(self, model):
        self.model = model
        self.prewarmed = 0
        self.closed = False
        RecordingQueryEmbedding.created.append(self)

    async def prewarm(self):
        self.prewarmed += 1
        return True

    async def close(self):
        self.closed = True


def rag_client(tmp_path, monkeypatch, *, base=None, encoder=RecordingQueryEmbedding):
    """Compose the harness with a ready fake RAG deployment and a stand-in query encoder."""
    from uuid import uuid4

    from src.application.services import harness_index
    from src.infrastructure.rag_deployment import RagReadiness
    from tests import test_agent_create_tools
    from tests.test_agent_create_tools import agent_client, answer

    class Vectors:
        async def close(self):
            pass

    class Deployment:
        selection = {"collection": {"model_fingerprint": MODEL}}
        encoder = object()
        vectors = Vectors()

        async def shutdown(self):
            pass

    namespace = uuid4()
    monkeypatch.setattr(
        "apps.harness.main.create_harness_rag",
        lambda artifacts, history_dir: (
            Deployment(),
            RagReadiness(True, (), namespace),
        ),
    )
    monkeypatch.setattr(harness_index, "QwenQueryEmbedding", encoder)
    if base is not None:
        monkeypatch.setattr(test_agent_create_tools, "FastAPI", lambda: base)
    RecordingQueryEmbedding.created.clear()
    client, _ = agent_client(
        tmp_path, monkeypatch, [answer("Xong.")], documents=False, image=False
    )
    return client


def test_lifespan_prewarms_ready_rag_and_closes_worker(
    auth_settings, tmp_path, monkeypatch
):
    monkeypatch.delenv(module.PREWARM_ENV, raising=False)
    client = rag_client(tmp_path, monkeypatch)
    with client:
        assert client.app.state.retrieval_service is not None
        for _ in range(200):
            if RecordingQueryEmbedding.created and (
                RecordingQueryEmbedding.created[0].prewarmed
            ):
                break
            time.sleep(0.01)
    [encoder] = RecordingQueryEmbedding.created
    assert encoder.model == MODEL and encoder.prewarmed == 1 and encoder.closed


def test_lifespan_prewarm_can_be_switched_off(auth_settings, tmp_path, monkeypatch):
    monkeypatch.setenv(module.PREWARM_ENV, "0")
    client = rag_client(tmp_path, monkeypatch)
    with client:
        assert client.app.state.retrieval_service is not None
    [encoder] = RecordingQueryEmbedding.created
    assert encoder.prewarmed == 0 and encoder.closed


def base_with_retrieval(encoder, services):
    """Mimic the base API lifespan owning a RetrievalService (ASSISTANT_RETRIEVAL_ENABLED=1)."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from fastapi import FastAPI

    from apps.api.services.retrieval import RetrievalService

    @asynccontextmanager
    async def lifespan(app):
        ingestion = SimpleNamespace(
            files=None, journal=None, vectors=None, model=encoder.model
        )
        service = RetrievalService(ingestion, encoder=encoder)
        services.append(service)
        app.state.retrieval_service = service
        try:
            yield
        finally:
            # As apps/api/storage/lifecycle.py: only what is still on app.state is shut down.
            if app.state.retrieval_service is not None:
                await app.state.retrieval_service.shutdown()
                app.state.retrieval_service = None

    return FastAPI(lifespan=lifespan)


def fake_query_embedding(directory, model=MODEL):
    worker = QwenQueryWorker(
        model,
        argv=[sys.executable, str(FAKE), "ok", model, str(directory)],
        memory=lambda: 64 * 1024**3,
        idle_seconds=0,
    )
    return QwenQueryEmbedding(model, worker=worker)


def test_lifespan_serves_base_retrieval_from_the_one_harness_worker(
    auth_settings, tmp_path, monkeypatch
):
    monkeypatch.delenv(module.PREWARM_ENV, raising=False)
    workers = tmp_path / "workers"
    workers.mkdir()
    own = fake_query_embedding(workers)
    services = []
    client = rag_client(
        tmp_path,
        monkeypatch,
        base=base_with_retrieval(own, services),
        encoder=lambda model: fake_query_embedding(workers, model),
    )
    with client:
        [base_retrieval] = services
        shared = client.app.state.index_service.query_encoder()
        assert base_retrieval.encoder is shared and own.worker.closed
        client.portal.call(base_retrieval.encoder.encode, "query")
        client.portal.call(client.app.state.retrieval_service.encoder.encode, "q")
        [pid] = worker_pids(workers)
        assert shared.worker.pid == pid
    assert base_retrieval.closing and shared.worker.closed
    assert shared.worker.pid is None and gone(pid)
    assert worker_pids(workers) == [pid]


def test_lifespan_hands_back_a_base_retrieval_with_another_model(
    auth_settings, tmp_path, monkeypatch
):
    monkeypatch.setenv(module.PREWARM_ENV, "0")
    workers = tmp_path / "workers"
    workers.mkdir()
    other = fake_query_embedding(workers, "b" * 64)
    services = []
    client = rag_client(
        tmp_path,
        monkeypatch,
        base=base_with_retrieval(other, services),
        encoder=lambda model: fake_query_embedding(workers, model),
    )
    with client:
        [base_retrieval] = services
        assert base_retrieval.encoder is other and not other.worker.closed
        client.portal.call(base_retrieval.encoder.encode, "query")
        pid = other.worker.pid
        assert pid is not None
    # The base lifespan shut its own service down, which killed its worker.
    assert base_retrieval.closing and other.worker.closed
    assert other.worker.pid is None and gone(pid)
