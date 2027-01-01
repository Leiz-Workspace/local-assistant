"""Exclusive GPU jobs in the app: broker files, the approval card, the job service and routes.

ADR-228 §5 (INFRA-4). The host handler is a fake that renames request.json and writes state.json
step by step from the service's own sleep, so every test is deterministic. Nothing here touches a
GPU, a model, docker, systemd or the real runtime directory.
"""

import asyncio
import json
import logging
import os
import stat
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness import gpu_broker, gpu_jobs
from benchmarks import measurement_lock
from apps.harness.gpu_jobs import ExclusiveGpuJobs, approval_text
from apps.harness.main import settings_root
from apps.harness.service import HarnessError, PreemptibleAdmission
from apps.harness.voice import HarnessGPUAdmission
from src.application.services.approvals import (
    INTERACTIVE_TTL_SECONDS,
    KINDS,
    ApprovalStore,
)
from src.infrastructure.gpu_pause_state import HostPause

OWNER = uuid4()
OTHER = uuid4()
WORKSPACE = uuid4()


class Catalog:
    def __init__(self, *owners):
        self.specifications = [
            SimpleNamespace(owner_id=owner, workspace_id=WORKSPACE) for owner in owners
        ]


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeHost:
    """The host handler, one step per service poll: take the request, then emit states."""

    def __init__(
        self,
        directory,
        states=("pausing", "running", "resuming", "done"),
        code=None,
        pickup=True,
        honor_cancel=True,
        stall_at=None,
    ):
        self.directory = directory
        self.states, self.code = list(states), code
        self.pickup, self.honor_cancel, self.stall_at = pickup, honor_cancel, stall_at
        self.job = None
        self.queue = []
        self.written = []
        self.observed = []
        self.on_state = None
        self.cancelling = False

    def write(self, state):
        record = dict(
            id=self.job["id"],
            job_kind=self.job["job_kind"],
            stack=self.job["stack"],
            state=state,
            started_at="2026-12-18T00:00:00Z",
            expected_end="2026-12-18T00:30:00Z",
        )
        if state in gpu_broker.FINAL:
            record["finished_at"] = "2026-12-18T00:31:00Z"
            if state == "failed":
                record["code"] = self.code or "worker_failed"
        (self.directory / gpu_broker.STATE).write_text(json.dumps(record))
        os.chmod(self.directory / gpu_broker.STATE, 0o600)
        self.written.append(state)
        if state in gpu_broker.FINAL:
            for name in (gpu_broker.PROCESSING, gpu_broker.CANCEL):
                try:
                    os.unlink(self.directory / name)
                except FileNotFoundError:
                    pass
        if self.on_state is not None:
            self.on_state(state)

    def cancel_named(self):
        try:
            data = json.loads((self.directory / gpu_broker.CANCEL).read_text())
        except FileNotFoundError:
            return False
        return data.get("id") == self.job["id"]

    def step(self):
        if self.job is None:
            request = self.directory / gpu_broker.REQUEST
            if self.pickup and request.exists():
                os.rename(request, self.directory / gpu_broker.PROCESSING)
                self.job = json.loads(
                    (self.directory / gpu_broker.PROCESSING).read_text()
                )
                self.queue = list(self.states)
            return
        if not self.queue:
            return
        if (
            self.honor_cancel
            and self.cancel_named()
            and self.written
            and self.written[-1] in {"pausing", "running"}
        ):
            self.queue = ["resuming", "cancelled"]
            self.cancelling = True
        if (
            not self.cancelling
            and self.stall_at is not None
            and self.written[-1:] == [self.stall_at]
        ):
            return
        self.write(self.queue.pop(0))
        if self.queue == [] and self.written[-1] in gpu_broker.FINAL:
            self.job = None


@pytest.fixture
def broker_dir(tmp_path):
    directory = tmp_path / "run" / gpu_broker.DIRECTORY_NAME
    directory.mkdir(parents=True, mode=0o700)
    os.chmod(directory.parent, 0o700)
    return directory


@pytest.fixture
def job_root(tmp_path):
    return tmp_path / "home" / gpu_broker.JOB_ROOT


def state_root_for(job_root):
    """The guard's state root of a test: <tmp>/state, with an empty dir per stack."""
    root = job_root.parents[len(gpu_broker.JOB_ROOT.parts)] / "state"
    for name in measurement_lock.STACK_DIRS.values():
        (root / name / "harness").mkdir(parents=True, exist_ok=True)
    return root


def make_jobs(
    broker_dir,
    job_root,
    *,
    host=None,
    clock=None,
    voice=False,
    catalog=None,
    measurement_root=False,
):
    clock = clock or Clock()
    admission = PreemptibleAdmission()
    gpu = HarnessGPUAdmission(clock=clock)
    host_record = {"value": None}
    gpu.configure_exclusive(host_pause=lambda: host_record["value"])
    admission.pause_gate = gpu.core_paused

    async def sleep(seconds):
        clock.now += seconds
        if host is not None:
            host.step()
        await asyncio.sleep(0)

    jobs = ExclusiveGpuJobs(
        admission,
        gpu,
        stack="core",
        catalog=catalog or Catalog(OWNER, OTHER),
        directory=broker_dir,
        root=job_root,
        measurement_root=state_root_for(job_root)
        if measurement_root is False
        else measurement_root,
        clock=clock,
        wall=lambda: 1_800_000_000.0,
        sleep=sleep,
        poll_seconds=1.0,
    )
    jobs.approvals.clock = clock
    return jobs, admission, gpu, host_record, clock


async def approve(jobs, owner=OWNER, job_kind="video", eta=600, **options):
    job = jobs.propose(owner, job_kind, eta, **options)
    review = jobs.review(owner, job["id"])
    decided = jobs.decide(
        owner, job["id"], "approve", review["scope_digest"], review["review_nonce"]
    )
    return job["id"], decided


async def settle(jobs, job_id, limit=4000):
    for _ in range(limit):
        if jobs.rows[job_id]["state"] in gpu_jobs.TERMINAL:
            return jobs.rows[job_id]
        await asyncio.sleep(0)
    raise AssertionError(jobs.rows[job_id]["state"])


# -- approvals.py kind -----------------------------------------------------------------------------


def test_the_gpu_exclusive_kind_is_an_interactive_approval():
    assert "gpu_exclusive" in KINDS
    clock = Clock()
    store = ApprovalStore(Catalog(OWNER), clock=clock)
    request = store.create(OWNER, WORKSPACE, "gpu_exclusive", b"tac vu")
    assert store.review(OWNER, request)["remaining_seconds"] == INTERACTIVE_TTL_SECONDS


# -- the broker files ------------------------------------------------------------------------------


