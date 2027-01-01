"""Test the records written about finished conversations, with a real store and a fake CORE."""

import asyncio
import contextlib
import json
import logging
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio

from apps.harness import chat_records as module
from apps.harness.chat_records import ChatRecords
from apps.harness.inference import IncompleteCompletion
from apps.harness.service import PreemptibleAdmission
from src.infrastructure.chat_store import ChatStore
from tests.test_chat_store import DAY, NOW, add, message, pair

ANSWER = dict(
    topic="Thuê kho",
    points=["Chốt 17.500.000 đồng một tháng.", "Ký ngày 12/12/2026."],
    other_words=["nhà xưởng"],
)


class World:
    """A store with one finished conversation, and a CORE that answers what the test says."""

    def __init__(self, root):
        """Open the store at a time when the conversation is long finished."""
        self.now = NOW
        self.store = ChatStore(root / "chats", lambda: self.now, reserve_bytes=0)
        self.admission = PreemptibleAdmission()
        self.service = SimpleNamespace(
            admission=self.admission, profile="core", inference=self
        )
        self.owner, self.asked, self.answer = uuid4(), [], None
        self.records = None
        self.keep("c1")

    def keep(self, chat):
        """Keep a conversation that is finished."""
        file = [dict(name="bao-gia.xlsx", content="x")]
        rows = [
            *pair(1, "Giá thuê kho?", "Chốt 17.500.000 đồng.", chat, attachments=file),
            *pair(2, "Cảm ơn " + "dài " * 400, "Vâng.", chat, NOW + 5),
        ]
        add(self.store, self.owner, *rows, chat=chat)
        self.now += DAY

    async def plan(self, messages, *, schema, max_output_tokens):
        """Answer as CORE does, or fail as the test says."""
        assert self.admission.taken == 1 and max_output_tokens == 1000
        self.asked.append(messages[0]["content"])
        answer = ANSWER
        if self.answer:
            answer = await self.answer() or ANSWER
        return json.dumps(answer), {}

    def start(self, **options):
        """Start the worker without a quiet time."""
        self.records = ChatRecords(self.store, self.service, quiet_seconds=0, **options)
        self.records.start()

    def record(self, chat="c1"):
        """The record of a conversation, or None."""
        found = self.store.transcript(self.owner, chat)
        return found and found["record"]

    async def until(self, condition):
        """Wait until something holds."""
        async with asyncio.timeout(20):
            while not condition():
                await asyncio.sleep(0.005)


@pytest_asyncio.fixture
async def world(tmp_path, monkeypatch):
    """Yield a world with short waits; the worker must leave CORE free."""
    for name in ("LOOK_SECONDS", "HOLD_SECONDS", "PAUSE_SECONDS", "FAULT_SECONDS"):
        monkeypatch.setattr(module, name, 0.01)
    made = World(tmp_path)
    yield made
    if made.records:
        await made.records.close()
    assert not made.admission.in_use()
    made.store.close()


@pytest.mark.asyncio
async def test_a_record_holds_only_numbers_that_were_said(world, caplog):
    caplog.set_level(logging.INFO)
    world.start()
    await world.until(world.record)
    record = world.record()
    # 12/12/2026 stands in no message.
    assert record["points"] == ["Chốt 17.500.000 đồng một tháng."]
    assert record["files"] == ["bao-gia.xlsx"] and record["questions"] == 2
    assert (record["first"], record["last"]) == (NOW, NOW + 6)
    (asked,) = world.asked
    data = json.loads(asked.split("\n\n", 1)[1])
    assert [list(line)[0] for line in data["messages"]] == ["user", "assistant"] * 2
    assert data["messages"][0]["files"] == ["bao-gia.xlsx"]
    assert "[…]" in data["messages"][2]["user"]
    await world.until(lambda: "points=1 dropped=1" in caplog.text)
    assert "17.500" not in caplog.text
    assert "bao-gia" not in caplog.text and "Thuê kho" not in caplog.text
    # Nothing new: CORE is not asked again.
    await asyncio.sleep(0.1)
    assert len(world.asked) == 1


