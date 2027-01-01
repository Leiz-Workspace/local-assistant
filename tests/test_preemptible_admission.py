"""ADR-207 §7.1: the CORE slot admits background work in one order; any foreground request preempts it."""

import asyncio
import contextlib

import pytest

from apps.harness import service
from apps.harness.service import (
    AdmissionBusy,
    AdmissionPreempted,
    CorePausedError,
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


# --- a paused CORE and background work ------------------------------------------------------------


@pytest.mark.asyncio
async def test_background_work_leaves_the_loop_to_others_while_core_is_paused():
    """The wait_turn() and background() loop of the memory and index jobs, on a free slot."""
    admission = PreemptibleAdmission()
    loop = asyncio.get_running_loop()
    asked, beats = [], 0

    def gate():
        # Without the wait the loop below never suspends: end it so the test can fail.
        asked.append(1)
        return object() if len(asked) < 5000 else None

    admission.pause_gate = gate

    async def worker():
        while True:
            await admission.wait_turn("index")
            try:
                async with admission.background():
                    return
            except AdmissionBusy:
                continue

    task = asyncio.create_task(worker())
    end = loop.time() + 0.3
    while loop.time() < end:
        await asyncio.sleep(0.01)
        beats += 1
    assert beats > 10 and len(asked) == 1 and not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not admission.in_use()


@pytest.mark.asyncio
async def test_a_foreground_request_is_served_while_background_work_sits_out_a_pause(
    monkeypatch,
):
    monkeypatch.setattr(service, "PAUSED_WAIT_SECONDS", 0.05)
    admission = PreemptibleAdmission()
    state = [object()]
    admission.pause_gate = lambda: state[0]

    async def refused():
        async with admission.background():
            raise AssertionError("not reached")

    task = asyncio.create_task(refused())
    await settle()
    state[0] = None
    async with asyncio.timeout(0.04):
        await admission.acquire()
    with pytest.raises(AdmissionBusy, match="core_paused"):
        await task
    admission.release()


# --- one order among the kinds of background work -------------------------------------------------


async def take_turn(admission, kind, order, hold=0):
    """Wait for a turn as the background jobs do, and note it once the slot is held."""
    while True:
        await admission.wait_turn(kind)
        try:
            async with admission.background():
                order.append(kind)
                await asyncio.sleep(hold)
                return
        except AdmissionBusy:
            continue


async def finish(*tasks):
    async with asyncio.timeout(2):
        await asyncio.gather(*tasks)


@pytest.mark.asyncio
async def test_the_turn_and_the_slot_are_taken_without_a_suspension():
    admission, ran = PreemptibleAdmission(), []
    asyncio.get_running_loop().call_soon(ran.append, "other")
    await admission.wait_turn("index")
    async with admission.background():
        assert ran == []


@pytest.mark.asyncio
async def test_memory_goes_first_although_it_asked_last():
    admission, order = PreemptibleAdmission(), []
    await admission.acquire()
    tasks = []
    for kind in ("pages", "index", "memory", "memory"):
        tasks.append(asyncio.create_task(take_turn(admission, kind, order)))
        await settle()
    assert order == []
    admission.release()
    await finish(*tasks)
    assert order == ["memory", "memory", "pages", "index"]


@pytest.mark.asyncio
async def test_the_other_kinds_alternate_however_many_wait():
    admission, order = PreemptibleAdmission(), []
    await admission.acquire()
    kinds = ["pages"] * 4 + ["index"] * 3
    tasks = [asyncio.create_task(take_turn(admission, kind, order)) for kind in kinds]
    await settle()
    admission.release()
    await finish(*tasks)
    assert order == ["pages", "index"] * 3 + ["pages"]
    assert admission._waiting == []


@pytest.mark.asyncio
async def test_a_kind_that_asks_again_at_once_does_not_pass_one_that_waits():
    admission, order = PreemptibleAdmission(), []

    async def worker(kind):
        for _ in range(3):
            await take_turn(admission, kind, order)

    await finish(worker("pages"), worker("index"))
    assert order == ["pages", "index"] * 3


@pytest.mark.asyncio
async def test_a_task_that_asks_again_at_once_does_not_pass_another_of_its_kind():
    admission, order = PreemptibleAdmission(), []

    async def worker(name):
        for _ in range(3):
            await admission.wait_turn("pages")
            async with admission.background():
                order.append(name)
                await asyncio.sleep(0)

    await finish(worker("first"), worker("second"))
    assert order == ["first", "second"] * 3


@pytest.mark.asyncio
async def test_people_go_before_every_background_turn():
    admission, order = PreemptibleAdmission(), []
    await admission.acquire()
    job = asyncio.create_task(take_turn(admission, "memory", order))
    await settle()
    person = asyncio.create_task(admission.acquire())
    await settle()
    admission.release()
    await person
    await settle()
    assert order == []
    admission.release()
    await finish(job)
    assert order == ["memory"]


@pytest.mark.asyncio
async def test_a_kind_that_is_always_preempted_does_not_hold_the_others_back():
    admission, order = PreemptibleAdmission(), []

    async def pages():
        while True:
            with contextlib.suppress(AdmissionPreempted):
                await take_turn(admission, "pages", order, hold=30)

    reader = asyncio.create_task(pages())
    await settle()
    index = asyncio.create_task(take_turn(admission, "index", order))
    await settle()
    assert order == ["pages"]
    async with admission:
        pass
    await finish(index)
    await settle()
    assert order == ["pages", "index", "pages"]
    reader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reader


@pytest.mark.asyncio
async def test_a_turn_that_is_let_go_keeps_its_place():
    """An index job yields to a memory job that rests; that must not cost it its turn."""
    admission, order = PreemptibleAdmission(), []
    await take_turn(admission, "index", order)
    await take_turn(admission, "pages", order)
    for _ in range(2):
        await admission.wait_turn("index")
    await admission.acquire()
    tasks = [
        asyncio.create_task(take_turn(admission, kind, order))
        for kind in ("pages", "index")
    ]
    await settle()
    admission.release()
    await finish(*tasks)
    assert order == ["index", "pages", "index", "pages"]


@pytest.mark.asyncio
async def test_a_cancelled_waiter_lets_the_next_kind_go():
    admission, order = PreemptibleAdmission(), []
    await take_turn(admission, "pages", order)
    await admission.acquire()
    pages = asyncio.create_task(take_turn(admission, "pages", order))
    await settle()
    index = asyncio.create_task(take_turn(admission, "index", order))
    await settle()
    # Both wake; the page task looks first and still sees the index job, whose turn it is.
    admission.release()
    index.cancel()
    await finish(pages)
    with pytest.raises(asyncio.CancelledError):
        await index
    assert order == ["pages", "pages"]
    assert admission._waiting == []


@pytest.mark.asyncio
async def test_a_task_cancelled_during_its_turn_lets_the_next_kind_go():
    admission, order = PreemptibleAdmission(), []
    index = asyncio.create_task(take_turn(admission, "index", order, hold=30))
    await settle()
    pages = asyncio.create_task(take_turn(admission, "pages", order))
    await settle()
    index.cancel()
    await finish(pages)
    assert index.cancelled() and order == ["index", "pages"]


@pytest.mark.asyncio
async def test_a_pause_refuses_turns_without_spinning_or_using_them_up(monkeypatch):
    monkeypatch.setattr(service, "PAUSED_WAIT_SECONDS", 0.05)
    admission, order, asked = PreemptibleAdmission(), [], []
    await take_turn(admission, "index", order)
    await take_turn(admission, "pages", order)
    state = [object()]

    def gate():
        # Without a wait the loop would never end: stop the pause so the test can fail.
        asked.append(1)
        return state[0] if len(asked) < 1000 else None

    admission.pause_gate = gate
    served = dict(admission._served)
    tasks = [
        asyncio.create_task(take_turn(admission, kind, order))
        for kind in ("pages", "index", "memory")
    ]
    await asyncio.sleep(0.22)
    # Three tasks, each asking about once in 50 ms.
    assert 3 <= len(asked) <= 18
    assert order == ["index", "pages"] and admission._served == served
    state[0] = None
    await finish(*tasks)
    assert sorted(order[2:]) == ["index", "memory", "pages"]


# --- when people last used CORE -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_last_foreground_is_the_time_of_the_last_foreground_release():
    admission, loop = PreemptibleAdmission(), asyncio.get_running_loop()
    # Nobody used CORE yet: any quiet time is already over.
    assert loop.time() - admission.last_foreground > 1e9
    began = loop.time()
    async with admission:
        assert admission.last_foreground < began
        await asyncio.sleep(0.02)
    ended = admission.last_foreground
    assert began + 0.01 < ended <= loop.time()
    await asyncio.sleep(0.02)
    await places(admission, [])
    admission.release()
    assert admission.last_foreground > ended


def test_a_release_outside_the_event_loop_is_noted_too():
    admission = PreemptibleAdmission()
    asyncio.run(admission.acquire())
    admission.release()
    assert admission.last_foreground > 0 and not admission.locked()


@pytest.mark.asyncio
async def test_last_foreground_ignores_background_work_even_when_preempted():
    admission, order = PreemptibleAdmission(), []
    await take_turn(admission, "pages", order)
    assert admission.last_foreground == float("-inf")
    job = asyncio.create_task(take_turn(admission, "pages", order, hold=30))
    await settle()
    await admission.acquire()
    with pytest.raises(AdmissionPreempted):
        await job
    # The person still holds the slot; only the release counts.
    assert admission.last_foreground == float("-inf")
    admission.release()
    assert admission.last_foreground > float("-inf")


# --- waiting with a place in the queue ------------------------------------------------------------


async def places(admission, seen, *, seconds=5, every=5):
    """Wait as a chat stream does, noting each place; the slot is held on return."""
    async with contextlib.aclosing(admission.queue(seconds, every)) as waiting:
        async for ahead in waiting:
            seen.append(ahead)


@pytest.mark.asyncio
async def test_a_free_slot_is_taken_without_a_place():
    admission, seen = PreemptibleAdmission(), []
    await places(admission, seen)
    assert seen == [] and admission.locked()
    admission.release()
    async with admission.background():
        # A background holder makes way; it is not a request ahead of the turn.
        assert admission._queue == []


@pytest.mark.asyncio
async def test_each_waiting_turn_sees_its_place_change_until_its_turn():
    admission, first, second = PreemptibleAdmission(), [], []
    await admission.acquire()
    one = asyncio.create_task(places(admission, first))
    await settle()
    two = asyncio.create_task(places(admission, second))
    await settle()
    assert (first, second) == ([1], [2])
    admission.release()
    await one
    await settle()
    assert (first, second) == ([1, 0], [2, 1]) and not two.done()
    admission.release()
    await two
    assert second == [2, 1, 0] and admission.locked()
    admission.release()
    assert not admission.in_use() and admission._queue == []


@pytest.mark.asyncio
async def test_a_waiting_turn_is_ahead_of_plain_foreground_requests_in_order():
    admission, seen, order = PreemptibleAdmission(), [], []

    async def plain(name):
        async with admission:
            order.append(name)

    await admission.acquire()
    before = asyncio.create_task(plain("before"))
    await settle()
    turn = asyncio.create_task(places(admission, seen))
    await settle()
    after = asyncio.create_task(plain("after"))
    await settle()
    admission.release()
    await turn
    await before
    order.append("turn")
    admission.release()
    await after
    assert order == ["before", "turn", "after"]
    assert (seen[0], seen[-1]) == (2, 0)


@pytest.mark.asyncio
async def test_an_unchanged_place_is_repeated():
    admission, seen = PreemptibleAdmission(), []
    await admission.acquire()
    task = asyncio.create_task(places(admission, seen, every=0.02))
    await asyncio.sleep(0.15)
    assert len(seen) >= 3 and set(seen) == {1}
    admission.release()
    await task
    assert seen[-1] == 0
    admission.release()


@pytest.mark.asyncio
async def test_a_wait_that_is_too_long_gives_its_place_back():
    admission, seen, behind = PreemptibleAdmission(), [], []
    await admission.acquire()
    late = asyncio.create_task(places(admission, seen, seconds=0.05))
    await settle()
    other = asyncio.create_task(places(admission, behind))
    with pytest.raises(TimeoutError):
        await late
    await settle()
    # The turn behind moves up at once.
    assert behind == [2, 1]
    admission.release()
    await other
    admission.release()
    async with asyncio.timeout(1):
        await admission.wait_idle()


@pytest.mark.asyncio
async def test_a_cancelled_wait_gives_its_place_back():
    admission, seen, behind = PreemptibleAdmission(), [], []
    await admission.acquire()
    gone = asyncio.create_task(places(admission, seen))
    await settle()
    other = asyncio.create_task(places(admission, behind))
    await settle()
    gone.cancel()
    with pytest.raises(asyncio.CancelledError):
        await gone
    await settle()
    assert behind == [2, 1]
    admission.release()
    await other
    admission.release()
    assert not admission.in_use() and admission._queue == []


@pytest.mark.asyncio
@pytest.mark.parametrize("steps", range(6))
async def test_a_cancel_around_the_handover_never_leaks_the_slot(steps):
    """The reader leaves some loop steps after the slot was released to it."""
    admission = PreemptibleAdmission()
    await admission.acquire()
    task = asyncio.create_task(places(admission, []))
    await settle()
    admission.release()
    for _ in range(steps):
        await asyncio.sleep(0)
    held = task.done()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    if held:
        admission.release()
    await settle()
    async with asyncio.timeout(1):
        await admission.wait_idle()
    async with admission.background():
        pass


@pytest.mark.asyncio
async def test_a_reader_that_leaves_on_its_turn_frame_gives_the_slot_back():
    admission = PreemptibleAdmission()
    await admission.acquire()
    waiting = admission.queue(5, 5)
    assert await anext(waiting) == 1
    admission.release()
    assert await anext(waiting) == 0
    assert admission.locked()
    await waiting.aclose()
    await settle()
    assert not admission.in_use()


@pytest.mark.asyncio
async def test_a_pause_reaches_a_turn_in_the_queue():
    admission, seen = PreemptibleAdmission(), []
    state = [None]
    admission.pause_gate = lambda: state[0]
    await admission.acquire()
    task = asyncio.create_task(places(admission, seen))
    await settle()
    state[0] = object()
    admission.release()
    with pytest.raises(CorePausedError):
        await task
    # And one that asks during the pause is refused at once, with no place.
    with pytest.raises(CorePausedError):
        await places(admission, [])
    assert seen == [1] and not admission.in_use()


# --- standing aside between two parts of a long turn -------------------------------------------


@pytest.mark.asyncio
async def test_standing_aside_does_nothing_while_nobody_waits():
    admission = PreemptibleAdmission()
    await admission.acquire()
    assert not admission.waited_for
    assert [ahead async for ahead in admission.aside(1, 1)] == []
    assert admission.last_foreground == float("-inf")
    admission.release()


@pytest.mark.asyncio
async def test_a_turn_that_stands_aside_lets_those_who_wait_go_first():
    """Background work stays out the whole time: the turn waits like everybody else."""
    admission, order = PreemptibleAdmission(), []

    async def other(name):
        async with admission:
            order.append(name)
            await asyncio.sleep(0)

    async def reading():
        await admission.wait_turn("pages")
        async with admission.background():
            order.append("background")

    await admission.acquire()
    pages = asyncio.create_task(reading())
    tasks = [asyncio.create_task(other(name)) for name in "ab"]
    await settle()
    assert admission.waited_for
    seen = [ahead async for ahead in admission.aside(1, 1)]
    order.append("turn")
    assert seen == [2, 1, 0] and admission.locked()
    await asyncio.gather(*tasks)
    await settle()
    assert order == ["a", "b", "turn"]
    admission.release()
    await pages
    assert order[-1] == "background"


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["stop", "timeout", "pause", "closed"])
async def test_a_turn_that_ends_while_aside_holds_nothing(end):
    """The one who went first keeps the slot, and no place is left behind."""
    admission, gate = PreemptibleAdmission(), asyncio.Event()
    state = [None]
    admission.pause_gate = lambda: state[0]

    async def other():
        async with admission:
            await gate.wait()

    async def turn(seconds):
        async for _ in admission.aside(seconds, 0.01):
            if end == "closed":
                return

    await admission.acquire()
    first = asyncio.create_task(other())
    await settle()
    places = turn(0.03 if end == "timeout" else 30)
    task = asyncio.create_task(places)
    await settle()
    if end == "stop":
        task.cancel()
    if end == "pause":
        state[0] = object()
    expected = dict(
        stop=asyncio.CancelledError, timeout=TimeoutError, pause=CorePausedError
    )
    async with asyncio.timeout(5):
        with (
            pytest.raises(expected[end])
            if end in expected
            else contextlib.nullcontext()
        ):
            await task
    await settle()
    assert admission.locked() and not admission.waited_for and not first.done()
    state[0] = None
    gate.set()
    await first
    assert not admission.locked()
    async with asyncio.timeout(1):
        await admission.acquire()
    admission.release()
