"""Test clips that wait until nobody uses Aevra (ADR-257), with the fake host of the GPU jobs."""

import asyncio
import contextlib
import os

import pytest
from test_gpu_jobs_app import OTHER, OWNER, FakeHost, broker_dir, job_root, make_jobs  # noqa: F401

from apps.harness import gpu_broker, gpu_jobs
from apps.harness.service import HarnessError

QUIET = gpu_jobs.QUIET_SECONDS
pytestmark = pytest.mark.asyncio


@pytest.fixture
def made(broker_dir, job_root):  # noqa: F811
    """(jobs, admission, gpu, host pause record, clock) with a host that does its work."""
    host = FakeHost(broker_dir)
    jobs, *rest = make_jobs(broker_dir, job_root, host=host)
    rest[0].last_foreground = rest[-1].now
    return jobs, *rest


def approve(jobs, owner=OWNER, when="quiet"):
    """Approve a new clip and return its id."""
    job = jobs.propose(owner, "video", 600)
    review = jobs.review(owner, job["id"])
    digest, nonce = review["scope_digest"], review["review_nonce"]
    decided = jobs.decide(owner, job["id"], "approve", digest, nonce, when)
    assert decided["state"] == "queued"
    assert decided.get("quiet", False) is (when == "quiet")
    return job["id"]


async def until(condition):
    """Let the fake clock run until something holds."""
    for _ in range(40000):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError("never")


async def test_it_begins_after_a_quarter_of_an_hour_without_anybody(made):
    """A message starts the time again, and until then nothing is busy."""
    jobs, admission, gpu, _, clock = made
    job, start = approve(jobs), clock.now
    row = jobs.rows[job]
    await until(lambda: clock.now >= start + QUIET - 30)
    assert row["state"] == "queued" and not jobs.busy()
    assert jobs.status(OWNER)["job_state"] is None and gpu.exclusive is None
    async with admission:
        pass
    # The clock of this test is not the one the admission notes.
    spoken = admission.last_foreground = clock.now
    await until(lambda: jobs.busy())
    assert clock.now >= spoken + QUIET and "quiet" not in jobs.get(OWNER, job)
    await until(lambda: row["state"] == "succeeded")


async def test_nothing_begins_during_a_measurement_voice_or_another_job(
    made, monkeypatch
):
    """Whatever would refuse the job is waited for instead."""
    jobs, admission, gpu, pause, clock = made
    refusal, stage = ["measurement_lock_held"], []
    monkeypatch.setattr(gpu_broker, "measurement_refusal", lambda root: refusal[0])
    job = approve(jobs)

    async def still(name, seconds=2 * QUIET):
        """The job goes on waiting for a while."""
        end = clock.now + seconds
        await until(lambda: clock.now >= end)
        assert not jobs.busy() and jobs.rows[job]["quiet"], name
        stage.append(name)

    await still("measured")
    refusal[0] = None
    gpu.residency = object()
    await until(lambda: jobs.rows[job]["quiet"])
    await still("voice")
    await admission.acquire()
    gpu.residency = None
    await still("chat")
    admission.release()
    admission.last_foreground = clock.now
    await until(lambda: jobs.rows[job]["state"] == "succeeded")
    assert stage == ["measured", "voice", "chat"]


async def test_a_refusal_at_the_last_moment_waits_for_the_next_quiet_time(
    made, monkeypatch
):
    """A measurement that began between the look and the pause does not lose the clip."""
    jobs, admission, _, _, clock = made
    seen = []

    def refusal(root):
        """Refuse only the second look, the one behind the CORE slot."""
        seen.append(clock.now)
        return "measurement_lock_held" if len(seen) == 2 else None

    monkeypatch.setattr(gpu_broker, "measurement_refusal", refusal)
    job = approve(jobs)
    await until(lambda: len(seen) == 2)
    # The release of the slot counts as use on the real clock.
    admission.last_foreground = clock.now
    await until(lambda: jobs.rows[job]["state"] == "succeeded")
    assert seen[2] >= seen[1] + QUIET


async def test_cancel_start_now_and_giving_up(made):
    """The owner may change his mind both ways; twelve hours without quiet are the end."""
    jobs, admission, _, _, clock = made
    job = approve(jobs)
    assert (await jobs.cancel(OWNER, job))["state"] == "cancelled"
    second = approve(jobs)
    with pytest.raises(HarnessError) as error:
        jobs.start_now(OTHER, second)
    assert error.value.code == "gpu_job_not_found"
    began = clock.now
    assert "quiet" not in jobs.start_now(OWNER, second)
    await until(lambda: jobs.rows[second]["state"] == "succeeded")
    assert clock.now < began + QUIET
    with pytest.raises(HarnessError) as error:
        jobs.start_now(OWNER, second)
    assert error.value.code == "gpu_job_state_conflict"
    third, began = approve(jobs), clock.now
    await admission.acquire()
    await until(lambda: jobs.rows[third]["state"] == "failed")
    admission.release()
    assert jobs.rows[third]["code"] == "gpu_job_never_quiet"
    assert clock.now >= began + gpu_jobs.QUIET_LIMIT_SECONDS


async def test_two_waiting_clips_run_one_after_the_other(made):
    """The second waits for a quiet time of its own, and an ordinary job is not held up."""
    jobs, admission, _, _, clock = made
    first, second = approve(jobs), approve(jobs, OTHER)
    now = approve(jobs, when="now")
    await until(lambda: jobs.rows[now]["state"] == "succeeded")
    admission.last_foreground = clock.now
    assert jobs.rows[first]["quiet"] and jobs.rows[second]["quiet"]
    await until(lambda: jobs.busy())
    assert jobs.rows[first]["quiet"] != jobs.rows[second]["quiet"]
    ran, waits = sorted((first, second), key=lambda job: jobs.rows[job]["quiet"])
    await until(lambda: jobs.rows[ran]["state"] == "succeeded" and not jobs.busy())
    ended = admission.last_foreground = clock.now
    await until(lambda: jobs.rows[waits]["state"] == "succeeded")
    assert clock.now >= ended + QUIET


async def test_waiting_clips_of_one_person_hold_nobody_else_up(made):
    """They take no place in the queue; the person himself may not add more."""
    jobs = made[0]
    for _ in range(gpu_jobs.MAX_OPEN):
        approve(jobs)
    now = approve(jobs, OTHER, "now")
    with pytest.raises(HarnessError) as error:
        jobs.admit(OWNER)
    assert error.value.code == "gpu_job_capacity"
    await until(lambda: jobs.rows[now]["state"] == "succeeded")
    for _ in range(gpu_jobs.MAX_OPEN):
        jobs.propose(OTHER, "video", 600)
    with pytest.raises(HarnessError):
        jobs.admit(OTHER)


async def test_the_speech_model_is_away_while_a_job_has_the_gpu(broker_dir, job_root):  # noqa: F811
    """give_way is entered before the lease is asked for and left after it is returned."""
    host, events = FakeHost(broker_dir), []
    jobs, _, gpu, _, _ = make_jobs(broker_dir, job_root, host=host)

    @contextlib.asynccontextmanager
    async def give_way():
        """Note the two ends."""
        events.append(gpu.exclusive)
        yield
        events.append(gpu.exclusive)

    jobs.give_way = give_way
    job = approve(jobs, when="now")
    await until(lambda: jobs.rows[job]["state"] == "succeeded" and len(events) == 2)
    assert events == [None, None]
    assert not os.path.exists(broker_dir / gpu_broker.REQUEST)
