"""Exercise the resident Stage A rerank worker owner (ADR-224) with a protocol-speaking fake."""

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest

from src.application.services.file_storage_policy import StoragePolicyError
from src.infrastructure import rag_rerank as module
from src.infrastructure.rag_rerank import RerankWorker

FAKE = Path(__file__).parent / "fixtures/fake_rag_rerank_worker.py"
SHA = module.profile_identity()[0]
DOCS = ["alpha beta", "gamma", "beta alpha gamma"]


def make_worker(tmp_path, mode="ok", **options):
    """Bind an owner to the fake worker; plenty of memory unless a test says otherwise."""
    options.setdefault("memory", lambda: 64 * 1024**3)
    options.setdefault("request_seconds", 2.0)
    options.setdefault("start_seconds", 10.0)
    options.setdefault("idle_seconds", 0)
    return RerankWorker(
        argv=[sys.executable, str(FAKE), mode, SHA, str(tmp_path)], **options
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


def test_committed_profile_is_pinned_and_bounded():
    profile = json.loads(module.PROFILE.read_text())
    assert profile["kind"] == "qwen3_yes_no"
    assert profile["repository"] == "Qwen/Qwen3-Reranker-0.6B"
    assert profile["revision"] == "e61197ed45024b0ed8a2d74b80b4d909f1255473"
    assert profile["max_pair_tokens"] == 1536
    assert profile["max_candidates"] == module.MAX_DOCUMENTS == 12
    assert profile["scoring"] == "softmax_no_yes_last_token"
    assert profile["class_token_ids"] == {"no": 2152, "yes": 9693}
    names = [artifact["local"] for artifact in profile["artifacts"]]
    assert "model.safetensors" in names
    assert not any(name.endswith((".bin", ".pt", ".pth", ".pkl")) for name in names)
    sha, tokens, threads, kind, candidates = module.profile_identity()
    assert len(sha) == 64 and tokens == 1536 and threads == profile["threads"]
    assert kind == "qwen3_yes_no" and threads <= 4 and candidates == 12


def test_committed_profile_matches_the_d27_pins():
    """The same bytes the D27 evaluation verified (configs/reranker-qwen-batch4-evaluation)."""
    profile = json.loads(module.PROFILE.read_text())
    d27 = json.loads(
        (module.ROOT / "configs/reranker-qwen-batch4-evaluation.json").read_text()
    )
    assert profile["revision"] == d27["revision"]
    assert profile["directory"] == "models/embedding/" + d27["id"]
    assert profile["class_token_ids"] == d27["class_token_ids"]
    assert {(a["local"], a["bytes"], a["sha256"]) for a in profile["artifacts"]} == {
        (a["local"], a["bytes"], a["sha256"]) for a in d27["artifacts"]
    }


def test_host_memory_admission_covers_the_worker_cap():
    from scripts import rag_reranker_worker

    assert module.WORKER_MEMORY_BYTES == rag_reranker_worker.MEMORY_BYTES
    assert 4 * 1024**3 <= module.WORKER_MEMORY_BYTES <= 6 * 1024**3
    assert module.MIN_AVAILABLE_MEMORY_BYTES > module.WORKER_MEMORY_BYTES
    assert module.MAX_REQUEST_BYTES == rag_reranker_worker.MAX_REQUEST_BYTES
    assert module.PROTOCOL == rag_reranker_worker.PROTOCOL


def test_worker_environment_is_cpu_only_offline_and_credential_free(monkeypatch):
    monkeypatch.setenv("ASSISTANT_SECRET_TOKEN", "x")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0")
    env = module.worker_environment(4)
    assert env["CUDA_VISIBLE_DEVICES"] == ""
    assert env["OMP_NUM_THREADS"] == "4"
    assert env["HF_HUB_OFFLINE"] == env["TRANSFORMERS_OFFLINE"] == "1"
    assert env["QWEN_INGESTION_PARENT_PID"] == str(os.getpid())
    assert "ASSISTANT_SECRET_TOKEN" not in env
    assert "RAG_RERANK_PROFILE" not in env and "RAG_RERANK_MODEL_DIR" not in env
    env = module.worker_environment(2, profile="/p.json", model_dir="/m")
    assert env["RAG_RERANK_PROFILE"] == "/p.json"
    assert env["RAG_RERANK_MODEL_DIR"] == "/m"


def test_worker_environment_profile_path_is_absolute(tmp_path, monkeypatch):
    # A relative RAG_RERANK_PROFILE left the worker on its default stage-a profile:
    # MODEL-EVAL-002 r1's R4 prewarm failed on exactly that (ADR-224 §11.7).
    monkeypatch.chdir(tmp_path)
    env = module.worker_environment(2, profile="configs/x.json")
    assert env["RAG_RERANK_PROFILE"] == str((tmp_path / "configs/x.json").resolve())


@pytest.mark.parametrize(
    ("value", "seconds"),
    [(None, 1800.0), ("0", 0.0), ("12.5", 12.5), ("-1", 1800.0), ("x", 1800.0)],
)
def test_idle_setting(value, seconds):
    environ = {} if value is None else {module.IDLE_ENV: value}
    assert module.idle_seconds_setting(environ) == seconds


@pytest.mark.parametrize(
    "change",
    [
        {"max_pair_tokens": 4},
        {"max_pair_tokens": "512"},
        {"kind": None},
        {"kind": "Bad Kind"},
        {"threads": 0},
        {"threads": True},
        {"max_candidates": 0},
        {"max_candidates": 13},
        {"max_candidates": "6"},
    ],
)
def test_profile_identity_refuses_out_of_range_fields(tmp_path, change):
    profile = json.loads(module.PROFILE.read_text())
    path = tmp_path / "profile.json"
    path.write_text(json.dumps({**profile, **change}))
    with pytest.raises(ValueError):
        module.profile_identity(path)


@pytest.mark.asyncio
async def test_lazy_start_reuse_and_scores_in_input_order(tmp_path):
    worker = make_worker(tmp_path)
    assert worker.pid is None and worker_pids(tmp_path) == []
    scores, tokens = await worker.score_with_tokens("alpha beta", DOCS)
    assert scores == [pytest.approx(2 / 3), 0.0, pytest.approx(2 / 3)]
    assert tokens == [6, 5, 7]
    pid = worker.pid
    assert await worker.score("gamma", DOCS) == [0.0, 0.5, 0.5]
    assert worker.pid == pid and worker.starts == 1
    assert worker.fingerprint == "f" * 64
    [record] = worker_pids(tmp_path)
    env = json.loads((tmp_path / f"worker-{record}").read_text())
    assert env["CUDA_VISIBLE_DEVICES"] == "" and env["MALLOC_ARENA_MAX"] == "2"
    assert env["OMP_NUM_THREADS"] == str(worker.threads)
    await worker.close()
    assert worker.pid is None and gone(pid)


@pytest.mark.asyncio
async def test_prewarm_starts_once(tmp_path):
    worker = make_worker(tmp_path)
    assert await worker.prewarm() is True
    pid = worker.pid
    await worker.score("alpha", DOCS)
    assert worker.pid == pid and worker.starts == 1
    await worker.close()
    assert gone(pid)
    assert await worker.prewarm() is False


@pytest.mark.asyncio
@pytest.mark.parametrize("documents", [[], ["x"] * 13, "abc", None])
async def test_bad_batch_is_refused_without_spawning(tmp_path, documents):
    worker = make_worker(tmp_path)
    with pytest.raises(StoragePolicyError) as error:
        await worker.score("q", documents)
    assert error.value.code == "rerank_input_invalid"
    assert worker_pids(tmp_path) == []


@pytest.mark.asyncio
async def test_boundary_twelve_documents_is_accepted(tmp_path):
    worker = make_worker(tmp_path)
    scores = await worker.score("a", ["a"] * 12)
    assert len(scores) == 12
    await worker.close()


@pytest.mark.asyncio
async def test_profile_candidate_cap_is_enforced_by_the_host(tmp_path):
    profile = json.loads(module.PROFILE.read_text())
    path = tmp_path / "profile.json"
    path.write_text(json.dumps({**profile, "max_candidates": 6}))
    sha = module.profile_identity(path)[0]
    worker = RerankWorker(
        argv=[sys.executable, str(FAKE), "ok", sha, str(tmp_path)],
        profile=path,
        memory=lambda: 64 * 1024**3,
        idle_seconds=0,
    )
    assert worker.max_candidates == 6
    with pytest.raises(StoragePolicyError) as error:
        await worker.score("a", ["a"] * 7)
    assert error.value.code == "rerank_input_invalid"
    assert worker_pids(tmp_path) == []
    assert len(await worker.score("a", ["a"] * 6)) == 6
    await worker.close()


async def wait_for(predicate, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return False


@pytest.mark.asyncio
async def test_retiring_worker_is_replaced_between_requests(tmp_path):
    worker = make_worker(tmp_path, "retire_once")
    scores = await worker.score("alpha beta", DOCS)
    # The retiring reply's scores are used; the old worker is reaped at once.
    assert scores == [pytest.approx(2 / 3), 0.0, pytest.approx(2 / 3)]
    [first] = worker_pids(tmp_path)
    assert worker.retirements == 1 and gone(first)
    # The replacement starts in the background, without any request waiting for it.
    assert await wait_for(lambda: worker.starts == 2 and worker.pid is not None)
    assert not worker.busy
    second = worker.pid
    assert second != first and len(worker_pids(tmp_path)) == 2
    assert len(await worker.score("alpha", DOCS)) == 3
    assert worker.pid == second and worker.starts == 2
    await worker.close()
    assert gone(second)


@pytest.mark.asyncio
async def test_retirement_during_close_starts_no_replacement(tmp_path):
    worker = make_worker(tmp_path, "retire_once")
    worker.closed = True
    await worker._retire(None)
    assert worker._starting is None and worker.starts == 0
    await worker.close()


@pytest.mark.asyncio
async def test_request_during_background_restart_waits_for_it(tmp_path):
    worker = make_worker(tmp_path, "retire_once")
    await worker.score("alpha", DOCS)
    # The caller does not wait for the restart, but a request right after it does (the
    # retrieval hook skips it instead through ``busy``).
    assert worker.busy is True
    assert len(await worker.score("alpha", DOCS)) == 3
    assert worker.starts == 2 and not worker.busy
    await worker.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["bad_retire", "retire_false"])
async def test_malformed_retire_flag_is_an_invalid_reply(tmp_path, mode):
    worker = make_worker(tmp_path, mode)
    with pytest.raises(StoragePolicyError) as error:
        await worker.score("alpha", DOCS)
    assert error.value.code == "rerank_reply_invalid"
    assert worker.pid is None and worker.retirements == 0
    await worker.close()


def test_parse_reply_retire_flag():
    good = json.dumps(dict(id=3, scores=[0.5], tokens=[4])).encode() + b"\n"
    assert module.parse_reply(good, 3, 1, 10) == ([0.5], [4], False)
    retiring = (
        json.dumps(dict(id=3, scores=[0.5], tokens=[4], retire=True)).encode() + b"\n"
    )
    assert module.parse_reply(retiring, 3, 1, 10) == ([0.5], [4], True)
    for value in (False, 1, "true", None):
        bad = (
            json.dumps(dict(id=3, scores=[0.5], tokens=[4], retire=value)).encode()
            + b"\n"
        )
        with pytest.raises(ValueError):
            module.parse_reply(bad, 3, 1, 10)
    refusal = json.dumps(dict(id=3, error="rerank_token_limit", retire=True)).encode()
    with pytest.raises(ValueError):
        module.parse_reply(refusal + b"\n", 3, 1, 10)


@pytest.mark.asyncio
async def test_busy_while_a_batch_runs(tmp_path):
    worker = make_worker(tmp_path, "slow")
    assert worker.busy is False
    task = asyncio.create_task(worker.score("alpha", DOCS))
    assert await wait_for(lambda: worker.busy)
    await task
    assert worker.busy is False
    await worker.close()


@pytest.mark.asyncio
async def test_timeout_kills_group_then_next_request_restarts(tmp_path):
    worker = make_worker(tmp_path, "hang_once", request_seconds=0.3)
    with pytest.raises(StoragePolicyError) as error:
        await worker.score("alpha", DOCS)
    assert error.value.code == "rerank_timeout"
    [first] = worker_pids(tmp_path)
    assert worker.pid is None and gone(first)
    assert len(await worker.score("alpha", DOCS)) == 3
    assert worker.starts == 2
    await worker.close()


@pytest.mark.asyncio
async def test_crash_mid_request_fails_finitely_and_restarts(tmp_path):
    worker = make_worker(tmp_path, "crash_once")
    with pytest.raises(StoragePolicyError) as error:
        await worker.score("alpha", DOCS)
    assert error.value.code == "rerank_failed"
    [first] = worker_pids(tmp_path)
    assert gone(first)
    assert len(await worker.score("alpha", DOCS)) == 3
    await worker.close()


@pytest.mark.asyncio
async def test_close_kills_whole_group_including_grandchild(tmp_path):
    worker = make_worker(tmp_path, "grandchild")
    await worker.score("alpha", DOCS)
    pid = worker.pid
    grandchild = int((tmp_path / "grandchild").read_text())
    await worker.close()
    assert gone(pid) and gone(grandchild)
    with pytest.raises(StoragePolicyError) as error:
        await worker.score("alpha", DOCS)
    assert error.value.code == "rerank_unavailable"


@pytest.mark.asyncio
async def test_cancelled_request_kills_and_reaps_worker(tmp_path):
    worker = make_worker(tmp_path, "hang_once", request_seconds=30)
    task = asyncio.create_task(worker.score("alpha", DOCS))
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
    assert len(await worker.score("alpha", DOCS)) == 3
    await worker.close()


@pytest.mark.asyncio
async def test_cancelled_caller_during_start_leaves_start_running(tmp_path):
    worker = make_worker(tmp_path, "slow_ready")
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.1):
            await worker.score("alpha", DOCS)
    assert len(await worker.score("alpha", DOCS)) == 3
    assert worker.starts == 1 and len(worker_pids(tmp_path)) == 1
    await worker.close()