def test_the_request_names_only_a_kind_an_id_a_stack_an_eta_and_a_time(broker_dir):
    job_id = str(uuid4())
    gpu_broker.write_request(broker_dir, job_id, "image_edit", "unrestricted", 75)
    path = broker_dir / gpu_broker.REQUEST
    info = os.lstat(path)
    assert stat.S_IMODE(info.st_mode) == 0o600
    data = json.loads(path.read_bytes())
    assert set(data) == {"id", "job_kind", "stack", "eta_seconds", "requested_at"}
    assert data["id"] == job_id and data["job_kind"] == "image_edit"
    assert data["eta_seconds"] == 75
    assert len(path.read_bytes()) <= gpu_broker.REQUEST_BYTES
    with pytest.raises(FileExistsError):
        gpu_broker.write_request(broker_dir, str(uuid4()), "video", "core", 60)
    assert [p.name for p in broker_dir.iterdir()] == [gpu_broker.REQUEST]


@pytest.mark.parametrize(
    "job_id,kind,stack,eta",
    [
        ("not-a-uuid", "video", "core", 60),
        ("UPPER", "video", "core", 60),
        ("12345678-1234-1234-1234-123456789abc", "video", "core", 60),
        (None, "video", "core", 60),
        ("{id}", "video", "core", 60),
        ("VALID", "shell", "core", 60),
        ("VALID", "video", "other", 60),
        ("VALID", "video", "core", 0),
        ("VALID", "video", "core", 2701),
        ("VALID", "video", "core", 60.0),
        ("VALID", "video", "core", True),
        ("VALID", "video", "core", "60"),
    ],
)
def test_request_fields_outside_the_allowlist_are_refused(job_id, kind, stack, eta):
    if job_id == "VALID":
        job_id = str(uuid4())
    elif job_id == "UPPER":
        job_id = str(uuid4()).upper()
    with pytest.raises(ValueError):
        gpu_broker.request_body(job_id, kind, stack, eta)


@pytest.mark.parametrize("eta", [1, 2700])
def test_the_eta_bounds_of_a_request_are_accepted(eta):
    body = gpu_broker.request_body(str(uuid4()), "video", "core", eta)
    assert json.loads(body)["eta_seconds"] == eta
    assert gpu_broker.MAX_JOB_SECONDS == gpu_jobs.MAX_EXCLUSIVE_SECONDS


def test_a_stale_request_is_replaced_and_a_young_one_is_not(broker_dir):
    first = str(uuid4())
    gpu_broker.write_request(broker_dir, first, "video", "core", 60)
    old = time.time() - gpu_broker.STALE_REQUEST_SECONDS - 5
    os.utime(broker_dir / gpu_broker.REQUEST, (old, old))
    assert gpu_broker.request_status(broker_dir) == "stale"
    second = str(uuid4())
    gpu_broker.write_request(broker_dir, second, "video", "core", 60)
    assert gpu_broker.request_owner(broker_dir) == second
    assert gpu_broker.request_status(broker_dir) == "queued"


def test_withdraw_removes_only_this_jobs_waiting_request(broker_dir):
    mine, theirs = str(uuid4()), str(uuid4())
    gpu_broker.write_request(broker_dir, theirs, "video", "core", 60)
    assert not gpu_broker.withdraw_request(broker_dir, mine)
    assert gpu_broker.request_owner(broker_dir) == theirs
    assert gpu_broker.withdraw_request(broker_dir, theirs)
    assert gpu_broker.request_status(broker_dir) == "absent"
    assert not gpu_broker.withdraw_request(broker_dir, theirs)


def test_cancel_names_one_job_and_replaces_an_old_cancel(broker_dir):
    old, mine = str(uuid4()), str(uuid4())
    assert gpu_broker.write_cancel(broker_dir, old)
    assert gpu_broker.write_cancel(broker_dir, mine)
    data = json.loads((broker_dir / gpu_broker.CANCEL).read_text())
    assert data == {"id": mine}
    assert stat.S_IMODE(os.lstat(broker_dir / gpu_broker.CANCEL).st_mode) == 0o600
    assert gpu_broker.write_cancel(broker_dir, mine)
    with pytest.raises(ValueError):
        gpu_broker.write_cancel(broker_dir, "../x")


def state_file(directory, **values):
    record = dict(
        id=str(uuid4()),
        job_kind="video",
        stack="core",
        state="running",
        started_at="2026-12-18T00:00:00Z",
    )
    record.update(values)
    (directory / gpu_broker.STATE).write_text(json.dumps(record))


@pytest.mark.parametrize(
    "values",
    [
        dict(state="sleeping"),
        dict(job_kind="shell"),
        dict(stack="other"),
        dict(code="Bad Code"),
        dict(code=7),
        dict(worker_exit=300),
        dict(worker_exit=True),
        dict(id="x"),
        dict(id=None),
        dict(started_at="x" * 80),
        dict(started_at="not a time"),
    ],
)
def test_an_invalid_state_file_is_refused(broker_dir, values):
    state_file(broker_dir, **values)
    with pytest.raises(ValueError):
        gpu_broker.read_state(broker_dir)


def test_state_file_duplicates_links_and_size_are_refused(broker_dir, tmp_path):
    path = broker_dir / gpu_broker.STATE
    path.write_text('{"state":"done","state":"failed"}')
    with pytest.raises(ValueError):
        gpu_broker.read_state(broker_dir)
    path.write_text(json.dumps({"state": "done", "pad": "x" * 5000}))
    with pytest.raises(ValueError):
        gpu_broker.read_state(broker_dir)
    path.unlink()
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps({"state": "done"}))
    path.symlink_to(target)
    with pytest.raises(ValueError):
        gpu_broker.read_state(broker_dir)
    path.unlink()
    assert gpu_broker.read_state(broker_dir) is None
    state_file(
        broker_dir, state="failed", id=None, job_kind=None, code="request_invalid"
    )
    assert gpu_broker.read_state(broker_dir)["code"] == "request_invalid"


def test_job_directories_are_private_and_removed_without_following_links(
    job_root, tmp_path
):
    job_id = str(uuid4())
    path = gpu_broker.create_job_dir(job_root, job_id)
    assert stat.S_IMODE(os.lstat(path).st_mode) == 0o700
    assert stat.S_IMODE(os.lstat(job_root).st_mode) == 0o700
    outside = tmp_path / "keep"
    outside.mkdir()
    (outside / "file").write_text("x")
    (path / "link").symlink_to(outside)
    assert gpu_broker.remove_job_dir(job_root, job_id)
    assert (outside / "file").exists() and not path.exists()
    assert not gpu_broker.remove_job_dir(job_root, job_id)
    os.chmod(job_root, 0o755)
    with pytest.raises(PermissionError):
        gpu_broker.create_job_dir(job_root, str(uuid4()))
    with pytest.raises(ValueError):
        gpu_broker.create_job_dir(job_root, "../escape")


