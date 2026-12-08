"""ADR-207 §7.1: the CORE slot admits background memory work that any foreground request preempts."""

import asyncio

import pytest

from apps.harness.service import (
    AdmissionBusy,
    AdmissionPreempted,
    PreemptibleAdmission,
    ProductHarness,
)


async def settle():
    for _ in range(5):
        await asyncio.sleep(0)


def test_the_harness_uses_the_preemptible_admission():
    assert isinstance(ProductHarness(object()).admission, PreemptibleAdmission)


@pytest.mark.asyncio
async def test_foreground_use_is_a_fifo_lock():
    admission = PreemptibleAdmission()
    order = []

    async def holder(name):
        async with admission:
            order.append(name)
            await asyncio.sleep(0)

    await admission.acquire()
    assert admission.locked()
    tasks = [asyncio.create_task(holder(name)) for name in "abc"]
    await settle()
    assert order == []
    admission.release()
    await asyncio.gather(*tasks)
    assert order == ["a", "b", "c"] and not admission.locked()


@pytest.mark.asyncio
async def test_background_takes_a_free_slot_without_suspending_and_is_not_locked():
    admission = PreemptibleAdmission()
    ran = []
    asyncio.get_running_loop().call_soon(ran.append, "other")
    async with admission.background():
        # Nothing else ran between the check and the acquire (asyncio fast path).
        assert ran == []
        # A background holder never reads as busy to status and busy frames.
        assert not admission.locked()
    assert not admission.locked()


@pytest.mark.asyncio
async def test_background_is_refused_while_held_or_awaited():
    admission = PreemptibleAdmission()
    await admission.acquire()
    with pytest.raises(AdmissionBusy):
        async with admission.background():
            pass
    waiter = asyncio.create_task(admission.acquire())
    await settle()
    admission.release()
    # The slot is free for an instant, but a foreground request waits for it.
    with pytest.raises(AdmissionBusy):
        async with admission.background():
            pass
    await waiter
    admission.release()


@pytest.mark.asyncio
async def test_a_foreground_request_preempts_the_background_holder_mid_call():
    admission = PreemptibleAdmission()
    started, outcome = asyncio.Event(), {}

    async def background_job():
        try:
            async with admission.background():
                started.set()
                async with asyncio.timeout(30):
                    await asyncio.sleep(30)
        except AdmissionPreempted:
            outcome["preempted"] = True
            # The task's cancel request was balanced, so it is not still being cancelled.
            outcome["cancelling"] = asyncio.current_task().cancelling()
            await asyncio.sleep(0)
            outcome["alive"] = True

    task = asyncio.create_task(background_job())
    await started.wait()
    loop = asyncio.get_running_loop()
    began = loop.time()
    async with asyncio.timeout(2):
        await admission.acquire()
    assert loop.time() - began < 1
    assert admission.locked()
    await task
    assert outcome == {"preempted": True, "cancelling": 0, "alive": True}
    admission.release()


@pytest.mark.asyncio
async def test_two_foreground_requests_cancel_the_holder_once():
    admission = PreemptibleAdmission()
    started, outcome = asyncio.Event(), []

    async def background_job():
        try:
            async with admission.background():
                started.set()
                await asyncio.sleep(30)
        except AdmissionPreempted:
            outcome.append("preempted")

    task = asyncio.create_task(background_job())
    await started.wait()
    first = asyncio.create_task(admission.acquire())
    second = asyncio.create_task(admission.acquire())
    await first
    await task
    assert outcome == ["preempted"]
    admission.release()
    await second
    admission.release()


@pytest.mark.asyncio
async def test_a_shutdown_cancel_stays_a_cancellation():
    admission = PreemptibleAdmission()
    started = asyncio.Event()

    async def background_job():
        async with admission.background():
            started.set()
            await asyncio.sleep(30)

    task = asyncio.create_task(background_job())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not admission.locked()
    async with admission.background():
        pass


@pytest.mark.asyncio
async def test_preemption_and_shutdown_together_stay_a_cancellation():
    admission = PreemptibleAdmission()
    started = asyncio.Event()

    async def background_job():
        async with admission.background():
            started.set()
            await asyncio.sleep(30)

    task = asyncio.create_task(background_job())
    await started.wait()
    waiter = asyncio.create_task(admission.acquire())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await waiter
    admission.release()


@pytest.mark.asyncio
async def test_a_swallowed_preemption_still_releases_and_balances():
    admission = PreemptibleAdmission()
    started, seen = asyncio.Event(), {}

    async def background_job():
        async with admission.background():
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                pass
        seen["cancelling"] = asyncio.current_task().cancelling()

    task = asyncio.create_task(background_job())
    await started.wait()
    await admission.acquire()
    await task
    assert seen == {"cancelling": 0}
    admission.release()


@pytest.mark.asyncio
async def test_wait_idle_waits_for_the_holder_and_every_foreground_waiter():
    admission = PreemptibleAdmission()
    await admission.wait_idle()
    await admission.acquire()
    idle = asyncio.create_task(admission.wait_idle())
    waiter = asyncio.create_task(admission.acquire())
    await settle()
    admission.release()
    await settle()
    # The waiter now holds the slot; idle is still pending.
    assert not idle.done()
    await waiter
    admission.release()
    async with asyncio.timeout(1):
        await idle


@pytest.mark.asyncio
async def test_a_cancelled_foreground_wait_leaves_no_phantom_waiter():
    admission = PreemptibleAdmission()
    await admission.acquire()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.01):
            await admission.acquire()
    admission.release()
    async with asyncio.timeout(1):
        await admission.wait_idle()
    async with admission.background():
        pass