@pytest.mark.asyncio
async def test_close_during_start_kills_starting_worker(tmp_path):
    worker = make_worker(tmp_path, "never_ready")
    task = asyncio.create_task(worker.score("alpha", DOCS))
    for _ in range(200):
        if worker_pids(tmp_path):
            break
        await asyncio.sleep(0.02)
    [pid] = worker_pids(tmp_path)
    await worker.close()
    with pytest.raises(StoragePolicyError) as error:
        await task
    assert error.value.code == "rerank_unavailable"
    assert gone(pid)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "code"),
    [
        ("oversize", "rerank_failed"),
        ("wrong_id", "rerank_reply_invalid"),
        ("nan", "rerank_reply_invalid"),
        ("above_one", "rerank_reply_invalid"),
        ("bool_value", "rerank_reply_invalid"),
        ("short", "rerank_reply_invalid"),
        ("tokens_over", "rerank_reply_invalid"),
        ("unknown_error", "rerank_reply_invalid"),
        ("extra_key", "rerank_reply_invalid"),
        ("non_json", "rerank_reply_invalid"),
    ],
)
async def test_invalid_replies_are_rejected_and_worker_killed(tmp_path, mode, code):
    worker = make_worker(tmp_path, mode)
    with pytest.raises(StoragePolicyError) as error:
        await worker.score("alpha", DOCS)
    assert error.value.code == code
    [pid] = worker_pids(tmp_path)
    assert worker.pid is None and gone(pid)
    await worker.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["limit", "input_invalid"])