@pytest.mark.parametrize(
    "environ,expected",
    [
        ({}, None),
        ({"XDG_RUNTIME_DIR": "rel"}, None),
        ({"XDG_RUNTIME_DIR": "/run/u"}, "/run/u/aevra-gpu"),
    ],
)
def test_the_broker_directory_needs_an_absolute_runtime_dir(environ, expected):
    found = gpu_broker.broker_directory(environ)
    assert (None if found is None else str(found)) == expected
    assert gpu_broker.job_root({"HOME": "rel"}) is None
    assert str(gpu_broker.job_root({"HOME": "/h"})) == "/h/.local/state/aevra/gpu-jobs"


# -- the job service -------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_approved_job_pauses_runs_and_resumes_with_chat_failing_fast(
    broker_dir, job_root, caplog
):
    host = FakeHost(broker_dir)
    jobs, admission, gpu, _, _ = make_jobs(broker_dir, job_root, host=host)
    seen = []

    def observe(state):
        paused = admission.paused()
        seen.append((state, gpu.mode, paused is not None, jobs.status(OWNER)["mode"]))

    host.on_state = observe
    prepared, collected = [], []

    async def prepare(job_dir):
        assert stat.S_IMODE(os.lstat(job_dir).st_mode) == 0o700
        (job_dir / "input.json").write_text("{}")
        prepared.append(job_dir)

    async def collect(job_dir):
        collected.append(sorted(p.name for p in job_dir.iterdir()))

    caplog.set_level(logging.INFO)
    job = jobs.propose(OWNER, "video", 600, prepare=prepare, collect=collect)
    assert job["state"] == "awaiting_approval" and job["approval_id"]
    assert not (broker_dir / gpu_broker.REQUEST).exists()
    review = jobs.review(OWNER, job["id"])
    assert review["artifact"] == approval_text("video", 600, job["id"])
    assert "13 phút" in review["artifact"]
    jobs.decide(
        OWNER, job["id"], "approve", review["scope_digest"], review["review_nonce"]
    )
    row = await settle(jobs, job["id"])
    assert row["state"] == "succeeded" and row["code"] is None
    assert host.written == ["pausing", "running", "resuming", "done"]
    # pausing: the lease was taken first; running: lease paused; resuming: lease resuming.
    assert [entry[:3] for entry in seen[:3]] == [
        ("pausing", "pausing", True),
        ("running", "pausing", True),
        ("resuming", "paused", True),
    ]
    assert gpu.exclusive is None and gpu.mode == "shared"
    assert not admission.in_use()
    assert admission.paused() is None
    assert prepared and collected == [["input.json"]]
    assert not (job_root / job["id"]).exists()
    text = caplog.text
    assert "model (chat" not in text and "Tác vụ" not in text
    with pytest.raises(HarnessError) as error:
        jobs.decide(
            OWNER, job["id"], "approve", review["scope_digest"], review["review_nonce"]
        )
    assert error.value.code == "gpu_job_state_conflict"


@pytest.mark.asyncio
async def test_a_rejected_card_never_writes_a_request(broker_dir, job_root):
    jobs, _, gpu, _, _ = make_jobs(broker_dir, job_root)
    job = jobs.propose(OWNER, "image", 120)
    review = jobs.review(OWNER, job["id"])
    result = jobs.decide(
        OWNER, job["id"], "reject", review["scope_digest"], review["review_nonce"]
    )
    assert result["state"] == "rejected" and result["code"] == "approval_rejected"
    assert list(broker_dir.iterdir()) == [] and gpu.exclusive is None