@pytest.mark.asyncio
async def test_a_later_record_builds_on_the_one_before(world):
    world.start()
    await world.until(world.record)
    rev = world.store.listing(world.owner)["chats"][0][1]
    rows = [message("q3", "Đổi thành 18.000.000 đồng", createdAt=NOW + 9)]
    world.store.add_messages(world.owner, "c1", rev, rows)
    world.now += DAY
    await world.until(lambda: len(world.asked) == 2)
    data = json.loads(world.asked[1].split("\n\n", 1)[1])
    assert data["earlier_record"] == ["Chốt 17.500.000 đồng một tháng."]
    assert data["messages"] == [{"user": "Đổi thành 18.000.000 đồng"}]
    await world.until(lambda: world.record()["questions"] == 3)
    # A number of the record before counts as said, and its files stay.
    assert world.record()["points"] == ["Chốt 17.500.000 đồng một tháng."]
    assert world.record()["files"] == ["bao-gia.xlsx"]


def test_a_long_conversation_loses_its_oldest_messages():
    messages = [("user", f"tin {i} " + "x" * 600, []) for i in range(100, 0, -1)]
    asked = module.record_request(dict(record=None, messages=messages))
    assert len(asked) < module.INPUT_CHARS + len(module.QUESTION) + 100
    lines = json.loads(asked.split("\n\n", 1)[1])["messages"]
    assert lines[-1]["user"].startswith("tin 100 ")
    assert not lines[0]["user"].startswith("tin 1 ")


@pytest.mark.asyncio
async def test_a_person_goes_first_and_the_record_is_written_afterwards(world):
    begun, never = asyncio.Event(), asyncio.Event()

    async def slow():
        """Take long the first time."""
        if not begun.is_set():
            begun.set()
            await never.wait()

    world.answer = slow
    world.start()
    await begun.wait()
    async with asyncio.timeout(5):
        await world.admission.acquire()
    await asyncio.sleep(0.05)
    assert world.record() is None and len(world.asked) == 1
    world.admission.release()
    await world.until(world.record)
    assert len(world.asked) == 2


@pytest.mark.asyncio
async def test_a_measurement_or_a_paused_core_holds_it_back(world, monkeypatch):
    held = ["measurement_lock_held"]
    monkeypatch.setattr(module, "blocked", lambda admission, root: held and held[0])
    world.start()
    await asyncio.sleep(0.1)
    held[0] = "core_paused"
    await asyncio.sleep(0.1)
    assert world.asked == []
    held.clear()
    await world.until(world.record)


@pytest.mark.asyncio
async def test_a_conversation_that_fails_twice_is_left_until_it_changes(world):
    world.keep("c2")
    failures = iter(
        [IncompleteCompletion("INCOMPLETE"), dict(topic="x"), TimeoutError()]
    )

    async def fail():
        """Fail with an unfinished answer, a wrong one and one that takes too long."""
        failure = next(failures, None)
        if isinstance(failure, Exception):
            raise failure
        return failure

    world.answer = fail
    world.start()
    # Two failures of the newest, one of the other, and then its record.
    await world.until(lambda: world.record("c1"))
    await asyncio.sleep(0.1)
    assert len(world.asked) == 4 and world.record("c2") is None
    rev = {row[0]: row[1] for row in world.store.listing(world.owner)["chats"]}["c2"]
    world.store.add_messages(
        world.owner, "c2", rev, [message("q3", "còn nữa", chat="c2")]
    )
    world.now += DAY
    await world.until(lambda: world.record("c2"))


@pytest.mark.asyncio
async def test_core_being_away_is_not_the_fault_of_the_conversation(world):
    async def away():
        """Refuse the first five connections."""
        if len(world.asked) <= 5:
            raise httpx.ConnectError("refused")

    world.answer = away
    world.start()
    await world.until(world.record)
    assert len(world.asked) == 6


@pytest.mark.asyncio
async def test_a_conversation_deleted_meanwhile_gets_no_record(world):
    async def delete():
        """Delete the conversation while CORE writes."""
        world.store.delete(world.owner, [("c1", 99)])

    world.answer = delete
    world.start()
    await world.until(lambda: world.asked)
    await asyncio.sleep(0.1)
    assert world.store.search(world.owner, "kho nhà xưởng") == []
    assert len(world.asked) == 1


@pytest.mark.asyncio
async def test_other_stacks_write_no_records(world):
    world.service.profile = "image"
    world.start()
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(0.1):
            await world.until(lambda: world.asked)
    assert world.asked == []