async def test_well_formed_refusal_keeps_worker(tmp_path, mode):
    worker = make_worker(tmp_path, mode)
    with pytest.raises(StoragePolicyError) as error:
        await worker.score("alpha", DOCS)
    assert (
        error.value.code
        == {
            "limit": "rerank_token_limit",
            "input_invalid": "rerank_input_invalid",
        }[mode]
    )
    assert error.value.status_code == 422
    pid = worker.pid
    with pytest.raises(StoragePolicyError):
        await worker.score("alpha", DOCS)
    assert worker.pid == pid and worker.starts == 1
    await worker.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["start_error", "bad_identity", "bad_kind", "bad_tokens"]
)
async def test_start_failure_is_finite_and_backs_off(tmp_path, mode):
    worker = make_worker(tmp_path, mode)
    with pytest.raises(StoragePolicyError) as error:
        await worker.score("alpha", DOCS)
    assert error.value.code == "rerank_unavailable"
    [pid] = worker_pids(tmp_path)
    assert gone(pid)
    with pytest.raises(StoragePolicyError):
        await worker.score("alpha", DOCS)
    assert len(worker_pids(tmp_path)) == 1
    await worker.close()


@pytest.mark.asyncio
async def test_start_timeout_is_finite(tmp_path):
    worker = make_worker(tmp_path, "never_ready", start_seconds=0.3)
    with pytest.raises(StoragePolicyError) as error:
        await worker.score("alpha", DOCS)
    assert error.value.code == "rerank_unavailable"
    [pid] = worker_pids(tmp_path)
    assert gone(pid)
    await worker.close()