@pytest.mark.asyncio
async def test_a_changed_review_or_wrong_nonce_is_refused_and_the_card_stays(
    broker_dir, job_root
):
    jobs, *_ = make_jobs(broker_dir, job_root)
    job = jobs.propose(OWNER, "image", 120)
    review = jobs.review(OWNER, job["id"])
    with pytest.raises(HarnessError) as error:
        jobs.decide(OWNER, job["id"], "approve", "0" * 64, review["review_nonce"])
    assert error.value.code == "approval_review_changed"
    with pytest.raises(HarnessError) as error:
        jobs.decide(OWNER, job["id"], "approve", review["scope_digest"], "A" * 43)
    assert error.value.code == "approval_review_changed"
    assert jobs.get(OWNER, job["id"])["state"] == "awaiting_approval"
    assert list(broker_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_an_expired_card_can_never_start(broker_dir, job_root):
    jobs, _, _, _, clock = make_jobs(broker_dir, job_root)
    job = jobs.propose(OWNER, "video", 600)
    review = jobs.review(OWNER, job["id"])
    clock.now += INTERACTIVE_TTL_SECONDS + 1
    assert jobs.get(OWNER, job["id"])["state"] == "expired"
    with pytest.raises(HarnessError) as error:
        jobs.decide(
            OWNER, job["id"], "approve", review["scope_digest"], review["review_nonce"]
        )
    assert error.value.code == "gpu_job_state_conflict"
    assert list(broker_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_another_owner_sees_nothing(broker_dir, job_root):
    jobs, *_ = make_jobs(broker_dir, job_root)
    job = jobs.propose(OWNER, "video", 600)
    for call in (
        lambda: jobs.get(OTHER, job["id"]),
        lambda: jobs.review(OTHER, job["id"]),
        lambda: jobs.decide(OTHER, job["id"], "approve", "0" * 64, "A" * 43),
    ):
        with pytest.raises(HarnessError) as error:
            call()
        assert error.value.code == "gpu_job_not_found"
    with pytest.raises(HarnessError):
        await jobs.cancel(OTHER, job["id"])
    assert jobs.list(OTHER) == [] and len(jobs.list(OWNER)) == 1
    assert jobs.status(OTHER)["jobs"] == []


@pytest.mark.parametrize(
    "kind,eta,code",
    [
        ("shell", 60, "gpu_job_kind_invalid"),
        ("video", 0, "gpu_job_eta_invalid"),
        ("video", 2701, "gpu_job_eta_invalid"),
        ("video", 60.0, "gpu_job_eta_invalid"),
        ("video", True, "gpu_job_eta_invalid"),
    ],
)
def test_proposals_outside_the_bounds_are_refused(
    broker_dir, job_root, kind, eta, code
):
    jobs, *_ = make_jobs(broker_dir, job_root)
    with pytest.raises(HarnessError) as error:
        jobs.propose(OWNER, kind, eta)
    assert error.value.code == code and not jobs.rows


def test_the_eta_boundaries_are_accepted(broker_dir, job_root):
    jobs, *_ = make_jobs(broker_dir, job_root)
    assert jobs.propose(OWNER, "video", 1)["downtime_minutes"] == 4
    assert jobs.propose(OWNER, "video", 2700)["downtime_minutes"] == 48


def test_capacity_is_one_running_and_three_waiting(broker_dir, job_root):
    jobs, *_ = make_jobs(broker_dir, job_root)
    for _ in range(gpu_jobs.MAX_OPEN):
        jobs.propose(OWNER, "image", 60)
    with pytest.raises(HarnessError) as error:
        jobs.propose(OWNER, "image", 60)
    assert error.value.code == "gpu_job_capacity" and error.value.status == 429


def test_without_a_workspace_catalog_no_job_is_proposed(broker_dir, job_root):
    jobs, *_ = make_jobs(broker_dir, job_root)
    jobs.approvals = None
    with pytest.raises(HarnessError) as error:
        jobs.propose(OWNER, "video", 60)
    assert error.value.code == "approval_unavailable"
    jobs, *_ = make_jobs(broker_dir, job_root, catalog=Catalog(OTHER))
    with pytest.raises(HarnessError) as error:
        jobs.propose(OWNER, "video", 60)
    assert error.value.code == "approval_workspace_not_found"


@pytest.mark.asyncio
async def test_cancelling_a_card_or_a_queued_job_writes_nothing(broker_dir, job_root):
    jobs, admission, gpu, _, _ = make_jobs(broker_dir, job_root)
    card = jobs.propose(OWNER, "video", 60)
    assert (await jobs.cancel(OWNER, card["id"]))["state"] == "cancelled"
    # A chat turn holds the CORE slot, so the approved job waits for it.
    await admission.acquire()
    job_id, _ = await approve(jobs)
    await asyncio.sleep(0)
    assert jobs.rows[job_id]["state"] == "queued"
    assert jobs.busy()
    result = await jobs.cancel(OWNER, job_id)
    assert result["state"] == "cancelled" and result["code"] is None
    admission.release()
    assert list(broker_dir.iterdir()) == [] and gpu.exclusive is None
    assert not jobs.busy()


@pytest.mark.asyncio
async def test_cancelling_a_running_job_asks_the_host_and_waits_for_its_resume(
    broker_dir, job_root
):
    host = FakeHost(broker_dir, stall_at="running")
    jobs, admission, gpu, _, _ = make_jobs(broker_dir, job_root, host=host)
    job_id, _ = await approve(jobs)
    for _ in range(200):
        if jobs.rows[job_id]["state"] == "running":
            break
        await asyncio.sleep(0)
    assert gpu.mode == "paused"
    result = await jobs.cancel(OWNER, job_id)
    assert result["state"] == "running" and result["cancel_requested"]
    host.stall_at = None
    row = await settle(jobs, job_id)
    assert row["state"] == "cancelled"
    assert host.written == ["pausing", "running", "resuming", "cancelled"]
    assert gpu.exclusive is None and not admission.in_use()


@pytest.mark.asyncio
async def test_a_host_failure_code_reaches_the_job(broker_dir, job_root):
    host = FakeHost(
        broker_dir, states=("pausing", "resuming", "failed"), code="core_resume_failed"
    )
    jobs, _, gpu, host_record, _ = make_jobs(broker_dir, job_root, host=host)
    job_id, _ = await approve(jobs)
    row = await settle(jobs, job_id)
    assert row["state"] == "failed" and row["code"] == "core_resume_failed"
    assert gpu.exclusive is None
    # The guard's failed record still pauses chat; the banner says so in red.
    host_record["value"] = HostPause("failed", job_id, None)
    status = jobs.status(OWNER)
    assert status["mode"] == "failed" and status["retry_after"] is None


@pytest.mark.asyncio
async def test_a_refused_pause_reports_the_guard_code(broker_dir, job_root):
    host = FakeHost(
        broker_dir, states=("pausing", "failed"), code="measurement_lock_held"
    )
    jobs, *_ = make_jobs(broker_dir, job_root, host=host)
    job_id, _ = await approve(jobs)
    row = await settle(jobs, job_id)
    assert (row["state"], row["code"]) == ("failed", "measurement_lock_held")


@pytest.mark.asyncio
async def test_without_the_host_broker_nothing_pauses(broker_dir, job_root):
    broker_dir.rmdir()
    jobs, admission, gpu, _, _ = make_jobs(broker_dir, job_root)
    job_id, _ = await approve(jobs)
    row = await settle(jobs, job_id)
    assert row["code"] == "gpu_broker_unavailable"
    assert gpu.exclusive is None and not admission.in_use()
    assert not job_root.exists()


@pytest.mark.asyncio
async def test_a_request_nobody_takes_is_withdrawn_after_a_minute(broker_dir, job_root):
    host = FakeHost(broker_dir, pickup=False)
    jobs, _, gpu, _, clock = make_jobs(broker_dir, job_root, host=host)
    start = clock.now
    job_id, _ = await approve(jobs)
    row = await settle(jobs, job_id)
    assert row["code"] == "gpu_broker_not_running"
    assert gpu_jobs.PICKUP_SECONDS <= clock.now - start <= gpu_jobs.PICKUP_SECONDS + 2
    assert not (broker_dir / gpu_broker.REQUEST).exists()
    assert gpu.exclusive is None


@pytest.mark.asyncio
async def test_a_handler_that_ends_without_a_state_is_lost(broker_dir, job_root):
    host = FakeHost(broker_dir, states=())
    jobs, *_ = make_jobs(broker_dir, job_root, host=host)

    def vanish():
        FakeHost.step(host)
        try:
            os.unlink(broker_dir / gpu_broker.PROCESSING)
        except FileNotFoundError:
            pass

    host.step = vanish
    job_id, _ = await approve(jobs)
    row = await settle(jobs, job_id)
    assert row["code"] == "gpu_broker_lost"


@pytest.mark.asyncio
async def test_a_host_that_never_finishes_times_out_after_a_cancel(
    broker_dir, job_root
):
    host = FakeHost(broker_dir, stall_at="running", honor_cancel=False)
    jobs, _, gpu, _, clock = make_jobs(broker_dir, job_root, host=host)
    start = clock.now
    job_id, _ = await approve(jobs, eta=60)
    row = await settle(jobs, job_id, limit=20000)
    assert row["code"] == "gpu_job_timeout"
    expected = (
        gpu_jobs.PAUSE_SECONDS
        + 60
        + gpu_jobs.RESUME_SECONDS
        + gpu_jobs.CANCEL_GRACE_SECONDS
    )
    assert expected <= clock.now - start <= expected + 3
    assert json.loads((broker_dir / gpu_broker.CANCEL).read_text()) == {"id": job_id}
    assert gpu.exclusive is None


@pytest.mark.asyncio
async def test_a_late_host_that_honours_the_cancel_still_reads_as_a_timeout(
    broker_dir, job_root
):
    host = FakeHost(broker_dir, stall_at="running")
    jobs, _, _, _, clock = make_jobs(broker_dir, job_root, host=host)
    job_id, _ = await approve(jobs, eta=60)
    row = await settle(jobs, job_id, limit=20000)
    # Stalled until the app's deadline sent cancel.json; the host then resumed and cancelled.
    assert host.written[-2:] == ["resuming", "cancelled"]
    assert (row["state"], row["code"]) == ("failed", "gpu_job_timeout")


@pytest.mark.parametrize(
    "setup,code",
    [
        ("voice", "gpu_exclusive_voice_resident"),
        ("short", "gpu_exclusive_short_lease_held"),
        ("host", "core_paused"),
    ],
)
@pytest.mark.asyncio
async def test_the_lease_refusals_end_the_job_before_any_request(
    broker_dir, job_root, setup, code
):
    jobs, admission, gpu, host_record, _ = make_jobs(broker_dir, job_root)
    if setup == "voice":
        lease = gpu.acquire()
    elif setup == "short":
        lease = gpu.try_image_lease()
    else:
        host_record["value"] = HostPause("paused", "other", 30)
    job_id, _ = await approve(jobs)
    row = await settle(jobs, job_id)
    assert row["code"] == code
    assert list(broker_dir.iterdir()) == [] and gpu.exclusive is None
    assert not admission.in_use()
    if setup == "voice":
        gpu.release(lease)
    elif setup == "short":
        gpu.release_image_lease(lease)


@pytest.mark.asyncio
async def test_waiting_for_a_long_chat_turn_is_bounded(
    broker_dir, job_root, monkeypatch
):
    monkeypatch.setattr(gpu_jobs, "ADMISSION_SECONDS", 0.05)
    jobs, admission, gpu, _, _ = make_jobs(broker_dir, job_root)
    await admission.acquire()
    job_id, _ = await approve(jobs)
    for _ in range(100):
        if jobs.rows[job_id]["state"] in gpu_jobs.TERMINAL:
            break
        await asyncio.sleep(0.01)
    assert jobs.rows[job_id]["code"] == "gpu_job_admission_timeout"
    admission.release()
    assert gpu.exclusive is None and list(broker_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_two_approved_jobs_run_one_after_the_other(broker_dir, job_root):
    host = FakeHost(broker_dir)
    jobs, _, gpu, _, _ = make_jobs(broker_dir, job_root, host=host)
    first, _ = await approve(jobs)
    second, _ = await approve(jobs, job_kind="image", eta=120)
    order = []
    host.on_state = lambda state: order.append((host.job["id"], state))
    await settle(jobs, first)
    await settle(jobs, second)
    ids = [job for job, _ in order]
    assert ids == [first] * 4 + [second] * 4
    assert jobs.rows[second]["state"] == "succeeded" and gpu.exclusive is None


@pytest.mark.asyncio
async def test_closing_the_app_mid_job_asks_the_host_to_stop_and_frees_the_lease(
    broker_dir, job_root
):
    host = FakeHost(broker_dir, stall_at="running")
    jobs, admission, gpu, _, _ = make_jobs(broker_dir, job_root, host=host)
    job_id, _ = await approve(jobs)
    card = jobs.propose(OWNER, "image", 60)
    for _ in range(200):
        if jobs.rows[job_id]["state"] == "running":
            break
        await asyncio.sleep(0)
    await jobs.close()
    row = jobs.rows[job_id]
    assert (row["state"], row["code"]) == ("cancelled", "gpu_jobs_closed")
    assert json.loads((broker_dir / gpu_broker.CANCEL).read_text()) == {"id": job_id}
    assert gpu.exclusive is None and not admission.in_use()
    assert jobs.rows[card["id"]]["state"] == "cancelled"
    with pytest.raises(HarnessError) as error:
        jobs.propose(OWNER, "image", 60)
    assert error.value.code == "gpu_jobs_unavailable"


@pytest.mark.asyncio
async def test_closing_before_the_host_takes_the_request_withdraws_it(
    broker_dir, job_root
):
    host = FakeHost(broker_dir, pickup=False)
    jobs, _, gpu, _, _ = make_jobs(broker_dir, job_root, host=host)
    job_id, _ = await approve(jobs)
    for _ in range(50):
        if (broker_dir / gpu_broker.REQUEST).exists():
            break
        await asyncio.sleep(0)
    await jobs.close()
    assert not (broker_dir / gpu_broker.REQUEST).exists()
    assert not (broker_dir / gpu_broker.CANCEL).exists()
    assert gpu.exclusive is None


@pytest.mark.asyncio
async def test_status_reports_mode_return_time_and_jobs(broker_dir, job_root):
    host = FakeHost(broker_dir, stall_at="running")
    jobs, _, gpu, host_record, _ = make_jobs(broker_dir, job_root, host=host)
    status = jobs.status(OWNER)
    assert status["mode"] == "shared" and status["broker"] and status["approvals"]
    assert status["expected_end"] is None and status["jobs"] == []
    job_id, _ = await approve(jobs, eta=600)
    for _ in range(200):
        if jobs.rows[job_id]["state"] == "running":
            break
        await asyncio.sleep(0)
    status = jobs.status(OWNER)
    assert status["mode"] == "paused" and status["job_kind"] == "video"
    assert 1 <= status["retry_after"] <= 600 and status["expected_end"].endswith("Z")
    assert status["jobs"][0]["state"] == "running"
    assert "approval_id" not in status["jobs"][0]
    host.stall_at = None
    await settle(jobs, job_id)
    host_record["value"] = HostPause("paused", job_id, 40)
    status = jobs.status(OWNER)
    assert status["mode"] == "paused" and status["retry_after"] == 40
    host_record["value"] = None
    assert jobs.status(OWNER)["mode"] == "shared"


def test_a_corrupt_state_file_is_logged_once_and_the_job_keeps_waiting(
    broker_dir, job_root
):
    async def scenario():
        host = FakeHost(broker_dir, stall_at="running")
        jobs, *_ = make_jobs(broker_dir, job_root, host=host)
        job_id, _ = await approve(jobs)
        for _ in range(200):
            if jobs.rows[job_id]["state"] == "running":
                break
            await asyncio.sleep(0)
        (broker_dir / gpu_broker.STATE).write_text("{not json")
        for _ in range(20):
            await asyncio.sleep(0)
        assert jobs.rows[job_id]["state"] == "running"
        host.stall_at = None
        host.step()
        return await settle(jobs, job_id)

    row = asyncio.run(scenario())
    assert row["state"] == "succeeded"


# -- routes, /status and the stack switch ----------------------------------------------------------


@pytest.mark.asyncio
async def test_without_video_and_music_routes_answer_disabled_and_status_has_no_gpu_block(
    tmp_path, monkeypatch, auth_settings
):
    from test_harness_voice_composition import UI, build, client, pair

    monkeypatch.delenv("ASSISTANT_VOICE_ENABLED", raising=False)
    app, _, _ = build(tmp_path, monkeypatch, voice=False)
    async with app.router.lifespan_context(app), client(app) as http:
        await pair(http, auth_settings)
        assert app.state.gpu_jobs is None
        response = await http.get("/api/v1/harness/gpu/state", headers=UI)
        assert response.status_code == 200 and response.json() == {"enabled": False}
        response = await http.post(
            "/api/v1/harness/gpu/jobs",
            headers=UI,
            json={"job_kind": "video", "eta_seconds": 60},
        )
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "gpu_exclusive_disabled"
        status = (await http.get("/api/v1/harness/status", headers=UI)).json()
        assert "gpu" not in status


@pytest.mark.asyncio
async def test_with_video_on_routes_run_the_card_flow_and_block_a_switch(
    tmp_path, monkeypatch, auth_settings, private_home
):
    from test_harness_voice_composition import UI, build, client, pair

    runtime = tmp_path / "runtime"
    (runtime / gpu_broker.DIRECTORY_NAME).mkdir(mode=0o700)
    (runtime / "aevra-switch").mkdir(mode=0o700)
    monkeypatch.setenv("ASSISTANT_VIDEO_GENERATION_ENABLED", "1")
    monkeypatch.delenv("ASSISTANT_VOICE_ENABLED", raising=False)
    app, _, _ = build(tmp_path, monkeypatch, voice=False)
    owner = auth_settings["principals"][0]
    async with app.router.lifespan_context(app), client(app) as http:
        await pair(http, auth_settings)
        jobs = app.state.gpu_jobs
        assert isinstance(jobs, ExclusiveGpuJobs)
        # The fixture app has no workspace catalog; give the store one for this owner.
        jobs.catalog = Catalog(owner)
        jobs.approvals = ApprovalStore(jobs.catalog)
        status = (await http.get("/api/v1/harness/status", headers=UI)).json()
        assert (
            status["gpu"]["exclusive_jobs"] is True
            and status["gpu"]["mode"] == "shared"
        )
        assert status["gpu"]["broker"] is True
        base = "/api/v1/harness/gpu/jobs"
        response = await http.post(
            base, headers=UI, json={"job_kind": "image", "eta_seconds": 60, "x": 1}
        )
        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "gpu_job_request_invalid"
        response = await http.post(
            base, headers=UI, json={"job_kind": "image", "eta_seconds": 2701}
        )
        assert response.status_code == 422
        # A video needs its inputs written first: it starts only through POST /generations.
        response = await http.post(
            base, headers=UI, json={"job_kind": "video", "eta_seconds": 60}
        )
        assert response.status_code == 422 and jobs.rows == {}
        response = await http.post(
            base, headers=UI, json={"job_kind": "image", "eta_seconds": 60}
        )
        assert response.status_code == 200, response.text
        job = response.json()
        assert job["state"] == "awaiting_approval"
        response = await http.get(f"{base}/not-a-uuid", headers=UI)
        assert response.status_code == 404
        review = (await http.get(f"{base}/{job['id']}/review", headers=UI)).json()
        assert review["artifact"].startswith("Tác vụ GPU độc quyền: tạo ảnh.")
        state = (await http.get("/api/v1/harness/gpu/state", headers=UI)).json()
        assert state["enabled"] is True and state["jobs"][0]["id"] == job["id"]
        # Hold the CORE slot like a running chat turn so the approved job stays queued.
        await app.state.product_harness.admission.acquire()
        response = await http.post(
            f"{base}/{job['id']}/decision",
            headers=UI,
            json={
                "decision": "approve",
                "scope_digest": review["scope_digest"],
                "review_nonce": review["review_nonce"],
            },
        )
        assert response.status_code == 200 and response.json()["state"] == "queued"
        response = await http.post(
            "/api/v1/harness/stack/switch", headers=UI, json={"profile": "unrestricted"}
        )
        assert response.status_code == 409
        response = await http.post(f"{base}/{job['id']}/cancel", headers=UI)
        assert response.json()["state"] == "cancelled"
        # Approved for a quiet time (ADR-257): it waits, holds nothing up and can begin now.
        job = jobs.propose(owner, "image", 60)
        review = (await http.get(f"{base}/{job['id']}/review", headers=UI)).json()
        decision = {
            "decision": "approve",
            "scope_digest": review["scope_digest"],
            "review_nonce": review["review_nonce"],
        }
        url = f"{base}/{job['id']}/decision"
        response = await http.post(url, headers=UI, json={**decision, "when": "later"})
        assert response.status_code == 422
        response = await http.post(url, headers=UI, json={**decision, "when": "quiet"})
        assert response.json()["quiet"] is True and not jobs.busy()
        response = await http.post(f"{base}/{job['id']}/start", headers=UI)
        assert response.json()["state"] == "queued" and jobs.busy()
        response = await http.post(f"{base}/{job['id']}/start", headers=UI)
        assert response.status_code == 409
        await http.post(f"{base}/{job['id']}/cancel", headers=UI)
        app.state.product_harness.admission.release()
        assert os.listdir(runtime / gpu_broker.DIRECTORY_NAME) == []


def test_job_routes_are_loopback_only_and_the_banner_is_not():
    from apps.harness import tailnet

    assert any(
        "/api/v1/harness/gpu/jobs/x/cancel".startswith(prefix)
        for prefix in tailnet.LOOPBACK_ONLY_API
    )
    assert not any(
        "/api/v1/harness/gpu/state".startswith(prefix)
        for prefix in tailnet.LOOPBACK_ONLY_API
    )


def test_job_ids_from_the_app_fit_the_lease_and_guard_patterns():
    from scripts import aevra_stack
    from src.application.services.gpu_admission import JOB_ID

    job_id = str(uuid4())
    assert JOB_ID.fullmatch(job_id) and aevra_stack.PAUSE_JOB.fullmatch(job_id)
    when = datetime.now(timezone.utc) - timedelta(seconds=1)
    body = gpu_broker.request_body(
        job_id, "image_edit", "unrestricted", gpu_jobs.MAX_EXCLUSIVE_SECONDS, when
    )
    assert len(body) <= gpu_broker.REQUEST_BYTES


# -- review fixes: eta on the request, measurement lock before the lease, job dir lifetime -------


@pytest.mark.asyncio
async def test_the_request_carries_the_eta_the_owner_approved(broker_dir, job_root):
    host = FakeHost(broker_dir)
    seen = []
    host.on_state = lambda state: seen.append(dict(host.job))
    jobs, _, _, _, _ = make_jobs(broker_dir, job_root, host=host)
    job_id, _ = await approve(jobs, eta=75)
    row = await settle(jobs, job_id)
    assert row["state"] == "succeeded"
    assert seen[0]["eta_seconds"] == 75 and seen[0]["id"] == job_id
    review_text = approval_text("video", 75, job_id)
    assert "tối đa 75 giây cho tác vụ" in review_text


def write_lock(root, stack="core", **values):
    """A measurement lock file as benchmarks/measurement_lock.py writes it, for this process."""
    record = dict(
        owner="bench-test",
        purpose="s0",
        pid=os.getpid(),
        pid_ns=measurement_lock.pid_namespace(),
        pid_start=measurement_lock.proc_start_ticks(os.getpid()),
        started_at="2026-12-18T00:00:00+00:00",
        expected_end="2026-12-18T06:00:00+00:00",
        stack=stack,
        token=uuid4().hex,
    )
    record.update(values)
    path = root / measurement_lock.STACK_DIRS[stack] / measurement_lock.LOCK_NAME
    path.write_text(json.dumps(record))
    path.chmod(0o600)
    return path


@pytest.mark.parametrize(
    "lock,code",
    [
        ("live_core", "measurement_lock_held"),
        ("live_other", "measurement_lock_held"),
        ("foreign", "measurement_lock_foreign"),
        ("invalid", "measurement_lock_invalid"),
        ("unknown_root", "measurement_lock_unverified"),
    ],
)
@pytest.mark.asyncio
async def test_a_measurement_lock_fails_the_job_before_chat_is_paused(
    broker_dir, job_root, monkeypatch, lock, code
):
    if measurement_lock.pid_namespace() is None:
        pytest.skip("this process's pid namespace is unknown")
    root = state_root_for(job_root)
    if lock == "live_core":
        write_lock(root)
    elif lock == "live_other":
        write_lock(root, "unrestricted")
    elif lock == "foreign":
        write_lock(root, pid_ns="pid:[1]")
    elif lock == "invalid":
        path = write_lock(root)
        path.write_text("{not json")
    host = FakeHost(broker_dir)
    jobs, admission, gpu, _, _ = make_jobs(
        broker_dir,
        job_root,
        host=host,
        measurement_root=None if lock == "unknown_root" else root,
    )
    leases, refusals = [], []
    original = gpu.acquire_exclusive

    def spy(*args, **kwargs):
        leases.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(gpu, "acquire_exclusive", spy)
    original_paused = admission.paused

    def watch():
        result = original_paused()
        if result is not None:
            refusals.append(result)
        return result

    monkeypatch.setattr(admission, "paused", watch)
    job_id, _ = await approve(jobs)
    # A chat turn that arrives meanwhile is answered, never refused with core_paused.
    for _ in range(50):
        assert admission.paused() is None
        await asyncio.sleep(0)
    row = await settle(jobs, job_id)
    assert (row["state"], row["code"]) == ("failed", code)
    assert leases == [] and refusals == [] and gpu.exclusive is None
    assert gpu.mode == "shared" and not admission.in_use()
    assert list(broker_dir.iterdir()) == [] and host.written == []
    assert not (job_root / job_id).exists()
    await admission.acquire()
    admission.release()


@pytest.mark.asyncio
async def test_a_stale_measurement_lock_does_not_block_a_job(broker_dir, job_root):
    root = state_root_for(job_root)
    # The runner died and its pid was reused: the start time no longer matches.
    start = measurement_lock.proc_start_ticks(os.getpid())
    if start is None:
        pytest.skip("this process's start time is unreadable")
    write_lock(root, pid_start=start + 12345)
    host = FakeHost(broker_dir)
    jobs, _, _, _, _ = make_jobs(broker_dir, job_root, host=host, measurement_root=root)
    job_id, _ = await approve(jobs)
    row = await settle(jobs, job_id)
    assert row["state"] == "succeeded"


@pytest.mark.parametrize(
    "harness,expected",
    [
        (None, None),
        ("", None),
        ("rel/aevra-core-stack/harness", None),
        ("/s/aevra-core-stack/harness", "/s"),
        ("/s/aevra-unrestricted-stack/harness", "/s"),
        ("/s/aevra-core-stack/other", None),
        ("/s/elsewhere/harness", None),
    ],
)
def test_the_measurement_root_follows_the_guard_layout(harness, expected):
    found = gpu_broker.measurement_root(harness)
    assert (None if found is None else str(found)) == expected


def test_a_packaged_app_without_benchmarks_still_finds_its_state_root(monkeypatch):
    """The wheel and the deb ship apps and src only; startup must not import benchmarks."""
    from benchmarks.measurement_lock import STACK_DIRS

    assert gpu_broker.STACK_DIRS == tuple(STACK_DIRS.values())
    monkeypatch.setitem(sys.modules, "benchmarks", None)
    monkeypatch.setitem(sys.modules, "benchmarks.measurement_lock", None)
    assert settings_root("/s/aevra-core-stack/harness") == Path("/s")
    assert settings_root("/elsewhere") == "/elsewhere"


@pytest.mark.asyncio
async def test_an_app_closed_mid_job_keeps_the_job_dir_until_the_host_is_idle(
    broker_dir, job_root
):
    host = FakeHost(broker_dir, stall_at="running")
    jobs, _, _, _, _ = make_jobs(broker_dir, job_root, host=host)
    job_id, _ = await approve(jobs)
    for _ in range(200):
        if jobs.rows[job_id]["state"] == "running":
            break
        await asyncio.sleep(0)
    (job_root / job_id / "worker.log").write_text("still writing")
    await jobs.close()
    # The worker is still in its TERM grace: its directory and log stay.
    assert (job_root / job_id / "worker.log").exists()
    # A sweep while the handler still holds the job removes nothing.
    assert gpu_broker.remove_finished_job_dirs(job_root, broker_dir) == 0
    assert (job_root / job_id).exists()
    # The handler finishes (processing.json gone); the next job sweeps the old directory.
    host.write("cancelled")
    other = FakeHost(broker_dir)
    again, _, _, _, _ = make_jobs(broker_dir, job_root, host=other)
    second, _ = await approve(again)
    row = await settle(again, second)
    assert row["state"] == "succeeded"
    assert not (job_root / job_id).exists() and not (job_root / second).exists()


@pytest.mark.asyncio
async def test_a_host_that_never_reports_back_leaves_the_job_dir(broker_dir, job_root):
    host = FakeHost(broker_dir, stall_at="running", honor_cancel=False)
    jobs, _, _, _, _ = make_jobs(broker_dir, job_root, host=host)
    job_id, _ = await approve(jobs, eta=60)
    row = await settle(jobs, job_id, limit=20000)
    assert row["code"] == "gpu_job_timeout"
    assert (job_root / job_id).exists()


@pytest.mark.asyncio
async def test_a_withdrawn_request_removes_the_job_dir(broker_dir, job_root):
    host = FakeHost(broker_dir, pickup=False)
    jobs, _, _, _, _ = make_jobs(broker_dir, job_root, host=host)
    job_id, _ = await approve(jobs)
    row = await settle(jobs, job_id, limit=20000)
    assert row["code"] == "gpu_broker_not_running"
    assert not (job_root / job_id).exists()


def test_the_sweep_keeps_the_current_job_and_foreign_names(broker_dir, job_root):
    mine, old = str(uuid4()), str(uuid4())
    for name in (mine, old):
        gpu_broker.create_job_dir(job_root, name)
    (job_root / "notes").mkdir()
    gpu_broker.write_request(broker_dir, str(uuid4()), "video", "core", 60)
    # A request waits: the host may be about to start it, nothing is removed.
    assert gpu_broker.remove_finished_job_dirs(job_root, broker_dir, keep={mine}) == 0
    (broker_dir / gpu_broker.REQUEST).unlink()
    assert gpu_broker.remove_finished_job_dirs(job_root, broker_dir, keep={mine}) == 1
    assert (job_root / mine).exists() and (job_root / "notes").exists()
    assert not (job_root / old).exists()
    assert gpu_broker.remove_finished_job_dirs(None, broker_dir) == 0


# -- a caller in this process: check, wait and the output readers ----------------------------------


@pytest.mark.asyncio
async def test_the_job_succeeds_only_after_its_output_was_read(broker_dir, job_root):
    jobs, admission, gpu, _, _ = make_jobs(
        broker_dir, job_root, host=FakeHost(broker_dir)
    )
    gate, reading = asyncio.Event(), asyncio.Event()

    async def collect(job_dir):
        reading.set()
        await gate.wait()

    job_id, _ = await approve(jobs, collect=collect)
    waiter = asyncio.create_task(jobs.wait(OWNER, job_id))
    await reading.wait()
    assert jobs.get(OWNER, job_id)["state"] == "resuming"
    assert not waiter.done() and admission.locked() and gpu.exclusive is not None
    gate.set()
    done = await waiter
    # The wait ends only with the lease, the slot and the job directory given back.
    assert done["state"] == "succeeded"
    assert not admission.locked() and gpu.exclusive is None
    assert not (job_root / job_id).exists()


@pytest.mark.asyncio
async def test_a_failing_output_reader_fails_the_job_without_its_text(
    broker_dir, job_root, caplog
):
    jobs, admission, gpu, _, _ = make_jobs(
        broker_dir, job_root, host=FakeHost(broker_dir)
    )

    async def collect(job_dir):
        raise ValueError("PRIVATE-TEXT")

    job_id, _ = await approve(jobs, collect=collect)
    done = await jobs.wait(OWNER, job_id)
    assert (done["state"], done["code"]) == ("failed", "gpu_job_failed")
    assert not admission.locked() and gpu.exclusive is None
    assert "error=ValueError" in caplog.text and "PRIVATE-TEXT" not in caplog.text


@pytest.mark.asyncio
async def test_a_cancel_during_the_output_read_waits_for_the_reader(
    broker_dir, job_root
):
    jobs, _, gpu, _, _ = make_jobs(broker_dir, job_root, host=FakeHost(broker_dir))
    reading, gate = asyncio.Event(), asyncio.Event()

    async def collect(job_dir):
        reading.set()
        await gate.wait()

    job_id, _ = await approve(jobs, collect=collect)
    await reading.wait()
    assert (await jobs.cancel(OWNER, job_id))["cancel_requested"] is True
    assert gpu.exclusive is not None
    gate.set()
    assert (await jobs.wait(OWNER, job_id))["state"] == "cancelled"


@pytest.mark.asyncio
async def test_a_failed_worker_leaves_its_directory_to_the_failed_reader(
    broker_dir, job_root
):
    jobs, _, _, _, _ = make_jobs(
        broker_dir,
        job_root,
        host=FakeHost(broker_dir, states=("pausing", "running", "resuming", "failed")),
    )
    read, collected = [], []

    async def failed(job_dir):
        read.append(job_dir.is_dir())

    async def collect(job_dir):
        collected.append(job_dir)

    job_id, _ = await approve(jobs, collect=collect, failed=failed)
    done = await jobs.wait(OWNER, job_id)
    assert (done["state"], done["code"]) == ("failed", "worker_failed")
    assert read == [True] and collected == []


@pytest.mark.asyncio
async def test_waiting_expires_an_unanswered_card_and_hides_other_owners(
    broker_dir, job_root
):
    jobs, _, _, _, _ = make_jobs(broker_dir, job_root)
    job = jobs.propose(OWNER, "video", 600)
    with pytest.raises(HarnessError):
        await jobs.wait(OTHER, job["id"])
    states = []
    done = await jobs.wait(OWNER, job["id"], states.append)
    assert (done["state"], done["code"]) == ("expired", "approval_expired")
    assert states[0] == "awaiting_approval" and states[-1] == "expired"
    assert len(states) <= INTERACTIVE_TTL_SECONDS + 2


@pytest.mark.asyncio
async def test_check_names_every_refusal_known_before_the_card(
    broker_dir, job_root, tmp_path
):
    def code(jobs):
        with pytest.raises(HarnessError) as error:
            jobs.check(OWNER)
        return error.value.code

    jobs, _, gpu, _, _ = make_jobs(broker_dir, job_root)
    jobs.check(OWNER)
    assert jobs.rows == {}
    lease = gpu.acquire()
    assert code(jobs) == "gpu_exclusive_voice_resident"
    gpu.release(lease)
    write_lock(state_root_for(job_root))
    assert code(jobs) == "measurement_lock_held"
    jobs, _, _, _, _ = make_jobs(broker_dir, job_root, measurement_root=None)
    assert code(jobs) == "measurement_lock_unverified"
    jobs.directory = tmp_path / "missing"
    assert code(jobs) == "gpu_broker_unavailable"
    for _ in range(gpu_jobs.MAX_OPEN):
        jobs.propose(OWNER, "image", 60)
    assert code(jobs) == "gpu_job_capacity"
    jobs.approvals = None
    assert code(jobs) == "approval_unavailable"
    await jobs.close()
    assert code(jobs) == "gpu_jobs_unavailable"


@pytest.mark.asyncio
async def test_a_finished_row_is_kept_while_its_task_still_holds_the_gpu(
    broker_dir, job_root
):
    jobs, _, _, _, _ = make_jobs(broker_dir, job_root)
    gate = asyncio.Event()
    first = jobs.propose(OWNER, "video", 60)["id"]
    await jobs.cancel(OWNER, first)
    jobs.tasks[first] = asyncio.create_task(gate.wait())
    for _ in range(gpu_jobs.MAX_ROWS + 2):
        await jobs.cancel(OWNER, jobs.propose(OWNER, "video", 60)["id"])
    assert first in jobs.rows and len(jobs.rows) <= gpu_jobs.MAX_ROWS
    gate.set()
    await jobs.tasks[first]
    await jobs.cancel(OWNER, jobs.propose(OWNER, "video", 60)["id"])
    assert first not in jobs.rows
