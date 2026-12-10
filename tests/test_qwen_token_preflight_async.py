"""Async token preflight: same request and reply rules as the thread version, and a cancel
or timeout kills and joins the worker group before the shared admission is free again.

No model weights: the worker is a controlled stand-in or a fake run_worker_async.
"""

import asyncio
import json
import os
import sys
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.application.services.file_storage_policy import StoragePolicyError
from src.infrastructure import qwen_token_preflight as adapter

FINGERPRINT = "a" * 64


def plan(*texts):
    return SimpleNamespace(
        job_id=uuid4(),
        model_fingerprint=FINGERPRINT,
        points=tuple(SimpleNamespace(text=text) for text in texts or ("x",)),
    )


def reply(**fields):
    body = dict(model_fingerprint=FINGERPRINT, max_tokens=512, counts=[7])
    body.update(fields)
    return json.dumps(body)


def gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


async def wait_gone(pid, seconds=5):
    deadline = time.monotonic() + seconds
    while not gone(pid):
        assert time.monotonic() < deadline
        await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_async_preflight_sends_the_same_worker_request(monkeypatch):
    monkeypatch.setattr(adapter.shutil, "which", lambda name: "/trusted/uv")
    seen = {}

    async def run(command, **options):
        seen.update(command=command, **options)
        return 0, reply()

    monkeypatch.setattr(adapter, "run_worker_async", run)
    counted = plan("Sao lưu Postgres")
    assert await adapter.preflight_plan_async(counted) == (7,)
    assert seen["command"] == [
        "/trusted/uv",
        "run",
        "--offline",
        "--frozen",
        "--script",
        str(adapter.WORKER),
    ]
    assert seen["cwd"] == adapter.ROOT and seen["timeout"] == 90
    assert json.loads(seen["input"])["texts"] == ["Sao lưu Postgres"]
    assert seen["env"]["HF_HUB_OFFLINE"] == "1" and "VAULT_TOKEN" not in seen["env"]
    assert adapter.ADMISSION.acquire(blocking=False)
    adapter.ADMISSION.release()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "code"),
    [
        ((2, json.dumps({"error": "ingestion_token_limit"})), "ingestion_token_limit"),
        ((0, reply(counts=[513])), "ingestion_token_limit"),
        ((1, reply()), "ingestion_token_preflight_failed"),
        ((0, "private-marker"), "ingestion_token_preflight_failed"),
        ((0, reply(model_fingerprint="b" * 64)), "ingestion_token_preflight_failed"),
        ((0, "x" * 16385), "ingestion_token_preflight_failed"),
        (TimeoutError(), "ingestion_token_preflight_failed"),
        (OSError("spawn failed"), "ingestion_token_preflight_failed"),
    ],
)
async def test_async_preflight_refusals_match_the_thread_version(
    monkeypatch, outcome, code
):
    monkeypatch.setattr(adapter.shutil, "which", lambda name: "/trusted/uv")

    async def run(command, **options):
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(adapter, "run_worker_async", run)
    with pytest.raises(StoragePolicyError) as error:
        await adapter.preflight_plan_async(plan())
    assert error.value.code == code and "private-marker" not in str(error.value)
    assert adapter.ADMISSION.acquire(blocking=False)
    adapter.ADMISSION.release()


@pytest.mark.asyncio
async def test_async_preflight_is_busy_while_the_thread_version_runs(monkeypatch):
    monkeypatch.setattr(
        adapter,
        "run_worker_async",
        lambda *a, **k: pytest.fail("worker must not spawn"),
    )
    assert adapter.ADMISSION.acquire(blocking=False)
    try:
        with pytest.raises(StoragePolicyError) as error:
            await adapter.preflight_plan_async(plan())
    finally:
        adapter.ADMISSION.release()
    assert (error.value.code, error.value.status_code) == ("ingestion_token_busy", 429)
    monkeypatch.setattr(adapter.shutil, "which", lambda name: None)
    with pytest.raises(StoragePolicyError) as error:
        await adapter.preflight_plan_async(plan())
    assert error.value.code == "ingestion_token_runtime_unavailable"
    assert adapter.ADMISSION.acquire(blocking=False)
    adapter.ADMISSION.release()


def stand_in(marker):
    """A worker that starts its own child, records both pids and never answers."""
    return [
        sys.executable,
        "-I",
        "-c",
        "import os, subprocess, sys, time\n"
        "sys.stdin.read()\n"
        "child = subprocess.Popen(['sleep', '60'])\n"
        f"open({str(marker)!r}, 'w').write(f'{{os.getpid()}} {{child.pid}}')\n"
        "time.sleep(60)\n",
    ]


async def recorded_pids(marker, task):
    deadline = time.monotonic() + 20
    while not marker.exists() or len(marker.read_text().split()) != 2:
        assert time.monotonic() < deadline and not task.done()
        await asyncio.sleep(0.02)
    return [int(value) for value in marker.read_text().split()]


@pytest.mark.asyncio
async def test_cancel_kills_and_joins_the_group_before_the_admission_is_free(
    monkeypatch, tmp_path
):
    marker = tmp_path / "pids"
    monkeypatch.setattr(adapter.shutil, "which", lambda name: "/uv")
    real = adapter._worker_request

    def request(counted):
        _, env, data = real(counted)
        return stand_in(marker), env, data

    monkeypatch.setattr(adapter, "_worker_request", request)
    task = asyncio.create_task(adapter.preflight_plan_async(plan()))
    parent, child = await recorded_pids(marker, task)
    assert not adapter.ADMISSION.acquire(blocking=False)
    started = time.monotonic()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert time.monotonic() - started < 5
    # The thread version, which the query encoder uses, is admitted right away.
    assert adapter.ADMISSION.acquire(blocking=False)
    adapter.ADMISSION.release()
    assert gone(parent)
    await wait_gone(child)


@pytest.mark.asyncio
async def test_timeout_kills_the_group_and_raises(tmp_path):
    marker = tmp_path / "pids"
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        await adapter.run_worker_async(
            stand_in(marker), cwd=tmp_path, env=env, input="", timeout=2
        )
    assert time.monotonic() - started < 15
    parent, child = [int(value) for value in marker.read_text().split()]
    assert gone(parent)
    await wait_gone(child)


@pytest.mark.asyncio
async def test_run_worker_async_returns_code_and_text(tmp_path):
    echo = "import os, sys; print(os.getcwd()); print(sys.stdin.read()); sys.exit(3)"
    code, stdout = await adapter.run_worker_async(
        [sys.executable, "-I", "-c", echo],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
        input="dữ liệu",
        timeout=30,
    )
    assert code == 3
    assert stdout.splitlines() == [str(tmp_path.resolve()), "dữ liệu"]