@pytest.mark.asyncio
async def test_memory_preflight_refuses_without_spawning(tmp_path):
    worker = make_worker(tmp_path, memory=lambda: module.WORKER_MEMORY_BYTES)
    with pytest.raises(StoragePolicyError) as error:
        await worker.score("alpha", DOCS)
    assert error.value.code == "rerank_memory_unavailable"
    assert worker_pids(tmp_path) == []


@pytest.mark.asyncio
async def test_idle_shutdown_and_restart_on_demand(tmp_path):
    worker = make_worker(tmp_path, idle_seconds=0.2)
    await worker.score("alpha", DOCS)
    pid = worker.pid
    for _ in range(100):
        if worker.pid is None:
            break
        await asyncio.sleep(0.05)
    assert worker.pid is None and gone(pid)
    await worker.score("alpha", DOCS)
    assert worker.starts == 2
    await worker.close()


@pytest.mark.asyncio
async def test_concurrent_batches_are_serialized(tmp_path):
    worker = make_worker(tmp_path, "slow")
    results = await asyncio.gather(
        worker.score("alpha", DOCS), worker.score("gamma", DOCS)
    )
    assert results[0] != results[1]
    lines = (tmp_path / "requests").read_text().splitlines()
    assert [json.loads(line)["id"] for line in lines] == [1, 2]
    await worker.close()
